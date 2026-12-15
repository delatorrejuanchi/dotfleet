"""Pure semantic status projection of accepted history, current facts, and plan."""

import dataclasses
import enum
import pathlib
import typing
from collections.abc import Mapping

from dotfleet import contract
from dotfleet.application import compile_source, fleet, outcomes
from dotfleet.contract import filesystem
from dotfleet.domain import (
    deployment,
    document_keys,
    key_path,
    observation,
    ownership,
    permissions,
    routing,
    selection,
    source,
    structured,
    transition,
)


class ResourceOwnership(enum.StrEnum):
    NEW = "new"
    OWNED = "owned"
    WITHDRAWN = "withdrawn"


@dataclasses.dataclass(frozen=True, slots=True)
class ComparisonEqual:
    pass


@dataclasses.dataclass(frozen=True, slots=True)
class PermissionsOnly:
    """Content matches, but whole-file permissions differ."""


@dataclasses.dataclass(frozen=True, slots=True)
class ComparisonDifferent:
    paths: tuple[key_path.KeyPath, ...] = ()
    detail: str | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class ComparisonInapplicable:
    detail: str


@dataclasses.dataclass(frozen=True, slots=True)
class ComparisonUnavailable:
    detail: str


type ComparisonState = (
    ComparisonEqual
    | PermissionsOnly
    | ComparisonDifferent
    | ComparisonInapplicable
    | ComparisonUnavailable
)


type ModeComparison = permissions.ModeComparison | ComparisonInapplicable


@dataclasses.dataclass(frozen=True, slots=True)
class ResourceStatus:
    destination: filesystem.DestinationPath
    ownership: ResourceOwnership
    resource_kind: contract.ResourceKind
    previous_resource_kind: contract.ResourceKind | None
    kept_difference: ComparisonState
    current_source_difference: ComparisonState
    source_change: ComparisonState
    installed_change: ComparisonState
    mode_difference: ModeComparison
    kept_mode: ownership.FilePermissions | None
    filesystem_action: transition.FilesystemAction | None
    ownership_action: deployment.OwnershipAction | None
    key_changes: deployment.KeyChanges
    selected_source: compile_source.SelectedSource | None
    has_explanation: bool


@dataclasses.dataclass(frozen=True, slots=True)
class ReadyStatus:
    kind: typing.Literal["clean", "applicable"]
    operation_count: int


@dataclasses.dataclass(frozen=True, slots=True)
class ConflictedStatus:
    conflicts: tuple[transition.Conflict, ...]
    held_destinations: tuple[filesystem.DestinationPath, ...]
    kind: typing.Literal["blocked"] = dataclasses.field(default="blocked", init=False)


def _summary(result: transition.ReconciliationResult) -> ReadyStatus | ConflictedStatus:
    """Keep counts and held paths, never operation contents or apply state."""
    match result:
        case transition.CleanReconciliation():
            return ReadyStatus(result.kind, 0)
        case transition.ApplicableReconciliation(change):
            return ReadyStatus(result.kind, len(change.filesystem_operations))
        case transition.BlockedReconciliation(conflicts, held):
            return ConflictedStatus(conflicts, tuple(op.destination for op in held))


@dataclasses.dataclass(frozen=True, slots=True)
class EvaluatedTargetStatus:
    target_definition: routing.TargetDefinition
    needs_enrollment: bool
    reconciliation: ReadyStatus | ConflictedStatus
    resources: tuple[ResourceStatus, ...]


type TargetStatus = outcomes.BlockedTarget | EvaluatedTargetStatus


@dataclasses.dataclass(frozen=True, slots=True)
class StatusReport:
    source_revision: source.SourceRevision
    selection: selection.FleetSelection
    source_path: pathlib.Path | None
    worktree_dirty: bool
    targets: tuple[TargetStatus, ...]

    @property
    def has_blocks(self) -> bool:
        return any(
            isinstance(target, outcomes.BlockedTarget)
            or isinstance(target.reconciliation, ConflictedStatus)
            for target in self.targets
        )


def build_status(
    prepared: fleet.PreparedFleetDeployment,
    *,
    fleet_selection: selection.FleetSelection,
    source_path: pathlib.Path | None = None,
    worktree_dirty: bool = False,
    committed_source: compile_source.CommittedSource | None = None,
) -> StatusReport:
    """Build a pure typed status report from a prepared fleet deployment."""
    if (
        committed_source is not None
        and committed_source.source_revision != prepared.source_revision
    ):
        raise ValueError("status explanations must match the prepared source revision")
    explanations = (
        committed_source.layout.selected if committed_source is not None else None
    )
    targets: list[TargetStatus] = []
    for target in prepared.targets:
        if isinstance(target, outcomes.BlockedTarget):
            targets.append(target)
            continue
        plan = target.plan
        resources: list[ResourceStatus] = []
        for resource in plan.resources:
            destination = resource.state.destination
            resources.append(
                _resource_status(
                    resource,
                    selected_source=explanations.get(destination)
                    if explanations is not None
                    else None,
                    has_explanation=explanations is not None,
                )
            )
        targets.append(
            EvaluatedTargetStatus(
                target_definition=target.target_definition,
                needs_enrollment=target.needs_enrollment,
                reconciliation=_summary(plan.reconciliation),
                resources=tuple(resources),
            )
        )
    return StatusReport(
        source_revision=prepared.source_revision,
        selection=fleet_selection,
        source_path=source_path,
        worktree_dirty=worktree_dirty,
        targets=tuple(targets),
    )


def _resource_status(
    resource: deployment.ResourcePlan,
    *,
    selected_source: compile_source.SelectedSource | None,
    has_explanation: bool,
) -> ResourceStatus:
    previous = resource.state.previous
    desired = resource.state.desired
    observed = resource.state.observed
    kind = resource.state.resource_kind
    change = resource.state.kind_change
    ownership_kind = (
        ResourceOwnership.NEW
        if previous is None
        else ResourceOwnership.WITHDRAWN
        if desired is None
        else ResourceOwnership.OWNED
    )
    if previous is None:
        kept_difference = installed_change = ComparisonInapplicable(
            "no accepted history"
        )
        source_change = ComparisonInapplicable("no previous source intent")
    else:
        kept_difference = _compare(previous.declared, previous.accepted)
        installed_change = _since(previous, resource.state, installed=True)
        source_change = (
            ComparisonDifferent(detail="resource kind is changing")
            if change
            else _since(previous, resource.state, installed=False)
        )
    mode_difference: ModeComparison = (
        ComparisonInapplicable("no current source file mode")
        if desired is None or isinstance(desired, source.SymbolicLinkResource)
        else permissions.compare(resource.state)
        or ComparisonInapplicable("no installed file mode")
    )
    prior = ownership.accepted_permissions(previous)
    current = _current_difference(resource.state)
    if prior:
        kept_difference = _with_permissions(
            kept_difference, prior.source_mode, prior.accepted_mode
        )
        installed_change = _with_permissions(
            installed_change, prior.accepted_mode, observed.mode
        )
    if isinstance(desired, source.WholeFileResource):
        current = _with_permissions(current, desired.mode, observed.mode)
        if prior:
            source_change = _with_permissions(
                source_change, prior.source_mode, desired.mode
            )
    return ResourceStatus(
        destination=observed.destination,
        ownership=ownership_kind,
        resource_kind=kind,
        previous_resource_kind=change[0] if change else None,
        kept_difference=kept_difference,
        current_source_difference=current,
        source_change=source_change,
        installed_change=installed_change,
        mode_difference=mode_difference,
        kept_mode=prior if prior and prior.is_kept else None,
        filesystem_action=(
            None if resource.operation is None else resource.operation.action
        ),
        ownership_action=resource.ownership_action,
        key_changes=resource.key_changes(),
        selected_source=selected_source,
        has_explanation=has_explanation,
    )


type Mode = filesystem.FileMode | filesystem.ObservedMode | None


def _with_permissions(
    content: ComparisonState, left: Mode, right: Mode
) -> ComparisonState:
    if (
        isinstance(content, ComparisonEqual)
        and left
        and right
        and left.value != right.value
    ):
        return PermissionsOnly()
    return content


type Fingerprint = contract.Digest | Mapping[str, object] | None


def _compare(left: Fingerprint, right: Fingerprint) -> ComparisonState:
    if left == right:
        return ComparisonEqual()
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return ComparisonDifferent(document_keys.different_paths(left, right))
    return ComparisonDifferent()


def _since(
    history: ownership.OwnershipEntry,
    state: observation.ResourceState,
    *,
    installed: bool,
) -> ComparisonState:
    """Check only the earlier scope on disk. Git may also add new keys."""
    previous = history.accepted if installed else history.declared
    if not installed and isinstance(history, ownership.DocumentHistory):
        declaration = state.source_document
        if declaration is None:
            return ComparisonDifferent(
                document_keys.different_paths(history.declared, {})
            )
        return _compare(
            history.declared,
            document_keys.fingerprints(history.resource_kind, declaration.values),
        )
    content = state.observed.content if installed else state.comparison_source
    if isinstance(content, filesystem.MissingContent):
        return _compare(previous, None)
    if isinstance(history, ownership.DocumentHistory):
        try:
            document = state.installed_document
        except structured.StructuredContentError:
            return _unavailable(history.resource_kind)
        if document is None:
            return ComparisonDifferent()
        return _compare(previous, ownership.accepted_keys(history.declared, document))
    match history, content:
        case (ownership.WholeFileHistory(), filesystem.FileContent()) | (
            ownership.SymbolicLinkHistory(),
            filesystem.SymbolicLinkContent(),
        ):
            return _compare(previous, ownership.fingerprint(content))
    return ComparisonDifferent()


def _unavailable(kind: contract.ResourceKind) -> ComparisonUnavailable:
    return ComparisonUnavailable(
        f"content cannot be explained under {kind.value} ownership"
    )


def _current_difference(state: observation.ResourceState) -> ComparisonState:
    if state.requires_withdrawal:
        return ComparisonUnavailable("resource kind is changing")
    installed = state.observed.content
    declared = state.comparison_source
    if installed == declared:
        return ComparisonEqual()
    kind = state.resource_kind
    if kind.is_document and isinstance(installed, filesystem.FileContent):
        try:
            paths = state.changed_paths(state.source_document)
        except structured.StructuredContentError:
            return _unavailable(kind)
        return ComparisonDifferent(paths) if paths else ComparisonEqual()
    return ComparisonDifferent()
