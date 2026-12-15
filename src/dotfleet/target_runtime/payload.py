"""A controller's checked request to change one account."""

from __future__ import annotations

import dataclasses
import typing

from dotfleet import contract
from dotfleet.contract import accounts, claims, filesystem


@dataclasses.dataclass(frozen=True, slots=True)
class WriteFile:
    data: bytes
    mode: filesystem.FileMode


@dataclasses.dataclass(frozen=True, slots=True)
class WriteSymbolicLink:
    target: filesystem.RelativeLinkTarget


@dataclasses.dataclass(frozen=True, slots=True)
class SetFileMode:
    mode: filesystem.FileMode


@dataclasses.dataclass(frozen=True, slots=True)
class RemoveResource:
    pass


type FilesystemOperation = WriteFile | WriteSymbolicLink | SetFileMode | RemoveResource


def _parse_operation(
    raw: object,
    where: str,
    expected: filesystem.ObservedResource,
) -> FilesystemOperation:
    obj = contract.require_object(raw, where)
    kind = contract.require_str(obj.get("kind"), f"{where}.kind")
    content = expected.content
    match kind:
        case "write-file":
            contract.require_keys(obj, {"kind", "content_base64", "mode"}, where=where)
            if not isinstance(
                content, filesystem.FileContent | filesystem.MissingContent
            ):
                raise contract.record_error(where, "requires an absent path or file")
            return WriteFile(
                contract.decode_canonical_base64(
                    obj["content_base64"], f"{where}.content_base64"
                ),
                filesystem.FileMode.parse(obj["mode"], f"{where}.mode"),
            )
        case "write-symbolic-link":
            contract.require_keys(obj, {"kind", "target"}, where=where)
            if not isinstance(
                content, filesystem.SymbolicLinkContent | filesystem.MissingContent
            ):
                raise contract.record_error(
                    where, "requires an absent path or symbolic link"
                )
            target = filesystem.RelativeLinkTarget.parse(
                obj["target"], f"{where}.target"
            )
            try:
                target.require_within_home(expected.destination)
            except ValueError as error:
                raise contract.record_error(f"{where}.target", str(error)) from error
            return WriteSymbolicLink(target)
        case "remove-resource":
            contract.require_keys(obj, {"kind"}, where=where)
            if not isinstance(
                content, filesystem.FileContent | filesystem.SymbolicLinkContent
            ):
                raise contract.record_error(
                    where, "requires an existing file or symbolic link"
                )
            return RemoveResource()
        case "set-file-mode":
            contract.require_keys(obj, {"kind", "mode"}, where=where)
            if not isinstance(content, filesystem.FileContent):
                raise contract.record_error(where, "requires an existing regular file")
            return SetFileMode(filesystem.FileMode.parse(obj["mode"], f"{where}.mode"))
        case _:
            raise contract.record_error(
                f"{where}.kind",
                "must be write-file, write-symbolic-link, "
                "remove-resource or set-file-mode",
            )


@dataclasses.dataclass(frozen=True, slots=True)
class Resource:
    expected: filesystem.ObservedResource
    operation: FilesystemOperation | None

    @classmethod
    def parse(cls, raw: object, where: str) -> typing.Self:
        row = contract.require_object(raw, where, required={"expected", "operation"})
        expected = filesystem.ObservedResource.parse(
            row["expected"], f"{where}.expected"
        )
        operation = row["operation"]
        return cls(
            expected,
            None
            if operation is None
            else _parse_operation(operation, f"{where}.operation", expected),
        )


@dataclasses.dataclass(frozen=True, slots=True)
class ApplyPayload:
    enrollment: accounts.TargetEnrollment
    membership: contract.SourceMembership
    expected_operating_system: accounts.OperatingSystem
    expected_layout_digest: contract.Digest
    expected_ledger_digest: contract.Digest
    kept_ledger: claims.Ledger | None
    next_ledger: claims.Ledger
    resources: tuple[Resource, ...]

    @property
    def destinations(self) -> tuple[filesystem.DestinationPath, ...]:
        return tuple(item.expected.destination for item in self.resources)

    @classmethod
    def parse(cls, raw: object, where: str = "payload") -> typing.Self:
        obj = contract.require_object(
            raw,
            where,
            required={
                "enrollment",
                "membership",
                "expected_operating_system",
                "expected_layout_digest",
                "expected_ledger_digest",
                "kept_ledger",
                "next_ownership_ledger",
                "resources",
            },
        )
        enrollment = accounts.TargetEnrollment.parse(
            obj["enrollment"], f"{where}.enrollment"
        )

        def ledger(name: str) -> claims.Ledger:
            return claims.Ledger.parse(
                obj[name], f"{where}.{name}", enrollment=enrollment
            )

        resources = tuple(
            Resource.parse(item, f"{where}.resources[{index}]")
            for index, item in enumerate(
                contract.require_list(obj["resources"], f"{where}.resources")
            )
        )
        if len({item.expected.destination for item in resources}) != len(resources):
            raise contract.record_error(
                f"{where}.resources", "must hold one observation per destination"
            )
        return cls(
            enrollment,
            contract.SourceMembership.parse(obj["membership"], f"{where}.membership"),
            accounts.OperatingSystem.parse(
                obj["expected_operating_system"], f"{where}.expected_operating_system"
            ),
            contract.Digest.parse(
                obj["expected_layout_digest"], f"{where}.expected_layout_digest"
            ),
            contract.Digest.parse(
                obj["expected_ledger_digest"], f"{where}.expected_ledger_digest"
            ),
            None if obj["kept_ledger"] is None else ledger("kept_ledger"),
            ledger("next_ownership_ledger"),
            resources,
        )
