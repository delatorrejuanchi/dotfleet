"""Reusable in-memory fleet fixtures for orchestration and rendering tests."""

import uuid

from dotfleet import contract
from dotfleet.application import fleet, outcomes
from dotfleet.contract import accounts, filesystem
from dotfleet.domain import (
    base,
    deployment,
    failure,
    observation,
    ownership,
    policy,
    routing,
    selection,
    source,
    structured,
)

SOURCE_ID = contract.SourceId("example/dotfiles")
REVISION = source.SourceRevision(
    SOURCE_ID,
    base.CommitOid("1" * 40),
)


class FakeConnection:
    def __init__(self, failure: BaseException | None = None) -> None:
        self.failure = failure
        self.submitted: deployment.TargetPlan | None = None

    def apply(self, plan: deployment.TargetPlan) -> deployment.ApplyOutcome:
        self.submitted = plan
        if self.failure is not None:
            raise self.failure
        return deployment.ApplyOutcome()


def history(
    path: str,
    declared: bytes,
    installed: bytes | None = None,
    kind: contract.ResourceKind = contract.ResourceKind.WHOLE_FILE,
) -> ownership.OwnershipEntry:
    destination = filesystem.DestinationPath(path)
    mode = filesystem.FileMode(0o600)
    content = declared if installed is None else installed
    if kind.is_document:
        resource = source.DocumentResource(
            destination, structured.Document(kind, declared), mode
        )
        return ownership.document_agreement(
            resource, structured.Document(kind, content, "installed")
        )
    return ownership.agreement(
        source.WholeFileResource(destination, declared, mode),
        filesystem.FileContent(content),
        mode=filesystem.ObservedMode(mode.value),
    )


def prepare_resources(
    resources: tuple[source.DesiredResource, ...],
    installed: dict[str, filesystem.ContentSnapshot],
    *,
    histories: tuple[ownership.OwnershipEntry, ...] = (),
    name: str = "workstation",
    route: routing.AccessRoute | None = None,
    connection: FakeConnection | None = None,
    modes: dict[str, filesystem.ObservedMode] | None = None,
    missing_parents: tuple[filesystem.DestinationPath, ...] = (),
    resolution_policy: policy.ResolutionPolicy = policy.DEFAULT_POLICY,
) -> fleet.PreparedTarget:
    alias = selection.RemoteAlias(name)
    identity = contract.TargetIdentity(uuid.uuid5(uuid.NAMESPACE_DNS, name))
    enrollment = accounts.TargetEnrollment(SOURCE_ID, identity)
    system = accounts.OperatingSystem.LINUX
    definition = (
        routing.RemoteTarget(alias, identity, route)
        if isinstance(route, routing.SshAccessRoute)
        else routing.LocalTarget(identity)
    )
    desired = source.DesiredResourceSet(
        REVISION,
        definition,
        system,
        tuple(sorted(resources, key=lambda resource: resource.destination)),
    )
    ledger = ownership.OwnershipLedger(
        enrollment,
        tuple(sorted(histories, key=lambda entry: entry.destination)),
    )
    facts = observation.TargetObservation(
        enrollment,
        system,
        resources=tuple(
            filesystem.ObservedResource(
                filesystem.DestinationPath(path),
                snapshot,
                (modes or {}).get(path, filesystem.ObservedMode(0o600))
                if isinstance(
                    snapshot, filesystem.FileContent | filesystem.DirectoryContent
                )
                else None,
            )
            for path, snapshot in sorted(installed.items())
        ),
        layout_digest=contract.Digest.of_json({}),
        missing_parents=missing_parents,
    )
    plan = deployment.TargetPlan(
        desired,
        observation.TargetInspection(facts, ledger),
        resolution_policy=resolution_policy,
    )
    return fleet.PreparedTarget(plan, connection or FakeConnection())


def prepared_target(name: str, connection: FakeConnection) -> fleet.PreparedTarget:
    path = filesystem.DestinationPath(".config/value")
    return prepare_resources(
        (source.WholeFileResource(path, b"desired\n", filesystem.FileMode(0o600)),),
        {path.value: filesystem.MissingContent()},
        name=name,
        route=routing.SshAccessRoute(routing.SshDestination(name)),
        connection=connection,
    )


def blocked_target(name: str) -> outcomes.BlockedTarget:
    prepared = prepared_target(name, FakeConnection())
    defn = prepared.target_definition
    return outcomes.BlockedTarget(
        selector=defn.selector,
        reason=failure.BlockReason.UNREACHABLE,
        detail="unreachable",
        target_identity=defn.target_identity,
        route=defn.access_route,
    )


def prepared_fleet(
    *targets: fleet.TargetPreparation,
) -> fleet.PreparedFleetDeployment:
    return fleet.PreparedFleetDeployment(
        REVISION,
        targets,
    )
