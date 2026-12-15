"""Single wire codec translating controller domain values to/from the target runtime."""

import base64
import typing

from dotfleet import contract
from dotfleet.contract import accounts, claims, filesystem
from dotfleet.domain import (
    deployment,
    failure,
    observation,
    transition,
)

type JsonObject = contract.JsonObject


def describe_request() -> JsonObject:
    return {"command": "describe"}


def verify_account(
    expected: contract.TargetIdentity, observed: contract.TargetIdentity | None
) -> None:
    """Verify the UUID before acting on an inventory or sending private data."""
    if observed is None:
        raise failure.TargetNotEnrolled(
            f"account is not enrolled; expected identity {expected}"
        )
    if observed != expected:
        raise failure.TargetIdentityMismatch(
            f"account identity {observed} does not match expected {expected}"
        )


def _optional_identity(raw: object) -> contract.TargetIdentity | None:
    return (
        None if raw is None else contract.TargetIdentity.parse(raw, "target_identity")
    )


def parse_identity(value: object) -> contract.TargetIdentity | None:
    try:
        obj = contract.require_object(value, "result", required={"target_identity"})
        return _optional_identity(obj["target_identity"])
    except ValueError as error:
        raise failure.TargetProtocolError(
            f"invalid account identity: {error}"
        ) from error


def parse_target_description(
    value: object, expected: contract.TargetIdentity | None = None
) -> observation.TargetDescription:
    try:
        obj = contract.require_object(value, "describe_result")
        contract.require_keys(
            obj,
            {
                "hostname",
                "operating_system",
                "target_identity",
                "inventory_error",
                "accepted_sources",
            },
            where="describe_result",
        )
        hostname = contract.require_str(obj["hostname"], "describe_result.hostname")
        system = accounts.OperatingSystem.parse(
            obj["operating_system"], "operating_system"
        )
        identity = _optional_identity(obj["target_identity"])
        if expected is not None:
            verify_account(expected, identity)
        inventory_error = contract.require_optional_str(
            obj["inventory_error"], "describe_result.inventory_error"
        )
        accepted_sources = accounts.parse_source_ids(
            obj["accepted_sources"], "describe_result.accepted_sources"
        )
        if identity is None and accepted_sources:
            raise ValueError("an unenrolled account cannot have sources")
    except ValueError as error:
        raise failure.TargetProtocolError(
            f"invalid target description: {error}"
        ) from error
    return observation.TargetDescription(
        hostname=hostname,
        operating_system=system,
        target_identity=identity,
        accepted_sources=accepted_sources,
        inventory_error=inventory_error,
    )


def inspect_request(
    enrollment: accounts.TargetEnrollment,
    desired_destinations: tuple[filesystem.DestinationPath, ...],
    *,
    local: bool = False,
) -> JsonObject:
    return {
        "command": "inspect-self" if local else "inspect",
        "enrollment": enrollment.to_json(),
        "desired_destinations": [
            str(destination) for destination in desired_destinations
        ],
    }


def parse_target_inspection(
    value: object,
    *,
    expected_enrollment: accounts.TargetEnrollment,
    desired_destinations: tuple[filesystem.DestinationPath, ...],
) -> observation.TargetInspection:
    try:
        obj = contract.require_object(
            value,
            "inspect_result",
            required={
                "enrollment",
                "operating_system",
                "ownership_ledger",
                "resources",
                "missing_parents",
                "layout_digest",
                "membership",
            },
        )
    except ValueError as error:
        raise failure.TargetProtocolError(
            f"target result has unknown or missing fields: {error}"
        ) from error

    try:
        returned_enrollment = accounts.TargetEnrollment.parse(
            obj["enrollment"], "enrollment"
        )
        if returned_enrollment != expected_enrollment:
            raise failure.TargetIdentityMismatch(
                "authenticated target enrollment mismatch"
            )
        system = accounts.OperatingSystem.parse(
            obj["operating_system"], "operating_system"
        )
        ledger = claims.Ledger.parse(
            obj["ownership_ledger"],
            "ownership_ledger",
            enrollment=expected_enrollment,
        )
        resources = tuple(
            filesystem.ObservedResource.parse(item, f"resources[{idx}]")
            for idx, item in enumerate(
                contract.require_list(obj["resources"], "resources")
            )
        )
        missing_parents = tuple(
            filesystem.DestinationPath.parse(item, f"missing_parents[{idx}]")
            for idx, item in enumerate(
                contract.require_list(obj["missing_parents"], "missing_parents")
            )
        )
        membership = contract.SourceMembership.parse(obj["membership"], "membership")
    except failure.TargetIdentityMismatch:
        raise
    except (KeyError, TypeError, ValueError) as error:
        raise failure.TargetStateInvalid(
            f"target inspection result is invalid: {error}"
        ) from error

    expected_destinations = set(desired_destinations) | {
        entry.destination for entry in ledger.entries
    }
    observed_destinations = {resource.destination for resource in resources}
    if not expected_destinations.issubset(observed_destinations):
        raise failure.TargetProtocolError(
            "target returned incomplete inspected resources"
        )
    try:
        filesystem.require_distinct_destinations(expected_destinations)
    except ValueError as error:
        raise failure.TargetObservationUnsupported(
            f"destinations collide: {error}"
        ) from error

    try:
        return observation.TargetInspection(
            target_observation=observation.TargetObservation(
                returned_enrollment,
                system,
                resources,
                contract.Digest.parse(obj["layout_digest"], "layout_digest"),
                membership,
                missing_parents=missing_parents,
            ),
            ownership_ledger=ledger,
        )
    except ValueError as error:
        raise failure.TargetStateInvalid(
            f"target inspection violates domain invariants: {error}"
        ) from error


def _operation_record(
    operation: transition.FilesystemOperation | None,
) -> JsonObject | None:
    if operation is None:
        return None
    record: dict[str, object] = {"kind": operation.kind}
    match operation:
        case transition.WriteFile():
            record.update(
                content_base64=base64.b64encode(operation.content).decode("ascii"),
                mode=operation.mode.value,
            )
        case transition.WriteSymbolicLink():
            record.update(target=str(operation.target))
        case transition.SetFileMode():
            record["mode"] = operation.mode.value
        case transition.RemoveResource():
            pass
        case _:
            typing.assert_never(operation)
    return record


def apply_request(applicable: transition.ApplicableTransition) -> JsonObject:
    inspection = applicable.inspection
    observed = inspection.target_observation
    payload: JsonObject = {
        "enrollment": observed.enrollment.to_json(),
        "membership": observed.membership.value,
        "expected_operating_system": observed.operating_system.value,
        "expected_layout_digest": str(observed.layout_digest),
        "expected_ledger_digest": str(inspection.ownership_ledger.digest),
        "next_ownership_ledger": applicable.next_ownership_ledger.to_json(),
        "kept_ledger": applicable.kept_ledger.to_json()
        if applicable.kept_ledger
        else None,
        "resources": [
            {
                "expected": item.expected.to_json(),
                "operation": _operation_record(item.operation),
            }
            for item in applicable.resources
        ],
    }
    return {"command": "apply", "payload": payload}


def parse_apply_outcome(value: object) -> deployment.ApplyOutcome:
    obj = contract.require_object(
        value,
        "apply_result",
        required={"applied", "interrupted"},
    )
    if not contract.require_bool(obj["applied"], "apply_result.applied"):
        raise ValueError("apply did not commit")
    raw_interrupted = contract.require_optional_str(
        obj["interrupted"], "apply_result.interrupted"
    )
    interrupted = (
        None if raw_interrupted is None else contract.Interruption(raw_interrupted)
    )
    return deployment.ApplyOutcome(
        interrupted=interrupted,
    )
