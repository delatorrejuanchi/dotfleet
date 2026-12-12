"""Comparison records shared by the controller and the account runtime."""

from __future__ import annotations

import dataclasses
import types
import typing
from collections.abc import Mapping

from dotfleet import contract
from dotfleet.contract import accounts, filesystem


@dataclasses.dataclass(frozen=True, slots=True)
class FilePermissions:
    source_mode: filesystem.FileMode
    accepted_mode: filesystem.ObservedMode | None

    @property
    def is_kept(self) -> bool:
        return (
            self.accepted_mode is not None
            and self.source_mode.value != self.accepted_mode.value
        )


@dataclasses.dataclass(frozen=True, slots=True)
class WholeFileHistory:
    destination: filesystem.DestinationPath
    declared: contract.Digest
    accepted: contract.Digest | None
    permissions: FilePermissions
    resource_kind: typing.ClassVar[contract.ResourceKind] = (
        contract.ResourceKind.WHOLE_FILE
    )

    def __post_init__(self) -> None:
        if (self.accepted is None) != (self.permissions.accepted_mode is None):
            raise ValueError("an accepted file and its mode must be recorded together")


@dataclasses.dataclass(frozen=True, slots=True)
class SymbolicLinkHistory:
    destination: filesystem.DestinationPath
    declared: contract.Digest
    accepted: contract.Digest | None
    resource_kind: typing.ClassVar[contract.ResourceKind] = (
        contract.ResourceKind.SYMBOLIC_LINK
    )


# A tree keeps the names and shapes needed for withdrawal. Leaves are digests,
# including for arrays. Absence is an omitted key, never a JSON null literal.
MAX_NESTING_DEPTH = 100


def _tree(raw: object, where: str, depth: int = 1) -> dict[str, object]:
    if depth > MAX_NESTING_DEPTH:
        raise contract.record_error(where, "document history is too deep")
    result: dict[str, object] = {}
    for name, value in contract.require_object(raw, where).items():
        key = contract.require_str(name, where)
        key.encode()
        if "\x00" in key:
            raise contract.record_error(where, "a declared key name cannot contain NUL")
        result[key] = (
            _tree(value, where, depth + 1)
            if isinstance(value, dict)
            else contract.Digest.parse(value, where)
        )
    return result


def _snapshot(
    tree: Mapping[str, object], declared: object = None
) -> Mapping[str, object]:
    """Copy each branch so no caller can change an admitted decision."""
    result: dict[str, object] = {}
    for key, value in tree.items():
        if declared is not None and (
            not isinstance(declared, Mapping) or key not in declared
        ):
            raise ValueError("accepted history includes undeclared keys")
        if isinstance(value, Mapping):
            scope = declared.get(key) if isinstance(declared, Mapping) else None
            value = _snapshot(typing.cast(Mapping[str, object], value), scope)
        elif not isinstance(value, contract.Digest):
            raise ValueError("history requires a comparison digest")
        result[key] = value
    return types.MappingProxyType(result)


@dataclasses.dataclass(frozen=True, slots=True)
class DocumentHistory:
    destination: filesystem.DestinationPath
    resource_kind: contract.ResourceKind
    declared: Mapping[str, object]
    accepted: Mapping[str, object] | None

    def __post_init__(self) -> None:
        if not self.resource_kind.is_document:
            raise ValueError("document history requires JSON or TOML")
        object.__setattr__(self, "declared", _snapshot(self.declared))
        if self.accepted is not None:
            object.__setattr__(
                self, "accepted", _snapshot(self.accepted, self.declared)
            )


type Entry = WholeFileHistory | SymbolicLinkHistory | DocumentHistory


def _record(value: object) -> object:
    if isinstance(value, Mapping):
        return {name: _record(child) for name, child in value.items()}
    if value is None:
        return None
    if not isinstance(value, contract.Digest):
        raise ValueError("history requires a comparison digest")
    return str(value)


def _entry_record(entry: Entry) -> contract.JsonObject:
    result: contract.JsonObject = {
        "destination": str(entry.destination),
        "resource_kind": entry.resource_kind.value,
        "declared": _record(entry.declared),
        "accepted": _record(entry.accepted),
    }
    if isinstance(entry, WholeFileHistory):
        result["source_mode"] = entry.permissions.source_mode.value
        mode = entry.permissions.accepted_mode
        result["accepted_mode"] = mode.value if mode is not None else None
    return result


def _parse_entry(raw: object, where: str) -> Entry:
    obj = contract.require_object(raw, where)
    kind = contract.ResourceKind.parse(
        obj.get("resource_kind"), f"{where}.resource_kind"
    )
    fields = {"destination", "resource_kind", "declared", "accepted"}
    if kind is contract.ResourceKind.WHOLE_FILE:
        fields.update(("source_mode", "accepted_mode"))
    contract.require_keys(obj, fields, where=where)
    destination = filesystem.DestinationPath.parse(
        obj["destination"], f"{where}.destination"
    )
    declared, accepted = obj["declared"], obj["accepted"]
    if kind.is_document:
        return DocumentHistory(
            destination,
            kind,
            _tree(declared, f"{where}.declared"),
            None if accepted is None else _tree(accepted, f"{where}.accepted"),
        )
    source_digest = contract.Digest.parse(declared, f"{where}.declared")
    accepted_digest = (
        None
        if accepted is None
        else contract.Digest.parse(accepted, f"{where}.accepted")
    )
    if kind is contract.ResourceKind.SYMBOLIC_LINK:
        return SymbolicLinkHistory(destination, source_digest, accepted_digest)
    mode = obj["accepted_mode"]
    return WholeFileHistory(
        destination,
        source_digest,
        accepted_digest,
        FilePermissions(
            filesystem.FileMode.parse(obj["source_mode"], f"{where}.source_mode"),
            None
            if mode is None
            else filesystem.ObservedMode.parse(mode, f"{where}.accepted_mode"),
        ),
    )


@dataclasses.dataclass(frozen=True, slots=True)
class Ledger:
    """One source's decisions on one account, ordered by destination."""

    enrollment: accounts.TargetEnrollment
    entries: tuple[Entry, ...]

    def __post_init__(self) -> None:
        destinations = self.destinations
        filesystem.require_distinct_destinations(destinations)
        if destinations != tuple(sorted(destinations)):
            raise ValueError("ledger entries must be sorted and unique")

    @classmethod
    def empty(cls, enrollment: accounts.TargetEnrollment) -> typing.Self:
        return cls(enrollment, ())

    @property
    def destinations(self) -> tuple[filesystem.DestinationPath, ...]:
        return tuple(entry.destination for entry in self.entries)

    def by_destination(self) -> dict[filesystem.DestinationPath, Entry]:
        return {entry.destination: entry for entry in self.entries}

    def to_json(self) -> contract.JsonObject:
        return {
            **self.enrollment.to_json(),
            "entries": [_entry_record(entry) for entry in self.entries],
        }

    @property
    def digest(self) -> contract.Digest:
        return contract.Digest.of_json(self.to_json())

    @classmethod
    def parse(
        cls,
        raw: object,
        where: str,
        *,
        enrollment: accounts.TargetEnrollment,
    ) -> typing.Self:
        obj = contract.require_object(raw, where).copy()
        raw_entries = contract.require_list(
            obj.pop("entries", None), f"{where}.entries"
        )
        enrollment.require_registration(obj, where)
        try:
            return cls(
                enrollment,
                tuple(
                    _parse_entry(entry, f"{where}.entries[{i}]")
                    for i, entry in enumerate(raw_entries)
                ),
            )
        except contract.RecordError:
            raise
        except ValueError as error:
            raise contract.record_error(where, str(error)) from error
