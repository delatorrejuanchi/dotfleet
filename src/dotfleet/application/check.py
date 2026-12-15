"""Compile the working tree offline for every supported operating system."""

import collections.abc
import dataclasses
import types

from dotfleet.application import compile_source
from dotfleet.contract import accounts


@dataclasses.dataclass(frozen=True, slots=True)
class WorktreeCheckReport:
    resource_count: int
    errors: collections.abc.Mapping[accounts.OperatingSystem, str]
    explanations: tuple[
        compile_source.SelectedSource | compile_source.SkippedSource, ...
    ]


def check_worktree(
    worktree: compile_source.WorktreeSource, *, explain: bool = False
) -> WorktreeCheckReport:
    errors: dict[accounts.OperatingSystem, str] = {}
    for system in accounts.OperatingSystem:
        try:
            compile_source.compile_worktree(worktree, system)
        except ValueError as error:
            errors[system] = str(error)
    return WorktreeCheckReport(
        len(worktree.layout.files),
        types.MappingProxyType(errors),
        worktree.layout.explanations if explain else (),
    )
