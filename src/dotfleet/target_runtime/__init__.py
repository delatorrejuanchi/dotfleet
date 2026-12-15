"""Standard-library target runtime, run locally or streamed over SSH.

The controller sends one JSON request per invocation and reads one framed
JSON response. This package needs only `dotfleet.contract` and the Python
3.12 standard library on the account.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import socket
import sys
import typing
import uuid

from dotfleet import contract
from dotfleet.contract import accounts, filesystem

from . import account, apply, errors, inspection, observe, payload

SESSION_PREFIX = contract.SESSION_PREFIX
FRAME_PREFIX = contract.FRAME_PREFIX
FRAME_SUFFIX = contract.FRAME_SUFFIX


@dataclasses.dataclass(frozen=True, slots=True)
class Describe:
    pass


@dataclasses.dataclass(frozen=True, slots=True)
class Probe:
    pass


@dataclasses.dataclass(frozen=True, slots=True)
class Attach:
    pass


@dataclasses.dataclass(frozen=True, slots=True)
class Apply:
    payload: payload.ApplyPayload


@dataclasses.dataclass(frozen=True, slots=True)
class Inspect:
    enrollment: accounts.TargetEnrollment
    desired: tuple[filesystem.DestinationPath, ...]
    self_target: bool
    """`inspect-self`: the local account, which may not be enrolled yet."""


type Request = Describe | Probe | Attach | Apply | Inspect


def parse_request(raw: object) -> Request:
    """Parse a request or raise ProtocolError naming what is wrong."""
    command = contract.require_object(raw, "request").get("command")

    def fields(required: set[str]) -> contract.JsonObject:
        return contract.require_object(raw, "request", required={"command", *required})

    match command:
        case "describe":
            fields(set())
            return Describe()
        case "probe":
            fields(set())
            return Probe()
        case "attach":
            fields(set())
            return Attach()
        case "apply":
            request = fields({"payload"})
            return Apply(payload.ApplyPayload.parse(request["payload"]))
        case "inspect" | "inspect-self":
            request = fields({"enrollment", "desired_destinations"})
            desired = tuple(
                filesystem.DestinationPath.parse(item, f"desired_destinations[{index}]")
                for index, item in enumerate(
                    contract.require_list(
                        request["desired_destinations"], "desired_destinations"
                    )
                )
            )
            if list(desired) != sorted(set(desired)):
                raise errors.ProtocolError(
                    "desired_destinations: must be sorted unique destinations"
                )
            return Inspect(
                accounts.TargetEnrollment.parse(request["enrollment"], "enrollment"),
                desired,
                self_target=command == "inspect-self",
            )
        case _:
            raise errors.ProtocolError(f"unknown target command: {command!r}")


def _identity(root_identity: contract.TargetIdentity | None) -> str | None:
    return None if root_identity is None else str(root_identity)


def dispatch(
    request: Request,
    location: accounts.AccountLocation,
) -> dict[str, object]:
    """Run one parsed request against the account at `location`."""
    root = location.state_root
    match request:
        case Describe():
            return {
                "hostname": socket.gethostname().split(".", 1)[0],
                "operating_system": observe.operating_system().value,
                **inspection.describe(root),
            }
        case Probe():
            observe.operating_system()
            return {"target_identity": _identity(account.read_enrollment(root))}
        case Attach():
            observe.operating_system()
            return {"target_identity": str(account.attach(location))}
        case Apply():
            return apply.apply(location, request.payload)
        case Inspect():
            return inspection.inspect(
                location,
                request.enrollment,
                request.desired,
                self_target=request.self_target,
            )
        case _:
            typing.assert_never(request)


def handle(
    raw: object,
    *,
    location: accounts.AccountLocation,
) -> dict[str, object]:
    """Parse and run one wire request (the in-process transport's entry point)."""
    return dispatch(parse_request(raw), location)


def _read_request(line: bytes) -> object:
    try:
        return json.loads(line)
    except ValueError as error:
        raise errors.ProtocolError(f"request is not JSON: {error}") from error


def _encode(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def main(
    *,
    location: accounts.AccountLocation | None = None,
) -> int:
    """Serve a framed request on stdin using the supplied account or passwd."""
    try:
        resolved = (
            accounts.AccountLocation.from_passwd() if location is None else location
        )
        request = _read_request(sys.stdin.buffer.readline())
        if isinstance(request, dict) and request.get("command") == "identify-session":
            session = typing.cast(dict[str, object], request)
            if set(session) != {"command", "nonce"} or not isinstance(
                session["nonce"], str
            ):
                raise errors.ProtocolError("session header: expected command and nonce")
            try:
                nonce = str(uuid.UUID(session["nonce"]))
            except ValueError as error:
                raise errors.ProtocolError("session header: invalid nonce") from error
            identity = _identity(account.read_enrollment(resolved.state_root))
            sys.stdout.write(f"{SESSION_PREFIX}{nonce} {_encode(identity)}\n")
            sys.stdout.flush()
            body = sys.stdin.buffer.readline()
            if not body:
                return 0
            request = _read_request(body)
        response: dict[str, object] = {
            "ok": True,
            "result": handle(request, location=resolved),
        }
    except Exception as error:
        response = {
            "ok": False,
            "error": errors.error_name(error),
            "detail": str(error),
        }
    with contextlib.suppress(BrokenPipeError):
        sys.stdout.write(FRAME_PREFIX + _encode(response) + FRAME_SUFFIX)
        sys.stdout.flush()
    return 0
