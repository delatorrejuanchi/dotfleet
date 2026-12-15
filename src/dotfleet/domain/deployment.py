"""Pure target plans, resource changes, and deployment outcomes."""

import dataclasses
import enum

from dotfleet import contract
from dotfleet.domain import (
    document_keys,
    observation,
    ownership,
    policy,
    reconciliation,
    source,
    structured,
    transition,
)
from dotfleet.domain.key_path import KeyPath


@dataclasses.dataclass(frozen=True, slots=True)
class ApplyOutcome:
    """Result returned after a completed apply."""

    interrupted: contract.Interruption | None = None


class OwnershipAction(enum.StrEnum):
    CLAIM_OWNERSHIP = "claim-ownership"
    RELEASE_OWNERSHIP = "release-ownership"
    UPDATE_HISTORY = "update-history"


@dataclasses.dataclass(frozen=True, slots=True)
class KeyChanges:
    claimed: tuple[KeyPath, ...]
    released: tuple[KeyPath, ...]

    def __post_init__(self) -> None:
        for paths in (self.claimed, self.released):
            if tuple(sorted(set(paths))) != paths:
                raise ValueError("key changes must be sorted and unique")
        if set(self.claimed) & set(self.released):
            raise ValueError("claimed and released keys must be disjoint")


@dataclasses.dataclass(frozen=True, slots=True)
class ResourcePlan:
    """The admitted facts and effects for one destination on one account."""

    state: observation.ResourceState
    admitted: transition.AcceptedDecision | None = None

    def __post_init__(self) -> None:
        if self.admitted is None:
            return
        desired, entry = self.state.desired, self.admitted.entry
        if (desired is None) != (entry is None):
            raise ValueError("ownership must follow the declaration")
        if entry is not None and (
            entry.destination != self.state.destination
            or entry.resource_kind is not self.state.resource_kind
        ):
            raise ValueError("ownership must match the declared destination and kind")

    def change(self) -> transition.ResourceChange:
        if self.admitted is None:
            raise ValueError("a held resource cannot be deployed")
        return transition.ResourceChange(
            self.state.observed,
            self.admitted.operation,
            self.keep,
            self.admitted.document,
        )

    @property
    def following(self) -> ownership.OwnershipEntry | None:
        return self.admitted.entry if self.admitted else self.state.previous

    @property
    def operation(self) -> transition.FilesystemOperation | None:
        return self.admitted.operation if self.admitted else None

    @property
    def result_document(self) -> structured.Document | None:
        """The verified merge result. Releasing an entire path needs no document."""
        return self.admitted.document if self.admitted else None

    @property
    def resolutions(self) -> tuple[transition.ResolutionDecision, ...]:
        return self.admitted.resolutions if self.admitted else ()

    @property
    def keep(self) -> transition.ResolutionDecision | None:
        return next(
            (
                item
                for item in self.resolutions
                if item.content_choice is policy.ContentChoice.INSTALLED
            ),
            None,
        )

    @property
    def kept_installed(self) -> bool:
        keep = self.keep
        return keep is not None and not keep.paths

    def key_changes(self) -> KeyChanges:
        """The precise changes in which source keys this account tracks."""

        def paths(entry: ownership.OwnershipEntry | None) -> set[KeyPath]:
            if not isinstance(entry, ownership.DocumentHistory):
                return set()
            return {KeyPath(path) for path in document_keys.leaves(entry.declared)}

        if self.state.previous == self.following:
            return KeyChanges((), ())
        before, after = paths(self.state.previous), paths(self.following)
        return KeyChanges(tuple(sorted(after - before)), tuple(sorted(before - after)))

    def overridden_keys(
        self, resolution: transition.ResolutionDecision
    ) -> tuple[KeyPath, ...]:
        """Identify earlier exceptions covered by this choice, including at a parent."""
        prior = self.state.previous
        if (
            resolution.content_choice is not policy.ContentChoice.SOURCE
            or not resolution.paths
            or not isinstance(prior, ownership.DocumentHistory)
        ):
            return ()
        kept = document_keys.different_paths(prior.declared, prior.accepted or {})
        return resolution.covered_keys(kept)

    @property
    def ownership_action(self) -> OwnershipAction | None:
        if self.state.previous == self.following:
            return None
        if self.state.previous is None:
            return OwnershipAction.CLAIM_OWNERSHIP
        if self.following is None:
            return OwnershipAction.RELEASE_OWNERSHIP
        return OwnershipAction.UPDATE_HISTORY


@dataclasses.dataclass(frozen=True, slots=True)
class TargetPlan:
    desired_resource_set: source.DesiredResourceSet
    inspection: observation.TargetInspection
    resolution_policy: policy.ResolutionPolicy = policy.DEFAULT_POLICY
    reconciliation: transition.ReconciliationResult = dataclasses.field(init=False)
    resources: tuple[ResourcePlan, ...] = dataclasses.field(init=False)

    def __post_init__(self) -> None:
        states = self.inspection.resources_for(self.desired_resource_set)
        accepted: list[ResourcePlan] = []
        conflicts: list[transition.Conflict] = []
        destinations = {state.destination for state in states}
        for rule in self.resolution_policy.rules:
            if rule.destination not in destinations:
                raise policy.InvalidChoice(
                    rule, "no current or previous declaration at this path"
                )
        by_destination = self.resolution_policy.by_destination()
        for state in states:
            choices = by_destination.get(state.destination, policy.NO_CHOICES)
            decision = reconciliation.decide(state, choices)
            match decision:
                case transition.AcceptedDecision():
                    accepted.append(ResourcePlan(state, decision))
                case transition.BlockedDecision(conflict):
                    conflicts.append(conflict)
        rows = tuple(accepted)
        result = _admit(self.inspection, rows, tuple(conflicts))
        # A conflict holds the whole account, including its independent changes.
        resources = (
            tuple(ResourcePlan(state) for state in states) if conflicts else rows
        )
        object.__setattr__(self, "resources", resources)
        object.__setattr__(self, "reconciliation", result)

    def deployment_request(self) -> transition.ApplicableTransition:
        if not isinstance(self.reconciliation, transition.ApplicableReconciliation):
            raise ValueError("only an applicable plan can be deployed")
        return self.reconciliation.transition


def _admit(
    inspection: observation.TargetInspection,
    accepted: tuple[ResourcePlan, ...],
    conflicts: tuple[transition.Conflict, ...],
) -> transition.ReconciliationResult:
    if conflicts:
        held = tuple(op for row in accepted if (op := row.operation) is not None)
        return transition.BlockedReconciliation(conflicts, held)
    resources = tuple(row.change() for row in accepted)
    entries = tuple(entry for row in accepted if (entry := row.following) is not None)
    if not transition.needs_apply(inspection, resources, entries):
        return transition.CleanReconciliation()
    following = dataclasses.replace(inspection.ownership_ledger, entries=entries)
    return transition.ApplicableReconciliation(
        transition.ApplicableTransition(inspection, resources, following)
    )
