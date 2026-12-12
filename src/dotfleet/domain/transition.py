"""Validated reconciliation decisions, physical operations, and transitions."""

import dataclasses
import enum
import typing

from dotfleet import contract
from dotfleet.contract import filesystem
from dotfleet.domain import observation, ownership, policy, structured
from dotfleet.domain.key_path import KeyPath
from dotfleet.domain.resolution import (
    ProtectedParent,
    StructuredResolution,
    Unresolved,
    require_scope_changes,
)


class ConflictReason(enum.StrEnum):
    NEW_TO_SOURCE = Unresolved.NEW_TO_SOURCE.value
    LOCAL_EDIT = Unresolved.LOCAL_EDIT.value
    SOURCE_CHANGED = Unresolved.SOURCE_CHANGED.value
    PARENT_NOT_WRITABLE = "parent-not-writable"
    RESOURCE_KIND = "resource-kind"
    STRUCTURED_MERGE = "structured-merge"
    OWNERSHIP_SCOPE = "ownership-scope"
    INVALID_STRUCTURED_CONTENT = "invalid-structured-content"
    LOCAL_EDIT_ON_WITHDRAWAL = "local-edit-on-withdrawal"
    FILE_PERMISSIONS = "file-permissions"
    UNSUPPORTED_OBSERVED_MODE = "unsupported-observed-mode"

    @classmethod
    def for_keys(cls, unresolved: StructuredResolution) -> ConflictReason:
        if unresolved.scope_changes:
            return cls.OWNERSHIP_SCOPE
        return cls.STRUCTURED_MERGE


@dataclasses.dataclass(frozen=True, slots=True)
class NoResolution:
    """This conflict admits no content choice."""


@dataclasses.dataclass(frozen=True, slots=True)
class WholeContentResolution:
    allowed_sides: tuple[policy.ContentChoice, ...]

    def __post_init__(self) -> None:
        if (
            not isinstance(self.allowed_sides, tuple)
            or not self.allowed_sides
            or len(set(self.allowed_sides)) != len(self.allowed_sides)
        ):
            raise ValueError("whole-content resolution requires unique choices")


@dataclasses.dataclass(frozen=True, slots=True)
class Conflict:
    """A blocker and its available choices, without installed or source content."""

    destination: filesystem.DestinationPath
    reason: ConflictReason
    resolution: NoResolution | WholeContentResolution | StructuredResolution = (
        dataclasses.field(default_factory=NoResolution)
    )
    detail: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.resolution, StructuredResolution):
            if self.reason is not ConflictReason.for_keys(self.resolution):
                raise ValueError(
                    "structured conflict reason must match its scope evidence"
                )
        elif self.reason is ConflictReason.STRUCTURED_MERGE or (
            self.reason is ConflictReason.OWNERSHIP_SCOPE
            and isinstance(self.resolution, WholeContentResolution)
        ):
            raise ValueError(
                "structured conflicts cannot grant whole-content authority"
            )

    @property
    def paths(self) -> tuple[KeyPath, ...]:
        if isinstance(self.resolution, StructuredResolution):
            return self.resolution.paths
        return ()

    @property
    def scope_changes(self) -> tuple[ProtectedParent, ...]:
        if isinstance(self.resolution, StructuredResolution):
            return self.resolution.scope_changes
        return ()


@dataclasses.dataclass(frozen=True, slots=True)
class ResolutionDecision:
    """An applied choice for the named keys or, if none, the whole path."""

    content_choice: policy.ContentChoice
    paths: tuple[KeyPath, ...] = ()
    scope_changes: tuple[ProtectedParent, ...] = ()
    permissions_only: bool = False

    def __post_init__(self) -> None:
        if self.permissions_only and self.paths:
            raise ValueError("a permission choice applies to the whole file")
        if self.paths != tuple(sorted(set(self.paths))):
            raise ValueError("resolution paths must be sorted and unique")
        require_scope_changes(
            self.scope_changes,
            self.paths if self.content_choice is policy.ContentChoice.INSTALLED else (),
        )

    def covered_keys(self, paths: tuple[KeyPath, ...]) -> tuple[KeyPath, ...]:
        """Choosing a scalar in place of a table supersedes its declared children."""
        if not self.paths:
            return ()
        selected = {key.segments for key in self.paths}
        return tuple(
            path
            for path in paths
            if any(
                path.segments[:i] in selected for i in range(1, len(path.segments) + 1)
            )
        )


class FilesystemAction(enum.StrEnum):
    CREATE = "create"
    UPDATE = "update"
    REMOVE = "remove"
    SET_MODE = "set-mode"


@dataclasses.dataclass(frozen=True, slots=True)
class WriteFile:
    destination: filesystem.DestinationPath
    expected: filesystem.ObservedResource
    content: bytes
    mode: filesystem.FileMode
    removed_paths: tuple[KeyPath, ...] = ()
    kind: typing.Literal["write-file"] = dataclasses.field(
        default="write-file", init=False
    )

    @property
    def action(self) -> FilesystemAction:
        return (
            FilesystemAction.CREATE
            if isinstance(self.expected.content, filesystem.MissingContent)
            else FilesystemAction.UPDATE
        )

    def __post_init__(self) -> None:
        _require_mutable_preimage(self.destination, self.expected)
        if isinstance(self.expected.content, filesystem.SymbolicLinkContent):
            raise ValueError("a file write cannot replace a symbolic link")
        if self.removed_paths and not isinstance(
            self.expected.content, filesystem.FileContent
        ):
            raise ValueError("removing keys requires an installed file")


@dataclasses.dataclass(frozen=True, slots=True)
class WriteSymbolicLink:
    destination: filesystem.DestinationPath
    expected: filesystem.ObservedResource
    target: filesystem.RelativeLinkTarget
    kind: typing.Literal["write-symbolic-link"] = dataclasses.field(
        default="write-symbolic-link", init=False
    )

    @property
    def action(self) -> FilesystemAction:
        return (
            FilesystemAction.CREATE
            if isinstance(self.expected.content, filesystem.MissingContent)
            else FilesystemAction.UPDATE
        )

    def __post_init__(self) -> None:
        _require_mutable_preimage(self.destination, self.expected)
        if isinstance(self.expected.content, filesystem.FileContent):
            raise ValueError("a link write cannot replace a regular file")
        self.target.require_within_home(self.destination)


@dataclasses.dataclass(frozen=True, slots=True)
class RemoveResource:
    destination: filesystem.DestinationPath
    expected: filesystem.ObservedResource
    kind: typing.Literal["remove-resource"] = dataclasses.field(
        default="remove-resource", init=False
    )

    @property
    def action(self) -> FilesystemAction:
        return FilesystemAction.REMOVE

    def __post_init__(self) -> None:
        _require_mutable_preimage(self.destination, self.expected)
        if isinstance(self.expected.content, filesystem.MissingContent):
            raise ValueError("a removal requires an existing file or symbolic link")


@dataclasses.dataclass(frozen=True, slots=True)
class SetFileMode:
    destination: filesystem.DestinationPath
    expected: filesystem.ObservedResource
    mode: filesystem.FileMode
    kind: typing.Literal["set-file-mode"] = dataclasses.field(
        default="set-file-mode", init=False
    )

    @property
    def action(self) -> FilesystemAction:
        return FilesystemAction.SET_MODE

    def __post_init__(self) -> None:
        _require_mutable_preimage(self.destination, self.expected)
        if not isinstance(self.expected.content, filesystem.FileContent):
            raise ValueError("a mode change requires an existing file")


def _require_mutable_preimage(
    destination: filesystem.DestinationPath, expected: filesystem.ObservedResource
) -> None:
    if expected.destination != destination:
        raise ValueError("operation destination must match its expected resource")
    if not isinstance(
        expected.content,
        filesystem.MissingContent
        | filesystem.FileContent
        | filesystem.SymbolicLinkContent,
    ):
        raise ValueError("operation requires an absent path, file, or symbolic link")


type FilesystemOperation = WriteFile | WriteSymbolicLink | RemoveResource | SetFileMode


@dataclasses.dataclass(frozen=True, slots=True)
class ResourceChange:
    """The observation required for a write or a change of ownership."""

    expected: filesystem.ObservedResource
    operation: FilesystemOperation | None
    keep: ResolutionDecision | None = None
    document: structured.Document | None = None

    def __post_init__(self) -> None:
        if self.operation is not None and self.operation.expected != self.expected:
            raise ValueError("operation does not match the planned observation")
        if self.keep and self.keep.content_choice is not policy.ContentChoice.INSTALLED:
            raise ValueError("only explicit keeps can be recorded before writes")
        if self.document:
            content = self.expected.content
            if isinstance(self.operation, WriteFile):
                content = filesystem.FileContent(self.operation.content)
            if content != filesystem.FileContent(self.document.content):
                raise ValueError("document must describe the planned contents")


def needs_apply(
    inspection: observation.TargetInspection,
    resources: tuple[ResourceChange, ...],
    entries: tuple[ownership.OwnershipEntry, ...],
) -> bool:
    return bool(
        any(item.operation is not None for item in resources)
        or entries != inspection.ownership_ledger.entries
        or inspection.target_observation.membership
        is not contract.SourceMembership.ENROLLED
    )


def _require_accepted_result(
    entry: ownership.OwnershipEntry,
    change: ResourceChange,
) -> None:
    """Verify retained history against what will actually be on disk."""
    observed, operation = change.expected, change.operation
    content, mode = observed.content, observed.mode
    match operation:
        case WriteFile():
            content = filesystem.FileContent(operation.content)
            mode = filesystem.ObservedMode(operation.mode.value)
        case WriteSymbolicLink():
            content = filesystem.SymbolicLinkContent(operation.target)
        case SetFileMode():
            mode = filesystem.ObservedMode(operation.mode.value)
        case RemoveResource():
            raise ValueError("a removed resource cannot retain ownership")
        case None:
            pass
        case _:
            typing.assert_never(operation)
    if not isinstance(
        content,
        filesystem.FileContent
        | filesystem.SymbolicLinkContent
        | filesystem.MissingContent,
    ) or not ownership.matches(entry, change.document or content, mode):
        raise ValueError(
            f"accepted result does not match the plan at {entry.destination}"
        )


@dataclasses.dataclass(frozen=True, slots=True)
class ApplicableTransition:
    inspection: observation.TargetInspection
    resources: tuple[ResourceChange, ...]
    next_ownership_ledger: ownership.OwnershipLedger
    kept_ledger: ownership.OwnershipLedger | None = dataclasses.field(init=False)

    @property
    def filesystem_operations(self) -> tuple[FilesystemOperation, ...]:
        return tuple(
            op for item in self.resources if (op := item.operation) is not None
        )

    def __post_init__(self) -> None:
        if not isinstance(self.resources, tuple):
            raise ValueError("transition resources must be a tuple")
        previous = self.inspection.ownership_ledger
        following = self.next_ownership_ledger
        if following.enrollment != previous.enrollment:
            raise ValueError(
                "next ownership ledger must match the inspected enrollment"
            )
        if not needs_apply(self.inspection, self.resources, following.entries):
            raise ValueError("an applicable transition requires work")

        prior = previous.by_destination()
        retained = following.by_destination()
        destinations = prior.keys() | retained.keys()
        observed = self.inspection.target_observation.resources
        expected = tuple(item for item in observed if item.destination in destinations)
        if (
            len(expected) != len(destinations)
            or tuple(item.expected for item in self.resources) != expected
        ):
            raise ValueError("every claim requires its inspected resource in order")

        early = prior.copy()
        writes = bool(self.filesystem_operations)
        for item in self.resources:
            path = item.expected.destination
            if path in retained:
                _require_accepted_result(retained[path], item)
            if not writes or item.keep is None:
                continue
            kept = ownership.early_keeps(
                prior.get(path), retained.get(path), item.keep.paths
            )
            if kept is None:
                early.pop(path, None)
            else:
                early[path] = kept

        # A keep and a write may share a document. Save just the choices
        # before any writes, so a retry cannot undo a deliberate release.
        kept_ledger = None
        if early != prior:
            kept_ledger = dataclasses.replace(
                previous, entries=tuple(early[path] for path in sorted(early))
            )
        object.__setattr__(self, "kept_ledger", kept_ledger)


@dataclasses.dataclass(frozen=True, slots=True)
class CleanReconciliation:
    kind: typing.Literal["clean"] = dataclasses.field(default="clean", init=False)


@dataclasses.dataclass(frozen=True, slots=True)
class BlockedReconciliation:
    """Unresolved conflicts and independent file changes waiting for them."""

    conflicts: tuple[Conflict, ...]
    held_operations: tuple[FilesystemOperation, ...] = ()
    kind: typing.Literal["blocked"] = dataclasses.field(default="blocked", init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.conflicts, tuple) or not isinstance(
            self.held_operations, tuple
        ):
            raise ValueError("blocked conflicts and held operations must be tuples")
        if not self.conflicts:
            raise ValueError("blocked reconciliation requires a conflict")
        destinations = tuple(conflict.destination for conflict in self.conflicts)
        if destinations != tuple(sorted(set(destinations))):
            raise ValueError("blocked conflicts must be sorted and unique")


@dataclasses.dataclass(frozen=True, slots=True)
class ApplicableReconciliation:
    transition: ApplicableTransition
    kind: typing.Literal["applicable"] = dataclasses.field(
        default="applicable", init=False
    )


type ReconciliationResult = (
    CleanReconciliation | BlockedReconciliation | ApplicableReconciliation
)


@dataclasses.dataclass(frozen=True, slots=True)
class AcceptedDecision:
    entry: ownership.OwnershipEntry | None
    operation: FilesystemOperation | None = None
    resolutions: tuple[ResolutionDecision, ...] = ()
    document: structured.Document | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.resolutions, tuple):
            raise ValueError("resolution decisions must be a tuple")
        sides = tuple(r.content_choice for r in self.resolutions)
        if sides != tuple(sorted(set(sides))):
            raise ValueError("resolution decisions must be sorted and unique")


@dataclasses.dataclass(frozen=True, slots=True)
class BlockedDecision:
    conflict: Conflict


type ResourceDecision = AcceptedDecision | BlockedDecision
