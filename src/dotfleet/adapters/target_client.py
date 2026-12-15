"""Typed controller client for the target runtime protocol."""

import typing

from dotfleet import contract
from dotfleet.adapters import target_protocol
from dotfleet.contract import accounts, filesystem
from dotfleet.domain import (
    deployment,
    failure,
    observation,
)

type JsonObject = target_protocol.JsonObject


class RuntimeTransport(typing.Protocol):
    def invoke(self, request: JsonObject) -> JsonObject: ...


def probe(transport: RuntimeTransport) -> contract.TargetIdentity | None:
    """Read the existing identity without creating account state."""
    return target_protocol.parse_identity(transport.invoke({"command": "probe"}))


def attach(transport: RuntimeTransport) -> contract.TargetIdentity:
    """Learn an account's identity, initializing it on first use."""
    identity = target_protocol.parse_identity(transport.invoke({"command": "attach"}))
    if identity is None:
        raise failure.TargetProtocolError("attachment returned no account identity")
    return identity


def describe(
    transport: RuntimeTransport, expected: contract.TargetIdentity | None = None
) -> observation.TargetDescription:
    result = transport.invoke(target_protocol.describe_request())
    return target_protocol.parse_target_description(result, expected)


class TargetClient:
    """One source's inspect and apply operations on a target account."""

    def __init__(
        self,
        transport: RuntimeTransport,
        enrollment: accounts.TargetEnrollment,
        *,
        local: bool = False,
    ) -> None:
        self._transport = transport
        self._enrollment = enrollment
        self._local = local

    def inspect(
        self,
        desired_destinations: tuple[filesystem.DestinationPath, ...],
    ) -> observation.TargetInspection:
        result = self._transport.invoke(
            target_protocol.inspect_request(
                self._enrollment, desired_destinations, local=self._local
            )
        )
        return target_protocol.parse_target_inspection(
            result,
            expected_enrollment=self._enrollment,
            desired_destinations=desired_destinations,
        )

    def apply(self, plan: deployment.TargetPlan) -> deployment.ApplyOutcome:
        request = plan.deployment_request()
        observed = request.inspection.target_observation
        if observed.enrollment != self._enrollment:
            raise failure.DeploymentRejected(
                "planned target enrollment does not match connection"
            )
        try:
            result = self._transport.invoke(target_protocol.apply_request(request))
        except (failure.TargetCommandNotStarted, failure.TargetBusy) as error:
            raise failure.DeploymentRejected(str(error)) from error
        try:
            return target_protocol.parse_apply_outcome(result)
        except ValueError as error:
            raise failure.TargetProtocolError(
                f"invalid target apply result: {error}"
            ) from error
