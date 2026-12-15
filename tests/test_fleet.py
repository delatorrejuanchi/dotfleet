import collections.abc
import threading
import time
import unittest
import unittest.mock

from dotfleet import contract
from dotfleet.adapters import cancellation, git
from dotfleet.application import compile_source, concurrency, fleet
from dotfleet.contract import accounts, filesystem
from dotfleet.domain import (
    deployment,
    observation,
    ownership,
    routing,
    source,
)
from tests import source_fixture
from tests.fleet_fixture import (
    SOURCE_ID,
    FakeConnection,
    blocked_target,
    prepared_fleet,
    prepared_target,
)


def _empty_target(
    definition: routing.TargetDefinition,
    destinations: tuple[filesystem.DestinationPath, ...],
    system: accounts.OperatingSystem = accounts.OperatingSystem.LINUX,
) -> fleet.SelectedTarget:
    enrollment = accounts.TargetEnrollment(SOURCE_ID, definition.target_identity)
    observed = observation.TargetObservation(
        enrollment,
        system,
        tuple(
            filesystem.ObservedResource(path, filesystem.MissingContent())
            for path in destinations
        ),
        layout_digest=contract.Digest.of_json({}),
    )
    return fleet.SelectedTarget(
        FakeConnection(),
        observation.TargetInspection(
            observed, ownership.OwnershipLedger.empty(enrollment)
        ),
    )


class FleetTests(unittest.TestCase):
    def test_templates_render_only_the_inspected_operating_system(self) -> None:
        fixture = source_fixture.RepositoryFixture()
        self.addCleanup(fixture.close)
        fixture.write("platform##template", b"{{ operating_system }}")
        fixture.commit()
        committed = compile_source.read_committed_source(
            git.GitRepository(fixture.path)
        )
        targets = tuple(
            source_fixture.target_definition(name) for name in ("desk", "server")
        )
        systems = {
            targets[0]: accounts.OperatingSystem.DARWIN,
            targets[1]: accounts.OperatingSystem.LINUX,
        }

        def resolve(
            definition: routing.TargetDefinition,
            destinations: tuple[filesystem.DestinationPath, ...],
            *,
            cancel: cancellation.Cancellation | None = None,
        ) -> fleet.SelectedTarget:
            assert isinstance(definition, routing.RemoteTarget)
            return _empty_target(definition, destinations, systems[definition])

        prepared = fleet.inspect_fleet(committed, targets, resolve).prepare()
        for target, expected in zip(
            prepared.targets, (b"darwin", b"linux"), strict=True
        ):
            assert isinstance(target, fleet.PreparedTarget)
            [platform] = target.plan.desired_resource_set.resources
            assert isinstance(platform, source.WholeFileResource)
            self.assertEqual(platform.content, expected)

    def test_parallel_inspections_preserve_target_order(
        self,
    ) -> None:
        fixture = source_fixture.RepositoryFixture()
        self.addCleanup(fixture.close)
        fixture.write("managed", b"ok\n")
        fixture.commit()
        committed = compile_source.read_committed_source(
            git.GitRepository(fixture.path)
        )
        barrier = threading.Barrier(2, timeout=5)

        def resolve(
            definition: routing.TargetDefinition,
            destinations: tuple[filesystem.DestinationPath, ...],
            *,
            cancel: cancellation.Cancellation | None = None,
        ) -> fleet.SelectedTarget:
            _ = cancel
            # Both workers must reach the barrier simultaneously (proving parallelism).
            barrier.wait()
            return _empty_target(definition, destinations)

        defs = (
            source_fixture.target_definition(),
            source_fixture.target_definition("alpha"),
        )
        prepared = fleet.inspect_fleet(committed, defs, resolve).prepare()
        self.assertEqual(
            [
                str(t.target_definition.selector)
                for t in prepared.targets
                if isinstance(t, fleet.PreparedTarget)
            ],
            ["workstation", "alpha"],
        )

    def test_interrupted_submission_stops_the_running_inspection_before_return(
        self,
    ) -> None:
        running = threading.Barrier(2, timeout=5)
        cancelled = threading.Event()

        class InterruptedTargets(tuple[str, ...]):
            def __iter__(self) -> collections.abc.Iterator[str]:
                yield self[0]
                running.wait()
                raise KeyboardInterrupt

        def inspect(_name: str, token: cancellation.Cancellation) -> None:
            running.wait()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if token.is_cancelled:
                    cancelled.set()
                    return
                time.sleep(0.01)

        with self.assertRaises(KeyboardInterrupt):
            concurrency.map_parallel(InterruptedTargets(("one", "two")), inspect)
        self.assertTrue(cancelled.is_set())

    def test_progress_exposes_each_result_before_the_next_attempt(self) -> None:
        failing = FakeConnection(OSError("unreachable during apply"))
        healthy = FakeConnection()
        first = prepared_target("first", failing)
        second = prepared_target("second", healthy)
        last = prepared_target("last", FakeConnection(KeyboardInterrupt()))
        prepared = prepared_fleet(first, blocked_target("offline"), second, last)
        events: list[fleet.FleetProgress] = []
        with self.assertRaises(KeyboardInterrupt):
            events.extend(fleet.apply_fleet(prepared))
        self.assertEqual(
            [(type(event), event.target) for event in events],
            [
                (fleet.AttemptStarted, first.target_definition),
                (fleet.FailedTarget, first.target_definition),
                (fleet.AttemptStarted, second.target_definition),
                (fleet.AppliedTarget, second.target_definition),
                (fleet.AttemptStarted, last.target_definition),
            ],
        )
        self.assertIs(failing.submitted, first.plan)
        self.assertIs(healthy.submitted, second.plan)

    def test_deferred_signal_commits_the_current_target_and_stops_dispatch(
        self,
    ) -> None:
        first, last = FakeConnection(), FakeConnection()
        prepared = prepared_fleet(
            prepared_target("one", first),
            blocked_target("offline"),
            prepared_target("two", last),
        )
        outcome = deployment.ApplyOutcome(interrupted=contract.Interruption.SIGTERM)
        with unittest.mock.patch.object(first, "apply", return_value=outcome):
            events = list(fleet.apply_fleet(prepared))
        self.assertIsNone(last.submitted)
        self.assertEqual(
            tuple(type(event) for event in events),
            (fleet.AttemptStarted, fleet.AppliedTarget),
        )
