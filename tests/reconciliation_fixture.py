import uuid

from dotfleet import contract
from dotfleet.contract import accounts, filesystem
from dotfleet.domain import (
    base,
    deployment,
    key_path,
    merge,
    observation,
    ownership,
    policy,
    routing,
    source,
    structured,
    transition,
)

SOURCE_ID = contract.SourceId("dotfiles")
TARGET_IDENTITY = contract.TargetIdentity(
    uuid.UUID("11111111-1111-4111-8111-111111111111")
)
MODE = filesystem.FileMode(0o600)
PATH = filesystem.DestinationPath(".config/tool/settings.json")
SYSTEM = accounts.OperatingSystem.LINUX


def source_revision(value: str = "1") -> source.SourceRevision:
    return source.SourceRevision(
        source_id=SOURCE_ID,
        commit_oid=base.CommitOid(value * 40),
    )


def enrollment() -> accounts.TargetEnrollment:
    return accounts.TargetEnrollment(SOURCE_ID, TARGET_IDENTITY)


def resource(
    content: bytes = b'{"source": 1}\n', mode: filesystem.FileMode = MODE
) -> source.DocumentResource:
    return source.DocumentResource(
        PATH, structured.Document(contract.ResourceKind.JSON, content), mode
    )


def resource_set(
    *resources: source.DesiredResource,
    desired_source_revision: source.SourceRevision | None = None,
) -> source.DesiredResourceSet:
    return source.DesiredResourceSet(
        desired_source_revision or source_revision(),
        routing.LocalTarget(TARGET_IDENTITY),
        SYSTEM,
        tuple(sorted(resources, key=lambda item: item.destination)),
    )


def observed(
    content: filesystem.ContentSnapshot,
    mode: filesystem.FileMode | filesystem.ObservedMode | None = None,
) -> observation.TargetObservation:
    observed_mode = filesystem.ObservedMode(mode.value) if mode is not None else None
    if isinstance(content, filesystem.FileContent) and observed_mode is None:
        observed_mode = filesystem.ObservedMode(MODE.value)
    return observation.TargetObservation(
        enrollment(),
        SYSTEM,
        (filesystem.ObservedResource(PATH, content, observed_mode),),
        layout_digest=contract.Digest.of_json({}),
    )


def ledger(
    previous_source: filesystem.DesiredContent,
    accepted: filesystem.AcceptedContent,
    resource_kind: contract.ResourceKind = (contract.ResourceKind.JSON),
    *,
    file_mode: filesystem.FileMode = MODE,
    accepted_mode: filesystem.ObservedMode | None = None,
) -> ownership.OwnershipLedger:
    mode = None
    resource: source.DesiredResource
    if isinstance(previous_source, filesystem.SymbolicLinkContent):
        resource = source.SymbolicLinkResource(PATH, previous_source.target)
    elif resource_kind.is_document:
        resource = source.DocumentResource(
            PATH,
            structured.Document(resource_kind, previous_source.content),
            file_mode,
        )
    else:
        resource = source.WholeFileResource(PATH, previous_source.content, file_mode)
        if isinstance(accepted, filesystem.FileContent):
            mode = accepted_mode or filesystem.ObservedMode(file_mode.value)
    if isinstance(resource, source.DocumentResource):
        assert not isinstance(accepted, filesystem.SymbolicLinkContent)
        applied = (
            structured.Document(resource_kind, accepted.content, "installed")
            if isinstance(accepted, filesystem.FileContent)
            else None
        )
        record = ownership.document_agreement(resource, applied)
    else:
        record = ownership.agreement(resource, accepted, mode=mode)
    return ownership.OwnershipLedger(enrollment(), (record,))


def merge_documents(
    kind: contract.ResourceKind,
    previous: bytes,
    accepted: bytes,
    desired: bytes,
    installed: bytes,
    *,
    key_choices: dict[key_path.KeyPath, policy.ContentChoice] | None = None,
) -> merge.StructuredMerge:
    record = ledger(
        filesystem.FileContent(previous), filesystem.FileContent(accepted), kind
    ).entries[0]
    assert isinstance(record, ownership.DocumentHistory) and record.accepted is not None
    return merge.merge_structured(
        record.declared,
        record.accepted,
        structured.Document(kind, desired),
        structured.Document(kind, installed, "installed"),
        key_choices=key_choices,
    )


def policy_for(
    choice: policy.ContentChoice | None,
    destination: filesystem.DestinationPath = PATH,
    path: tuple[str, ...] = (),
) -> policy.ResolutionPolicy:
    if choice is None:
        return policy.DEFAULT_POLICY
    spec = policy.format_key_spec(destination, key_path.KeyPath(path) if path else None)
    if choice is policy.ContentChoice.SOURCE:
        return policy.ResolutionPolicy.parse(use_source=(spec,))
    return policy.ResolutionPolicy.parse(keep_installed=(spec,))


def prepare(
    desired: source.DesiredResourceSet,
    target_observation: observation.TargetObservation,
    previous: ownership.OwnershipLedger,
    choice: policy.ContentChoice | None = None,
) -> deployment.TargetPlan:
    return deployment.TargetPlan(
        desired,
        observation.TargetInspection(target_observation, previous),
        policy_for(choice),
    )


def reconcile(
    desired: source.DesiredResourceSet,
    target_observation: observation.TargetObservation,
    previous: ownership.OwnershipLedger,
    choice: policy.ContentChoice | None = None,
) -> transition.ReconciliationResult:
    return prepare(desired, target_observation, previous, choice).reconciliation
