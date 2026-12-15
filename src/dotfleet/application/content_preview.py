"""Content admitted for presentation without exposing unmanaged structured values."""

import dataclasses
import enum
from collections.abc import Mapping

from dotfleet import contract
from dotfleet.contract import filesystem
from dotfleet.domain import (
    document_keys,
    key_path,
    observation,
    structured,
)

MAX_PREVIEW_BYTES = 64 * 1024


@dataclasses.dataclass(frozen=True, slots=True)
class AbsentValue:
    pass


@dataclasses.dataclass(frozen=True, slots=True)
class NonFileValue:
    kind: str


@dataclasses.dataclass(frozen=True, slots=True)
class MappingPresent:
    pass


@dataclasses.dataclass(frozen=True, slots=True)
class ScalarValue:
    format: contract.ResourceKind
    canonical_literal: str


@dataclasses.dataclass(frozen=True, slots=True)
class OmittedValue:
    reason: str


type ValueView = (
    AbsentValue | NonFileValue | MappingPresent | ScalarValue | OmittedValue
)


@dataclasses.dataclass(frozen=True, slots=True)
class LabeledValue:
    label: str
    value: ValueView


@dataclasses.dataclass(frozen=True, slots=True)
class OwnedPathView:
    path: key_path.KeyPath
    facts: tuple[LabeledValue, ...]


class OwnedEffectsKind(enum.StrEnum):
    VALUES = "values"
    NO_SEMANTIC_CHANGE = "no-semantic-change"
    ALREADY_MATCHES = "already-matches"
    NO_MANAGED_KEYS = "no-managed-keys"


@dataclasses.dataclass(frozen=True, slots=True)
class OwnedKeyEffectsView:
    outcome: OwnedEffectsKind
    paths: tuple[OwnedPathView, ...] = ()


@dataclasses.dataclass(frozen=True, slots=True)
class ContentFact:
    kind: str
    byte_count: int | None = None
    digest: contract.Digest | None = None
    target: filesystem.RelativeLinkTarget | None = None
    path_kind: filesystem.UnsupportedPathKind | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class NoContentPreview:
    pass


@dataclasses.dataclass(frozen=True, slots=True)
class ContentFactsView:
    facts: tuple[tuple[str, ContentFact], ...]


@dataclasses.dataclass(frozen=True, slots=True)
class WholeFileDiffView:
    destination: filesystem.DestinationPath
    old_content: bytes
    new_content: bytes
    old_label: str
    new_label: str


type ContentPreview = (
    NoContentPreview | ContentFactsView | WholeFileDiffView | OwnedKeyEffectsView
)


def content_fact(content: filesystem.ContentSnapshot | None) -> ContentFact:
    if content is None:
        return ContentFact("none")
    if isinstance(content, filesystem.FileContent):
        return ContentFact(
            "file", len(content.content), contract.Digest.of_bytes(content.content)
        )
    if isinstance(content, filesystem.SymbolicLinkContent):
        return ContentFact(content.kind, target=content.target)
    if isinstance(content, filesystem.UnsupportedContent):
        return ContentFact(content.kind, path_kind=content.path_kind)
    return ContentFact(content.kind)


def compared_values(
    state: observation.ResourceState,
    paths: tuple[key_path.KeyPath, ...],
    *,
    materialized: structured.Document | None = None,
) -> OwnedKeyEffectsView:
    installed = state.installed_document or NonFileValue(state.observed.content.kind)
    after = ("new", materialized) if materialized else ("source", state.source_document)
    return _path_values(state, paths, (("installed", installed), after))


def kept_values(
    state: observation.ResourceState, paths: tuple[key_path.KeyPath, ...]
) -> OwnedKeyEffectsView:
    return _path_values(state, paths, (("kept installed", state.installed_document),))


def _path_values(
    state: observation.ResourceState,
    paths: tuple[key_path.KeyPath, ...],
    facts: tuple[tuple[str, structured.Document | NonFileValue | None], ...],
) -> OwnedKeyEffectsView:
    """Show only values declared now or pending withdrawal."""
    kind = state.resource_kind
    requested = {path.segments for path in paths}
    visible = set(paths)
    literals: set[key_path.KeyPath] = set()
    # A scalar-to-table change can be one decision at the parent. Expand
    # only declared descendants present on at least one side.
    for scope in state.scopes:
        for leaf in document_keys.leaves(scope):
            path = key_path.KeyPath(leaf)
            if document_keys.declares_value(document_keys.value_at(scope, leaf)):
                literals.add(path)
            if any(leaf[:i] in requested for i in range(1, len(leaf))) and any(
                isinstance(document, structured.Document)
                and document_keys.value_at(document.values, leaf)
                is not document_keys.MISSING
                for _, document in facts
            ):
                visible.add(path)

    remaining = MAX_PREVIEW_BYTES

    def preview(
        document: structured.Document | NonFileValue | None, path: key_path.KeyPath
    ) -> ValueView:
        nonlocal remaining
        if document is None:
            return AbsentValue()
        if isinstance(document, NonFileValue):
            return document
        value = document_keys.value_at(document.values, path.segments)
        if value is document_keys.MISSING:
            return AbsentValue()
        if isinstance(value, Mapping):
            return MappingPresent()
        if path not in literals:
            return OmittedValue("no value is declared at this path")
        literal = document.literal(value)
        size = len(literal.encode())
        if size > remaining:
            return OmittedValue("value exceeds preview limit")
        remaining -= size
        return ScalarValue(kind, literal)

    return OwnedKeyEffectsView(
        OwnedEffectsKind.VALUES,
        tuple(
            OwnedPathView(
                path,
                tuple(
                    LabeledValue(label, preview(document, path))
                    for label, document in facts
                ),
            )
            for path in sorted(visible)
        ),
    )
