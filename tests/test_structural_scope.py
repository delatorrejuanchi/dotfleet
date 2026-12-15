"""Source shape changes must respect the accepted document's ownership scope."""

import collections.abc
import dataclasses
import json
import os
import unittest

import tomlkit

from dotfleet import contract
from dotfleet.contract import filesystem
from dotfleet.domain import (
    deployment,
    key_path,
    observation,
    policy,
    source,
    structured,
    transition,
)
from dotfleet.domain.resolution import DisputedKey, StructuredResolution, Unresolved
from tests import reconciliation_fixture, target_fixture

KINDS = (
    contract.ResourceKind.JSON,
    contract.ResourceKind.TOML,
)


def _encode(
    kind: contract.ResourceKind, value: collections.abc.Mapping[str, object]
) -> bytes:
    if kind is contract.ResourceKind.JSON:
        return (json.dumps(value) + "\n").encode()
    return tomlkit.dumps(dict(value)).encode()


def _decode(kind: contract.ResourceKind, content: bytes) -> dict[str, object]:
    if kind is contract.ResourceKind.JSON:
        return json.loads(content)
    return tomlkit.parse(content.decode()).unwrap()


def _resource(
    kind: contract.ResourceKind, value: collections.abc.Mapping[str, object]
) -> source.DocumentResource:
    content = _encode(kind, value)
    return source.DocumentResource(
        reconciliation_fixture.PATH,
        structured.Document(kind, content),
        reconciliation_fixture.MODE,
    )


def _reconcile(
    kind: contract.ResourceKind,
    previous_source: collections.abc.Mapping[str, object],
    accepted: collections.abc.Mapping[str, object],
    desired: collections.abc.Mapping[str, object],
    observed: collections.abc.Mapping[str, object],
    choice: policy.ContentChoice | None = None,
) -> transition.ReconciliationResult:
    inspection = observation.TargetInspection(
        reconciliation_fixture.observed(
            filesystem.FileContent(_encode(kind, observed))
        ),
        reconciliation_fixture.ledger(
            filesystem.FileContent(_encode(kind, previous_source)),
            filesystem.FileContent(_encode(kind, accepted)),
            kind,
        ),
    )
    return deployment.TargetPlan(
        reconciliation_fixture.resource_set(_resource(kind, desired)),
        inspection,
        reconciliation_fixture.policy_for(choice, path=("section",)),
    ).reconciliation


class StructuralScopeTests(unittest.TestCase):
    def test_undeclared_keys_are_protected_across_shapes_and_choices(
        self,
    ) -> None:
        old = {"section": {"owned": 1}}
        installed = {"section": {"owned": 1, "local": 2}}
        cases = [
            ("scalar replacement", old, installed, {"section": 3}, installed, None),
            ("array replacement", old, installed, {"section": [3]}, installed, None),
            (
                "a scalar in place of a presence-only descendant",
                {"section": {"editor": {}}},
                {"section": {"editor": {}}},
                {"section": False},
                {"section": {"editor": "local"}},
                policy.ContentChoice.SOURCE,
            ),
            (
                "four independent inputs",
                {"section": {"owned": {"source": 1}}},
                {"section": {"owned": {"source": 2, "local": 3}}},
                {"section": 6},
                {"section": {"owned": {"source": 4, "local": 5}}},
                None,
            ),
            (
                "a local scalar at an intermediate path",
                {"section": {"editor": {"name": "vim"}}},
                {"section": {"editor": {"name": "vim"}}},
                {"section": False},
                {"section": {"editor": "local"}},
                policy.ContentChoice.SOURCE,
            ),
            (
                "a local empty table at an intermediate path",
                {"section": {"editor": {"name": "vim"}}},
                {"section": {"editor": {}}},
                {"section": False},
                {"section": {"editor": {}}},
                policy.ContentChoice.SOURCE,
            ),
            (
                "empty owned map",
                {"section": {}},
                {"section": {"local": 2}},
                {"section": 3},
                {"section": {"local": 2}},
                None,
            ),
            (
                "empty local key",
                old,
                {"section": {"owned": 1, "": 2}},
                {"section": 3},
                {"section": {"owned": 1, "": 2}},
                None,
            ),
        ]
        empty = {"section": {}}
        scalar = {"section": 5}
        private = {"section": {"private": 1}}
        for choice in (None, *policy.ContentChoice):
            cases.extend(
                (
                    ("each content choice", old, old, scalar, installed, choice),
                    ("new children", {}, {}, old, {"section": [1]}, choice),
                    ("blocked withdrawal", old, old, {}, scalar, choice),
                    ("presence only", empty, empty, empty, scalar, choice),
                    ("restored after absence", empty, {}, {}, private, choice),
                    ("restored after scalar", empty, scalar, {}, private, choice),
                )
            )
        for kind in KINDS:
            for label, previous, accepted, desired, current, choice in cases:
                with self.subTest(kind=kind, case=label, choice=choice):
                    result = _reconcile(
                        kind, previous, accepted, desired, current, choice
                    )
                    if choice is policy.ContentChoice.INSTALLED:
                        assert isinstance(result, transition.ApplicableReconciliation)
                        self.assertEqual(result.transition.filesystem_operations, ())
                    else:
                        assert isinstance(result, transition.BlockedReconciliation)
                        self.assertEqual(
                            result.conflicts[0].reason,
                            transition.ConflictReason.OWNERSHIP_SCOPE,
                        )
                        assert isinstance(
                            result.conflicts[0].resolution,
                            StructuredResolution,
                        )
                        self.assertEqual(
                            result.conflicts[0].resolution.paths,
                            (key_path.KeyPath(("section",)),),
                        )
                        self.assertEqual(
                            result.conflicts[0]
                            .resolution.scope_changes[0]
                            .unmanaged_key_count,
                            1,
                        )
        result = _reconcile(
            contract.ResourceKind.JSON,
            {},
            {},
            {"section": 1},
            {"section": {"private": "app data"}},
            policy.ContentChoice.SOURCE,
        )
        assert isinstance(result, transition.BlockedReconciliation)
        self.assertEqual(
            result.conflicts[0].reason, transition.ConflictReason.OWNERSHIP_SCOPE
        )
        assert isinstance(result.conflicts[0].resolution, StructuredResolution)
        self.assertEqual(
            result.conflicts[0].resolution.paths, (key_path.KeyPath(("section",)),)
        )
        self.assertEqual(
            result.conflicts[0].resolution.scope_changes[0].unmanaged_key_count, 1
        )

    def test_kept_scalar_remains_an_exception_until_either_side_changes(self) -> None:
        before = {"section": 1}
        declared = {"section": {"owned": 1}}
        for kind in KINDS:
            with self.subTest(kind=kind):
                keep = _reconcile(
                    kind,
                    before,
                    before,
                    declared,
                    before,
                    policy.ContentChoice.INSTALLED,
                )
                assert isinstance(keep, transition.ApplicableReconciliation)
                self.assertFalse(keep.transition.filesystem_operations)
                current = reconciliation_fixture.observed(
                    filesystem.FileContent(_encode(kind, before))
                )
                history = keep.transition.next_ownership_ledger
                same = reconciliation_fixture.resource_set(_resource(kind, declared))
                self.assertIsInstance(
                    reconciliation_fixture.reconcile(same, current, history),
                    transition.CleanReconciliation,
                )
                # Deleting the scalar is a fresh edit, even when private keys
                # create the table that the scalar previously hid.
                for edited in ({}, {"section": {"local": 7}}):
                    actual = reconciliation_fixture.observed(
                        filesystem.FileContent(_encode(kind, edited))
                    )
                    review = reconciliation_fixture.reconcile(same, actual, history)
                    assert isinstance(review, transition.BlockedReconciliation)
                    self.assertEqual(
                        review.conflicts[0].paths,
                        (key_path.KeyPath(("section", "owned")),),
                    )
                more = {"section": {"owned": 1, "new": 2}}
                changed = reconciliation_fixture.resource_set(_resource(kind, more))
                blocked = reconciliation_fixture.reconcile(changed, current, history)
                assert isinstance(blocked, transition.BlockedReconciliation)
                self.assertEqual(
                    blocked.conflicts[0].paths, (key_path.KeyPath(("section",)),)
                )
                # Once a mapping reappears, its private children stay outside scope.
                local = {"section": {"owned": 1, "local": 7}}
                actual = reconciliation_fixture.observed(
                    filesystem.FileContent(_encode(kind, local))
                )
                result = reconciliation_fixture.prepare(changed, actual, history)
                (operation,) = result.deployment_request().filesystem_operations
                assert isinstance(operation, transition.WriteFile)
                self.assertEqual(
                    _decode(kind, operation.content),
                    {"section": {"owned": 1, "new": 2, "local": 7}},
                )

    def test_a_missing_key_needs_review_when_git_changes_its_shape(self) -> None:
        for kind in KINDS:
            nested = {"section": {"a": 2}}
            for before, accepted, after in (
                ({"section": 1}, {"section": 1}, nested),
                ({"section": {}}, {"section": {}}, nested),
                (nested, {}, {"section": {}}),
            ):
                with self.subTest(kind=kind, before=before, after=after):
                    result = _reconcile(kind, before, accepted, after, {})
                    assert isinstance(result, transition.BlockedReconciliation)
                    self.assertEqual(
                        result.conflicts[0].paths, (key_path.KeyPath(("section",)),)
                    )

    def test_concurrent_expansion_reviews_only_new_values_that_differ(self) -> None:
        previous = {"section": 1}
        desired = {"section": {"owned": 2, "same": 3}}
        for kind in KINDS:
            for local in ({}, {"local": 7, "same": 3}):
                with self.subTest(kind=kind, local=local):
                    result = _reconcile(
                        kind, previous, previous, desired, {"section": local}
                    )
                    assert isinstance(result, transition.BlockedReconciliation)
                    self.assertEqual(
                        {path.segments[-1] for path in result.conflicts[0].paths},
                        desired["section"].keys() - local.keys(),
                    )

    def test_collapsing_a_table_compares_the_previously_accepted_projection(
        self,
    ) -> None:
        before = {"section": {"owned": 1}}
        empty = {"section": {}}
        for kind in KINDS:
            with self.subTest(kind=kind):
                result = _reconcile(kind, before, empty, {"section": 2}, empty)
                assert isinstance(result, transition.BlockedReconciliation)
                issue = result.conflicts[0].resolution
                assert isinstance(issue, StructuredResolution)
                (key,) = issue.items
                assert isinstance(key, DisputedKey)
                self.assertEqual(key.reason, Unresolved.SOURCE_CHANGED)

    def test_withdrawing_an_empty_declaration_never_takes_private_children(
        self,
    ) -> None:
        previous = {"section": {}}
        installed = {"section": {"private": "app"}}
        for kind in KINDS:
            blocked = _reconcile(
                kind, previous, installed, {}, installed, policy.ContentChoice.SOURCE
            )
            assert isinstance(blocked, transition.BlockedReconciliation)
            (conflict,) = blocked.conflicts
            self.assertEqual(conflict.reason, transition.ConflictReason.OWNERSHIP_SCOPE)
            self.assertEqual(conflict.paths, (key_path.KeyPath(("section",)),))
            for choice in (None, policy.ContentChoice.INSTALLED):
                with self.subTest(kind=kind, choice=choice):
                    result = _reconcile(
                        kind, previous, installed, {}, installed, choice
                    )
                    assert isinstance(result, transition.ApplicableReconciliation)
                    self.assertFalse(result.transition.filesystem_operations)
                    history = result.transition.next_ownership_ledger.entries[0]
                    self.assertEqual(history.declared, {})

    def test_restored_empty_table_needs_review_after_accepting_a_scalar(self) -> None:
        for kind in KINDS:
            with self.subTest(kind=kind):
                declared = {"section": {}}
                accepted = {"section": True}
                withdrawal = _reconcile(kind, declared, accepted, {}, declared)
                assert isinstance(withdrawal, transition.BlockedReconciliation)
                self.assertEqual(
                    withdrawal.conflicts[0].paths, (key_path.KeyPath(("section",)),)
                )
                remove = _reconcile(
                    kind, declared, accepted, {}, declared, policy.ContentChoice.SOURCE
                )
                assert isinstance(remove, transition.ApplicableReconciliation)
                (write,) = remove.transition.filesystem_operations
                assert isinstance(write, transition.WriteFile)
                self.assertEqual(_decode(kind, write.content), {})

    def test_private_children_can_come_and_go_after_keeping_a_key_absent(
        self,
    ) -> None:
        declared = {"editor": {"theme": "dark"}}
        private = {"editor": {"local": 1}}
        for kind in KINDS:
            for earlier, installed in (({}, private), (private, {})):
                with self.subTest(kind=kind, installed=installed):
                    result = _reconcile(kind, declared, earlier, declared, installed)
                    self.assertIsInstance(result, transition.CleanReconciliation)

    def test_reappearing_children_after_kept_absence_block_withdrawal(self) -> None:
        result = _reconcile(
            contract.ResourceKind.JSON,
            {"section": {"owned": 1}},
            {},
            {},
            {"section": {"owned": 9, "other": 2}},
        )
        assert isinstance(result, transition.BlockedReconciliation)
        assert isinstance(result.conflicts[0].resolution, StructuredResolution)
        self.assertEqual(
            result.conflicts[0].resolution.paths,
            (key_path.KeyPath(("section", "owned")),),
        )

    def test_convergence_settles_a_preference_before_a_later_source_change(
        self,
    ) -> None:
        kind = contract.ResourceKind.JSON
        current = {"owned": 1, "local": 5}
        restored = _reconcile(kind, {"owned": 1}, {"owned": 9}, {"owned": 1}, current)
        assert isinstance(restored, transition.ApplicableReconciliation)
        self.assertEqual(restored.transition.filesystem_operations, ())
        changed = reconciliation_fixture.reconcile(
            reconciliation_fixture.resource_set(_resource(kind, {"owned": 2})),
            reconciliation_fixture.observed(
                filesystem.FileContent(_encode(kind, current))
            ),
            restored.transition.next_ownership_ledger,
        )
        assert isinstance(changed, transition.ApplicableReconciliation)
        (op,) = changed.transition.filesystem_operations
        assert isinstance(op, transition.WriteFile)
        self.assertEqual(_decode(kind, op.content), {"owned": 2, "local": 5})

    def test_keeping_a_foreign_mapping_never_claims_or_removes_its_values(self) -> None:
        kind = contract.ResourceKind.JSON
        source_value = {"section": 1}
        current = {"section": {"private": "app data"}}
        result = _reconcile(
            kind, {}, {}, source_value, current, policy.ContentChoice.INSTALLED
        )
        assert isinstance(result, transition.ApplicableReconciliation)
        history = result.transition.next_ownership_ledger
        entry = history.entries[0]
        self.assertEqual(entry.accepted, {"section": {}})
        device = reconciliation_fixture.observed(
            filesystem.FileContent(b'{"section":{"app":123}}')
        )
        self.assertIsInstance(
            reconciliation_fixture.reconcile(
                reconciliation_fixture.resource_set(_resource(kind, source_value)),
                device,
                history,
            ),
            transition.CleanReconciliation,
        )
        withdrew = reconciliation_fixture.reconcile(
            reconciliation_fixture.resource_set(), device, history
        )
        assert isinstance(withdrew, transition.ApplicableReconciliation)
        self.assertEqual(withdrew.transition.filesystem_operations, ())
        expanded = reconciliation_fixture.resource_set(
            _resource(kind, {"section": {"new": 2}})
        )
        blocked = reconciliation_fixture.reconcile(expanded, device, history)
        assert isinstance(blocked, transition.BlockedReconciliation)
        issue = blocked.conflicts[0].resolution
        assert isinstance(issue, StructuredResolution)
        path = key_path.KeyPath(("section", "new"))
        self.assertEqual(
            issue.items, (DisputedKey(path, False, Unresolved.SOURCE_CHANGED),)
        )
        changed = deployment.TargetPlan(
            expanded,
            observation.TargetInspection(device, history),
            reconciliation_fixture.policy_for(
                policy.ContentChoice.SOURCE, path=path.segments
            ),
        )
        (operation,) = changed.deployment_request().filesystem_operations
        assert isinstance(operation, transition.WriteFile)
        self.assertEqual(
            json.loads(operation.content), {"section": {"new": 2, "app": 123}}
        )

    def test_atomic_replacement_without_local_descendants_is_ordinary(self) -> None:
        previous = {"section": {"owned": 1}}
        for kind in KINDS:
            with self.subTest(kind=kind):
                installed = filesystem.FileContent(_encode(kind, previous))
                plan = reconciliation_fixture.prepare(
                    reconciliation_fixture.resource_set(
                        _resource(kind, {"section": 3})
                    ),
                    reconciliation_fixture.observed(installed),
                    reconciliation_fixture.ledger(installed, installed, kind),
                )
                result = plan.reconciliation
                assert isinstance(result, transition.ApplicableReconciliation)
                self.assertEqual(plan.resources[0].resolutions, ())
                operation = result.transition.filesystem_operations[0]
                assert isinstance(operation, transition.WriteFile)
                self.assertEqual(_decode(kind, operation.content), {"section": 3})


class StructuralScopeTransactionTests(unittest.TestCase):
    def test_non_utf8_native_link_is_a_target_scoped_resource_kind_block(self) -> None:
        target = target_fixture.TargetFixture()
        target.setUp()
        try:
            destination = target.home / "config"
            # Raw bytes exercise the native POSIX boundary before Python decoding.
            os.symlink(b"bad\xff", os.fsencode(destination))  # noqa: PTH211
            before = destination.lstat()
            resource = target.whole_file(b"source", "config")
            for choice in (None, *policy.ContentChoice):
                with self.subTest(choice=choice):
                    prepared = dataclasses.replace(
                        target.prepare((resource,), "1"),
                        resolution_policy=reconciliation_fixture.policy_for(
                            choice, resource.destination
                        ),
                    )
                    result = prepared.reconciliation
                    assert isinstance(result, transition.BlockedReconciliation)
                    self.assertEqual(
                        result.conflicts[0].reason,
                        transition.ConflictReason.RESOURCE_KIND,
                    )
                    self.assertEqual(
                        prepared.resources[0].state.observed.content,
                        filesystem.UnsupportedContent(
                            filesystem.UnsupportedPathKind.NON_UTF8_SYMBOLIC_LINK
                        ),
                    )
                    self.assertEqual(
                        os.readlink(os.fsencode(destination)),  # noqa: PTH115
                        b"bad\xff",
                    )
                    self.assertEqual(destination.lstat().st_ino, before.st_ino)
            self.assertEqual(
                target.target.inspect(()).ownership_ledger.entries,
                (),
            )
            destination.unlink()
            unicode_target = filesystem.RelativeLinkTarget("caf\u00e9/\U0001f600")
            destination.symlink_to(unicode_target.value)
            unicode_resource = source.SymbolicLinkResource(
                resource.destination, unicode_target
            )
            prepared = target.prepare((unicode_resource,), "1")
            self.assertIsInstance(
                prepared.reconciliation, transition.ApplicableReconciliation
            )
            self.assertEqual(
                prepared.inspection.target_observation.resources[0].content,
                filesystem.SymbolicLinkContent(unicode_target),
            )
        finally:
            target.tearDown()
