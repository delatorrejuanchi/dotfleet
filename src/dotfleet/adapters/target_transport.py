"""Local and native OpenSSH transports for the target runtime."""

import base64
import collections.abc
import contextlib
import copy
import dataclasses
import json
import os
import selectors
import shlex
import signal
import subprocess
import tempfile
import time
import typing
import uuid

from dotfleet import contract, target_runtime
from dotfleet.adapters import cancellation, runtime_bundle, target_protocol
from dotfleet.contract import accounts
from dotfleet.domain import failure, routing
from dotfleet.target_runtime import errors as runtime_errors

_COMMAND_TIMEOUT_SECONDS = 300
_CANCEL_POLL_SECONDS = 0.1
_CANCEL_KILL_GRACE_SECONDS = 0.25
_CANCELLABLE_COMMANDS: frozenset[str] = frozenset({"describe", "probe", "inspect"})

_RUNTIME_ERRORS: dict[contract.WireErrorCategory, type[Exception]] = {
    contract.WireErrorCategory.APPLY_REJECTED: failure.DeploymentRejected,
    contract.WireErrorCategory.APPLY_UNCERTAIN: failure.DeploymentUncertain,
    contract.WireErrorCategory.TARGET_IDENTITY_MISMATCH: failure.TargetIdentityMismatch,
    contract.WireErrorCategory.TARGET_NOT_ENROLLED: failure.TargetNotEnrolled,
    contract.WireErrorCategory.TARGET_BUSY: failure.TargetBusy,
    contract.WireErrorCategory.TARGET_OBSERVATION_UNSUPPORTED: (
        failure.TargetObservationUnsupported
    ),
    contract.WireErrorCategory.PROTOCOL_ERROR: failure.TargetStateInvalid,
    contract.WireErrorCategory.OS_ERROR: failure.TargetStateInvalid,
    contract.WireErrorCategory.TARGET_EXECUTION_FAILED: failure.TargetExecutionFailed,
}


def _runtime_error(
    category: contract.WireErrorCategory | str, detail: str
) -> Exception:
    try:
        typed = (
            category
            if isinstance(category, contract.WireErrorCategory)
            else contract.WireErrorCategory(category)
        )
    except ValueError:
        return failure.TargetExecutionFailed(detail)
    return _RUNTIME_ERRORS.get(typed, failure.TargetExecutionFailed)(detail)


class LocalRuntimeTransport:
    """Invoke the canonical target runtime in-process for an AccountLocation."""

    def __init__(
        self,
        location: accounts.AccountLocation,
    ) -> None:
        self._location = location

    def invoke(self, request: target_protocol.JsonObject) -> target_protocol.JsonObject:
        try:
            return target_runtime.handle(
                copy.deepcopy(request),
                location=self._location,
            )
        except Exception as error:
            raise _runtime_error(
                runtime_errors.error_category(error), str(error)
            ) from error


def _open_session(
    command: list[str], errors: typing.BinaryIO
) -> subprocess.Popen[bytes]:
    try:
        return subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=errors,
            env={**os.environ, "LC_ALL": "C"},
        )
    except OSError as error:
        raise failure.TargetUnreachable(f"cannot start ssh: {error}") from error


@dataclasses.dataclass(slots=True)
class _RequestBody:
    content: bytes
    dispatched: bool = False


@dataclasses.dataclass(slots=True)
class _SshSession:
    """One deadline covers both pipes, the identity check and the child exit."""

    command: list[str]
    process: subprocess.Popen[bytes]
    errors: typing.BinaryIO
    deadline: float
    active_cancel: cancellation.Cancellation | None

    def _wait_time(self) -> float:
        if self.active_cancel is not None:
            self.active_cancel.raise_if_cancelled()
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise failure.SshCommandTimeout("SSH target command timed out")
        return min(remaining, _CANCEL_POLL_SECONDS) if self.active_cancel else remaining

    def exchange(
        self, data: bytes, *, marker: bytes | None = None
    ) -> tuple[bytes, bool]:
        """Drain banners while uploading. A session marker leaves stdin open."""
        stdin, stdout = self.process.stdin, self.process.stdout
        assert stdin is not None and stdout is not None
        output = bytearray()
        pending = memoryview(data)
        line_start = 0
        with selectors.DefaultSelector() as ready:
            ready.register(stdin, selectors.EVENT_WRITE)
            ready.register(stdout, selectors.EVENT_READ)
            while ready.get_map():
                for key, _ in ready.select(self._wait_time()):
                    if key.fileobj is stdin:
                        try:
                            pending = pending[os.write(key.fd, pending) :]
                        except BlockingIOError:
                            continue
                        except BrokenPipeError:
                            # Keep reading to preserve SSH exit diagnostics.
                            ready.unregister(stdin)
                            continue
                        if not pending:
                            ready.unregister(stdin)
                            if marker is None:
                                stdin.close()
                    else:
                        try:
                            chunk = os.read(key.fd, 65536)
                        except BlockingIOError:
                            continue
                        if not chunk:
                            if marker is not None:
                                # No complete identity line. The peer may still
                                # be waiting for the request we cannot send.
                                stdin.close()
                                return bytes(output), False
                            ready.unregister(stdout)
                            continue
                        output.extend(chunk)
                        if marker is not None and b"\n" in chunk:
                            end = output.rfind(b"\n")
                            if output.find(marker, line_start, end) >= 0:
                                ready.unregister(stdout)
                            line_start = end + 1
        return bytes(output), not pending

    def finish(self, output: bytes) -> subprocess.CompletedProcess[bytes]:
        while True:
            try:
                code = self.process.wait(timeout=self._wait_time())
                break
            except subprocess.TimeoutExpired:
                continue
        if self.active_cancel is not None:
            self.active_cancel.raise_if_cancelled()
        self.errors.seek(0)
        return subprocess.CompletedProcess(
            self.command, code, output, self.errors.read()
        )


@contextlib.contextmanager
def _managed_ssh_session(
    command: list[str],
    active_cancel: cancellation.Cancellation | None,
) -> collections.abc.Generator[_SshSession]:
    if active_cancel is not None:
        active_cancel.raise_if_cancelled()
    deadline = time.monotonic() + _COMMAND_TIMEOUT_SECONDS
    with tempfile.TemporaryFile() as errors, _open_session(command, errors) as process:
        try:
            # Killing ssh need not close a pipe inherited by a helper.
            assert process.stdin is not None and process.stdout is not None
            os.set_blocking(process.stdin.fileno(), False)
            os.set_blocking(process.stdout.fileno(), False)
            yield _SshSession(command, process, errors, deadline, active_cancel)
        except cancellation.CancelledError:
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                process.send_signal(signal.SIGINT)
                process.wait(timeout=_CANCEL_KILL_GRACE_SECONDS)
            raise
        finally:
            # Leave shared ControlMaster processes alone. Popen reaps this child.
            if process.poll() is None:
                process.kill()


def _run_simple(
    command: list[str],
    bundle: bytes,
    body: _RequestBody,
    active_cancel: cancellation.Cancellation | None,
) -> subprocess.CompletedProcess[bytes]:
    with _managed_ssh_session(command, active_cancel) as session:
        output, body.dispatched = session.exchange(bundle + body.content)
        return session.finish(output)


def _verify_session(
    identity: bytes,
    expected: contract.TargetIdentity,
) -> None:
    try:
        raw = json.loads(identity)
        observed = (
            contract.TargetIdentity.parse(raw, "session identity")
            if raw is not None
            else None
        )
    except (ValueError, RecursionError) as error:
        raise failure.TargetProtocolError(
            "target returned an invalid session identity"
        ) from error
    target_protocol.verify_account(expected, observed)


def _exchange_with_account(
    command: list[str],
    bundle: bytes,
    request: target_protocol.JsonObject,
    body: _RequestBody,
    active_cancel: cancellation.Cancellation | None,
) -> subprocess.CompletedProcess[bytes]:
    """Verify the account UUID before sending private paths or bytes."""
    envelope = request["payload"] if request["command"] == "apply" else request
    target = accounts.TargetEnrollment.parse(
        envelope["enrollment"], "enrollment"
    ).target_identity
    nonce = str(uuid.uuid4())
    header = {"command": "identify-session", "nonce": nonce}
    marker = (contract.SESSION_PREFIX + nonce + " ").encode()
    bootstrap = bundle + json.dumps(header).encode() + b"\n"
    with _managed_ssh_session(command, active_cancel) as session:
        output, sent = session.exchange(bootstrap, marker=marker)
        banner, matched, reply = output.partition(marker)
        if matched and sent:
            identity, _, remainder = reply.partition(b"\n")
            _verify_session(identity, target)
            # A failed transfer after this point may still have reached the target.
            body.dispatched = True
            response, sent = session.exchange(body.content)
            output = banner + remainder + response
        completed = session.finish(output)
    if completed.returncode == 0 and body.dispatched and not sent:
        raise failure.TargetProtocolError(
            "SSH closed the request stream during transmission"
        )
    if (
        completed.returncode == 0
        and not body.dispatched
        and _framed_response(completed.stdout).get("ok") is True
    ):
        raise failure.TargetProtocolError(
            "SSH command ended without proving account identity"
        )
    return completed


class OpenSshRuntimeTransport:
    """Invoke the stdlib target runtime over native OpenSSH honoring ~/.ssh/config."""

    def __init__(
        self,
        route: routing.SshAccessRoute,
        *,
        cancellation: cancellation.Cancellation | None = None,
    ) -> None:
        self._route = route
        self._cancellation = cancellation

    @property
    def route(self) -> routing.SshAccessRoute:
        return self._route

    def invoke(self, request: target_protocol.JsonObject) -> target_protocol.JsonObject:
        body = _RequestBody(
            (
                json.dumps(request, ensure_ascii=False, separators=(",", ":")) + "\n"
            ).encode()
        )
        try:
            return self._invoke(request, body)
        except cancellation.CancelledError, failure.DeploymentRejected:
            raise
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            if request["command"] == "apply" and not body.dispatched:
                raise failure.DeploymentRejected(
                    f"no deployment request was sent: {error}"
                ) from error
            raise

    def _build_command(self, runtime_size: int) -> list[str]:
        bootstrap = (
            'import base64;exec(base64.b64decode("'
            + base64.b64encode(runtime_bundle.RUNTIME_BOOTSTRAP.encode()).decode()
            + '"))'
        )
        launch = "exec " + shlex.join(
            (
                self._route.python or "python3",
                "-I",
                "-S",
                "-c",
                bootstrap,
                str(runtime_size),
            )
        )
        remote_command = "exec /bin/sh -c " + shlex.quote(launch)
        return [
            "ssh",
            "-C",
            "-T",
            "-x",
            "-a",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "RemoteCommand=none",
            "-o",
            "PermitLocalCommand=no",
            "-o",
            "ClearAllForwardings=yes",
            "-o",
            "ConnectTimeout=10",
            "--",
            str(self._route.destination),
            remote_command,
        ]

    def _invoke(
        self, request: target_protocol.JsonObject, body: _RequestBody
    ) -> target_protocol.JsonObject:
        command_name = str(request["command"])
        active_cancel = (
            self._cancellation if command_name in _CANCELLABLE_COMMANDS else None
        )
        runtime_content = runtime_bundle.runtime_content()
        command = self._build_command(len(runtime_content))
        if command_name in {"inspect", "apply"}:
            completed = _exchange_with_account(
                command, runtime_content, request, body, active_cancel
            )
        else:
            completed = _run_simple(command, runtime_content, body, active_cancel)

        if completed.returncode != 0:
            detail = completed.stderr.decode(errors="replace").strip()
            if (
                not body.dispatched
                and completed.returncode == 255
                and not completed.stdout
            ):
                if "Host key verification failed" in detail:
                    raise failure.HostKeyVerificationError(
                        self._route.destination, detail
                    )
                if "Permission denied" in detail:
                    raise failure.TargetAuthenticationFailed(detail)
                raise failure.TargetUnreachable(
                    detail or f"SSH connection to {self._route.destination} failed"
                )
            raise failure.TargetProtocolError(
                f"SSH target execution exited {completed.returncode}"
                + (f": {detail}" if detail else "")
            )

        response = _framed_response(completed.stdout)
        if response.get("ok") is not True:
            if (
                response.get("ok") is not False
                or set(response) != {"ok", "error", "detail"}
                or not isinstance(response.get("error"), str)
                or not isinstance(response.get("detail"), str)
            ):
                raise failure.TargetProtocolError(
                    "target returned an invalid error response"
                )
            raise _runtime_error(response["error"], response["detail"])
        if set(response) != {"ok", "result"}:
            raise failure.TargetProtocolError(
                "target response has unknown or missing fields"
            )
        result = response.get("result")
        if not isinstance(result, dict):
            raise failure.TargetProtocolError("target result must be an object")
        return typing.cast(target_protocol.JsonObject, result)


def _framed_response(output: bytes) -> target_protocol.JsonObject:
    prefix = contract.FRAME_PREFIX.encode()
    suffix = contract.FRAME_SUFFIX.encode()
    if output.count(prefix) != 1:
        raise failure.TargetProtocolError("target returned an invalid response frame")
    _, _, remainder = output.partition(prefix)
    content, marker, _ = remainder.partition(suffix)
    if not marker:
        raise failure.TargetProtocolError("target returned a truncated response frame")
    try:
        response = json.loads(content)
    except (ValueError, RecursionError) as error:
        raise failure.TargetProtocolError("target returned invalid JSON") from error
    if not isinstance(response, dict):
        raise failure.TargetProtocolError("target response must be an object")
    return typing.cast(target_protocol.JsonObject, response)
