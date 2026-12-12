"""Immutable source and desired-resource types."""

import dataclasses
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
