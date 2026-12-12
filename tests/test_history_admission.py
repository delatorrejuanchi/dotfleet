"""Pure admission and reconciliation of accepted ownership history."""

import collections.abc
import json
import operator
import tomllib
import unittest

import tomlkit

from dotfleet import contract
from dotfleet.contract import filesystem
from dotfleet.domain import (
    ownership,
    source,
    structured,
    transition,
)
from tests import reconciliation_fixture

KINDS = (contract.ResourceKind.JSON, contract.ResourceKind.TOML)


def _encode(
    kind: contract.ResourceKind, value: collections.abc.Mapping[str, object]
) -> bytes:
    if kind is contract.ResourceKind.JSON:
        return json.dumps(dict(value)).encode()
    return tomlkit.dumps(dict(value)).encode()


def _decode(kind: contract.ResourceKind, content: bytes) -> dict[str, object]:
    if kind is contract.ResourceKind.JSON:
        return json.loads(content)
    return tomllib.loads(content.decode())


def _resource(
    kind: contract.ResourceKind, value: collections.abc.Mapping[str, object]
) -> source.DocumentResource:
    content = _encode(kind, value)
    if kind is contract.ResourceKind.JSON:
        return source.DocumentResource(
            reconciliation_fixture.PATH,
            structured.Document(contract.ResourceKind.JSON, content),
            reconciliation_fixture.MODE,
        )
    return source.DocumentResource(
        reconciliation_fixture.PATH,
        structured.Document(contract.ResourceKind.TOML, content),
        reconciliation_fixture.MODE,
    )


class HistoryTests(unittest.TestCase):
    def test_history_retains_decisions_without_copying_private_content(self) -> None:
        declaration = _resource(KINDS[0], {"app": {"days": 60, "name": "laptop"}})
        content = structured.Document(
            KINDS[0], b'{"app":{"days":30,"name":"private","token":"secret"}}'
        )
        entry = ownership.document_agreement(declaration, content)
        ledger = ownership.OwnershipLedger(
            reconciliation_fixture.enrollment(), (entry,)
        )
        wire = ledger.to_json()
        text = json.dumps(wire)
        for literal in ("laptop", "private", "token", "secret"):
            self.assertNotIn(literal, text)
        parsed = ownership.OwnershipLedger.parse(
            json.loads(text), "ledger", enrollment=ledger.enrollment
        )
        self.assertEqual(parsed, ledger)
        self.assertTrue(
            ownership.matches(
                parsed.entries[0],
                structured.Document(
                    KINDS[0], b'{"app":{"name":"private","days":30.0}}'
                ),
                None,
            )
        )
        wire["entries"][0]["accepted"]["app"]["undeclared"] = str(
            contract.Digest.of_bytes(b"")
        )
        with self.assertRaisesRegex(contract.RecordError, "undeclared"):
            ownership.OwnershipLedger.parse(
                wire, "ledger", enrollment=ledger.enrollment
            )

    def test_document_history_is_a_snapshot_of_both_trees(self) -> None:
        digest = contract.Digest.of_bytes(b"value")
        branch = {"key": digest}
        tree = {"app": branch}
        entry = ownership.DocumentHistory(
            reconciliation_fixture.PATH, contract.ResourceKind.JSON, tree, tree
        )
        branch.clear()
        for snapshot in (entry.declared, entry.accepted):
            assert snapshot is not None
            self.assertEqual(snapshot, {"app": {"key": digest}})
            self.assertRaises(TypeError, operator.setitem, snapshot["app"], "key", None)

    def test_fingerprints_follow_the_format_even_inside_arrays(self) -> None:
        for kind, left, right, equal in (
            (
                KINDS[0],
                b'{"a":[30.0,{"x":1,"y":2}]}',
                b'{"a":[30,{"y":2,"x":1}]}',
                True,
            ),
            (KINDS[0], b'{"a":true}', b'{"a":1}', False),
            (KINDS[0], b'{"a":null}', b"{}", False),
            (KINDS[0], b'{"a":-0.0}', b'{"a":0}', False),
            (
                KINDS[0],
                b'{"a":0.111111111111111111111111111111}',
                b'{"a":0.111111111111111111111111111112}',
                False,
            ),
            (KINDS[1], b"a=30", b"a=30.0", False),
            (KINDS[1], b"a=nan", b"a=-nan", True),
            (KINDS[1], b"a=2026-10-19", b'a="2026-10-19"', False),
            (KINDS[1], b"a=2026-12-01T00:15:00Z", b"a=2026-12-01T02:15:00+02:00", True),
            (KINDS[1], b"a=10:30:00.1234567", b"a=10:30:00.1234568", False),
        ):
            with self.subTest(left=left, right=right):
                resource = source.DocumentResource(
                    reconciliation_fixture.PATH,
                    structured.Document(kind, left),
                    reconciliation_fixture.MODE,
                )
                entry = ownership.document_agreement(resource, resource.document)
                self.assertEqual(
                    ownership.matches(entry, structured.Document(kind, right), None),
                    equal,
                )

    def test_declared_keys_must_be_addressable_as_command_arguments(self) -> None:
        with self.assertRaisesRegex(ValueError, "NUL"):
            reconciliation_fixture.resource(rb'{"app":{"x\u0000y":0}}')
        # An array is addressed as a unit. Its children need no key choices.
        reconciliation_fixture.resource(rb'{"app":[{"x\u0000y":0}]}')


class NewStructuredOwnershipTests(unittest.TestCase):
    def test_new_source_claim_after_clean_unowned_removal_applies_cleanly(
        self,
    ) -> None:
        for kind in KINDS:
            for newly_desired in (4, {"next": 4}, {}):
                with self.subTest(kind=kind, newly_desired=newly_desired):
                    previous_source = filesystem.FileContent(
                        _encode(kind, {"owned": 1})
                    )
                    previous = reconciliation_fixture.ledger(
                        previous_source, previous_source, kind
                    )
                    current = reconciliation_fixture.observed(previous_source)
                    unchanged = reconciliation_fixture.reconcile(
                        reconciliation_fixture.resource_set(
                            _resource(kind, {"owned": 1})
                        ),
                        current,
                        previous,
                    )
                    self.assertIsInstance(unchanged, transition.CleanReconciliation)
                    desired = {"owned": 1, "local": newly_desired}
                    plan = reconciliation_fixture.prepare(
                        reconciliation_fixture.resource_set(_resource(kind, desired)),
                        current,
                        previous,
                    )
                    claimed = plan.reconciliation
                    assert isinstance(claimed, transition.ApplicableReconciliation)
                    operation = claimed.transition.filesystem_operations[0]
                    assert isinstance(operation, transition.WriteFile)
                    self.assertEqual(_decode(kind, operation.content), desired)
                    self.assertEqual(plan.resources[0].resolutions, ())

    def test_present_unowned_values_and_removed_owned_containers_still_block(
        self,
    ) -> None:
        for kind in KINDS:
            for previous_source, applied, desired, observed in (
                (
                    {"owned": 1},
                    {"owned": 1},
                    {"owned": 1, "local": 4},
                    {"owned": 1, "local": 3},
                ),
                (
                    {"section": {"owned": 1}},
                    {"section": {"owned": 1}},
                    {"section": {"owned": 1, "new": 4}},
                    {},
                ),
            ):
                with self.subTest(kind=kind, previous=previous_source):
                    blocked = reconciliation_fixture.reconcile(
                        reconciliation_fixture.resource_set(_resource(kind, desired)),
                        reconciliation_fixture.observed(
                            filesystem.FileContent(_encode(kind, observed))
                        ),
                        reconciliation_fixture.ledger(
                            filesystem.FileContent(_encode(kind, previous_source)),
                            filesystem.FileContent(_encode(kind, applied)),
                            kind,
                        ),
                    )
                    self.assertIsInstance(blocked, transition.BlockedReconciliation)
