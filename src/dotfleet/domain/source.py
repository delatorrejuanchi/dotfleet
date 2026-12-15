"""Immutable source and desired-resource types."""

import collections.abc
import dataclasses
import enum
import fnmatch
import typing

from dotfleet import contract
from dotfleet.contract import accounts, filesystem
from dotfleet.domain import base, routing, structured


@dataclasses.dataclass(frozen=True, slots=True)
class SourceRevision:
    source_id: contract.SourceId
    commit_oid: base.CommitOid


@dataclasses.dataclass(frozen=True, slots=True)
class WholeFileResource:
    destination: filesystem.DestinationPath
    content: bytes
    mode: filesystem.FileMode
    resource_kind: typing.ClassVar[contract.ResourceKind] = (
        contract.ResourceKind.WHOLE_FILE
    )


@dataclasses.dataclass(frozen=True, slots=True)
class DocumentResource:
    destination: filesystem.DestinationPath
    document: structured.Document
    mode: filesystem.FileMode

    def __post_init__(self) -> None:
        self.document.require_addressable()

    @property
    def resource_kind(self) -> contract.ResourceKind:
        return self.document.resource_kind


@dataclasses.dataclass(frozen=True, slots=True)
class SymbolicLinkResource:
    destination: filesystem.DestinationPath
    target: filesystem.RelativeLinkTarget
    resource_kind: typing.ClassVar[contract.ResourceKind] = (
        contract.ResourceKind.SYMBOLIC_LINK
    )

    def __post_init__(self) -> None:
        self.target.require_within_home(self.destination)


type DesiredResource = WholeFileResource | DocumentResource | SymbolicLinkResource


def desired_content(
    resource: DesiredResource,
) -> filesystem.DesiredContent:
    if isinstance(resource, SymbolicLinkResource):
        return filesystem.SymbolicLinkContent(resource.target)
    if isinstance(resource, WholeFileResource):
        return filesystem.FileContent(resource.content)
    if isinstance(resource, DocumentResource):
        return filesystem.FileContent(resource.document.content)
    typing.assert_never(resource)


@dataclasses.dataclass(frozen=True, slots=True)
class RelativeGlob:
    """Case-sensitive source pattern. Wildcards can span path components."""

    value: str

    def __post_init__(self) -> None:
        pattern = self.value
        if (
            not isinstance(pattern, str)
            or "\\" in pattern
            or "\x00" in pattern
            or any(part in {"", ".", ".."} for part in pattern.split("/"))
        ):
            raise ValueError("glob must be normalized and relative")
        try:
            pattern.encode("utf-8")
        except UnicodeEncodeError as error:
            raise ValueError("glob must be valid UTF-8") from error

    def excludes(self, path: str) -> bool:
        return fnmatch.fnmatchcase(path, self.value) or path.startswith(
            self.value + "/"
        )

    def __str__(self) -> str:
        return self.value


class Strategy(enum.StrEnum):
    REPLACE = "replace"
    MERGE = "merge"

    def for_destination(
        self, destination: filesystem.DestinationPath
    ) -> contract.ResourceKind:
        match self:
            case Strategy.REPLACE:
                return contract.ResourceKind.WHOLE_FILE
            case Strategy.MERGE:
                match destination.path.suffix.lower():
                    case ".json":
                        return contract.ResourceKind.JSON
                    case ".toml":
                        return contract.ResourceKind.TOML
                    case _:
                        raise ValueError("merge requires a .json or .toml destination")


@dataclasses.dataclass(frozen=True, slots=True)
class FileRule:
    """A partial override from [defaults] or one literal rule path."""

    strategy: Strategy | None
    mode: filesystem.FileMode | None

    def __post_init__(self) -> None:
        if self.strategy is None and self.mode is None:
            raise ValueError("specify strategy or mode")


@dataclasses.dataclass(frozen=True, slots=True)
class FilePolicy:
    resource_kind: contract.ResourceKind
    mode: filesystem.FileMode
    strategy_origin: str | None
    mode_origin: str | None

    @classmethod
    def resolve(
        cls,
        destination: filesystem.DestinationPath,
        declarations: collections.abc.Iterable[tuple[str, FileRule]],
        *,
        executable: bool,
    ) -> typing.Self:
        """Apply declarations from defaults through the file, one field at a time."""
        strategy = Strategy.REPLACE
        mode = None
        strategy_origin = mode_origin = None
        for origin, rule in declarations:
            if rule.strategy is not None:
                strategy, strategy_origin = rule.strategy, origin
            if rule.mode is not None:
                mode, mode_origin = rule.mode, origin
        if mode is None:
            script = executable and strategy is Strategy.REPLACE
            mode = filesystem.FileMode(0o755 if script else 0o644)
        return cls(
            strategy.for_destination(destination), mode, strategy_origin, mode_origin
        )


def require_disjoint_destinations(
    destinations: tuple[filesystem.DestinationPath, ...],
) -> None:
    filesystem.require_distinct_destinations(destinations)
    leaves = set(destinations)
    if any(parent in leaves for path in destinations for parent in path.parents):
        raise ValueError("no resource may contain another resource")


@dataclasses.dataclass(frozen=True, slots=True)
class CompiledResources:
    resources: tuple[DesiredResource, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.resources, tuple):
            raise ValueError("desired resources must be a tuple")
        destinations = tuple(resource.destination for resource in self.resources)
        if tuple(sorted(destinations)) != destinations:
            raise ValueError("desired resources must be sorted by destination")
        require_disjoint_destinations(destinations)


@dataclasses.dataclass(frozen=True, slots=True)
class DesiredResourceSet:
    """Committed resources bound to the account and operating system."""

    source_revision: SourceRevision
    target_definition: routing.TargetDefinition
    operating_system: accounts.OperatingSystem
    resources: tuple[DesiredResource, ...]

    def __post_init__(self) -> None:
        CompiledResources(self.resources)
