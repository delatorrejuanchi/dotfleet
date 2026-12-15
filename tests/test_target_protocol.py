"""Wire protocol requests, replies and invalid record handling."""

import copy
import unittest
import unittest.mock

from dotfleet import contract, target_runtime
from dotfleet.adapters import target_client, target_protocol
from dotfleet.contract import accounts, filesystem
from dotfleet.domain import deployment, failure, observation, policy
from tests import target_fixture
from tests.target_fixture import ENROLLMENT


class TargetProtocolTests(target_fixture.TargetFixture, unittest.TestCase):
    def handle(self, request: target_protocol.JsonObject) -> target_protocol.JsonObject:
        return target_runtime.handle(copy.deepcopy(request), location=self.location)

    def test_description_requires_a_valid_operating_system_and_identity(self) -> None:
        reply = self.handle(target_protocol.describe_request())
        description = target_protocol.parse_target_description(reply)
        self.assertEqual(
            description.operating_system, target_runtime.observe.operating_system()
        )
        self.assertEqual(description.target_identity, ENROLLMENT.target_identity)
        for change in (
            {"operating_system": "plan9"},
            {"target_identity": "invalid"},
            {"architecture": "arm64"},
        ):
            with (
                self.subTest(change=change),
                self.assertRaises(failure.TargetProtocolError),
            ):
                target_protocol.parse_target_description({**reply, **change})

    def test_client_rejects_malformed_inspect_response_shape(self) -> None:
        class BrokenTransport:
            def invoke(
                self, request: target_client.JsonObject
            ) -> target_client.JsonObject:
                _ = request
                return {"unexpected": True}

        client = target_client.TargetClient(BrokenTransport(), ENROLLMENT)
        with self.assertRaises(failure.TargetProtocolError):
            client.inspect(())

    def test_client_rejects_mismatched_enrollment_on_inspect(self) -> None:
        raw = self.handle(target_protocol.inspect_request(ENROLLMENT, ()))
        tampered = copy.deepcopy(raw)
        enrollment = tampered["enrollment"]
        assert isinstance(enrollment, dict)
        enrollment["target_identity"] = str(contract.TargetIdentity.generate())

        class TamperedTransport:
            def invoke(
                self, request: target_client.JsonObject
            ) -> target_client.JsonObject:
                _ = request
                return tampered

        client = target_client.TargetClient(TamperedTransport(), ENROLLMENT)
        with self.assertRaises(failure.TargetIdentityMismatch):
            client.inspect(())

    def test_inspection_rejects_inconsistent_membership_and_parents(self) -> None:
        path = filesystem.DestinationPath("a/b/file")
        raw = self.handle(target_protocol.inspect_request(ENROLLMENT, (path,)))

        def inspect(**fields: object) -> observation.TargetInspection:
            return target_protocol.parse_target_inspection(
                {**raw, **fields},
                expected_enrollment=ENROLLMENT,
                desired_destinations=(path,),
            )

        valid = inspect()
        self.assertIs(
            valid.target_observation.membership, contract.SourceMembership.ENROLLED
        )
        for change in (
            {"membership": "unknown"},
            {"missing_parents": ["a/b", "a"]},
            {"missing_parents": ["a", "a"]},
        ):
            with (
                self.subTest(change=change),
                self.assertRaises(failure.TargetStateInvalid),
            ):
                inspect(**change)

    def test_inspection_parser_refuses_desired_and_owned_portable_aliases(
        self,
    ) -> None:
        self.deploy((self.whole_file(b"owned\n", ".Zshrc"),), "1")
        owned = filesystem.DestinationPath(".Zshrc")
        raw = self.handle(target_protocol.inspect_request(ENROLLMENT, (owned,)))
        parsed = target_protocol.parse_target_inspection(
            raw, expected_enrollment=ENROLLMENT, desired_destinations=(owned,)
        )
        self.assertEqual(
            [entry.destination for entry in parsed.ownership_ledger.entries], [owned]
        )

        # A response that also observes an alias the controller asked for: the
        # codec refuses the combined set even when the target did not.
        alias = filesystem.DestinationPath(".zshrc")
        combined = copy.deepcopy(raw)
        resources = combined["resources"]
        assert isinstance(resources, list)
        resources.append(
            filesystem.ObservedResource(alias, filesystem.MissingContent()).to_json()
        )
        with self.assertRaises(failure.TargetObservationUnsupported):
            target_protocol.parse_target_inspection(
                combined,
                expected_enrollment=ENROLLMENT,
                desired_destinations=(alias,),
            )

        # A ledger whose own entries alias each other is invalid target state.
        aliased_ledger = copy.deepcopy(raw)
        ledger = aliased_ledger["ownership_ledger"]
        assert isinstance(ledger, dict)
        entries = ledger["entries"]
        assert isinstance(entries, list)
        entries.append({**entries[0], "destination": str(alias)})
        entries.sort(key=lambda entry: entry["destination"])
        aliased_resources = aliased_ledger["resources"]
        assert isinstance(aliased_resources, list)
        aliased_resources.append(
            filesystem.ObservedResource(alias, filesystem.MissingContent()).to_json()
        )
        with self.assertRaises(failure.TargetStateInvalid):
            target_protocol.parse_target_inspection(
                aliased_ledger,
                expected_enrollment=ENROLLMENT,
                desired_destinations=(),
            )

    def test_apply_rechecks_ledger_even_when_file_is_unchanged(
        self,
    ) -> None:
        path = self.home / "config"
        path.write_bytes(b"old")
        path.chmod(0o600)
        update = self.prepare(
            (self.whole_file(b"new", "config"),),
            "2",
            policy=policy.ResolutionPolicy.parse(use_source=("config",)),
        )
        self.deploy((self.whole_file(b"old", "config"),), "1")
        with self.assertRaisesRegex(failure.DeploymentRejected, "ownership ledger"):
            self.target.apply(update)
        self.assertEqual(path.read_bytes(), b"old")

    def test_apply_rejects_a_change_to_the_operating_system_used_for_rendering(
        self,
    ) -> None:
        plan = self.prepare((self.whole_file(b"rendered", "env"),), "1")
        current = plan.inspection.target_observation.operating_system
        changed = next(
            system for system in accounts.OperatingSystem if system is not current
        )
        with (
            unittest.mock.patch.object(
                target_runtime.observe, "operating_system", return_value=changed
            ),
            self.assertRaisesRegex(failure.DeploymentRejected, "operating system"),
        ):
            self.target.apply(plan)
        self.assertFalse((self.home / "env").exists())
        self.assertEqual(self.target.inspect(()).ownership_ledger.entries, ())

    def test_apply_rejects_stale_precondition_without_changing_disk(self) -> None:
        self.deploy((self.whole_file(b"v1\n", ".zshrc"),), "1")
        plan = self.prepare((self.whole_file(b"v2\n", ".zshrc"),), "2")
        # External edit happens after inspect, before apply.
        (self.home / ".zshrc").write_bytes(b"concurrent-edit\n")
        with self.assertRaisesRegex(failure.DeploymentRejected, "precondition changed"):
            self.target.apply(plan)
        self.assertEqual((self.home / ".zshrc").read_bytes(), b"concurrent-edit\n")

    def test_stale_adoption_blocks_the_other_writes(self) -> None:
        existing = self.home / "keys"
        existing.write_bytes(b"one")
        existing.chmod(0o600)
        plan = self.prepare(
            (self.whole_file(b"one", "keys"), self.whole_file(b"two", "new")),
            "1",
        )
        [write] = plan.deployment_request().filesystem_operations
        self.assertEqual(write.destination.value, "new")
        existing.write_bytes(b"local")
        with self.assertRaisesRegex(failure.DeploymentRejected, "precondition changed"):
            self.target.apply(plan)
        self.assertFalse((self.home / "new").exists())
        self.assertEqual(self.target.inspect(()).ownership_ledger.entries, ())

    def test_apply_outcome_parser_preserves_interruptions(
        self,
    ) -> None:
        parsed = target_protocol.parse_apply_outcome(
            {
                "applied": True,
                "interrupted": "SIGINT",
            }
        )
        self.assertEqual(parsed.interrupted, contract.Interruption.SIGINT)
        assert parsed.interrupted is not None
        self.assertEqual(parsed.interrupted.exit_code, 130)
        valid = {"applied": True, "interrupted": None}
        self.assertEqual(
            target_protocol.parse_apply_outcome(valid), deployment.ApplyOutcome()
        )
        for broken in (
            {**valid, "applied": False},
            {**valid, "applied": 1},
            {**valid, "interrupted": 0},
            {**valid, "interrupted": "SIGKILL"},
            {**valid, "extra": True},
            {key: value for key, value in valid.items() if key != "interrupted"},
        ):
            with self.subTest(broken=broken), self.assertRaises(ValueError):
                target_protocol.parse_apply_outcome(broken)
