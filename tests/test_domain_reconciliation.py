"""Decisions visible at the account plan boundary."""

import dataclasses
import json
import unittest

from dotfleet import contract
from dotfleet.contract import accounts, filesystem
from dotfleet.domain import (
    deployment,
    observation,
    ownership,
    policy,
    source,
    transition,
)
from tests.reconciliation_fixture import (
    MODE,
    PATH,
    enrollment,
    ledger,
    observed,
    prepare,
    reconcile,
    resource,
    resource_set,
)

EMPTY = ownership.OwnershipLedger.empty(enrollment())
FILE = contract.ResourceKind.WHOLE_FILE
KEEP = policy.ContentChoice.INSTALLED
USE = policy.ContentChoice.SOURCE


class WholeFileTests(unittest.TestCase):
    def test_history_decides_when_git_and_disk_differ(self) -> None:
        # The same Git declaration and local value mean different things
        # depending on the earlier pair of decisions, independent of revision.
        desired = resource_set(source.WholeFileResource(PATH, b"60", MODE))
        disk = observed(filesystem.FileContent(b"30"))
        old = filesystem.FileContent(b"15")
        local = filesystem.FileContent(b"30")
        declared = filesystem.FileContent(b"60")
        for history, expected in (
            (EMPTY, transition.ConflictReason.NEW_TO_SOURCE),
            (ledger(local, local, FILE), "write"),
            (ledger(declared, local, FILE), "clean"),
            (ledger(declared, declared, FILE), transition.ConflictReason.LOCAL_EDIT),
            (ledger(declared, old, FILE), transition.ConflictReason.LOCAL_EDIT),
            (ledger(old, local, FILE), transition.ConflictReason.SOURCE_CHANGED),
        ):
            with self.subTest(history=history, expected=expected):
                plan = prepare(desired, disk, history)
                if expected == "clean":
                    self.assertIsInstance(
                        plan.reconciliation, transition.CleanReconciliation
                    )
                elif expected == "write":
                    (operation,) = plan.deployment_request().filesystem_operations
                    assert isinstance(operation, transition.WriteFile)
                    self.assertEqual(operation.content, b"60")
                else:
                    blocked = plan.reconciliation
                    assert isinstance(blocked, transition.BlockedReconciliation)
                    self.assertEqual(blocked.conflicts[0].reason, expected)
                    with self.assertRaises(ValueError):
                        plan.deployment_request()

    def test_matching_existing_file_is_adopted_and_can_be_removed(self) -> None:
        file = filesystem.FileContent(b"old")
        desired = resource_set(source.WholeFileResource(PATH, file.content, MODE))
        adopted = prepare(desired, observed(file), EMPTY).deployment_request()
        self.assertFalse(adopted.filesystem_operations)
        history = adopted.next_ownership_ledger
        self.assertIsInstance(
            reconcile(desired, observed(file), history), transition.CleanReconciliation
        )
        withdrawal = prepare(
            resource_set(), observed(file), history
        ).deployment_request()
        self.assertIsInstance(
            withdrawal.filesystem_operations[0], transition.RemoveResource
        )
        self.assertEqual(withdrawal.next_ownership_ledger, EMPTY)

    def test_deletion_requires_a_decision_even_when_only_disk_changed(self) -> None:
        old = filesystem.FileContent(b"old")
        previous = ledger(old, old, FILE)
        disk = observed(filesystem.MissingContent())
        desired = resource_set(source.WholeFileResource(PATH, old.content, MODE))
        self.assertIsInstance(
            reconcile(desired, disk, previous), transition.BlockedReconciliation
        )
        kept = prepare(desired, disk, previous, KEEP).deployment_request()
        self.assertFalse(kept.filesystem_operations)
        history = kept.next_ownership_ledger
        self.assertIsInstance(
            reconcile(desired, disk, history), transition.CleanReconciliation
        )
        changed = resource_set(source.WholeFileResource(PATH, b"new", MODE))
        self.assertIsInstance(
            reconcile(changed, disk, history), transition.BlockedReconciliation
        )
        repaired = prepare(desired, disk, history, USE).deployment_request()
        self.assertEqual(
            repaired.filesystem_operations[0].action, transition.FilesystemAction.CREATE
        )
        self.assertEqual(repaired.next_ownership_ledger, previous)

    def test_whole_file_keep_stops_an_ordinary_update_including_mode(self) -> None:
        old = filesystem.FileContent(b"old")
        previous = ledger(old, old, FILE)
        update = source.WholeFileResource(PATH, b"new", filesystem.FileMode(0o400))
        desired = resource_set(update)
        disk = observed(old)
        ordinary = prepare(desired, disk, previous).deployment_request()
        (write,) = ordinary.filesystem_operations
        assert isinstance(write, transition.WriteFile)
        self.assertEqual((write.content, write.mode), (update.content, update.mode))
        kept = prepare(desired, disk, previous, KEEP).deployment_request()
        self.assertFalse(kept.filesystem_operations)
        history = kept.next_ownership_ledger
        self.assertIsInstance(
            reconcile(desired, disk, history), transition.CleanReconciliation
        )
        changed = resource_set(dataclasses.replace(update, content=b"third"))
        self.assertIsInstance(
            reconcile(changed, disk, history), transition.BlockedReconciliation
        )
        self.assertEqual(
            prepare(desired, disk, history, USE)
            .deployment_request()
            .filesystem_operations,
            (write,),
        )

    def test_widening_permissions_requires_a_choice(self) -> None:
        item = filesystem.FileContent(b"same")
        for history in (EMPTY, ledger(item, item, FILE)):
            with self.subTest(history=history):
                wider = filesystem.FileMode(0o644)
                desired = resource_set(
                    source.WholeFileResource(PATH, item.content, wider)
                )
                blocked = reconcile(desired, observed(item), history)
                assert isinstance(blocked, transition.BlockedReconciliation)
                self.assertEqual(
                    blocked.conflicts[0].reason,
                    transition.ConflictReason.FILE_PERMISSIONS,
                )
                change = prepare(desired, observed(item), history, USE)
                (operation,) = change.deployment_request().filesystem_operations
                assert isinstance(operation, transition.SetFileMode)
                self.assertEqual(operation.mode, wider)

    def test_initial_adoption_may_tighten_only_read_and_write_access(self) -> None:
        current = filesystem.FileContent(b"same")
        desired = resource_set(source.WholeFileResource(PATH, current.content, MODE))
        result = prepare(desired, observed(current, filesystem.FileMode(0o640)), EMPTY)
        self.assertIsInstance(
            result.deployment_request().filesystem_operations[0], transition.SetFileMode
        )
        for installed in (0o700, 0o1600):
            with self.subTest(mode=oct(installed)):
                result = reconcile(
                    desired,
                    observed(current, filesystem.ObservedMode(installed)),
                    EMPTY,
                )
                self.assertIsInstance(result, transition.BlockedReconciliation)

    def test_managed_script_requires_approval_before_losing_execute_access(
        self,
    ) -> None:
        installed = filesystem.FileContent(b"script")
        mode = filesystem.FileMode(0o755)
        history = ledger(installed, installed, FILE, file_mode=mode)
        desired = resource_set(
            source.WholeFileResource(
                PATH, installed.content, filesystem.FileMode(0o600)
            )
        )
        account = observed(installed, mode)
        self.assertIsInstance(
            reconcile(desired, account, history), transition.BlockedReconciliation
        )
        (change,) = (
            prepare(desired, account, history, USE)
            .deployment_request()
            .filesystem_operations
        )
        self.assertIsInstance(change, transition.SetFileMode)

    def test_wider_access_requires_approval_on_an_update_and_applies_on_recreation(
        self,
    ) -> None:
        old = filesystem.FileContent(b"old")
        history = ledger(old, old, FILE)
        update = source.WholeFileResource(PATH, b"new", filesystem.FileMode(0o755))
        desired = resource_set(update)
        self.assertIsInstance(
            reconcile(desired, observed(old), history), transition.BlockedReconciliation
        )
        for installed in (old, filesystem.MissingContent()):
            with self.subTest(installed=installed):
                applied = prepare(desired, observed(installed), history, USE)
                (write,) = applied.deployment_request().filesystem_operations
                assert isinstance(write, transition.WriteFile)
                self.assertEqual(
                    (write.content, write.mode), (update.content, update.mode)
                )

    def test_matching_the_kept_mode_settles_the_exception(self) -> None:
        item = filesystem.FileContent(b"same")
        shared = filesystem.FileMode(0o644)
        disk = observed(item, MODE)
        explicit = source.WholeFileResource(PATH, item.content, shared)
        kept = prepare(resource_set(explicit), disk, EMPTY, KEEP).deployment_request()
        accepted = kept.next_ownership_ledger
        self.assertIsInstance(
            reconcile(resource_set(explicit), disk, accepted),
            transition.CleanReconciliation,
        )
        proposed = resource_set(dataclasses.replace(explicit, mode=MODE))
        match = prepare(proposed, disk, accepted).deployment_request()
        self.assertFalse(match.filesystem_operations)
        self.assertEqual(match.next_ownership_ledger, ledger(item, item, FILE))

    def test_new_local_mode_change_stops_update_and_removal(self) -> None:
        contents = filesystem.FileContent(b"script")
        executable = filesystem.FileMode(0o700)
        history = ledger(contents, contents, FILE, file_mode=executable)
        disk = observed(contents, MODE)
        script = source.WholeFileResource(PATH, contents.content, executable)
        for desired in (
            resource_set(script),
            resource_set(dataclasses.replace(script, content=b"edited")),
            resource_set(),
        ):
            with self.subTest(desired=desired):
                self.assertIsInstance(
                    reconcile(desired, disk, history), transition.BlockedReconciliation
                )
                self.assertFalse(
                    prepare(desired, disk, history, KEEP)
                    .deployment_request()
                    .filesystem_operations
                )
        repair = prepare(resource_set(script), disk, history, USE).deployment_request()
        (operation,) = repair.filesystem_operations
        assert isinstance(operation, transition.SetFileMode)
        self.assertEqual(operation.mode, executable)

    def test_withdraw_an_exception_in_place_unless_explicitly_removed(self) -> None:
        original = filesystem.FileContent(b"source")
        installed = filesystem.FileContent(b"local")
        history = ledger(original, installed, FILE)
        withdrawn = resource_set()
        disk = observed(installed)
        ordinary = prepare(withdrawn, disk, history).deployment_request()
        self.assertFalse(ordinary.filesystem_operations)
        self.assertEqual(ordinary.next_ownership_ledger, EMPTY)
        explicit = prepare(withdrawn, disk, history, USE).deployment_request()
        self.assertIsInstance(
            explicit.filesystem_operations[0], transition.RemoveResource
        )
        changed = observed(filesystem.FileContent(b"another edit"))
        result = reconcile(withdrawn, changed, history)
        assert isinstance(result, transition.BlockedReconciliation)
        self.assertEqual(
            result.conflicts[0].reason,
            transition.ConflictReason.LOCAL_EDIT_ON_WITHDRAWAL,
        )


class AccountPlanTests(unittest.TestCase):
    def test_kind_changes_always_require_withdrawal(self) -> None:
        item = filesystem.FileContent(b'{"source":1}')
        shared = resource(item.content)
        whole = source.WholeFileResource(PATH, item.content, MODE)
        link = source.SymbolicLinkResource(
            PATH, filesystem.RelativeLinkTarget("config")
        )
        for prior, replacement in (
            (FILE, shared),
            (contract.ResourceKind.JSON, whole),
            (FILE, link),
            (contract.ResourceKind.JSON, link),
        ):
            history = ledger(item, item, prior)
            for installed in (item, filesystem.MissingContent()):
                for choice in (None, KEEP, USE):
                    with self.subTest(kind=prior, new=replacement, choice=choice):
                        result = reconcile(
                            resource_set(replacement),
                            observed(installed),
                            history,
                            choice,
                        )
                        assert isinstance(result, transition.BlockedReconciliation)
                        (conflict,) = result.conflicts
                        self.assertEqual(
                            conflict.reason, transition.ConflictReason.OWNERSHIP_SCOPE
                        )
                        self.assertIsInstance(
                            conflict.resolution, transition.NoResolution
                        )

    def test_a_conflict_holds_independent_writes_and_adoptions(self) -> None:
        new = source.WholeFileResource(
            filesystem.DestinationPath(".bashrc"), b"shell", MODE
        )
        other = filesystem.ObservedResource(
            new.destination, filesystem.MissingContent()
        )
        disk = observed(filesystem.FileContent(b'{"source":2}'))
        state = dataclasses.replace(disk, resources=(other, *disk.resources))
        blocked = prepare(resource_set(new, resource()), state, EMPTY)
        result = blocked.reconciliation
        assert isinstance(result, transition.BlockedReconciliation)
        self.assertEqual(result.held_operations[0].destination, new.destination)
        self.assertTrue(all(row.admitted is None for row in blocked.resources))
        with self.assertRaises(ValueError):
            blocked.deployment_request()

    def test_only_explicit_keeps_and_releases_are_recorded_before_writes(self) -> None:
        old = filesystem.FileContent(b'{"app":{"drop":1,"change":2},"keep":3}')
        history = ledger(old, old)
        present = filesystem.FileContent(
            b'{"app":{"drop":1,"change":2,"new":7,"match":5},"keep":4,"local":6}'
        )
        desired = resource_set(
            resource(b'{"app":{"change":9,"new":8,"match":5},"keep":3}')
        )
        choices = policy.ResolutionPolicy.parse(
            keep_installed=(
                f"{PATH}#/app/drop",
                f"{PATH}#/app/new",
                f"{PATH}#/app/match",
                f"{PATH}#/keep",
            )
        )
        first = deployment.TargetPlan(
            desired,
            observation.TargetInspection(observed(present), history),
            choices,
        ).deployment_request()
        expected = ledger(
            filesystem.FileContent(b'{"app":{"change":2,"new":8},"keep":3}'),
            filesystem.FileContent(b'{"app":{"change":2,"new":7},"keep":4}'),
        )
        self.assertEqual(first.kept_ledger, expected)
        (write,) = first.filesystem_operations
        assert isinstance(write, transition.WriteFile)
        self.assertEqual(
            json.loads(write.content),
            {
                "app": {"drop": 1, "change": 9, "new": 7, "match": 5},
                "keep": 4,
                "local": 6,
            },
        )
        # The update and the matching sibling are recorded only after the write.
        before_write = prepare(desired, observed(present), expected)
        self.assertEqual(
            before_write.deployment_request().filesystem_operations, (write,)
        )
        after_write = prepare(
            desired,
            observed(filesystem.FileContent(write.content)),
            expected,
        )
        final = after_write.deployment_request()
        self.assertFalse(final.filesystem_operations)
        self.assertEqual(final.next_ownership_ledger, first.next_ownership_ledger)
        self.assertIsNone(final.kept_ledger)

    def test_keep_in_a_returned_document_survives_an_interrupted_update(self) -> None:
        previous = ledger(
            filesystem.FileContent(b'{"x":1}'), filesystem.MissingContent()
        )
        desired = resource_set(resource(b'{"x":1,"y":3}'))
        disk = observed(filesystem.FileContent(b'{"x":2,"private":42}'))
        change = deployment.TargetPlan(
            desired,
            observation.TargetInspection(disk, previous),
            policy.ResolutionPolicy.parse(keep_installed=(f"{PATH}#/x",)),
        ).deployment_request()
        (write,) = change.filesystem_operations
        assert isinstance(write, transition.WriteFile)
        self.assertEqual(json.loads(write.content), {"x": 2, "y": 3, "private": 42})
        retry = prepare(
            desired,
            observed(filesystem.FileContent(write.content)),
            change.kept_ledger or previous,
        )
        self.assertEqual(retry.deployment_request().filesystem_operations, ())

    def test_keeping_a_blocking_parent_survives_an_interrupted_sibling_update(
        self,
    ) -> None:
        old = filesystem.FileContent(b'{"ui":{"editor":{"name":"vim"},"zoom":1}}')
        disk = observed(filesystem.FileContent(b'{"ui":{"editor":null,"zoom":1}}'))
        desired = resource_set(resource(b'{"ui":{"editor":{"name":"vi"},"zoom":2}}'))
        change = deployment.TargetPlan(
            desired,
            observation.TargetInspection(disk, ledger(old, old)),
            policy.ResolutionPolicy.parse(keep_installed=(f"{PATH}#/ui/editor",)),
        ).deployment_request()
        (write,) = change.filesystem_operations
        assert isinstance(write, transition.WriteFile)
        self.assertEqual(json.loads(write.content), {"ui": {"editor": None, "zoom": 2}})
        assert change.kept_ledger is not None
        retry = prepare(desired, disk, change.kept_ledger)
        self.assertEqual(retry.deployment_request().filesystem_operations, (write,))
        released = prepare(
            resource_set(),
            observed(filesystem.FileContent(write.content)),
            change.next_ownership_ledger,
        ).deployment_request()
        (remove,) = released.filesystem_operations
        assert isinstance(remove, transition.WriteFile)
        self.assertEqual(json.loads(remove.content), {"ui": {"editor": None}})
        self.assertEqual(released.next_ownership_ledger.entries, ())

    def test_interrupted_choices_under_a_kept_scalar_do_not_accept_missing_siblings(
        self,
    ) -> None:
        previous = ledger(
            filesystem.FileContent(
                b'{"ui":{"theme":1,"zoom":2,"old":3},"retired":{"key":4}}'
            ),
            filesystem.FileContent(b'{"ui":1,"retired":2}'),
        )
        disk = observed(filesystem.FileContent(b'{"ui":{"old":3},"retired":{"key":4}}'))
        desired = resource_set(resource(b'{"ui":{"theme":1,"zoom":2}}'))
        choices = policy.ResolutionPolicy.parse(
            keep_installed=(
                f"{PATH}#/ui/theme",
                f"{PATH}#/ui/old",
                f"{PATH}#/retired/key",
            ),
            use_source=(f"{PATH}#/ui/zoom",),
        )
        change = deployment.TargetPlan(
            desired, observation.TargetInspection(disk, previous), choices
        ).deployment_request()
        # Stop before writing zoom. Released keys stay released even
        # when a fresh plan must ask about the children of a kept scalar.
        interrupted = change.kept_ledger or previous
        retry = reconcile(desired, disk, interrupted)
        assert isinstance(retry, transition.BlockedReconciliation)
        paths = {str(path) for path in retry.conflicts[0].paths}
        self.assertIn("#/ui/zoom", paths)
        self.assertLessEqual(paths, {"#/ui/theme", "#/ui/zoom"})

    def test_interruption_does_not_split_a_previous_atomic_decision(self) -> None:
        old = filesystem.FileContent(b'{"ui":1,"x":{"a":1}}')
        disk = observed(filesystem.FileContent(b'{"ui":{"local":7},"x":{"a":1}}'))
        desired = resource_set(
            resource(b'{"ui":{"theme":1,"zoom":2},"x":{"a":{"z":1}}}')
        )
        choices = policy.ResolutionPolicy.parse(
            keep_installed=(f"{PATH}#/ui/theme", f"{PATH}#/x/a"),
            use_source=(f"{PATH}#/ui/zoom",),
        )
        for accepted in (b'{"ui":1,"x":1}', b'{"x":1}', b'{"ui":{"local":7},"x":1}'):
            with self.subTest(accepted=accepted):
                previous = ledger(old, filesystem.FileContent(accepted))
                change = deployment.TargetPlan(
                    desired, observation.TargetInspection(disk, previous), choices
                ).deployment_request()
                interrupted = change.kept_ledger or previous
                retry = reconcile(desired, disk, interrupted)
                assert isinstance(retry, transition.BlockedReconciliation)
                self.assertEqual(
                    {str(path) for path in retry.conflicts[0].paths},
                    {"#/ui/theme", "#/ui/zoom", "#/x/a"},
                )
                repeated = deployment.TargetPlan(
                    desired, observation.TargetInspection(disk, interrupted), choices
                ).deployment_request()
                self.assertEqual(
                    repeated.filesystem_operations, change.filesystem_operations
                )

    def test_releasing_last_key_still_detects_a_missing_managed_document(self) -> None:
        old = filesystem.FileContent(b'{"old":1}')
        desired = resource_set(resource(b'{"new":2}'))
        change = deployment.TargetPlan(
            desired,
            observation.TargetInspection(observed(old), ledger(old, old)),
            policy.ResolutionPolicy.parse(keep_installed=(f"{PATH}#/old",)),
        ).deployment_request()
        assert change.kept_ledger is not None
        retry = reconcile(
            desired, observed(filesystem.MissingContent()), change.kept_ledger
        )
        assert isinstance(retry, transition.BlockedReconciliation)
        self.assertEqual(
            retry.conflicts[0].reason, transition.ConflictReason.LOCAL_EDIT
        )

    def test_transition_cannot_record_content_it_does_not_install(self) -> None:
        installed = filesystem.FileContent(b"old")
        previous = ledger(installed, installed, FILE)
        desired = source.WholeFileResource(PATH, b"new", MODE)
        plan = prepare(resource_set(desired), observed(installed), previous)
        change = plan.deployment_request()
        (resource_change,) = change.resources
        with self.assertRaisesRegex(ValueError, "accepted result"):
            dataclasses.replace(
                change,
                resources=(dataclasses.replace(resource_change, operation=None),),
            )

    def _plan(self) -> deployment.TargetPlan:
        return prepare(
            resource_set(resource()), observed(filesystem.MissingContent()), EMPTY
        )

    def test_plan_rejects_mismatched_accounts_platforms_and_inspections(self) -> None:
        plan = self._plan()
        desired = plan.desired_resource_set
        definition = desired.target_definition
        other_id = contract.TargetIdentity.generate()
        for invalid in (
            dataclasses.replace(
                desired,
                target_definition=dataclasses.replace(
                    definition, target_identity=other_id
                ),
            ),
            dataclasses.replace(
                desired, operating_system=accounts.OperatingSystem.DARWIN
            ),
        ):
            with self.subTest(desired=invalid), self.assertRaises(ValueError):
                deployment.TargetPlan(invalid, plan.inspection)
        with self.assertRaises(ValueError):
            dataclasses.replace(
                plan.inspection,
                ownership_ledger=dataclasses.replace(
                    plan.inspection.ownership_ledger,
                    enrollment=dataclasses.replace(
                        plan.inspection.ownership_ledger.enrollment,
                        target_identity=other_id,
                    ),
                ),
            )
        with self.assertRaises(ValueError):
            dataclasses.replace(
                plan,
                inspection=dataclasses.replace(
                    plan.inspection,
                    target_observation=dataclasses.replace(
                        plan.inspection.target_observation, resources=()
                    ),
                ),
            )
        extra = dataclasses.replace(
            plan.inspection.target_observation,
            resources=tuple(
                sorted(
                    (
                        *plan.inspection.target_observation.resources,
                        filesystem.ObservedResource(
                            filesystem.DestinationPath("extra"),
                            filesystem.MissingContent(),
                        ),
                    ),
                    key=lambda item: item.destination,
                )
            ),
        )
        self.assertEqual(
            {
                row.state.destination
                for row in dataclasses.replace(
                    plan,
                    inspection=dataclasses.replace(
                        plan.inspection, target_observation=extra
                    ),
                ).resources
            },
            {PATH},
        )
