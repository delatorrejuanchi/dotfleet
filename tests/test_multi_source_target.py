"""Multiple sources share one account with independent claims."""

import dataclasses
import json
import pathlib
import tempfile
import tomllib
import unittest
import unittest.mock

from dotfleet import contract
from dotfleet.adapters import target_client, target_transport
from dotfleet.application import fleet, status
from dotfleet.application import plan as plan_app
from dotfleet.cli import render_plan, render_status
from dotfleet.contract import accounts, filesystem
from dotfleet.domain import (
    deployment,
    key_path,
    routing,
    selection,
    source,
    structured,
    transition,
)
from dotfleet.domain.resolution import StructuredResolution
from dotfleet.target_runtime import account as runtime_account
from dotfleet.target_runtime import files as runtime_files
from tests import target_fixture
from tests.account_fixture import seed_source

PUBLIC = contract.SourceId("example/dotfiles")
PRIVATE = contract.SourceId("example/private")
TARGET_IDENTITY = target_fixture.TARGET_IDENTITY


class SharedTarget:
    def __init__(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        root = pathlib.Path(self.temporary_directory.name).resolve()
        self.home = root / "home"
        self.state = root / "state"
        self.home.mkdir()
        self.location = accounts.AccountLocation(self.home, self.state)

    def close(self) -> None:
        self.temporary_directory.cleanup()

    def client(
        self,
        source_id: contract.SourceId,
    ) -> target_client.TargetClient:
        return target_client.TargetClient(
            target_transport.LocalRuntimeTransport(self.location),
            accounts.TargetEnrollment(source_id, TARGET_IDENTITY),
        )

    def enroll(self, *source_ids: contract.SourceId) -> None:
        for sid in source_ids:
            seed_source(
                self.state,
                accounts.TargetEnrollment(sid, TARGET_IDENTITY),
            )

    def prepare(
        self,
        source_id: contract.SourceId,
        resources: tuple[source.DesiredResource, ...],
        revision_character: str,
    ) -> deployment.TargetPlan:
        client = self.client(source_id)
        ordered = tuple(sorted(resources, key=lambda r: r.destination))
        insp = client.inspect(tuple(r.destination for r in ordered))
        desired = source.DesiredResourceSet(
            dataclasses.replace(
                target_fixture.source_revision(revision_character), source_id=source_id
            ),
            routing.LocalTarget(TARGET_IDENTITY),
            insp.target_observation.operating_system,
            ordered,
        )
        return deployment.TargetPlan(desired, insp)

    def deploy(
        self,
        source_id: contract.SourceId,
        resources: tuple[source.DesiredResource, ...],
        revision_character: str,
    ) -> deployment.ApplyOutcome:
        return self.client(source_id).apply(
            self.prepare(source_id, resources, revision_character)
        )


class MultiSourceTargetTests(unittest.TestCase):
    def test_two_sources_share_toml_without_cross_disclosure(self) -> None:
        target = SharedTarget()
        self.addCleanup(target.close)
        target.enroll(PUBLIC, PRIVATE)
        dest = filesystem.DestinationPath(".codex/config.toml")
        (target.home / ".codex").mkdir(parents=True)
        (target.home / ".codex/config.toml").write_text('[app]\nlocal = "keep"\n')
        (target.home / ".codex/config.toml").chmod(0o600)

        pub_res = (
            source.DocumentResource(
                dest,
                structured.Document(contract.ResourceKind.TOML, b'model = "gpt-5"\n'),
                target_fixture.MODE,
            ),
        )
        priv_res = (
            source.DocumentResource(
                dest,
                structured.Document(
                    contract.ResourceKind.TOML,
                    b'secret_token = "SUPER-PRIVATE-VALUE"\n',
                ),
                target_fixture.MODE,
            ),
        )
        target.deploy(PUBLIC, pub_res, "1")
        target.deploy(PRIVATE, priv_res, "2")

        parsed = tomllib.loads((target.home / ".codex/config.toml").read_text())
        self.assertEqual(
            parsed,
            {
                "app": {"local": "keep"},
                "model": "gpt-5",
                "secret_token": "SUPER-PRIVATE-VALUE",
            },
        )

        # Public source changing model must never disclose private source's key.
        (target.home / ".codex/config.toml").write_text(
            'model = "drifted"\nsecret_token = "SUPER-PRIVATE-VALUE"\n'
            '[app]\nlocal = "keep"\n'
        )
        pub_prep = target.prepare(PUBLIC, pub_res, "1")
        batch = fleet.PreparedFleetDeployment(
            pub_prep.desired_resource_set.source_revision,
            (fleet.PreparedTarget(pub_prep, target.client(PUBLIC)),),
        )
        assert isinstance(pub_prep.reconciliation, transition.BlockedReconciliation)
        assert isinstance(
            pub_prep.reconciliation.conflicts[0].resolution,
            StructuredResolution,
        )
        self.assertEqual(
            pub_prep.reconciliation.conflicts[0].resolution.paths,
            (key_path.KeyPath(("model",)),),
        )
        plan_text = render_plan.render_plan_text(
            plan_app.build_plan_report(
                batch, fleet_selection=selection.DEFAULT_SELECTION
            )
        )
        status_json = render_status.render_status_json(
            status.build_status(batch, fleet_selection=selection.DEFAULT_SELECTION)
        )
        self.assertIn("model", plan_text)
        self.assertNotIn("SUPER-PRIVATE-VALUE", plan_text)
        self.assertNotIn("secret_token", plan_text)
        self.assertNotIn("SUPER-PRIVATE-VALUE", status_json)
        self.assertNotIn("secret_token", status_json)

    def test_an_edit_by_a_second_source_is_an_ordinary_local_edit(self) -> None:
        target = SharedTarget()
        self.addCleanup(target.close)
        target.enroll(PUBLIC, PRIVATE)
        path = filesystem.DestinationPath("app.json")

        def declaration(value: int) -> tuple[source.DocumentResource]:
            return (
                source.DocumentResource(
                    path,
                    structured.Document(
                        contract.ResourceKind.JSON,
                        json.dumps({"days": value}).encode(),
                    ),
                    target_fixture.MODE,
                ),
            )

        target.deploy(PUBLIC, declaration(60), "1")
        target.deploy(PRIVATE, declaration(60), "1")
        local = target.home / "app.json"
        local.write_text('{"days": 30}\n')
        manual = target.prepare(PUBLIC, declaration(60), "1").reconciliation
        self.assertIsInstance(manual, transition.BlockedReconciliation)
        local.write_text('{"days": 60}\n')
        target.deploy(PRIVATE, declaration(30), "2")
        self.assertEqual(
            target.prepare(PUBLIC, declaration(60), "1").reconciliation, manual
        )
        self.assertEqual(json.loads(local.read_bytes()), {"days": 30})

    def test_withdrawal_uses_only_the_selected_history(self) -> None:
        target = SharedTarget()
        self.addCleanup(target.close)
        target.enroll(PUBLIC, PRIVATE)
        file = source.WholeFileResource(
            filesystem.DestinationPath("app"), b"same", target_fixture.MODE
        )
        target.deploy(PUBLIC, (file,), "1")
        target.deploy(PRIVATE, (file,), "1")
        target.deploy(PUBLIC, (), "2")
        self.assertFalse((target.home / "app").exists())
        decision = target.prepare(PRIVATE, (file,), "1").reconciliation
        self.assertIsInstance(decision, transition.BlockedReconciliation)

    def test_interrupted_temporary_ledger_is_ignored_and_left_intact(self) -> None:

        target = SharedTarget()
        self.addCleanup(target.close)
        target.enroll(PUBLIC)
        directory = runtime_account.ledger_path(target.state, PUBLIC).parent
        # A process died before replacing a ledger. Only the reserved
        # temporary name is recognized as a leftover by account inventory.
        orphan = directory / runtime_files.new_temp_name()
        orphan.write_bytes(b"{")
        orphan.chmod(0o600)
        target.deploy(PRIVATE, (), "1")
        shown = target_client.describe(
            target_transport.LocalRuntimeTransport(target.location)
        )
        self.assertIsNone(shown.inventory_error)
        self.assertEqual(orphan.read_bytes(), b"{")
        orphan.rename(directory / ".dotfleet-tmp-broken")
        target.prepare(PUBLIC, (), "2")
        shown = target_client.describe(
            target_transport.LocalRuntimeTransport(target.location)
        )
        self.assertIsNotNone(shown.inventory_error)

    def test_only_the_selected_ledger_must_match_the_account(self) -> None:
        from dotfleet.domain import failure

        target = SharedTarget()
        self.addCleanup(target.close)
        target.enroll(PUBLIC)
        resource = source.WholeFileResource(
            filesystem.DestinationPath("app"), b"original", target_fixture.MODE
        )
        target.deploy(PUBLIC, (resource,), "1")
        other = contract.TargetIdentity.generate()
        runtime_account.write_enrollment(target.state, other)
        location = accounts.AccountLocation(target.home, target.state)

        def inspect(caller: contract.SourceId) -> None:
            client = target_client.TargetClient(
                target_transport.LocalRuntimeTransport(location),
                accounts.TargetEnrollment(caller, other),
            )
            client.inspect((resource.destination,))

        with self.assertRaises(failure.TargetStateInvalid):
            inspect(PUBLIC)
        inspect(PRIVATE)

    def test_unregistered_adoption_is_visible_until_retried(self) -> None:
        from dotfleet.domain import failure

        target = SharedTarget()
        self.addCleanup(target.close)
        target.enroll(PUBLIC)
        resource = source.WholeFileResource(
            filesystem.DestinationPath("app"), b"same", target_fixture.MODE
        )
        app = target.home / "app"
        app.write_bytes(b"same")
        app.chmod(target_fixture.MODE.value)
        with (
            unittest.mock.patch.object(
                runtime_account, "accept_source", side_effect=OSError()
            ),
            self.assertRaises(failure.DeploymentUncertain),
        ):
            target.deploy(PRIVATE, (resource,), "1")

        transport = target_transport.LocalRuntimeTransport(target.location)
        self.assertIsNotNone(target_client.describe(transport).inventory_error)
        target.deploy(PRIVATE, (resource,), "1")
        inventory = target_client.describe(transport)
        self.assertIsNone(inventory.inventory_error)
        self.assertIn(PRIVATE, inventory.accepted_sources)

    def test_damage_stops_its_source_and_account_inventory_only(self) -> None:
        from dotfleet.domain import failure

        target = SharedTarget()
        self.addCleanup(target.close)
        target.enroll(PUBLIC, PRIVATE)
        ledger = runtime_account.ledger_path(target.state, PRIVATE)
        receipt = runtime_account.receipt_path(target.state, PRIVATE)
        for damage, path in (
            ("corrupt-receipt", receipt),
            ("corrupt-ledger", ledger),
            ("missing-ledger", ledger),
        ):
            with self.subTest(damage=damage):
                original = path.read_bytes()
                if damage == "missing-ledger":
                    path.unlink()
                else:
                    path.write_bytes(b"{")
                with self.assertRaises(failure.TargetStateInvalid):
                    target.client(PRIVATE).inspect(())
                shown = target_client.describe(
                    target_transport.LocalRuntimeTransport(target.location)
                )
                self.assertIsNotNone(shown.inventory_error)
                self.assertEqual(shown.accepted_sources, (PUBLIC,))
                file = source.WholeFileResource(
                    filesystem.DestinationPath(damage), b"ok", target_fixture.MODE
                )
                target.deploy(PUBLIC, (file,), "1")
                self.assertEqual((target.home / damage).read_bytes(), b"ok")
                path.write_bytes(original)
                path.chmod(0o600)
