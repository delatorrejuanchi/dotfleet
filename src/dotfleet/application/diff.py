"""Pure semantic diff comparing installed account state against committed source."""

import dataclasses

from dotfleet import contract
from dotfleet.application import content_preview, fleet, outcomes
from dotfleet.contract import filesystem
from dotfleet.domain import (
    observation,
    permissions,
    routing,
    source,
    structured,
)


@dataclasses.dataclass(frozen=True, slots=True)
class InvalidStructuredDiff:
    destination: filesystem.DestinationPath
    resource_kind: contract.ResourceKind


@dataclasses.dataclass(frozen=True, slots=True)
class ScopeChangeDiff:
    previous_kind: contract.ResourceKind
    desired: source.DesiredResource


type ModeDiff = filesystem.FileMode | permissions.ModeComparison


@dataclasses.dataclass(frozen=True, slots=True)
class WholeFileDiff:
    destination: filesystem.DestinationPath
    installed: filesystem.ContentSnapshot
    source: filesystem.AcceptedContent
    mode_diff: ModeDiff | None


@dataclasses.dataclass(frozen=True, slots=True)
class StructuredNonFileDiff:
    destination: filesystem.DestinationPath
    resource_kind: contract.ResourceKind
    observed_kind: str
    withdrawn: bool


@dataclasses.dataclass(frozen=True, slots=True)
class StructuredKeyDiff:
    destination: filesystem.DestinationPath
    resource_kind: contract.ResourceKind
    values: tuple[content_preview.OwnedPathView, ...]
    mode_diff: ModeDiff | None


type ResourceDiff = (
    InvalidStructuredDiff
    | ScopeChangeDiff
    | WholeFileDiff
    | StructuredNonFileDiff
    | StructuredKeyDiff
)


@dataclasses.dataclass(frozen=True, slots=True)
class EvaluatedTargetDiff:
    target_definition: routing.TargetDefinition
    resources: tuple[ResourceDiff, ...]


type TargetDiff = outcomes.BlockedTarget | EvaluatedTargetDiff


@dataclasses.dataclass(frozen=True, slots=True)
class DiffReport:
    targets: tuple[TargetDiff, ...]

    @property
    def has_blocks(self) -> bool:
        return any(
            isinstance(target, outcomes.BlockedTarget) for target in self.targets
        )

    @property
    def has_errors(self) -> bool:
        return any(
            isinstance(res, InvalidStructuredDiff | ScopeChangeDiff)
            for target in self.targets
            if isinstance(target, EvaluatedTargetDiff)
            for res in target.resources
        )


def _diff_resource(
    resource: observation.ResourceState,
) -> ResourceDiff | None:
    dest = resource.observed.destination
    observed = resource.observed
    desired = resource.desired
    previous = resource.previous
    kind = resource.resource_kind

    if resource.requires_withdrawal:
        assert previous is not None and desired is not None
        return ScopeChangeDiff(previous.resource_kind, desired)

    modes = permissions.compare(resource)
    mode_diff = (
        modes
        if modes and modes.kind is permissions.ModeRelation.DIFFERENT
        else resource.creation_mode
    )
    if kind.is_document:
        return _diff_structured(resource, mode_diff)

    requested = resource.comparison_source
    if observed.content == requested and mode_diff is None:
        return None
    return WholeFileDiff(dest, observed.content, requested, mode_diff)


def _diff_structured(
    resource: observation.ResourceState,
    mode_diff: ModeDiff | None,
) -> ResourceDiff | None:
    dest = resource.destination
    kind = resource.resource_kind
    observed = resource.observed
    desired = resource.desired
    if isinstance(observed.content, filesystem.MissingContent):
        if desired is None:
            return None
    elif not isinstance(observed.content, filesystem.FileContent):
        return StructuredNonFileDiff(
            destination=dest,
            resource_kind=kind,
            observed_kind=observed.content.kind,
            withdrawn=desired is None,
        )

    try:
        paths = resource.changed_paths(resource.source_document)
    except structured.StructuredContentError:
        return InvalidStructuredDiff(destination=dest, resource_kind=kind)

    if not paths and mode_diff is None:
        return None

    return StructuredKeyDiff(
        destination=dest,
        resource_kind=kind,
        values=content_preview.compared_values(resource, paths).paths,
        mode_diff=mode_diff,
    )


def build_diff(
    inspection: fleet.FleetInspection,
    *,
    destinations: tuple[filesystem.DestinationPath, ...] = (),
) -> DiffReport:
    """Include only requested destinations, counting unchanged paths as matches."""
    requested = set(destinations)
    unmatched = requested.copy()
    blocked: list[outcomes.BlockedTarget] = []
    targets: list[TargetDiff] = []

    for target in inspection.targets:
        if isinstance(target, outcomes.BlockedTarget):
            blocked.append(target)
            targets.append(target)
            continue
        diffs: list[ResourceDiff] = []
        states = target.inspection.resources_for(target.desired)
        for state in states:
            dest = state.destination
            if requested and dest not in requested:
                continue
            unmatched.discard(dest)
            item = _diff_resource(state)
            if item is not None:
                diffs.append(item)
        targets.append(
            EvaluatedTargetDiff(
                target_definition=target.desired.target_definition,
                resources=tuple(diffs),
            )
        )

    if unmatched and len(blocked) < len(targets):
        raise outcomes.UnmatchedDestinationError(min(unmatched), tuple(blocked))

    return DiffReport(targets=tuple(targets))
