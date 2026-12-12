"""Automatic decisions and explicit choices for files, links and keys."""

import collections.abc
import dataclasses
import enum
import itertools
import typing

from dotfleet.domain import policy
from dotfleet.domain.key_path import KeyPath


class Automatic(enum.Enum):
    MATCH = enum.auto()
    UPDATE = enum.auto()
    RETAIN = enum.auto()


class Unresolved(enum.StrEnum):
    NEW_TO_SOURCE = "new-to-source"
    LOCAL_EDIT = "local-edit"
    SOURCE_CHANGED = "source-changed"


type Decision = Automatic | Unresolved | policy.ContentChoice


def decide[T](
    *,
    previous_source: T,
    accepted: T | Unresolved,
    source: T,
    installed: T,
    absent: T,
    choice: policy.ContentChoice | None,
) -> Decision:
    """Compare one item, after identifying its scope and normalizing its values.

    Withdrawing an accepted exception releases it in place. Withdrawing an
    ordinary match removes it. Either action can be overridden by name.
    """
    if installed == source:
        return Automatic.MATCH
    if choice is not None:
        return choice
    # A new child can inherit a decision about a formerly atomic parent.
    if isinstance(accepted, Unresolved):
        return accepted
    if previous_source == absent and accepted == absent:
        return Automatic.UPDATE if installed == absent else Unresolved.NEW_TO_SOURCE
    if installed != accepted:
        return Unresolved.LOCAL_EDIT
    if accepted == previous_source:
        return Automatic.UPDATE
    if source in (absent, previous_source):
        return Automatic.RETAIN
    return Unresolved.SOURCE_CHANGED


@dataclasses.dataclass(frozen=True, slots=True)
class ProtectedParent:
    path: KeyPath
    unmanaged_key_count: int
    allowed_sides: typing.ClassVar[tuple[policy.ContentChoice, ...]] = (
        policy.ContentChoice.INSTALLED,
    )

    def __post_init__(self) -> None:
        if type(self.unmanaged_key_count) is not int or self.unmanaged_key_count <= 0:
            raise ValueError("a protected parent requires a positive unmanaged count")


@dataclasses.dataclass(frozen=True, slots=True)
class DisputedKey:
    """The caller can select the source or accept the installed key."""

    path: KeyPath
    source_removes: bool
    reason: Unresolved
    allowed_sides: typing.ClassVar[tuple[policy.ContentChoice, ...]] = tuple(
        policy.ContentChoice
    )


type KeyConflict = DisputedKey | ProtectedParent


@dataclasses.dataclass(frozen=True, slots=True)
class StructuredResolution:
    """Keep each blocked key with its allowed choices and their effects."""

    items: tuple[KeyConflict, ...]
    can_keep_document: bool = False

    def __post_init__(self) -> None:
        ordered = sorted(self.items, key=lambda item: item.path)
        if not ordered:
            raise ValueError("a resolution requires at least one key conflict")
        for left, right in itertools.pairwise(ordered):
            if left.path.overlaps(right.path):
                raise ValueError("structured conflict paths must be disjoint")
        # Keep path order within each group and lead with protected parents.
        ordered.sort(key=lambda item: isinstance(item, DisputedKey))
        object.__setattr__(self, "items", tuple(ordered))

    @property
    def paths(self) -> tuple[KeyPath, ...]:
        return tuple(item.path for item in self.items)

    @property
    def scope_changes(self) -> tuple[ProtectedParent, ...]:
        return tuple(item for item in self.items if isinstance(item, ProtectedParent))

    @property
    def source_removals(self) -> tuple[KeyPath, ...]:
        return tuple(
            item.path
            for item in self.items
            if isinstance(item, DisputedKey) and item.source_removes
        )


def require_scope_changes(
    changes: tuple[ProtectedParent, ...],
    eligible: collections.abc.Iterable[KeyPath],
) -> None:
    """A resolved protected parent must have an installed choice."""
    if not isinstance(changes, tuple):
        raise ValueError("expected a tuple of structured scope changes")
    if not changes:
        return
    parents = tuple(change.path for change in changes)
    unique = set(parents)
    if parents != tuple(sorted(unique)) or not unique.issubset(eligible):
        raise ValueError(
            "scope parents must be unique, sorted and associated with decisions"
        )
