"""Whole-file permission choices and safe shared-file mode admission."""

import dataclasses
import enum

from dotfleet.contract import filesystem
from dotfleet.domain import observation, source
from dotfleet.domain.transition import (
    Conflict,
    ConflictReason,
    SetFileMode,
)


class ModeRelation(enum.StrEnum):
    EQUAL = "equal"
    WITHIN_BOUND = "within-bound"
    DIFFERENT = "different"


@dataclasses.dataclass(frozen=True, slots=True)
class ModeComparison:
    kind: ModeRelation
    installed: filesystem.ObservedMode
    source: filesystem.FileMode
    issue: str | None = None


def compare(resource: observation.ResourceState) -> ModeComparison | None:
    """Compare exact permissions for whole files and an upper bound for shared ones."""
    desired, installed = resource.desired, resource.observed.mode
    if not isinstance(
        desired, source.WholeFileResource | source.DocumentResource
    ) or not isinstance(resource.observed.content, filesystem.FileContent):
        return None
    assert installed is not None
    if installed.value == desired.mode.value:
        kind = ModeRelation.EQUAL
    elif isinstance(
        desired, source.DocumentResource
    ) and installed.within_document_bound(desired.mode):
        kind = ModeRelation.WITHIN_BOUND
    else:
        kind = ModeRelation.DIFFERENT
    issue = (
        document_mode_issue(installed)
        if isinstance(desired, source.DocumentResource)
        else None
    )
    return ModeComparison(kind, installed, desired.mode, issue)


def document_mode_operation(
    resource: source.DocumentResource,
    observed: filesystem.ObservedResource,
) -> SetFileMode | None:
    assert observed.mode is not None
    tightened = observed.mode.value & resource.mode.value
    if tightened == observed.mode.value:
        return None
    return SetFileMode(resource.destination, observed, filesystem.FileMode(tightened))


def document_mode_issue(installed: filesystem.ObservedMode) -> str | None:
    if not installed.value & 0o400:
        return "mode without owner read permission"
    if installed.value & 0o7000:
        return "special mode bits"
    return None


def unsupported_document_mode_conflict(
    resource: source.DocumentResource,
    installed: filesystem.ObservedMode,
) -> Conflict | None:
    issue = document_mode_issue(installed)
    if issue is None:
        return None
    return Conflict(
        resource.destination,
        ConflictReason.UNSUPPORTED_OBSERVED_MODE,
        detail=f"unsupported merged document mode {installed} ({issue})",
    )


def can_tighten(current: filesystem.ObservedMode, wanted: filesystem.FileMode) -> bool:
    """Only ordinary read/write permissions may be removed automatically."""
    return not (wanted.value & ~current.value or current.value & ~wanted.value & ~0o666)
