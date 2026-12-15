"""Target platform, filesystem observations and the selected source's history."""

import dataclasses
import functools
from collections.abc import Mapping

from dotfleet import contract
from dotfleet.contract import accounts, filesystem
from dotfleet.domain import document_keys, ownership, source, structured
from dotfleet.domain.key_path import KeyPath


@dataclasses.dataclass(frozen=True, slots=True)
class TargetDescription:
    """Account-wide inventory for target show, independent of any one source."""

    hostname: str
    operating_system: accounts.OperatingSystem
    target_identity: contract.TargetIdentity | None
    accepted_sources: tuple[contract.SourceId, ...]
    inventory_error: str | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class TargetObservation:
    enrollment: accounts.TargetEnrollment
    operating_system: accounts.OperatingSystem
    resources: tuple[filesystem.ObservedResource, ...]
    layout_digest: contract.Digest
    membership: contract.SourceMembership = contract.SourceMembership.ENROLLED
    missing_parents: tuple[filesystem.DestinationPath, ...] = ()

    def __post_init__(self) -> None:
        if not all(
            isinstance(value, tuple) for value in (self.resources, self.missing_parents)
        ):
            raise ValueError("observation collections must be tuples")
        if tuple(sorted(set(self.missing_parents))) != self.missing_parents:
            raise ValueError("missing parents must be sorted and unique")
        destinations = tuple(resource.destination for resource in self.resources)
        if tuple(sorted(set(destinations))) != destinations:
            raise ValueError("observed resources must be sorted and unique")


@dataclasses.dataclass(frozen=True)
class ResourceState:
    """Desired, installed and previously accepted state at one destination."""

    observed: filesystem.ObservedResource
    desired: source.DesiredResource | None
    previous: ownership.OwnershipEntry | None

    def __post_init__(self) -> None:
        if self.desired is None and self.previous is None:
            raise ValueError("a resource requires desired or previous ownership")
        for item in (self.desired, self.previous):
            if item is not None and item.destination != self.destination:
                raise ValueError("resource destinations must match")

    @property
    def destination(self) -> filesystem.DestinationPath:
        return self.observed.destination

    @property
    def resource_kind(self) -> contract.ResourceKind:
        if self.desired is not None:
            return self.desired.resource_kind
        if self.previous is not None:
            return self.previous.resource_kind
        raise ValueError("resource plan requires desired or previous ownership")

    @property
    def creation_mode(self) -> filesystem.FileMode | None:
        if isinstance(self.observed.content, filesystem.MissingContent) and isinstance(
            self.desired, source.WholeFileResource | source.DocumentResource
        ):
            return self.desired.mode
        return None

    @property
    def desired_content(self) -> filesystem.DesiredContent | None:
        return source.desired_content(self.desired) if self.desired else None

    @property
    def comparison_source(self) -> filesystem.AcceptedContent:
        return self.desired_content or filesystem.MissingContent()

    @property
    def source_document(self) -> structured.Document | None:
        return (
            self.desired.document
            if isinstance(self.desired, source.DocumentResource)
            else None
        )

    @functools.cached_property
    def _installed_document(self) -> structured.Document | str | None:
        """Delay parsing until comparison. A complete release needs no values."""
        content = self.observed.content
        if not isinstance(content, filesystem.FileContent):
            return None
        # A pending change of strategy can still explain the old history.
        kind = self.previous.resource_kind if self.previous else self.resource_kind
        if not kind.is_document:
            return None
        document = self.source_document
        if (
            document
            and kind is document.resource_kind
            and content.content == document.content
        ):
            return document
        try:
            return structured.Document(kind, content.content, "installed")
        except structured.StructuredContentError as error:
            return str(error)

    @property
    def installed_document(self) -> structured.Document | None:
        result = self._installed_document
        if isinstance(result, str):
            raise structured.StructuredContentError(result)
        return result

    @property
    def scopes(self) -> tuple[Mapping[str, object], ...]:
        """Include withdrawn keys until the account accepts their withdrawal."""
        scopes: list[Mapping[str, object]] = []
        if document := self.source_document:
            scopes.append(document.values)
        if (
            isinstance(self.previous, ownership.DocumentHistory)
            and not self.kind_change
        ):
            scopes.append(self.previous.declared)
        return tuple(scopes)

    def changed_paths(self, after: structured.Document | None) -> tuple[KeyPath, ...]:
        installed = self.installed_document
        return document_keys.changed_paths(
            self.resource_kind,
            scopes=self.scopes,
            before=installed.values if installed else {},
            after=after.values if after else {},
        )

    @property
    def requires_withdrawal(self) -> bool:
        return self.kind_change is not None

    @property
    def kind_change(
        self,
    ) -> tuple[contract.ResourceKind, contract.ResourceKind] | None:
        if (
            self.previous is None
            or self.desired is None
            or self.previous.resource_kind is self.desired.resource_kind
        ):
            return None
        return self.previous.resource_kind, self.desired.resource_kind


@dataclasses.dataclass(frozen=True, slots=True)
class TargetInspection:
    target_observation: TargetObservation
    ownership_ledger: ownership.OwnershipLedger

    def __post_init__(self) -> None:
        if self.target_observation.enrollment != self.ownership_ledger.enrollment:
            raise ValueError("target inspection enrollment must match ownership ledger")

    def resources_for(
        self, desired: source.DesiredResourceSet
    ) -> tuple[ResourceState, ...]:
        """Join current and prior declarations with one complete observation."""
        observed = self.target_observation
        account = observed.enrollment
        definition = desired.target_definition
        if (
            desired.source_revision.source_id != account.source_id
            or definition.target_identity != account.target_identity
        ):
            raise ValueError(
                "desired, observation, and ownership identities must match"
            )
        if desired.operating_system is not observed.operating_system:
            raise ValueError("compiled and observed operating systems must match")

        intents = {resource.destination: resource for resource in desired.resources}
        history = self.ownership_ledger.by_destination()
        expected = intents.keys() | history.keys()
        filesystem.require_distinct_destinations(sorted(expected))
        resources = tuple(
            ResourceState(
                resource,
                intents.get(resource.destination),
                history.get(resource.destination),
            )
            for resource in observed.resources
            if resource.destination in expected
        )
        if len(resources) != len(expected):
            raise ValueError(
                "observation must cover at least the reconciled destinations"
            )
        return resources
