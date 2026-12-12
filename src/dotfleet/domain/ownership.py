"""Build and compare the selected source's record of accepted decisions."""

import typing
from collections.abc import Mapping

from dotfleet import contract
from dotfleet.contract import claims, filesystem
from dotfleet.domain import document_keys, source, structured
from dotfleet.domain.key_path import KeyPath

OwnershipLedger = claims.Ledger
OwnershipEntry = claims.Entry
WholeFileHistory = claims.WholeFileHistory
SymbolicLinkHistory = claims.SymbolicLinkHistory
DocumentHistory = claims.DocumentHistory
FilePermissions = claims.FilePermissions


def fingerprint(content: filesystem.AcceptedContent) -> contract.Digest | None:
    match content:
        case filesystem.FileContent(data):
            return contract.Digest.of_bytes(data)
        case filesystem.SymbolicLinkContent(target):
            return contract.Digest.of_bytes(str(target).encode())
        case filesystem.MissingContent():
            return None


def accepted_permissions(entry: OwnershipEntry | None) -> FilePermissions | None:
    return entry.permissions if isinstance(entry, WholeFileHistory) else None


def accepted_keys(
    declared: Mapping[str, object],
    document: structured.Document,
) -> Mapping[str, object]:
    return document_keys.fingerprints(
        document.resource_kind, document_keys.project(declared, document.values)
    )


def matches(
    entry: OwnershipEntry,
    content: filesystem.AcceptedContent | structured.Document,
    mode: filesystem.ObservedMode | None,
) -> bool:
    """Does the proposed filesystem result justify the new record?"""
    if isinstance(content, filesystem.MissingContent):
        return entry.accepted is None
    match entry:
        case WholeFileHistory():
            return (
                isinstance(content, filesystem.FileContent)
                and entry.permissions.accepted_mode == mode
                and entry.accepted == fingerprint(content)
            )
        case SymbolicLinkHistory():
            return isinstance(
                content, filesystem.SymbolicLinkContent
            ) and entry.accepted == fingerprint(content)
        case DocumentHistory():
            return (
                isinstance(content, structured.Document)
                and content.resource_kind is entry.resource_kind
                and entry.accepted == accepted_keys(entry.declared, content)
            )


def document_agreement(
    resource: source.DocumentResource, applied: structured.Document | None
) -> DocumentHistory:
    if applied and applied.resource_kind is not resource.resource_kind:
        raise ValueError("accepted document must match the declared format")
    kind = resource.resource_kind
    declared = document_keys.fingerprints(kind, resource.document.values)
    return DocumentHistory(
        resource.destination,
        kind,
        declared,
        accepted_keys(declared, applied) if applied else None,
    )


def agreement(
    resource: source.WholeFileResource | source.SymbolicLinkResource,
    applied_content: filesystem.AcceptedContent,
    *,
    mode: filesystem.ObservedMode | None = None,
) -> WholeFileHistory | SymbolicLinkHistory:
    destination = resource.destination
    if isinstance(resource, source.WholeFileResource):
        if isinstance(applied_content, filesystem.SymbolicLinkContent):
            raise ValueError("cannot accept a symbolic link as a regular file")
        return WholeFileHistory(
            destination,
            contract.Digest.of_bytes(resource.content),
            fingerprint(applied_content),
            FilePermissions(resource.mode, mode),
        )
    if isinstance(applied_content, filesystem.FileContent):
        raise ValueError("cannot accept a regular file as a symbolic link")
    return SymbolicLinkHistory(
        destination,
        contract.Digest.of_bytes(str(resource.target).encode()),
        fingerprint(applied_content),
    )


def _replace(
    tree: Mapping[str, object],
    path: tuple[str, ...],
    value: object,
    *,
    preserve_scalar: bool = False,
) -> Mapping[str, object]:
    """Copy just the ancestors of a decision, pruning empty branches on release."""
    result = dict(tree)
    key = path[0]
    if len(path) > 1:
        branch = tree.get(key)
        if preserve_scalar and isinstance(branch, contract.Digest):
            # Children hidden by a scalar cannot be saved independently.
            # Keep the scalar so a retry asks again about missing siblings.
            return tree
        value = (
            _replace(
                typing.cast(Mapping[str, object], branch)
                if isinstance(branch, Mapping)
                else {},
                path[1:],
                value,
                preserve_scalar=preserve_scalar,
            )
            or document_keys.MISSING
        )
    if value is document_keys.MISSING:
        result.pop(key, None)
    else:
        result[key] = value
    return result


def early_keeps(
    previous: OwnershipEntry | None,
    following: OwnershipEntry | None,
    paths: tuple[KeyPath, ...],
) -> OwnershipEntry | None:
    """Save only deliberate exceptions and releases before the first write.

    An empty tuple denotes a whole-file keep. A merged document may have a
    keep, a withdrawal and a write side by side.
    Use the old record everywhere except the named decisions. A matching
    pre-existing value cannot become removable until normal completion.
    """
    if not paths:
        # A choice for the entire destination has no independent siblings.
        return following
    record = following or previous
    if not isinstance(record, DocumentHistory):
        raise ValueError("key choices require a document")
    before = previous if isinstance(previous, DocumentHistory) else None
    after = following if isinstance(following, DocumentHistory) else None
    declared = before.declared if before else {}
    # A document kept absent has no accepted keys. Once it returns, each
    # declared key can be kept independently, just as on first use.
    baseline = (before.accepted or {}) if before else {}
    accepted = baseline
    next_declared = after.declared if after else {}
    next_accepted = after.accepted if after else {}
    for key in paths:
        want = document_keys.value_at(next_declared, key.segments)
        have = document_keys.value_at(next_accepted, key.segments)
        if want is not document_keys.MISSING:
            if want == have:
                continue
            if before and document_keys.hidden_by_parent(
                before.declared, baseline, key.segments
            ):
                # Splitting an atomic decision would change the result for
                # its other children. A retry must review them together.
                continue
        declared = _replace(declared, key.segments, want)
        accepted = _replace(accepted, key.segments, have, preserve_scalar=True)
    if not declared and after is None:
        return None
    # A deliberate release can remove the last child under a kept scalar.
    return DocumentHistory(
        record.destination,
        record.resource_kind,
        declared,
        document_keys.project(declared, accepted),
    )
