"""Inspect accounts in parallel and apply planned changes in order."""

import collections.abc
import dataclasses
import typing

from dotfleet import contract
from dotfleet.adapters import cancellation
from dotfleet.application import compile_source, concurrency, outcomes
from dotfleet.contract import filesystem
from dotfleet.domain import (
    deployment,
    failure,
    observation,
    policy,
    routing,
    source,
    transition,
)


class TargetConnection(typing.Protocol):
    def apply(self, plan: deployment.TargetPlan) -> deployment.ApplyOutcome: ...


@dataclasses.dataclass(frozen=True, slots=True)
class SelectedTarget:
    connection: TargetConnection = dataclasses.field(compare=False, repr=False)
    inspection: observation.TargetInspection


class TargetResolver(typing.Protocol):
    def __call__(
        self,
        definition: routing.TargetDefinition,
        desired_destinations: tuple[filesystem.DestinationPath, ...],
        /,
        *,
        cancel: cancellation.Cancellation | None = None,
    ) -> SelectedTarget: ...


@dataclasses.dataclass(frozen=True, slots=True)
class PreparedTarget:
    plan: deployment.TargetPlan
    connection: TargetConnection = dataclasses.field(compare=False, repr=False)

    @property
    def target_definition(self) -> routing.TargetDefinition:
        return self.plan.desired_resource_set.target_definition

    @property
    def needs_enrollment(self) -> bool:
        return (
            self.plan.inspection.target_observation.membership
            is not contract.SourceMembership.ENROLLED
        )


type TargetSelection = routing.TargetDefinition | outcomes.BlockedTarget
type TargetPreparation = PreparedTarget | outcomes.BlockedTarget


@dataclasses.dataclass(frozen=True, slots=True)
class PreparedFleetDeployment:
    source_revision: source.SourceRevision
    targets: tuple[TargetPreparation, ...]

    def __post_init__(self) -> None:
        identities = tuple(
            target.target_definition.target_identity
            for target in self.targets
            if isinstance(target, PreparedTarget)
        )
        if len(identities) != len(set(identities)):
            raise ValueError("prepared fleet account identities must be unique")
        for target in self.targets:
            if not isinstance(target, PreparedTarget):
                continue
            if target.plan.desired_resource_set.source_revision != self.source_revision:
                raise ValueError("prepared target must match the fleet source revision")
            if target.plan.resolution_policy.rules and len(self.targets) != 1:
                raise ValueError("explicit choices require a single account")


@dataclasses.dataclass(frozen=True, slots=True)
class TargetInputs:
    desired: source.DesiredResourceSet
    inspection: observation.TargetInspection
    connection: TargetConnection = dataclasses.field(compare=False, repr=False)


@dataclasses.dataclass(frozen=True, slots=True)
class FleetInspection:
    """A comparison needs the source and account, but no deployment decisions."""

    source_revision: source.SourceRevision
    targets: tuple[TargetInputs | outcomes.BlockedTarget, ...]

    def prepare(
        self, choices: policy.ResolutionPolicy = policy.DEFAULT_POLICY
    ) -> PreparedFleetDeployment:
        if choices.rules and len(self.targets) != 1:
            raise ValueError("explicit choices require a single account")
        prepared: list[TargetPreparation] = []
        for target in self.targets:
            if isinstance(target, outcomes.BlockedTarget):
                prepared.append(target)
                continue
            plan = deployment.TargetPlan(target.desired, target.inspection, choices)
            prepared.append(PreparedTarget(plan, target.connection))
        return PreparedFleetDeployment(self.source_revision, tuple(prepared))


@dataclasses.dataclass(frozen=True, slots=True)
class AttemptStarted:
    target: routing.TargetDefinition
    operations: tuple[outcomes.OperationRef, ...]


@dataclasses.dataclass(frozen=True, slots=True)
class AppliedTarget:
    target: routing.TargetDefinition
    outcome: deployment.ApplyOutcome
    operations: tuple[outcomes.OperationRef, ...]


@dataclasses.dataclass(frozen=True, slots=True)
class RejectedTarget:
    target: routing.TargetDefinition
    detail: str


@dataclasses.dataclass(frozen=True, slots=True)
class FailedTarget:
    target: routing.TargetDefinition
    detail: str


type FleetTargetResult = AppliedTarget | RejectedTarget | FailedTarget
type FleetProgress = AttemptStarted | FleetTargetResult


@dataclasses.dataclass(frozen=True, slots=True)
class CleanTarget:
    target: routing.TargetDefinition


@dataclasses.dataclass(frozen=True, slots=True)
class ConflictedTarget:
    target: routing.TargetDefinition
    conflicts: tuple[transition.Conflict, ...]
    resolution_policy: policy.ResolutionPolicy


@dataclasses.dataclass(frozen=True, slots=True)
class InterruptedTarget:
    target: routing.TargetDefinition


@dataclasses.dataclass(frozen=True, slots=True)
class SkippedTarget:
    target: routing.TargetDefinition
    signal: contract.Interruption


type InactiveTarget = outcomes.BlockedTarget | CleanTarget | ConflictedTarget
type DeploymentProgress = InactiveTarget | FleetProgress
type DeploymentResult = (
    InactiveTarget | FleetTargetResult | InterruptedTarget | SkippedTarget
)


@dataclasses.dataclass(frozen=True, slots=True)
class DeploymentReport:
    source_revision: source.SourceRevision
    targets: tuple[DeploymentResult, ...]
    interrupted: contract.Interruption | None


def _inspect_one(
    committed_source: compile_source.CommittedSource,
    definition: TargetSelection,
    resolver: TargetResolver,
    token: cancellation.Cancellation,
) -> TargetInputs | outcomes.BlockedTarget:
    if isinstance(definition, outcomes.BlockedTarget):
        return definition
    try:
        selected = resolver(
            definition, committed_source.layout.destinations, cancel=token
        )
        observed = selected.inspection.target_observation
        try:
            desired = compile_source.compile_source(
                committed_source, definition, observed.operating_system
            )
        except ValueError as error:
            return outcomes.BlockedTarget(
                selector=definition.selector,
                reason=failure.BlockReason.SOURCE_INVALID,
                detail=str(error),
                target_identity=definition.target_identity,
                route=definition.access_route,
            )
        return TargetInputs(desired, selected.inspection, selected.connection)
    except cancellation.CancelledError:
        raise
    except (
        failure.TrustFailure,
        failure.TargetNotEnrolled,
        failure.TargetObservationUnsupported,
        failure.TargetAuthenticationFailed,
        failure.TargetBusy,
        failure.TargetStateInvalid,
        failure.TargetExecutionFailed,
        OSError,
    ) as error:
        return outcomes.BlockedTarget.from_error(
            definition.selector, error, definition=definition
        )


def inspect_fleet(
    committed_source: compile_source.CommittedSource,
    definitions: tuple[TargetSelection, ...],
    resolver: TargetResolver,
) -> FleetInspection:
    identities = [
        d.target_identity
        for d in definitions
        if isinstance(d, routing.TargetDefinition)
    ]
    if not definitions or len(set(identities)) != len(identities):
        raise ValueError(
            "fleet inspection requires a nonempty selection of unique targets"
        )
    targets = concurrency.map_parallel(
        definitions,
        lambda definition, token: _inspect_one(
            committed_source, definition, resolver, token
        ),
    )
    return FleetInspection(committed_source.source_revision, targets)


def apply_fleet(
    prepared: PreparedFleetDeployment,
) -> collections.abc.Iterator[FleetProgress]:
    """Submit applicable plans in order, stopping on immediate or deferred signals."""
    for item in prepared.targets:
        if not isinstance(item, PreparedTarget):
            continue
        result = item.plan.reconciliation
        if not isinstance(result, transition.ApplicableReconciliation):
            continue
        definition = item.target_definition
        operations = tuple(
            outcomes.OperationRef.from_operation(op)
            for op in result.transition.filesystem_operations
        )
        yield AttemptStarted(definition, operations)
        try:
            outcome = item.connection.apply(item.plan)
        except (
            failure.DeploymentRejected,
            failure.TargetIdentityMismatch,
            failure.TargetNotEnrolled,
        ) as error:
            # The target checks membership under the lock before accepting changes.
            yield RejectedTarget(definition, str(error))
        except (OSError, RuntimeError, ValueError) as error:
            yield FailedTarget(definition, str(error))
        else:
            yield AppliedTarget(definition, outcome, operations)
            if outcome.interrupted is not None:
                return


def _before_apply(item: TargetPreparation) -> InactiveTarget | routing.TargetDefinition:
    if isinstance(item, outcomes.BlockedTarget):
        return item
    target = item.target_definition
    match item.plan.reconciliation:
        case transition.CleanReconciliation():
            return CleanTarget(target)
        case transition.BlockedReconciliation(conflicts=conflicts):
            return ConflictedTarget(target, conflicts, item.plan.resolution_policy)
        case transition.ApplicableReconciliation():
            return target


def run_deployment(
    prepared: PreparedFleetDeployment,
    progress: collections.abc.Callable[[DeploymentProgress], None] | None = None,
) -> DeploymentReport:
    """Preserve completed outcomes if interrupted during or between submissions."""
    initial = tuple(map(_before_apply, prepared.targets))
    completed: dict[contract.TargetIdentity, FleetTargetResult] = {}
    active: routing.TargetDefinition | None = None
    interrupted: contract.Interruption | None = None
    try:
        if progress is not None:
            for item in initial:
                if not isinstance(item, routing.TargetDefinition):
                    progress(item)
        for event in apply_fleet(prepared):
            if isinstance(event, AttemptStarted):
                if progress is not None:
                    progress(event)
                active = event.target
                continue
            completed[event.target.target_identity] = event
            active = None
            if isinstance(event, AppliedTarget):
                interrupted = event.outcome.interrupted
            if progress is not None:
                progress(event)
    except KeyboardInterrupt:
        interrupted = interrupted or contract.Interruption.SIGINT

    results: list[DeploymentResult] = []
    for item in initial:
        if not isinstance(item, routing.TargetDefinition):
            results.append(item)
        elif item.target_identity in completed:
            results.append(completed[item.target_identity])
        elif item == active:
            results.append(InterruptedTarget(item))
        else:
            assert interrupted is not None
            results.append(SkippedTarget(item, interrupted))
    return DeploymentReport(prepared.source_revision, tuple(results), interrupted)
