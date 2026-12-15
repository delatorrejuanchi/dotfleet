"""Run the distributed target runtime in an isolated process per request."""

import os
import pathlib
import sys
import tempfile
import tomllib
import unittest
import unittest.mock

from dotfleet import contract
from dotfleet.adapters import target_client
from dotfleet.application import fleet
from dotfleet.contract import accounts, filesystem
from dotfleet.domain import policy, source, structured, transition
from tests import runtime_fixture, streamed_account, target_fixture


class StreamedRuntimeTests(target_fixture.TargetFixture, unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        root = pathlib.Path(self.temporary_directory.name)
        self.home, self.state = root / "home", root / "state"
        self.home.mkdir()
        self.location = accounts.AccountLocation(self.home, self.state)
        self.python = os.environ.get("DOTFLEET_TEST_PYTHON", sys.executable)
        self.transport = runtime_fixture.StreamedTransport(self.python, self.location)
        identity = target_client.attach(self.transport)
        self.enrollment = accounts.TargetEnrollment(target_fixture.SOURCE_ID, identity)
        self.target = target_client.TargetClient(self.transport, self.enrollment)

    def test_deploy_sends_a_single_apply_request(self) -> None:
        original = self.whole_file(b"old", "config")
        plan = self.prepare((original,), "1")
        batch = fleet.PreparedFleetDeployment(
            plan.desired_resource_set.source_revision,
            (fleet.PreparedTarget(plan, self.target),),
        )
        with unittest.mock.patch.object(
            self.transport, "invoke", wraps=self.transport.invoke
        ) as invoke:
            _, applied = fleet.apply_fleet(batch)
        self.assertEqual(
            [call.args[0]["command"] for call in invoke.call_args_list], ["apply"]
        )
        assert isinstance(applied, fleet.AppliedTarget)
        self.assertEqual((self.home / "config").read_bytes(), b"old")

    def test_missing_reply_after_success_does_not_repeat_an_update(self) -> None:
        resources = (self.whole_file(b"installed", "app"),)
        plan = self.prepare(resources, "1")
        lost_reply = runtime_fixture.StreamedTransport(
            self.python,
            self.location,
            before_main=(
                "import os\n"
                "dispatch = engine.dispatch\n"
                "def stop(*args, **kwargs):\n"
                "    dispatch(*args, **kwargs)\n"
                f"    os._exit({streamed_account.CRASH_EXIT_CODE})\n"
                "engine.dispatch = stop\n"
            ).encode(),
        )
        with self.assertRaises(runtime_fixture.Crashed):
            target_client.TargetClient(lost_reply, self.enrollment).apply(plan)
        self.assertEqual((self.home / "app").read_bytes(), b"installed")
        self.assertIsInstance(
            self.prepare(resources, "1").reconciliation, transition.CleanReconciliation
        )

    def test_replan_after_losing_the_last_history_save_keeps_released_key(self) -> None:
        path = filesystem.DestinationPath("app.toml")

        def document(content: bytes) -> source.DocumentResource:
            return source.DocumentResource(
                path,
                structured.Document(contract.ResourceKind.TOML, content),
                target_fixture.MODE,
            )

        # The controller can accept syntax a 3.12 target cannot parse.
        # The target only needs the comparison records.
        initial = (
            b'ui = {theme = "dark", zoom = 2,}\n'
            if sys.version_info >= (3, 15)
            else b'ui = {theme = "dark", zoom = 2}\n'
        )
        self.deploy((document(initial),), "1")
        installed = self.home / path.value
        self.assertEqual(installed.read_bytes(), initial)

        changed = (document(b"ui.zoom = 3\n"),)
        keep = policy.ResolutionPolicy.parse(keep_installed=("app.toml#/ui/theme",))
        plan = self.prepare(changed, "2", policy=keep)

        # Stop after replacing the document, before the final ledger update.
        crashing = runtime_fixture.StreamedTransport(
            self.python,
            self.location,
            before_main=(
                "import os\n"
                "replace = os.replace\n"
                "def stop(src, dst, **kwargs):\n"
                "    replace(src, dst, **kwargs)\n"
                "    if dst == 'app.toml':\n"
                f"        os._exit({streamed_account.CRASH_EXIT_CODE})\n"
                "os.replace = stop\n"
            ).encode(),
        )
        with self.assertRaises(runtime_fixture.Crashed):
            target_client.TargetClient(crashing, self.enrollment).apply(plan)

        # The next process should record the match without deleting theme.
        fresh = self.prepare(changed, "2")
        result = fresh.reconciliation
        assert isinstance(result, transition.ApplicableReconciliation)
        self.assertEqual(result.transition.filesystem_operations, ())
        self.target.apply(fresh)
        self.assertEqual(
            tomllib.loads(installed.read_text()), {"ui": {"theme": "dark", "zoom": 3}}
        )
        self.assertIsInstance(
            self.prepare(changed, "2").reconciliation, transition.CleanReconciliation
        )
