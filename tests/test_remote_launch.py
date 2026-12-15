"""Exercise the exact remote command without contacting an SSH server."""

import os
import pathlib
import shlex
import shutil
import subprocess
import sys
import tempfile
import typing
import unittest
import unittest.mock

from dotfleet.adapters import (
    runtime_bundle,
    target_client,
    target_transport,
)
from dotfleet.contract import accounts
from dotfleet.domain import failure, routing
from tests import streamed_account, target_fixture


class RemoteLaunchTests(unittest.TestCase):
    def invoke_through_shell(
        self,
        shell: str,
        home: pathlib.Path,
        state: pathlib.Path | None,
        environment: dict[str, str],
        request: target_client.JsonObject,
        *,
        bundle_prefix: bytes = b"",
        python: str | None = None,
    ) -> target_client.JsonObject:
        # Home is explicit: runtime identity deliberately ignores shell HOME.
        injection = (
            "runtime_environment = dict(__import__('os').environ)\n"
            "assert all(runtime_environment.get(key) == value "
            "for key, value in "
            + repr(
                {
                    "PATH": "/usr/bin:/bin",
                    "LC_ALL": "C",
                }
            )
            + ".items())\n"
            "assert not {'HOME', 'ZDOTDIR', 'PYTHONPATH', "
            "'PYTHONSTARTUP', 'DOTFLEET_SELECT_PYTHON'} & runtime_environment.keys()\n"
        ).encode()
        content = bundle_prefix + streamed_account.bundle(
            home, state, before_main=injection
        )
        base_session = streamed_account.shell_session(shell, home, environment)

        def checked_session(
            command: list[str], errors: typing.BinaryIO
        ) -> subprocess.Popen[bytes]:
            # The account shell sees this exact command. fish interprets \\
            # and \' within single quotes, whereas POSIX shells retain \\.
            self.assertNotIn("\\", command[-1])
            self.assertNotIn("\n", command[-1])
            return base_session(command, errors)

        with (
            unittest.mock.patch.object(
                runtime_bundle, "runtime_content", return_value=content
            ),
            unittest.mock.patch.object(
                target_transport,
                "_open_session",
                side_effect=checked_session,
            ),
        ):
            route = routing.SshAccessRoute(
                routing.SshDestination("alice@workstation.example"),
                python=python,
            )
            return target_transport.OpenSshRuntimeTransport(route).invoke(request)

    def test_account_shells_select_python_then_run_in_a_clean_environment(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            home = root / "home"
            home.mkdir()
            state = root / "state"
            shim_directory = root / "version manager's shims"
            shim_directory.mkdir()
            shim = shim_directory / "python3"
            # A version-manager shim may require account environment while
            # selecting Python. sys.executable must bypass it after isolation.
            shim.write_text(
                "#!/bin/sh\n"
                f'test "$HOME" = {shlex.quote(str(home))} || exit 99\n'
                'exec "$DOTFLEET_SELECT_PYTHON" "$@"\n'
            )
            shim.chmod(0o700)
            environment = {
                "PATH": str(shim_directory) + os.pathsep + os.defpath,
                "HOME": str(home),
                "ZDOTDIR": str(home),
                "XDG_STATE_HOME": str(root / "shell ' state"),
                "DOTFLEET_SELECT_PYTHON": os.environ.get(
                    "DOTFLEET_TEST_PYTHON", sys.executable
                ),
                "PYTHONPATH": str(root / "unwanted imports"),
                "PYTHONSTARTUP": str(root / "unwanted startup"),
            }
            shells = ["/bin/sh"]
            shells.extend(
                shell
                for name in ("bash", "zsh", "dash", "ksh", "csh", "tcsh", "fish")
                if (shell := shutil.which(name)) is not None
            )
            for shell in shells:
                for executable in (None, str(shim)):
                    with self.subTest(shell=shell, python=executable):
                        result = self.invoke_through_shell(
                            shell,
                            home,
                            state,
                            environment
                            if executable is None
                            else environment | {"PATH": os.defpath},
                            {"command": "probe"},
                            python=executable,
                        )
                        self.assertIsNone(result["target_identity"])
                        self.assertFalse(state.exists())

    def test_unsupported_native_python_rejects_before_bundle_execution(self) -> None:
        interpreter = pathlib.Path("/usr/bin/python3")
        if not interpreter.exists():
            self.skipTest("no system Python interpreter")
        version = subprocess.run(
            [
                str(interpreter),
                "-I",
                "-S",
                "-c",
                "import sys; print(sys.version_info >= (3, 12))",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.strip()
        if version == "True":
            self.skipTest("system Python is supported")
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            home = root / "home"
            home.mkdir()
            state = root / "state"
            marker = root / "bundle-executed"
            bundle_prefix = (
                f"__import__('pathlib').Path({str(marker)!r}).write_text('executed')\n"
            ).encode()
            with self.assertRaisesRegex(
                failure.TargetProtocolError,
                r"requires Python 3\.12 or newer; .* is Python",
            ):
                self.invoke_through_shell(
                    "/bin/sh",
                    home,
                    state,
                    {"PATH": "/usr/bin:/bin", "HOME": str(home)},
                    {"command": "attach"},
                    bundle_prefix=bundle_prefix,
                )
            self.assertFalse(marker.exists())
            self.assertFalse(state.exists())

    def test_missing_python_is_an_execution_failure_without_state_changes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            home = root / "home"
            home.mkdir()
            state = root / "state"
            with self.assertRaisesRegex(failure.TargetProtocolError, "python3"):
                self.invoke_through_shell(
                    "/bin/sh",
                    home,
                    state,
                    {"PATH": str(root / "absent-bin"), "HOME": str(home)},
                    {"command": "attach"},
                )
            self.assertFalse(state.exists())

    def test_unenrolled_response_maps_the_same_typed_local_and_streamed_failure(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            home = root / "home"
            home.mkdir()
            state = root / "state"
            location = accounts.AccountLocation(home.resolve(), state.resolve())
            request: target_client.JsonObject = {
                "command": "inspect",
                "enrollment": target_fixture.ENROLLMENT.to_json(),
                "desired_destinations": [],
            }
            with self.assertRaises(failure.TargetNotEnrolled):
                target_transport.LocalRuntimeTransport(location).invoke(request)
            with self.assertRaises(failure.TargetNotEnrolled):
                self.invoke_through_shell(
                    "/bin/sh",
                    home,
                    state,
                    {
                        "PATH": str(pathlib.Path(sys.executable).parent)
                        + os.pathsep
                        + os.defpath,
                        "HOME": str(home),
                    },
                    request,
                )
            self.assertFalse(state.exists())

    def test_direct_loader_enforces_python_312_floor_before_reading_the_bundle(
        self,
    ) -> None:
        # Keep the direct-loader boundary covered on hosts whose system Python
        # is already supported, too. Reading stdin is itself a forbidden effect
        # when the interpreter is below Python 3.12.
        for version_tuple in ((3, 9, 6), (3, 11, 9)):
            with self.subTest(rejected=version_tuple):
                launch = (
                    "import sys\n"
                    f"sys.version_info = {version_tuple!r}\n"
                    "class Unreadable:\n"
                    "    @property\n"
                    "    def buffer(self):\n"
                    "        raise AssertionError('runtime bundle was read')\n"
                    "sys.stdin = Unreadable()\n"
                    f"exec({runtime_bundle.RUNTIME_LOADER!r})\n"
                )
                completed = subprocess.run(
                    [sys.executable, "-I", "-S", "-c", launch, "0"],
                    capture_output=True,
                    timeout=30,
                )
                self.assertNotEqual(completed.returncode, 0)
                self.assertIn(b"requires Python 3.12 or newer", completed.stderr)
                self.assertNotIn(b"runtime bundle was read", completed.stderr)
                self.assertEqual(completed.stdout, b"")

        # Simulated Python 3.12 and 3.14 both pass the floor check and run the bundle.
        bundle = b"print('bundle-ok')\n"
        for version_tuple in ((3, 12, 0), (3, 14, 0)):
            with self.subTest(accepted=version_tuple):
                launch = (
                    "import sys\n"
                    f"sys.version_info = {version_tuple!r}\n"
                    f"exec({runtime_bundle.RUNTIME_LOADER!r})\n"
                )
                completed = subprocess.run(
                    [sys.executable, "-I", "-S", "-c", launch, str(len(bundle))],
                    input=bundle,
                    capture_output=True,
                    timeout=30,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertEqual(completed.stdout, b"bundle-ok\n")
