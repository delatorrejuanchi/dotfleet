"""Wire-level runtime drivers shared by the runtime and bundle tests.

Requests are plain JSON objects built the way the controller builds them, so the
tests exercise the runtime's own parsers rather than controller-side types.
"""

import base64
import collections.abc
import dataclasses
import json
import pathlib
import subprocess
import tempfile
import typing
import unittest

from dotfleet import contract, target_runtime
from dotfleet.adapters import runtime_bundle
from dotfleet.contract import accounts
from tests import streamed_account

type JsonObject = dict[str, typing.Any]

SOURCE = "example/dotfiles"
IDENTITY = "11111111-1111-4111-8111-111111111111"


@dataclasses.dataclass(frozen=True)
class File:
    data: bytes
    mode: int = 0o644


@dataclasses.dataclass(frozen=True)
class Link:
    target: str


type Desired = File | Link | None
"""What a destination should hold. None removes it and releases the claim."""


def encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def enrollment_json(identity: str = IDENTITY) -> JsonObject:
    return {"schema_version": 1, "source_id": SOURCE, "target_identity": identity}


def content_json(desired: File | Link) -> JsonObject:
    match desired:
        case File():
            return {"kind": "file", "content_base64": encode(desired.data)}
        case Link():
            return {"kind": "symbolic-link", "target": desired.target}


def ledger_entry(destination: str, desired: File | Link) -> JsonObject:
    kind = "whole-file" if isinstance(desired, File) else "symbolic-link"
    data = desired.data if isinstance(desired, File) else desired.target.encode()
    digest = str(contract.Digest.of_bytes(data))
    entry: JsonObject = {
        "destination": destination,
        "resource_kind": kind,
        "declared": digest,
        "accepted": digest,
    }
    if isinstance(desired, File):
        entry.update(
            source_mode=desired.mode,
            accepted_mode=desired.mode,
        )
    return entry


def ledger_json(entries: list[JsonObject], identity: str = IDENTITY) -> JsonObject:
    return {**enrollment_json(identity), "entries": entries}


def _operation(observed: JsonObject, desired: Desired) -> JsonObject | None:
    content = observed["content"]
    match desired:
        case File(data=data, mode=mode):
            if content == content_json(desired):
                if observed["mode"] == mode:
                    return None
                return {
                    "kind": "set-file-mode",
                    "mode": mode,
                }
            return {
                "kind": "write-file",
                "content_base64": encode(data),
                "mode": mode,
            }
        case Link(target=target):
            if content == content_json(desired):
                return None
            return {
                "kind": "write-symbolic-link",
                "target": target,
            }
        case None:
            if content["kind"] == "missing":
                return None
            return {
                "kind": "remove-resource",
            }


class WireAccount:
    """A disposable account driven only through target runtime wire requests."""

    def __init__(self, directory: pathlib.Path, *, python: str | None = None) -> None:
        self.home = directory / "home"
        self.home.mkdir()
        self.state = directory / "state" / "dotfleet"
        self.location = accounts.AccountLocation(home=self.home, state_root=self.state)
        self._streamed = (
            None if python is None else StreamedTransport(python, self.location)
        )

    def request(
        self,
        request: JsonObject,
    ) -> JsonObject:
        if self._streamed is not None:
            return self._streamed.invoke(request)
        return target_runtime.handle(request, location=self.location)

    def attach(self) -> None:
        self.identity = self.request({"command": "attach"})["target_identity"]

    def inspect(self, desired: collections.abc.Iterable[str] = ()) -> JsonObject:
        return self.request(
            {
                "command": "inspect",
                "enrollment": enrollment_json(self.identity),
                "desired_destinations": sorted(desired),
            }
        )

    def payload(self, desired: collections.abc.Mapping[str, Desired]) -> JsonObject:
        """Plan like the controller: claim each desired destination, release others."""
        inspection = self.inspect(desired)
        effective = inspection["ownership_ledger"]
        observed = {item["destination"]: item for item in inspection["resources"]}
        entries = [
            ledger_entry(name, item)
            for name, item in sorted(desired.items())
            if item is not None
        ]
        resources = [
            {
                "expected": expected,
                "operation": _operation(expected, desired[name])
                if name in desired
                else None,
            }
            for name, expected in sorted(observed.items())
        ]
        return {
            "enrollment": enrollment_json(self.identity),
            "membership": inspection["membership"],
            "expected_operating_system": inspection["operating_system"],
            "expected_layout_digest": inspection["layout_digest"],
            "expected_ledger_digest": contract.digest(effective),
            "kept_ledger": None,
            "next_ownership_ledger": ledger_json(entries, self.identity),
            "resources": resources,
        }

    def apply(self, desired: collections.abc.Mapping[str, Desired]) -> JsonObject:
        return self.request({"command": "apply", "payload": self.payload(desired)})

    def temps(self) -> list[pathlib.Path]:
        return sorted(self.home.rglob(".dotfleet-tmp-*"))


class WireTestCase(unittest.TestCase):
    """Start each test with a new attached account, ready for wire requests."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.account = WireAccount(pathlib.Path(directory.name).resolve())
        self.home = self.account.home
        self.account.attach()


class RemoteError(Exception):
    """A framed runtime failure, keeping the wire error category."""

    def __init__(self, category: str, detail: str) -> None:
        super().__init__(f"{category}: {detail}")
        self.category = category


def framed_result(output: str) -> JsonObject:
    """Decode exactly one response frame that spans the whole output.

    Raises RemoteError for a framed failure and AssertionError for anything the
    controller would reject as a protocol violation.
    """
    prefix, suffix = contract.FRAME_PREFIX, contract.FRAME_SUFFIX
    if (
        not output.startswith(prefix)
        or not output.endswith(suffix)
        or output.count(prefix) != 1
    ):
        raise AssertionError(f"unframed runtime output: {output!r}")
    response = json.loads(output[len(prefix) : -len(suffix)])
    if response.get("ok") is True and set(response) == {"ok", "result"}:
        return response["result"]
    if response.get("ok") is False and set(response) == {"ok", "error", "detail"}:
        raise RemoteError(response["error"], response["detail"])
    raise AssertionError(f"malformed runtime response: {response!r}")


class Crashed(Exception):
    """The runtime process exited at its injected fault point."""


class StreamedTransport:
    """Run each request in a fresh `-I -S` process exactly as SSH launches it."""

    def __init__(
        self,
        python: str,
        location: accounts.AccountLocation,
        *,
        before_main: bytes = b"",
    ) -> None:
        self.python = python
        self.driver = streamed_account.bundle(
            location.home,
            location.state_root,
            before_main=before_main,
        )

    def invoke(self, request: JsonObject) -> JsonObject:
        completed = subprocess.run(
            [
                self.python,
                "-I",
                "-S",
                "-c",
                runtime_bundle.RUNTIME_BOOTSTRAP,
                str(len(self.driver)),
            ],
            input=self.driver + json.dumps(request).encode() + b"\n",
            capture_output=True,
            timeout=60,
            env={"PATH": "/usr/bin:/bin"},
            check=False,
        )
        if completed.returncode == streamed_account.CRASH_EXIT_CODE:
            raise Crashed
        if completed.returncode != 0:
            raise AssertionError(completed.stderr.decode())
        return framed_result(completed.stdout.decode())
