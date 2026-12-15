"""AccessResolver translates runtime and transport failures into fleet blocks."""

import json
import pathlib
import tempfile
import unittest
import unittest.mock

from dotfleet import contract
from dotfleet.adapters import cancellation, git, target_client, target_transport
from dotfleet.application import access, compile_source, fleet, outcomes
from dotfleet.contract import accounts, filesystem
from dotfleet.domain import (
    failure,
    observation,
    ownership,
    routing,
)
from tests import fleet_fixture, source_fixture, target_fixture


class AccessResolverTests(unittest.TestCase):
    def test_inspection_retains_timeout_and_authentication_failure_categories(
        self,
    ) -> None:
        definition = source_fixture.target_definition()
        for error in (
            failure.SshCommandTimeout("SSH target command timed out"),
            failure.TargetAuthenticationFailed("Permission denied"),
        ):
            with self.subTest(error=type(error).__name__):
                transport = unittest.mock.Mock(spec=target_client.RuntimeTransport)
                transport.invoke.side_effect = error
                resolver = access.AccessResolver(
                    target_fixture.SOURCE_ID,
                    self.disposable_location(),
                    transport_factory=unittest.mock.Mock(return_value=transport),
                )
                with self.assertRaises(type(error)):
                    resolver(definition, ())

    def test_malformed_local_ledger_blocks_only_its_target(
        self,
    ) -> None:
        fixture = target_fixture.TargetFixture()
        fixture.setUp()
        repository = source_fixture.RepositoryFixture()
        try:
            fixture.deploy((fixture.whole_file(b"owned", "config"),), "1")
            ledger_path = next(fixture.state.glob("sources/*.json"))
            original_ledger = ledger_path.read_text()

            repository.write("config", b"desired\n")
            repository.commit()
            committed = compile_source.read_committed_source(
                git.GitRepository(repository.path)
            )
            local_resolver = access.AccessResolver(
                target_fixture.SOURCE_ID, fixture.location
            )

            def resolve(
                definition: routing.TargetDefinition,
                destinations: tuple[filesystem.DestinationPath, ...],
                *,
                cancel: cancellation.Cancellation | None = None,
            ) -> fleet.SelectedTarget:
                if isinstance(definition, routing.LocalTarget):
                    return local_resolver(definition, destinations, cancel=cancel)
                enrollment = accounts.TargetEnrollment(
                    target_fixture.SOURCE_ID,
                    definition.target_identity,
                )
                target_observation = observation.TargetObservation(
                    enrollment,
                    accounts.OperatingSystem.LINUX,
                    tuple(
                        filesystem.ObservedResource(
                            destination, filesystem.MissingContent()
                        )
                        for destination in destinations
                    ),
                    layout_digest=contract.Digest.of_json({}),
                )
                return fleet.SelectedTarget(
                    fleet_fixture.FakeConnection(),
                    observation.TargetInspection(
                        target_observation,
                        ownership.OwnershipLedger.empty(enrollment),
                    ),
                )

            for field, invalid, message in (
                ("resource_kind", [], "string"),
                ("destination", "bad\udcff", "valid UTF-8"),
            ):
                with self.subTest(field=field):
                    ledger = json.loads(original_ledger)
                    ledger["entries"][0][field] = invalid
                    ledger_path.write_text(json.dumps(ledger))
                    with self.assertRaisesRegex(failure.TargetStateInvalid, message):
                        fixture.target.inspect(())
                    prepared = fleet.inspect_fleet(
                        committed,
                        (
                            routing.LocalTarget(target_fixture.TARGET_IDENTITY),
                            source_fixture.target_definition("z-later"),
                        ),
                        resolve,
                    ).prepare()
                    first, later = prepared.targets
                    assert isinstance(first, outcomes.BlockedTarget)
                    self.assertEqual(
                        first.reason, failure.BlockReason.TARGET_STATE_INVALID
                    )
                    self.assertIsInstance(later, fleet.PreparedTarget)
                    self.assertEqual((fixture.home / "config").read_bytes(), b"owned")
                    self.assertEqual(json.loads(ledger_path.read_text()), ledger)
        finally:
            repository.close()
            fixture.tearDown()

    def disposable_location(self) -> accounts.AccountLocation:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        return accounts.AccountLocation(
            (root / "home").resolve(), (root / "state").resolve()
        )

    def test_ssh_identity_mismatch_is_trust_failure(
        self,
    ) -> None:
        fixture = target_fixture.TargetFixture()
        fixture.setUp()
        try:

            def transport_factory(
                _route: routing.SshAccessRoute,
                *,
                cancellation: cancellation.Cancellation | None = None,
            ) -> target_transport.LocalRuntimeTransport:
                _ = cancellation
                return target_transport.LocalRuntimeTransport(fixture.location)

            resolver = access.AccessResolver(
                target_fixture.SOURCE_ID,
                fixture.location,
                transport_factory=transport_factory,
            )
            with self.assertRaises(failure.TrustFailure):
                resolver(source_fixture.target_definition(), ())
        finally:
            fixture.tearDown()

    def test_malformed_target_state_is_not_reported_as_a_trust_failure(self) -> None:
        class InvalidStateTransport:
            def invoke(
                self, request: target_client.JsonObject
            ) -> target_client.JsonObject:
                _ = request
                return {
                    "enrollment": {},
                    "operating_system": "linux",
                    "ownership_ledger": {},
                    "resources": [],
                    "missing_parents": [],
                    "layout_digest": contract.digest({}),
                    "membership": "enrolled",
                }

        definition = source_fixture.target_definition()

        def invalid_transport(
            _route: routing.SshAccessRoute,
            *,
            cancellation: cancellation.Cancellation | None = None,
        ) -> InvalidStateTransport:
            _ = cancellation
            return InvalidStateTransport()

        resolver = access.AccessResolver(
            contract.SourceId("example/dotfiles"),
            self.disposable_location(),
            transport_factory=invalid_transport,
        )
        with self.assertRaises(failure.TargetStateInvalid):
            resolver(definition, ())
