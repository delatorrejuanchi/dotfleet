"""Account identity, enrollment, operating system and storage locations."""

from __future__ import annotations

import dataclasses
import typing

from dotfleet import contract


class OperatingSystem(contract.RecordEnum):
    DARWIN = "darwin"
    LINUX = "linux"


@dataclasses.dataclass(frozen=True, slots=True)
class TargetEnrollment:
    """A source's binding to one account."""

    source_id: contract.SourceId
    target_identity: contract.TargetIdentity

    @classmethod
    def parse(cls, raw: object, where: str = "") -> typing.Self:
        obj = contract.require_object(
            raw,
            where,
            required={"schema_version", "source_id", "target_identity"},
        )
        contract.require_schema_version_1(obj, where)
        prefix = f"{where}." if where else ""
        return cls(
            contract.SourceId.parse(obj["source_id"], f"{prefix}source_id"),
            contract.TargetIdentity.parse(
                obj["target_identity"], f"{prefix}target_identity"
            ),
        )

    def to_json(self) -> contract.JsonObject:
        return {
            "schema_version": contract.SCHEMA_VERSION,
            "source_id": str(self.source_id),
            "target_identity": str(self.target_identity),
        }

    def require_registration(self, raw: object, where: str) -> None:
        expected = self.to_json()
        record = contract.require_object(raw, where, required=expected.keys())
        contract.require_schema_version_1(record, where)
        if record != expected:
            raise contract.record_error(
                where,
                f"must belong to source {self.source_id.value!r} in account "
                f"{self.target_identity}",
            )
