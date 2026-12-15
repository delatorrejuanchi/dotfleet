"""The streamed runtime bundle loads in isolation and serves Python 3.12 targets.

Set DOTFLEET_TEST_PYTHON to a Python 3.12 interpreter to run the streamed bundle
end to end on the oldest supported target Python. The test skips when unset.
"""

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

from dotfleet import contract, target_runtime
from dotfleet.adapters import runtime_bundle, target_protocol
from dotfleet.contract import accounts
from tests import runtime_fixture

TEST_PYTHON = "DOTFLEET_TEST_PYTHON"


def _python_312() -> str:
    """The configured Python 3.12, skipping when none is configured."""
    python = os.environ.get(TEST_PYTHON, "")
    if not python:
        raise unittest.SkipTest(f"set {TEST_PYTHON} to a Python 3.12 interpreter")
    if not pathlib.Path(python).is_file():
        raise AssertionError(f"{TEST_PYTHON} names no interpreter: {python}")
    version = subprocess.run(
        [python, "-I", "-S", "-c", "import sys; print(sys.version_info[:2])"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    if version != "(3, 12)":
        raise AssertionError(f"{TEST_PYTHON} must be Python 3.12, not {version}")
    return python


class BundleTests(unittest.TestCase):
    def test_library_loads_in_an_isolated_interpreter(self) -> None:
        completed = subprocess.run(
            [sys.executable, "-I", "-S", "-c", "exec(__import__('sys').stdin.read())"],
            input="import sys\nfinders = sys.meta_path.copy()\n"
            + runtime_bundle.runtime_library().decode()
            + "assert sys.meta_path == finders\n"
            + "import json\n"
            + "print(json.dumps(sorted(n for n in sys.modules if 'dotfleet' in n)))\n",
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        root = pathlib.Path(target_runtime.__file__).parent.parent
        expected = ["dotfleet"]
        for package in ("contract", "target_runtime"):
            for path in (root / package).glob("*.py"):
                suffix = "" if path.stem == "__init__" else "." + path.stem
                expected.append("dotfleet." + package + suffix)
        self.assertEqual(json.loads(completed.stdout), sorted(expected))

    def test_streamed_runtime_serves_every_command_on_python_3_12(self) -> None:
        python = _python_312()
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory).resolve()
            account = runtime_fixture.WireAccount(root, python=python)
            home = account.home
            self.assertIsNone(
                account.request({"command": "describe"})["target_identity"]
            )
            self.assertIsNone(account.request({"command": "probe"})["target_identity"])
            account.attach()
            self.assertEqual(
                account.request({"command": "describe"})["accepted_sources"], []
            )
            self.assertEqual(
                account.request({"command": "probe"})["target_identity"],
                account.identity,
            )
            self.assertEqual(
                account.request({"command": "attach"}),
                {"target_identity": account.identity},
            )

            created = account.apply(
                {
                    ".config/a": runtime_fixture.File(b"one"),
                    ".config/link": runtime_fixture.Link("a"),
                    "gone": runtime_fixture.File(b"bye", 0o600),
                    "mode": runtime_fixture.File(b"m", 0o600),
                }
            )
            self.assertEqual(created, {"applied": True, "interrupted": None})
            self.assertEqual((home / ".config/a").read_bytes(), b"one")
            self.assertEqual((home / ".config/link").readlink(), pathlib.Path("a"))

            changed = account.apply(
                {
                    ".config/a": runtime_fixture.File(b"two"),
                    ".config/link": runtime_fixture.Link("../mode"),
                    "gone": None,
                    "mode": runtime_fixture.File(b"m", 0o640),
                },
            )
            self.assertTrue(changed["applied"])
            self.assertEqual((home / ".config/a").read_bytes(), b"two")
            self.assertEqual(
                (home / ".config/link").readlink(), pathlib.Path("../mode")
            )
            self.assertFalse((home / "gone").exists())
            self.assertEqual((home / "mode").stat().st_mode & 0o777, 0o640)
            self.assertEqual(account.temps(), [])

            inspection = target_protocol.parse_target_inspection(
                account.inspect(),
                expected_enrollment=accounts.TargetEnrollment.parse(
                    runtime_fixture.enrollment_json(account.identity)
                ),
                desired_destinations=(),
            )
            self.assertIs(
                inspection.target_observation.membership,
                contract.SourceMembership.ENROLLED,
            )
            self.assertEqual(
                [
                    str(entry.destination)
                    for entry in inspection.ownership_ledger.entries
                ],
                [".config/a", ".config/link", "mode"],
            )
            with self.assertRaises(runtime_fixture.RemoteError) as raised:
                account.request({"command": "rename"})
            self.assertEqual(raised.exception.category, "ProtocolError")


if __name__ == "__main__":
    unittest.main()
