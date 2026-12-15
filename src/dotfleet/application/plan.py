"""Immutable deployment-plan projection with explicit content disclosure."""

import dataclasses
import itertools
import pathlib
from collections.abc import Mapping

from dotfleet import contract
from dotfleet.application import content_preview, fleet, outcomes
from dotfleet.application.content_preview import (
    ContentPreview,
    OwnedKeyEffectsView,
)
from dotfleet.contract import filesystem
from dotfleet.domain import (
    deployment,
    document_keys,
    key_path,
    observation,
    ownership,
    policy,
    routing,
    selection,
    source,
    structured,
    transition,
)


@dataclasses.dataclass(frozen=True, slots=True)
class NewFileSummary:
    byte_count: int
    line_count: int | None
    resource_kind: contract.ResourceKind


@dataclasses.dataclass(frozen=True, slots=True)
class FileWriteView:
    ref: outcomes.FileOperationRef
    old_kind: str
    preview: ContentPreview | NewFileSummary


@dataclasses.dataclass(frozen=True, slots=True)
class LinkWriteView:
    ref: outcomes.OperationRef
    target: filesystem.RelativeLinkTarget
    installed: content_preview.ContentFact


@dataclasses.dataclass(frozen=True, slots=True)
class RemoveView:
    ref: outcomes.OperationRef
    installed: content_preview.ContentFact


@dataclasses.dataclass(frozen=True, slots=True)
class ModeView:
    ref: outcomes.FileOperationRef


type OperationView = FileWriteView | LinkWriteView | RemoveView | ModeView


@dataclasses.dataclass(frozen=True, slots=True)
class ConflictView:
    metadata: transition.Conflict
    preview: ContentPreview
    missing: bool
    withdrawn: bool
    installed_mode: filesystem.ObservedMode | None
    creation_mode: filesystem.FileMode | None


@dataclasses.dataclass(frozen=True, slots=True)
class ForgetKeptMode:
    accepted_mode: filesystem.ObservedMode


@dataclasses.dataclass(frozen=True, slots=True)
class InstalledChoiceView:
    retained: bool
    installed_kind: str
    preview: ContentPreview


@dataclasses.dataclass(frozen=True, slots=True)
class ReleaseView:
    """Presence in the resulting merged document, independent of ownership."""

    present: tuple[key_path.KeyPath, ...]
    empty_parents: tuple[key_path.KeyPath, ...]

    def overlaps(self, claimed: tuple[key_path.KeyPath, ...]) -> bool:
        # Each side contains only leaves. An ancestor sorts immediately
        # before its first descendant on the other side.
        paths = sorted((*self.present, *claimed))
        return any(a.overlaps(b) for a, b in itertools.pairwise(paths))


@dataclasses.dataclass(frozen=True, slots=True)
class OwnershipChangeView:
    action: deployment.OwnershipAction
    key_changes: deployment.KeyChanges
    release: ReleaseView | None
    adoption_kind: contract.ResourceKind | None
    permission_change: ownership.FilePermissions | ForgetKeptMode | None
    installed_choice: InstalledChoiceView | None
    implied_by_operation: bool


@dataclasses.dataclass(frozen=True, slots=True)
class ResolutionView:
    decision: transition.ResolutionDecision
    overridden: tuple[key_path.KeyPath, ...]
    preview: ContentPreview


@dataclasses.dataclass(frozen=True, slots=True)
class CleanPlanView:
    pass


@dataclasses.dataclass(frozen=True, slots=True)
class ConflictedPlanView:
    conflicts: tuple[ConflictView, ...]
    held_operations: tuple[outcomes.OperationRef, ...]


@dataclasses.dataclass(frozen=True, slots=True)
class ResourcePlanView:
    """The effects of one admitted decision, kept together for review."""

    destination: filesystem.DestinationPath
    ownership: OwnershipChangeView | None
    resolutions: tuple[ResolutionView, ...]
    operation: OperationView | None


@dataclasses.dataclass(frozen=True, slots=True)
class ApplicablePlanView:
    resources: tuple[ResourcePlanView, ...]
    missing_parents: tuple[filesystem.DestinationPath, ...]

    @property
    def operations(self) -> tuple[OperationView, ...]:
        return tuple(row.operation for row in self.resources if row.operation)


type PlanStateView = CleanPlanView | ConflictedPlanView | ApplicablePlanView


@dataclasses.dataclass(frozen=True, slots=True)
class EvaluatedTargetPlanView:
    selector: selection.TargetSelector
    target_identity: contract.TargetIdentity
    route: routing.AccessRoute
    needs_enrollment: bool
    resolution_policy: policy.ResolutionPolicy
    state: PlanStateView


type TargetPlanView = outcomes.BlockedTarget | EvaluatedTargetPlanView


@dataclasses.dataclass(frozen=True, slots=True)
class PlanReport:
    source_revision: source.SourceRevision
    selection: selection.FleetSelection
    source_path: pathlib.Path | None
    targets: tuple[TargetPlanView, ...]

    @property
    def has_blocks(self) -> bool:
        return any(
            isinstance(target, outcomes.BlockedTarget)
            or isinstance(target.state, ConflictedPlanView)
            for target in self.targets
        )


def _key_effects(
    state: observation.ResourceState,
    *,
    materialized: structured.Document | None = None,
) -> OwnedKeyEffectsView | content_preview.NoContentPreview:
    observed = state.observed.content
    after = materialized or state.source_document
    paths = state.changed_paths(after)
    if not paths:
        if state.desired is None and materialized is None:
            return content_preview.NoContentPreview()
        outcome = (
            content_preview.OwnedEffectsKind.NO_MANAGED_KEYS
            if not isinstance(observed, filesystem.FileContent)
            else content_preview.OwnedEffectsKind.NO_SEMANTIC_CHANGE
            if materialized
            else content_preview.OwnedEffectsKind.ALREADY_MATCHES
        )
        return OwnedKeyEffectsView(outcome)
    return content_preview.compared_values(state, paths, materialized=materialized)


def _installed_fact(state: observation.ResourceState) -> content_preview.ContentFact:
    """Managing keys never grants a preview of the containing file or link."""
    if state.resource_kind.is_document:
        return content_preview.ContentFact(state.observed.content.kind)
    return content_preview.content_fact(state.observed.content)


def _conflict_preview(
    conflict: transition.Conflict,
    state: observation.ResourceState,
) -> ContentPreview:
    if state.requires_withdrawal:
        return content_preview.NoContentPreview()
    kind = state.resource_kind
    observed, desired = state.observed.content, state.desired_content
    if kind.is_document:
        if conflict.paths:
            return content_preview.compared_values(state, conflict.paths)
        if isinstance(observed, filesystem.MissingContent) and state.desired:
            return _key_effects(state)
        return content_preview.ContentFactsView(
            (("installed", _installed_fact(state)),)
        )
    if (
        isinstance(desired, filesystem.FileContent)
        and isinstance(observed, filesystem.FileContent)
        and desired != observed
    ):
        return content_preview.WholeFileDiffView(
            conflict.destination,
            observed.content,
            desired.content,
            "installed",
            "source",
        )
    facts = [("installed", _installed_fact(state))]
    if desired is not None:
        facts.append(("source", content_preview.content_fact(desired)))
    return content_preview.ContentFactsView(tuple(facts))


def _conflict_view(
    conflict: transition.Conflict,
    state: observation.ResourceState,
) -> ConflictView:
    return ConflictView(
        metadata=conflict,
        preview=_conflict_preview(conflict, state),
        missing=isinstance(state.observed.content, filesystem.MissingContent),
        withdrawn=state.desired is None,
        installed_mode=state.observed.mode,
        creation_mode=state.creation_mode,
    )


def _operation_view(
    resource: deployment.ResourcePlan,
) -> OperationView | None:
    operation = resource.operation
    if operation is None:
        return None
    state = resource.state
    ref = outcomes.OperationRef.from_operation(operation)
    expected = operation.expected
    previous = state.previous
    if isinstance(operation, transition.RemoveResource):
        return RemoveView(ref, _installed_fact(state))
    if isinstance(operation, transition.WriteSymbolicLink):
        return LinkWriteView(ref, operation.target, _installed_fact(state))
    assert isinstance(ref, outcomes.FileOperationRef)
    if isinstance(operation, transition.SetFileMode):
        return ModeView(ref)
    kind = state.resource_kind
    if isinstance(expected.content, filesystem.MissingContent) and (
        previous is None or not kind.is_document
    ):
        try:
            line_count = len(operation.content.decode().splitlines())
        except UnicodeDecodeError:
            line_count = None
        preview: ContentPreview | NewFileSummary = NewFileSummary(
            len(operation.content), line_count, kind
        )
    elif kind.is_document:
        assert resource.result_document
        preview = _key_effects(state, materialized=resource.result_document)
    else:
        old = (
            expected.content.content
            if isinstance(expected.content, filesystem.FileContent)
            else b""
        )
        preview = content_preview.WholeFileDiffView(
            operation.destination, old, operation.content, "installed", "new"
        )
    return FileWriteView(ref, expected.content.kind, preview)


def _installed_choice(resource: deployment.ResourcePlan) -> InstalledChoiceView:
    state = resource.state
    observed, desired = state.observed.content, state.desired_content
    kind = state.resource_kind
    preview: ContentPreview = content_preview.NoContentPreview()
    if kind.is_document:
        if state.desired or resource.result_document:
            preview = _key_effects(state)
    elif isinstance(observed, filesystem.FileContent) and isinstance(
        desired, filesystem.FileContent
    ):
        preview = content_preview.WholeFileDiffView(
            state.destination,
            observed.content,
            desired.content,
            "kept-installed",
            "declined-source",
        )
    return InstalledChoiceView(state.desired is not None, observed.kind, preview)


def _release_view(
    resource: deployment.ResourcePlan, released: tuple[key_path.KeyPath, ...]
) -> ReleaseView | None:
    if not released or not resource.result_document:
        return None
    values = resource.result_document.values
    parents = {
        key_path.KeyPath(path.segments[:-1])
        for path in released
        if len(path.segments) > 1
    }
    following = resource.following

    def stays(path: key_path.KeyPath) -> bool:
        # A scalar replaced by the parent table of new keys is gone,
        # even though its path still exists.
        value = document_keys.value_at(values, path.segments)
        if isinstance(value, Mapping) and isinstance(
            following, ownership.DocumentHistory
        ):
            return not isinstance(
                document_keys.value_at(following.declared, path.segments), Mapping
            )
        return value is not document_keys.MISSING

    return ReleaseView(
        tuple(path for path in released if stays(path)),
        tuple(
            sorted(
                path
                for path in parents
                if document_keys.value_at(values, path.segments) == {}
            )
        ),
    )


def _ownership_view(
    resource: deployment.ResourcePlan,
) -> OwnershipChangeView | None:
    action = resource.ownership_action
    if action is None:
        return None
    installed = resource.kept_installed
    previous, following, operation = (
        resource.state.previous,
        resource.following,
        resource.operation,
    )
    changes = resource.key_changes()
    adoption = (
        following.resource_kind
        if following
        and previous is None
        and not isinstance(resource.state.observed.content, filesystem.MissingContent)
        else None
    )
    prior = ownership.accepted_permissions(previous)
    new = ownership.accepted_permissions(following)
    permission_change: ownership.FilePermissions | ForgetKeptMode | None = None
    if prior != new:
        if new and new.is_kept:
            permission_change = new
        elif prior and prior.is_kept:
            assert prior.accepted_mode is not None
            permission_change = ForgetKeptMode(prior.accepted_mode)
    # New and removed whole paths are self-explanatory. Always show a
    # change in managed keys, adoption, permission exceptions or keeps.
    implied = (
        operation is not None
        and (
            action is not deployment.OwnershipAction.RELEASE_OWNERSHIP
            or operation.action is transition.FilesystemAction.REMOVE
        )
        and not (changes.claimed and previous is not None)
        and not changes.released
        and not adoption
        and not permission_change
        and not installed
    )
    return OwnershipChangeView(
        action,
        changes,
        _release_view(resource, changes.released),
        adoption,
        permission_change,
        _installed_choice(resource)
        if operation is None
        and (installed or action is deployment.OwnershipAction.RELEASE_OWNERSHIP)
        else None,
        implied,
    )


def _resolution_view(
    resolution: transition.ResolutionDecision,
    resource: deployment.ResourcePlan,
) -> ResolutionView:
    preview: ContentPreview = content_preview.NoContentPreview()
    if resolution.paths and resolution.content_choice is policy.ContentChoice.INSTALLED:
        # A withdrawn key stays on disk but disappears from the next ledger.
        preview = content_preview.kept_values(resource.state, resolution.paths)
    return ResolutionView(
        resolution,
        resource.overridden_keys(resolution),
        preview,
    )


def _resource_view(resource: deployment.ResourcePlan) -> ResourcePlanView:
    return ResourcePlanView(
        resource.state.destination,
        _ownership_view(resource),
        tuple(_resolution_view(r, resource) for r in resource.resolutions),
        _operation_view(resource),
    )


def build_plan_report(
    prepared: fleet.PreparedFleetDeployment,
    *,
    fleet_selection: selection.FleetSelection,
    source_path: pathlib.Path | None = None,
) -> PlanReport:
    """Project admitted choices and safe content; never expose prepared connections."""
    targets: list[TargetPlanView] = []
    for target in prepared.targets:
        if isinstance(target, outcomes.BlockedTarget):
            targets.append(target)
            continue
        plan = target.plan
        result = plan.reconciliation
        obs = plan.inspection.target_observation
        state: PlanStateView
        if isinstance(result, transition.CleanReconciliation):
            state = CleanPlanView()
        elif isinstance(result, transition.BlockedReconciliation):
            states = {row.state.destination: row.state for row in plan.resources}
            conflicts = tuple(
                _conflict_view(conflict, states[conflict.destination])
                for conflict in result.conflicts
            )
            state = ConflictedPlanView(
                conflicts,
                tuple(
                    outcomes.OperationRef.from_operation(op)
                    for op in result.held_operations
                ),
            )
        else:
            change = result.transition
            created_parents = {
                parent
                for op in change.filesystem_operations
                if op.action is transition.FilesystemAction.CREATE
                for parent in op.destination.parents
            }
            state = ApplicablePlanView(
                tuple(_resource_view(row) for row in plan.resources),
                tuple(p for p in obs.missing_parents if p in created_parents),
            )
        definition = target.target_definition
        targets.append(
            EvaluatedTargetPlanView(
                definition.selector,
                definition.target_identity,
                definition.access_route,
                target.needs_enrollment,
                plan.resolution_policy,
                state,
            )
        )
    return PlanReport(
        prepared.source_revision,
        fleet_selection,
        source_path,
        tuple(targets),
    )
