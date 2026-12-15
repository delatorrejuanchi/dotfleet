"""Exercise the native OpenSSH launch boundary without contacting an SSH server."""

import collections.abc
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import typing
import unittest
import unittest.mock
import uuid

from dotfleet import contract, target_runtime
from dotfleet.adapters import (
    cancellation,
    runtime_bundle,
    target_client,
    target_transport,
)
from dotfleet.contract import accounts
from dotfleet.domain import failure, routing
from tests import streamed_account, target_fixture


def frame(response: dict[str, object]) -> bytes:
    return (
        contract.FRAME_PREFIX + json.dumps(response) + contract.FRAME_SUFFIX
    ).encode()


def _fake_session(
    returncode: int,
    stdout: bytes,
    stderr: bytes = b"",
    *,
    handshake: bytes = b"",
) -> collections.abc.Callable[[list[str], typing.BinaryIO], subprocess.Popen[bytes]]:
    """Use real pipes, including for a peer that refuses the request."""
    script = "import sys\n"
    if handshake:
        script += f"sys.stdin.buffer.read({len(runtime_bundle.runtime_content())})\n"
        script += "sys.stdin.buffer.readline()\n"
        script += f"sys.stdout.buffer.write({handshake!r})\nsys.stdout.flush()\n"
    if returncode != 255:
        script += "sys.stdin.buffer.read()\n"
    script += f"sys.stdout.buffer.write({stdout!r})\n"
    script += f"sys.stderr.buffer.write({stderr!r})\nsys.exit({returncode})\n"

    def launch(_command: list[str], errors: typing.BinaryIO) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            [sys.executable, "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=errors,
        )

    return launch


def route(
    destination: str = "workstation", python: str | None = None
) -> routing.SshAccessRoute:
    return routing.SshAccessRoute(routing.SshDestination(destination), python)


class SshTransportTests(unittest.TestCase):
    def test_ssh_destination_validation_rejects_options_whitespace_and_controls(
        self,
    ) -> None:
        self.assertEqual(str(routing.SshDestination("desktop")), "desktop")
        self.assertEqual(
            str(routing.SshDestination("owner@box.example.com")),
            "owner@box.example.com",
        )
        for bad in ("", "-oProxyCommand=evil", "host name", "host\nname", "host\x1b"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                routing.SshDestination(bad)

    def test_host_key_refusal_is_a_trust_failure_before_command_start(self) -> None:
        stderr = b"Host key verification failed.\n"
        with (
            unittest.mock.patch.object(
                target_transport,
                "_open_session",
                side_effect=_fake_session(255, b"", stderr),
            ),
            self.assertRaises(failure.HostKeyVerificationError) as raised,
        ):
            target_transport.OpenSshRuntimeTransport(route()).invoke(
                {"command": "probe"}
            )
        err = raised.exception
        self.assertIsInstance(err, failure.TrustFailure)
        self.assertIsInstance(err, failure.TargetCommandNotStarted)
        self.assertEqual(err.destination, routing.SshDestination("workstation"))
        self.assertEqual(err.detail, stderr.decode().strip())

    def test_authentication_and_unreachable_exit_255_are_typed(self) -> None:
        for stderr, expected in (
            (
                b"owner@workstation: Permission denied (publickey).\n",
                failure.TargetAuthenticationFailed,
            ),
            (
                b"ssh: connect to host workstation port 22: Connection refused\n",
                failure.TargetUnreachable,
            ),
        ):
            with (
                self.subTest(expected=expected.__name__),
                unittest.mock.patch.object(
                    target_transport,
                    "_open_session",
                    side_effect=_fake_session(255, b"", stderr),
                ),
                self.assertRaises(expected),
            ):
                target_transport.OpenSshRuntimeTransport(route()).invoke(
                    {"command": "probe"}
                )

    def test_response_frame_contains_only_the_runtime_result(self) -> None:
        response = frame({"ok": True, "result": {"target": None}})
        for output in (
            response,
            b"shell startup noise\n" + response + b"trailing shell output\n",
        ):
            with (
                self.subTest(output=output),
                unittest.mock.patch.object(
                    target_transport,
                    "_open_session",
                    side_effect=_fake_session(0, output),
                ),
            ):
                result = target_transport.OpenSshRuntimeTransport(route()).invoke(
                    {"command": "probe"}
                )
                self.assertEqual(result, {"target": None})
        truncated = response.removesuffix(contract.FRAME_SUFFIX.encode())
        for output in (
            b'{"ok":true,"result":{}}',
            response + response,
            truncated,
            contract.FRAME_SUFFIX.encode() + truncated,
        ):
            with (
                self.subTest(output=output),
                unittest.mock.patch.object(
                    target_transport,
                    "_open_session",
                    side_effect=_fake_session(0, output),
                ),
                self.assertRaises(failure.TargetProtocolError),
            ):
                target_transport.OpenSshRuntimeTransport(route()).invoke(
                    {"command": "probe"}
                )

    @unittest.skipUnless(shutil.which("ssh"), "native OpenSSH client")
    def test_native_ssh_command_honors_an_alias_and_overrides_unsafe_options(
        self,
    ) -> None:
        native_run = subprocess.run
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            config = home / ".ssh" / "config"
            config.parent.mkdir(mode=0o700)
            config.write_text(
                "Host workstation\n"
                "  HostName real-box.example\n"
                "  User owner\n"
                "  Port 2222\n"
                "  ForwardAgent yes\n"
                "  ForwardX11 yes\n"
                "  RequestTTY force\n"
                "  RemoteCommand echo hostile\n"
                "  PermitLocalCommand yes\n"
                "  LocalCommand echo hostile\n"
                "  BatchMode no\n"
                "  StrictHostKeyChecking no\n"
                "  LocalForward 8080 localhost:80\n"
            )
            config.chmod(0o600)

            def inspect(
                command: list[str], errors: typing.BinaryIO
            ) -> subprocess.Popen[bytes]:
                self.assertNotIn("-F", command)
                self.assertIn("-a", command)
                separator = command.index("--")
                self.assertEqual(command[separator + 1], "workstation")
                # Resolve the exact options against the disposable user config.
                resolved = native_run(
                    [command[0], "-G", "-F", str(config), *command[1 : separator + 2]],
                    check=True,
                    capture_output=True,
                    text=True,
                    env={**os.environ, "HOME": str(home)},
                )
                options = dict(
                    line.split(" ", 1) for line in resolved.stdout.splitlines()
                )
                self.assertEqual(options["hostname"], "real-box.example")
                self.assertEqual(options["user"], "owner")
                self.assertEqual(options["port"], "2222")
                self.assertEqual(options["forwardagent"], "no")
                self.assertEqual(options["forwardx11"], "no")
                self.assertIn(options["requesttty"], ("no", "false"))
                self.assertIn(options.get("remotecommand"), (None, "none"))
                self.assertEqual(options["permitlocalcommand"], "no")
                self.assertEqual(options["clearallforwardings"], "yes")
                self.assertEqual(options["batchmode"], "yes")
                self.assertIn(options["stricthostkeychecking"], ("yes", "true"))
                self.assertEqual(options["connecttimeout"], "10")
                return _fake_session(
                    0, frame({"ok": True, "result": {"target": None}})
                )(command, errors)

            with unittest.mock.patch.object(
                target_transport, "_open_session", side_effect=inspect
            ):
                target_transport.OpenSshRuntimeTransport(route()).invoke(
                    {"command": "probe"}
                )

    def test_login_output_can_fill_the_pipe_before_the_runtime_reads(self) -> None:
        bundle = b"." * (1024 * 1024)
        banner = b"!" * len(bundle) + b"\n"
        command = [
            sys.executable,
            "-c",
            "import sys; sys.stdout.buffer.write(b'!' * 1048576 + b'\\n'); "
            "sys.stdout.flush(); print(len(sys.stdin.buffer.read()))",
        ]
        body = target_transport._RequestBody(b"request")
        with unittest.mock.patch.object(
            target_transport, "_COMMAND_TIMEOUT_SECONDS", 3
        ):
            result = target_transport._run_simple(command, bundle, body, None)
        self.assertEqual(result.stdout, banner + b"1048583\n")
        self.assertTrue(body.dispatched)

    def test_simple_command_drop_after_sending_is_not_unreachable(self) -> None:
        # Real children on real pipes: one dies before reading the request,
        # the other reads all of it and then loses the connection.
        def child(
            source: str,
        ) -> collections.abc.Callable[..., subprocess.Popen[bytes]]:
            def launch(
                command: list[str], errors: typing.BinaryIO
            ) -> subprocess.Popen[bytes]:
                _ = command
                return subprocess.Popen(
                    [sys.executable, "-c", source],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=errors,
                )

            return launch

        refused = (
            "import sys\n"
            "sys.stderr.write('ssh: connect to workstation: Connection refused\\n')\n"
            "sys.exit(255)\n"
        )
        dropped = (
            "import sys\n"
            "sys.stdin.buffer.read()\n"
            "sys.stderr.write('Connection to workstation closed by remote host.\\n')\n"
            "sys.exit(255)\n"
        )
        for source, expected in (
            (refused, failure.TargetUnreachable),
            (dropped, failure.TargetProtocolError),
        ):
            with (
                self.subTest(expected=expected.__name__),
                unittest.mock.patch.object(
                    target_transport, "_open_session", side_effect=child(source)
                ),
                self.assertRaises(expected) as raised,
            ):
                target_transport.OpenSshRuntimeTransport(route()).invoke(
                    {"command": "describe"}
                )
            if expected is failure.TargetProtocolError:
                self.assertNotIsInstance(
                    raised.exception, failure.TargetCommandNotStarted
                )
                self.assertIn("exited 255", str(raised.exception))

    def test_apply_classifies_pre_send_failures_as_rejected_and_post_send_as_failed(
        self,
    ) -> None:
        cases = (
            ("refused", 255, b"", b"Connection refused\n", False, True),
            ("auth", 255, b"", b"Permission denied\n", False, True),
            ("host-key", 255, b"", b"Host key verification failed.\n", False, True),
            ("malformed-before-send", 0, b"unfinished", b"", False, True),
            (
                "runtime-rejected",
                0,
                frame(
                    {"ok": False, "error": "ApplyRejected", "detail": "stale ledger"}
                ),
                b"",
                True,
                True,
            ),
            (
                "invalid-rejection-flag",
                0,
                frame({"ok": 0, "error": "ApplyRejected", "detail": "stale ledger"}),
                b"",
                True,
                False,
            ),
            ("post-send-exit-255", 255, b"", b"Connection closed\n", True, False),
            ("post-send-malformed", 0, b"unfinished", b"", True, False),
        )
        request = {
            "command": "apply",
            "payload": {"enrollment": target_fixture.ENROLLMENT.to_json()},
        }
        for name, code, stdout, stderr, dispatched, rejected in cases:
            with self.subTest(case=name):

                def exchange(
                    command: list[str],
                    _bundle: bytes,
                    _request: target_client.JsonObject,
                    body: target_transport._RequestBody,
                    _cancel: cancellation.Cancellation | None,
                    code: int = code,
                    stdout: bytes = stdout,
                    stderr: bytes = stderr,
                    dispatched: bool = dispatched,
                ) -> subprocess.CompletedProcess[bytes]:
                    body.dispatched = dispatched
                    return subprocess.CompletedProcess(command, code, stdout, stderr)

                with (
                    unittest.mock.patch.object(
                        target_transport, "_exchange_with_account", side_effect=exchange
                    ),
                    self.assertRaises(RuntimeError) as raised,
                ):
                    target_transport.OpenSshRuntimeTransport(route()).invoke(request)
                # Rejected deployments sent nothing that could have applied.
                self.assertEqual(
                    isinstance(raised.exception, failure.DeploymentRejected), rejected
                )
                if not rejected:
                    self.assertIsInstance(raised.exception, failure.TargetProtocolError)

    @unittest.skipUnless(shutil.which("zsh"), "real zsh launch boundary")
    def test_shell_configuration_changes_do_not_move_enrollment_or_break_output(
        self,
    ) -> None:
        fixture = target_fixture.TargetFixture()
        fixture.setUp()
        try:
            account_bin = fixture.home / "bin"
            account_bin.mkdir()
            (account_bin / "python3").symlink_to(
                os.environ.get("DOTFLEET_TEST_PYTHON", sys.executable)
            )
            content = streamed_account.bundle(fixture.home, None)
            (fixture.home / ".zshenv").write_text("print 'initial startup output'\n")
            with (
                unittest.mock.patch.object(
                    target_transport,
                    "_open_session",
                    side_effect=streamed_account.shell_session(
                        "zsh",
                        fixture.home,
                        {
                            "HOME": str(fixture.home),
                            "ZDOTDIR": str(fixture.home),
                            "PATH": str(account_bin) + os.pathsep + os.defpath,
                        },
                    ),
                ),
                unittest.mock.patch.object(
                    runtime_bundle, "runtime_content", return_value=content
                ),
            ):
                transport = target_transport.OpenSshRuntimeTransport(route())
                identity = target_client.attach(transport)
                client = target_client.TargetClient(
                    transport,
                    accounts.TargetEnrollment(target_fixture.SOURCE_ID, identity),
                )
                fixture.target = client
                initial = fixture.whole_file(
                    b"print 'initial startup output'\n", ".zshenv"
                )
                fixture.deploy((initial,), "1")
                startup = fixture.whole_file(
                    b'export XDG_STATE_HOME="$HOME/moved-state"\n'
                    b"export HOME=/changed/by/startup\n"
                    b'print "changed startup output"\n',
                    ".zshenv",
                )
                fixture.deploy((startup,), "2")
                inspection = client.inspect((startup.destination,))
                self.assertEqual(
                    inspection.ownership_ledger.entries[0].accepted,
                    contract.Digest.of_bytes(startup.content),
                )
            state = accounts.state_root_for_home(fixture.home)
            self.assertTrue((state / "target-enrollment.json").is_file())
            self.assertFalse((fixture.home / "moved-state/dotfleet").exists())
        finally:
            fixture.tearDown()

    def test_eof_before_the_identity_newline_never_sends_the_request(self) -> None:
        enrollment = target_fixture.ENROLLMENT.to_json()
        identity = enrollment["target_identity"]
        partial = f"{contract.SESSION_PREFIX}nonce {json.dumps(identity)}".encode()
        # The peer closes its output but keeps waiting for input.
        command = [
            sys.executable,
            "-c",
            "import os, sys; sys.stdin.buffer.readline(); "
            f"os.write(1, {partial!r}); os.close(1); sys.stdin.buffer.read()",
        ]
        body = target_transport._RequestBody(b"private")
        with (
            unittest.mock.patch.object(
                target_transport.uuid, "uuid4", return_value="nonce"
            ),
            unittest.mock.patch.object(target_transport, "_COMMAND_TIMEOUT_SECONDS", 3),
            self.assertRaises(failure.TargetProtocolError) as raised,
        ):
            target_transport._exchange_with_account(
                command,
                b"",
                {"command": "inspect", "enrollment": enrollment},
                body,
                None,
            )
        self.assertNotIsInstance(raised.exception, failure.SshCommandTimeout)
        self.assertFalse(body.dispatched)

    def test_dropped_request_reports_ssh_failure_after_account_verification(
        self,
    ) -> None:
        enrollment = target_fixture.ENROLLMENT.to_json()
        identity = enrollment["target_identity"]
        marker = f"{contract.SESSION_PREFIX}nonce {json.dumps(identity)}\n"

        disconnect = _fake_session(
            255, b"", b"lost connection mid-request", handshake=marker.encode()
        )
        with (
            unittest.mock.patch.object(
                target_transport.uuid, "uuid4", return_value="nonce"
            ),
            unittest.mock.patch.object(
                target_transport, "_open_session", side_effect=disconnect
            ),
            self.assertRaisesRegex(failure.TargetProtocolError, "lost connection"),
        ):
            target_transport.OpenSshRuntimeTransport(route()).invoke(
                {"command": "apply", "payload": {"enrollment": enrollment}}
            )

    def test_unverified_session_receives_no_private_request_bytes(self) -> None:
        transport = target_transport.OpenSshRuntimeTransport(route())
        enrollment = target_fixture.ENROLLMENT.to_json()
        mismatched = str(uuid.uuid4())
        private = {"enrollment": enrollment, "private": "only-for-the-verified-account"}
        sent = bytearray()
        write = os.write

        def capture(fd: int, content: bytes) -> int:
            count = write(fd, content)
            sent.extend(content[:count])
            return count

        for reply, inspection_error in (
            ("not-json", failure.TargetProtocolError),
            ('{"target_id": 1}', failure.TargetProtocolError),
            (json.dumps("invalid"), failure.TargetProtocolError),
            ("null", failure.TargetNotEnrolled),
            (json.dumps(mismatched), failure.TargetIdentityMismatch),
        ):
            for request, expected in (
                ({"command": "inspect", **private}, inspection_error),
                ({"command": "apply", "payload": private}, failure.DeploymentRejected),
            ):
                invalid = _fake_session(
                    0,
                    frame({"ok": True, "result": {}}),
                    handshake=f"{contract.SESSION_PREFIX}nonce {reply}\n".encode(),
                )
                sent.clear()
                with (
                    self.subTest(command=request["command"], reply=reply),
                    unittest.mock.patch.object(
                        target_transport.uuid, "uuid4", return_value="nonce"
                    ),
                    unittest.mock.patch.object(
                        target_transport, "_open_session", side_effect=invalid
                    ),
                    unittest.mock.patch.object(os, "write", side_effect=capture),
                ):
                    with self.assertRaises(expected):
                        transport.invoke(request)
                    self.assertNotIn(b"only-for-the-verified-account", sent)
                    self.assertEqual(
                        json.loads(sent.removeprefix(runtime_bundle.runtime_content())),
                        {"command": "identify-session", "nonce": "nonce"},
                    )

    def test_inherited_pipes_cannot_extend_a_timeout_or_cancellation(self) -> None:
        # A helper can retain either end of the pipes after ssh is gone.
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                command = [
                    sys.executable,
                    "-c",
                    "import subprocess; subprocess.run(['/bin/sleep', '2'])",
                ]
                token = cancellation.Cancellation()
                timer = threading.Timer(0.2, token.cancel)
                if cancel:
                    timer.start()
                try:
                    started = time.monotonic()
                    with (
                        unittest.mock.patch.object(
                            target_transport,
                            "_COMMAND_TIMEOUT_SECONDS",
                            4 if cancel else 0.2,
                        ),
                        self.assertRaises(
                            cancellation.CancelledError
                            if cancel
                            else failure.SshCommandTimeout
                        ),
                    ):
                        target_transport._run_simple(
                            command,
                            b"x" * (1024 * 1024),
                            target_transport._RequestBody(b"request"),
                            token,
                        )
                    self.assertLess(time.monotonic() - started, 1.5)
                finally:
                    timer.cancel()

    def test_timeout_terminates_a_stalled_ssh_child(self) -> None:
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(lambda: (child.kill(), child.wait()))
        with (
            unittest.mock.patch.object(
                target_transport, "_open_session", return_value=child
            ),
            unittest.mock.patch.object(
                target_transport, "_COMMAND_TIMEOUT_SECONDS", 0.1
            ),
            self.assertRaises(failure.SshCommandTimeout) as raised,
        ):
            target_transport.OpenSshRuntimeTransport(route()).invoke(
                {"command": "describe"}
            )
        self.assertIsNotNone(child.poll())
        self.assertIsInstance(raised.exception, failure.TargetExecutionFailed)
        self.assertNotIsInstance(raised.exception, failure.TargetCommandNotStarted)

    def test_local_and_streamed_runtime_report_the_same_filesystem_error(self) -> None:
        request = {"command": "probe"}
        error = IsADirectoryError("expected a file")
        response = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            location = accounts.AccountLocation(root / "home", root / "state")
            with (
                unittest.mock.patch.object(target_runtime, "handle", side_effect=error),
                unittest.mock.patch.object(
                    sys,
                    "stdin",
                    unittest.mock.Mock(
                        buffer=io.BytesIO(json.dumps(request).encode() + b"\n")
                    ),
                ),
                unittest.mock.patch.object(sys, "stdout", response),
            ):
                target_runtime.main(location=location)
                local = target_transport.LocalRuntimeTransport(location)
                with self.assertRaisesRegex(
                    failure.TargetStateInvalid, "expected a file"
                ):
                    local.invoke(request)
        with (
            unittest.mock.patch.object(
                target_transport,
                "_open_session",
                side_effect=_fake_session(0, response.getvalue().encode()),
            ),
            self.assertRaisesRegex(failure.TargetStateInvalid, "expected a file"),
        ):
            target_transport.OpenSshRuntimeTransport(route()).invoke(request)


class CooperativeCancellationTests(unittest.TestCase):
    def test_read_only_ssh_cancels_promptly_and_spares_control_master(self) -> None:
        # An unrelated ControlMaster runs in its own session.
        master = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            start_new_session=True,
        )
        self.addCleanup(lambda: (master.kill(), master.wait()))
        spawned: list[subprocess.Popen[bytes]] = []
        started = threading.Barrier(3)

        def slow_session(
            command: list[str], errors: typing.BinaryIO
        ) -> subprocess.Popen[bytes]:
            _ = command
            process = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=errors,
            )
            spawned.append(process)
            started.wait(timeout=5)
            return process

        token = cancellation.Cancellation()
        outcomes: list[BaseException | None] = []

        def describe() -> None:
            transport = target_transport.OpenSshRuntimeTransport(
                route("slow.example"), cancellation=token
            )
            try:
                transport.invoke({"command": "describe"})
            except BaseException as error:
                outcomes.append(error)
            else:
                outcomes.append(None)

        with unittest.mock.patch.object(
            target_transport, "_open_session", side_effect=slow_session
        ):
            workers = [threading.Thread(target=describe) for _ in range(2)]
            for worker in workers:
                worker.start()
            started.wait(timeout=5)
            begun = time.monotonic()
            token.cancel()
            for worker in workers:
                worker.join(timeout=5)
        self.assertLess(time.monotonic() - begun, 2.0)
        self.assertEqual(len(outcomes), 2)
        for outcome in outcomes:
            self.assertIsInstance(outcome, cancellation.CancelledError)
        self.assertEqual(len(spawned), 2)
        for process in spawned:
            self.assertIsNotNone(process.poll())
        self.assertIsNone(master.poll())

    def test_cancellation_never_interrupts_an_in_flight_apply(self) -> None:
        fixture = target_fixture.TargetFixture()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        token = cancellation.Cancellation()
        launch = streamed_account.shell_session(
            "/bin/sh",
            fixture.home,
            {"HOME": str(fixture.home), "PATH": os.defpath},
        )
        sessions = 0

        def cancel_once_started(
            command: list[str], errors: typing.BinaryIO
        ) -> subprocess.Popen[bytes]:
            nonlocal sessions
            sessions += 1
            process = launch(command, errors)
            token.cancel()
            return process

        python = os.environ.get("DOTFLEET_TEST_PYTHON") or sys.executable
        client = target_client.TargetClient(
            target_transport.OpenSshRuntimeTransport(
                route(python=python), cancellation=token
            ),
            target_fixture.ENROLLMENT,
        )
        with (
            unittest.mock.patch.object(
                target_transport, "_open_session", side_effect=launch
            ) as session,
            unittest.mock.patch.object(
                runtime_bundle,
                "runtime_content",
                return_value=streamed_account.bundle(fixture.home, fixture.state),
            ),
        ):
            plan = fixture.prepare(
                (fixture.whole_file(b"applied\n", ".applied"),), "1", client
            )
            session.side_effect = cancel_once_started
            client.apply(plan)
        self.assertTrue(token.is_cancelled)
        self.assertEqual(sessions, 1)
        self.assertEqual((fixture.home / ".applied").read_bytes(), b"applied\n")
        inspection = fixture.target.inspect(())
        self.assertEqual(
            inspection.ownership_ledger.entries[0].accepted,
            contract.Digest.of_bytes(b"applied\n"),
        )

    def test_apply_ignores_a_previously_cancelled_token(self) -> None:
        token = cancellation.Cancellation()
        token.cancel()
        transport = target_transport.OpenSshRuntimeTransport(
            route("box.example"), cancellation=token
        )
        saw_process = False

        def exits_cleanly(
            command: list[str], errors: typing.BinaryIO
        ) -> subprocess.Popen[bytes]:
            nonlocal saw_process
            saw_process = True
            _ = command
            return subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.exit(0)"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=errors,
            )

        request: dict[str, object] = {
            "command": "apply",
            "payload": {
                "enrollment": {
                    "schema_version": 1,
                    "source_id": "example/dotfiles",
                    "target_identity": str(uuid.uuid4()),
                }
            },
        }
        # The session starts despite the cancelled token, then the missing
        # identity handshake rejects the deployment before anything is sent.
        with (
            unittest.mock.patch.object(
                target_transport, "_open_session", side_effect=exits_cleanly
            ),
            self.assertRaises(failure.DeploymentRejected),
        ):
            transport.invoke(request)
        self.assertTrue(saw_process)


if __name__ == "__main__":
    unittest.main()
