"""Format-aware merges from source, installed, and accepted content history."""

import dataclasses
import typing
from collections.abc import Mapping

from dotfleet import contract
from dotfleet.domain import document_keys, policy, resolution, structured
from dotfleet.domain.document_keys import MISSING
from dotfleet.domain.key_path import KeyPath


class InvalidKeyChoice(ValueError):
    """A key choice cannot apply to this document."""

    def __init__(self, path: KeyPath, reason: str) -> None:
        self.path = path
        super().__init__(reason)


@dataclasses.dataclass(frozen=True, slots=True)
class StructuredMerge:
    document: structured.Document
    unresolved: resolution.StructuredResolution | None
    resolutions: tuple[tuple[KeyPath, policy.ContentChoice], ...]
    scope_changes: tuple[resolution.ProtectedParent, ...] = ()
    removed_paths: tuple[KeyPath, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.resolutions, tuple) or any(
            not isinstance(item, tuple) for item in self.resolutions
        ):
            raise ValueError("structured resolutions must be tuples")
        paths = self.resolved_paths
        for group in (self.removed_paths, paths):
            if group != tuple(sorted(set(group))):
                raise ValueError("structured paths must be sorted and unique")
        if set(self.conflicts) & set(paths):
            raise ValueError("a conflicted key cannot have an effective choice")
        resolution.require_scope_changes(
            self.scope_changes, self.paths_for(policy.ContentChoice.INSTALLED)
        )

    @property
    def content(self) -> bytes:
        return self.document.content

    @property
    def conflicts(self) -> tuple[KeyPath, ...]:
        return self.unresolved.paths if self.unresolved else ()

    def paths_for(self, side: policy.ContentChoice) -> tuple[KeyPath, ...]:
        return tuple(path for path, choice in self.resolutions if choice is side)

    @property
    def resolved_paths(self) -> tuple[KeyPath, ...]:
        return tuple(path for path, _ in self.resolutions)


def _table(value: object) -> Mapping[str, object]:
    return (
        typing.cast(Mapping[str, object], value) if isinstance(value, Mapping) else {}
    )


@dataclasses.dataclass(slots=True)
class _DocumentMerge:
    """Visit only declared keys. Copy every other value from disk."""

    kind: contract.ResourceKind
    choices: dict[KeyPath, policy.ContentChoice]
    conflicts: list[resolution.KeyConflict] = dataclasses.field(default_factory=list)
    resolutions: list[tuple[KeyPath, policy.ContentChoice]] = dataclasses.field(
        default_factory=list
    )
    removed: list[KeyPath] = dataclasses.field(default_factory=list)
    protected: list[resolution.ProtectedParent] = dataclasses.field(
        default_factory=list
    )

    def mapping(
        self,
        previous: object,
        accepted: object,
        desired: Mapping[str, object],
        installed: Mapping[str, object],
        parent: tuple[str, ...] = (),
    ) -> dict[str, object]:
        result = dict(installed)
        declared = _table(previous)
        for key in sorted(declared.keys() | desired.keys()):
            path = KeyPath((*parent, key))
            value = self.merge_key(
                path,
                declared.get(key, MISSING),
                document_keys.accepted_child(previous, accepted, key),
                desired.get(key, MISSING),
                installed.get(key, MISSING),
            )
            if value is not MISSING:
                result[key] = value
            elif key in result:
                del result[key]
                self.removed.append(path)
        return result

    def merge_key(
        self,
        path: KeyPath,
        previous: object,
        accepted: object,
        desired: object,
        installed: object,
    ) -> object:
        # A nonempty declaration owns children, never the containing table.
        if _table(desired) or (
            _table(previous) and (desired is MISSING or desired == {})
        ):
            # An installed scalar hides all children. A missing parent
            # still needs its own decision if it was explicitly declared.
            if not isinstance(installed, Mapping) and (
                installed is not MISSING
                or isinstance(previous, contract.Digest)
                or previous == {}
            ):
                return self.atomic(path, previous, accepted, desired, installed)
            children = self.mapping(
                previous,
                accepted,
                _table(desired),
                _table(installed),
                path.segments,
            )
            if desired == {} and installed is MISSING:
                return self.atomic(path, previous, accepted, desired, installed)
            if path in self.choices:
                scope = _table(desired) or previous
                example = KeyPath(document_keys.leaves(scope, path.segments)[0])
                raise InvalidKeyChoice(path, f"Name a key such as {example}")
            # Removing the last child leaves an existing table in place.
            return MISSING if not children and installed is MISSING else children

        if isinstance(installed, Mapping) and desired == {}:
            # An explicitly empty declaration owns presence alone.
            self.choices.pop(path, None)
            return installed
        return self.atomic(path, previous, accepted, desired, installed)

    def atomic(
        self,
        path: KeyPath,
        previous: object,
        accepted: object,
        desired: object,
        installed: object,
    ) -> object:
        have = document_keys.fingerprint(
            self.kind, document_keys.project_value(previous, installed)
        )
        choice = self.choices.pop(path, None)
        decision = resolution.decide(
            previous_source=previous,
            accepted=accepted,
            source=document_keys.fingerprint(self.kind, desired),
            installed=have,
            absent=MISSING,
            choice=choice,
        )
        if decision in (resolution.Automatic.MATCH, resolution.Automatic.RETAIN):
            return installed
        if collateral := document_keys.unmanaged_count(previous, desired, installed):
            if desired is MISSING and decision is resolution.Automatic.UPDATE:
                # Release accepted presence without removing private children.
                return installed
            protected = resolution.ProtectedParent(path, collateral)
            if decision is not policy.ContentChoice.INSTALLED:
                self.conflicts.append(protected)
                return installed
            self.protected.append(protected)
        if isinstance(decision, resolution.Unresolved):
            self.conflicts.append(
                resolution.DisputedKey(path, desired is MISSING, decision)
            )
            return installed
        if isinstance(decision, policy.ContentChoice):
            self.resolutions.append((path, decision))
        return installed if decision is policy.ContentChoice.INSTALLED else desired

    def require_all_choices(
        self, previous: Mapping[str, object], desired: Mapping[str, object]
    ) -> None:
        for path in self.choices:
            current = document_keys.value_at(desired, path.segments)
            earlier = document_keys.value_at(previous, path.segments)
            if current is MISSING and earlier is MISSING:
                raise InvalidKeyChoice(path, "the source declares no such key")
            raise InvalidKeyChoice(
                path, "this key cannot be chosen separately from its parent"
            )


def merge_structured(
    previous_source: Mapping[str, object],
    accepted: Mapping[str, object],
    desired: structured.Document | None,
    observed: structured.Document,
    *,
    key_choices: Mapping[KeyPath, policy.ContentChoice] | None = None,
) -> StructuredMerge:
    """Reconcile typed values against saved fingerprints, preserving equal bytes."""
    if desired and desired.resource_kind is not observed.resource_kind:
        raise ValueError("cannot merge different document formats")
    source = desired.values if desired else {}
    decisions = _DocumentMerge(observed.resource_kind, dict(key_choices or {}))
    try:
        intended = decisions.mapping(previous_source, accepted, source, observed.values)
        decisions.require_all_choices(previous_source, source)
        result = observed.updated(intended)
    except RecursionError as error:
        raise structured.StructuredContentError(
            "structured reconciliation input is too deep"
        ) from error
    return StructuredMerge(
        document=result,
        unresolved=resolution.StructuredResolution(
            tuple(decisions.conflicts), can_keep_document=desired is None
        )
        if decisions.conflicts
        else None,
        resolutions=tuple(decisions.resolutions),
        scope_changes=tuple(decisions.protected),
        removed_paths=tuple(decisions.removed),
    )
