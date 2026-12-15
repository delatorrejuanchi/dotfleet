"""Raw supported TOML must survive semantic decisions and an independent reader."""

import dataclasses
import datetime
import tomllib
import unittest

from dotfleet import contract
from dotfleet.contract import filesystem
from dotfleet.domain import (
    source,
    structured,
    transition,
)
from dotfleet.domain.key_path import KeyPath
from tests import reconciliation_fixture, target_fixture
from tests.reconciliation_fixture import merge_documents

AOT = b"[[t]]\na=1\n[u]\na=2\n[t.sub]\na=3\n"


class TomlConsumerContractTests(unittest.TestCase):
    def test_withdrawal_preserves_a_toml_1_0_key_escape(self) -> None:
        # Removing the last child can require writing its parent as a header.
        initial = b'"\\u001b".shortcut = "next"\n'
        result = merge_documents(
            contract.ResourceKind.TOML, initial, initial, b"", initial
        )
        self.assertIn(b'"\\u001b"', result.content)
        self.assertEqual(tomllib.loads(result.content.decode()), {"\x1b": {}})

    def test_withdrawing_dotted_siblings_preserves_local_lines_and_empty_parent(
        self,
    ) -> None:
        retained = b"# local clock\na.clock = 07:32:00.123456789  # exact\n"
        outside = b"other = 0x0A  # outside the table\n"
        previous = b"a.first = {}\na.second = {}\n"
        for local in (b"", retained):
            with self.subTest(local=bool(local)):
                observed = b"a.second = {}\n" + outside + b"a.first = {}\n" + local
                result = merge_documents(
                    contract.ResourceKind.TOML,
                    previous,
                    previous,
                    b"",
                    observed,
                )
                self.assertFalse(result.conflicts)
                self.assertIn(outside, result.content)
                if local:
                    self.assertIn(retained, result.content)
                self.assertEqual(
                    structured.parse_toml_object(result.content, "fixture"),
                    {
                        "a": structured.parse_toml_object(retained, "clock")["a"]
                        if local
                        else {},
                        "other": 10,
                    },
                )

    def test_replacing_nested_dotted_table_removes_all_its_fragments(self) -> None:
        previous = b"[root.app.theme]\nlight = 1\ndark = 2\n"
        keep = b'root.app.local.font = "mono" # application preference\n'
        observed = b"root.app.theme.light = 1\n" + keep + b"root.app.theme.dark = 2\n"
        for desired, expected in (
            (b'root.app.theme = "auto"\n', "auto"),
            (b"", {}),
        ):
            with self.subTest(desired=desired):
                result = merge_documents(
                    contract.ResourceKind.TOML,
                    previous,
                    previous,
                    desired,
                    observed,
                )
                self.assertFalse(result.conflicts)
                self.assertIn(keep, result.content)
                self.assertEqual(
                    tomllib.loads(result.content.decode()),
                    {"root": {"app": {"local": {"font": "mono"}, "theme": expected}}},
                )

    def test_timestamp_text_does_not_require_a_layout_parser_for_reading(self) -> None:
        content = (
            b"when = 2001-02-03T07:32:00.123456Z\n"
            b'example = "07:32:00.1234567"  # 07:32:00.123456789\n'
            b'"07:32:00.1234567" = 1\n"07:32:00.123456\\u0021" = 2\n'
            b"[[a.d]]\ng=2\n[u]\nb=1\n[a.d.t]\nx=1\n"
        )
        document = structured.Document(contract.ResourceKind.TOML, content)
        previous = filesystem.FileContent(content)
        resource = source.DocumentResource(
            reconciliation_fixture.PATH, document, reconciliation_fixture.MODE
        )
        result = reconciliation_fixture.reconcile(
            reconciliation_fixture.resource_set(resource),
            reconciliation_fixture.observed(previous),
            reconciliation_fixture.ledger(
                previous, previous, contract.ResourceKind.TOML
            ),
        )
        self.assertIsInstance(result, transition.CleanReconciliation)
        self.assertEqual(
            structured.parse_toml_object(content, "fixture"),
            tomllib.loads(content.decode()),
        )

    def test_timestamp_text_does_not_supply_the_fraction_of_a_real_time(self) -> None:
        content = (
            b'"07:32:00.1234567" = 1\n"07:32:00.123456\\u0021" = 2\n'
            b"when = 2001-02-03T07:32:00.123456Z # 07:32:00.123456787\n"
            b'example = """\n"07:32:00.1234567"\n"""\n'
            b'[[a.d]]\nvalues = [07:32:00.123456789, "07:32:00.123456788"]\n'
            b"[u]\nb=1\n[a.d.t]\nx=1\n"
        )
        values = structured.parse_toml_object(content, "fixture")
        expected = tomllib.loads(content.decode())
        expected["a"]["d"][0]["values"][0] = structured.PreciseTomlTime(
            datetime.time(7, 32, 0, 123456), "123456789"
        )
        self.assertEqual(values, expected)

    def test_array_subtable_after_unrelated_table_keeps_values_and_history(
        self,
    ) -> None:
        expected = {"t": [{"a": 1, "sub": {"a": 3}}], "u": {"a": 2}}
        self.assertEqual(tomllib.loads(AOT.decode()), expected)
        self.assertEqual(structured.parse_toml_object(AOT, "fixture"), expected)
        resource = source.DocumentResource(
            reconciliation_fixture.PATH,
            structured.Document(contract.ResourceKind.TOML, AOT),
            reconciliation_fixture.MODE,
        )
        accepted = filesystem.FileContent(AOT)
        previous = reconciliation_fixture.ledger(
            accepted, accepted, contract.ResourceKind.TOML
        )
        self.assertIsInstance(
            reconciliation_fixture.reconcile(
                reconciliation_fixture.resource_set(resource),
                reconciliation_fixture.observed(accepted),
                previous,
            ),
            transition.CleanReconciliation,
        )
        changed = dataclasses.replace(
            resource,
            document=structured.Document(
                contract.ResourceKind.TOML, AOT.replace(b"a=3", b"a=4")
            ),
        )
        result = reconciliation_fixture.reconcile(
            reconciliation_fixture.resource_set(changed),
            reconciliation_fixture.observed(accepted),
            previous,
        )
        assert isinstance(result, transition.ApplicableReconciliation)
        operation = result.transition.filesystem_operations[0]
        assert isinstance(operation, transition.WriteFile)
        self.assertEqual(
            tomllib.loads(operation.content.decode()),
            {"t": [{"a": 1, "sub": {"a": 4}}], "u": {"a": 2}},
        )

    def test_submicrosecond_source_and_target_edits_are_real_decisions(self) -> None:
        previous = b"# local\r\nowned=07:32:00.123456789\r\n"
        changed = b"# local\r\nowned=07:32:00.123456788\r\n"
        for desired, observed, conflict_paths, expected in (
            (b"owned=07:32:00.1234567890\n", previous, (), previous),
            (changed, previous, (), changed),
            (previous, changed, (("owned",),), changed),
            (b"", changed, (("owned",),), changed),
        ):
            with self.subTest(desired=desired):
                result = merge_documents(
                    contract.ResourceKind.TOML,
                    previous,
                    previous,
                    desired,
                    observed,
                )
                self.assertEqual(
                    result.conflicts, tuple(KeyPath(path) for path in conflict_paths)
                )
                self.assertEqual(result.content, expected)

    def test_invalid_owned_document_conflict_preserves_parser_detail(self) -> None:
        accepted = filesystem.FileContent(b"owned=1\n")
        resource = source.DocumentResource(
            reconciliation_fixture.PATH,
            structured.Document(contract.ResourceKind.TOML, accepted.content),
            reconciliation_fixture.MODE,
        )
        result = reconciliation_fixture.reconcile(
            reconciliation_fixture.resource_set(resource),
            reconciliation_fixture.observed(filesystem.FileContent(b"owned=[\n")),
            reconciliation_fixture.ledger(
                accepted, accepted, contract.ResourceKind.TOML
            ),
        )
        assert isinstance(result, transition.BlockedReconciliation)
        detail = result.conflicts[0].detail
        assert detail is not None
        self.assertIn("installed", detail)
        self.assertIn("line 2, column 1", detail)
        self.assertIn("syntax or duplicate-key error", detail)


class NativeOwnershipTests(unittest.TestCase):
    def test_owned_edit_never_regenerates_an_unmanaged_array_of_tables(self) -> None:
        fixture = target_fixture.TargetFixture()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        path = filesystem.DestinationPath("settings.toml")
        initial = source.DocumentResource(
            path,
            structured.Document(contract.ResourceKind.TOML, b"owned = 1\n"),
            target_fixture.MODE,
        )
        fixture.deploy((initial,), "1")
        destination = fixture.home / str(path)
        unmanaged = b"# application comment\n[[x]]\n[[x]]\n[x.x.y]\n[[x.x.z]]\n"
        before = initial.document.content + unmanaged
        destination.write_bytes(before)
        updated = dataclasses.replace(
            initial,
            document=structured.Document(contract.ResourceKind.TOML, b"owned = 2\n"),
        )
        prepared = fixture.prepare((updated,), "2")
        result = prepared.reconciliation
        if isinstance(result, transition.BlockedReconciliation):
            # The editor cannot keep this layout today. The plan must name that
            # as the reason instead of proposing any write.
            [conflict] = result.conflicts
            self.assertIs(
                conflict.reason,
                transition.ConflictReason.INVALID_STRUCTURED_CONTENT,
            )
            self.assertIsInstance(conflict.resolution, transition.NoResolution)
            self.assertEqual(result.held_operations, ())
            self.assertEqual(destination.read_bytes(), before)
        else:
            fixture.target.apply(prepared)
            installed = destination.read_bytes()
            self.assertIn(unmanaged, installed)
            self.assertEqual(
                tomllib.loads(installed.decode()),
                tomllib.loads(before.decode()) | {"owned": 2},
            )

    def test_array_of_tables_does_not_capture_later_dotted_keys(self) -> None:
        desired = b'[[project.network.routes]]\nhost = "example"\n'
        local = b'project.network.device = "desk"  # app\nproject.name = "alpha"\n'
        for old in (
            b"project.network.enabled = true\n",
            b'project.network.routes = [{ host = "previous" }]\n',
            b'project.network.routes.host = "previous"\n',
        ):
            with self.subTest(previous=old):
                result = merge_documents(
                    contract.ResourceKind.TOML,
                    old,
                    old,
                    desired,
                    old + local,
                )
                self.assertIn(b'project.network.device = "desk"  # app', result.content)
                self.assertEqual(
                    tomllib.loads(result.content.decode()),
                    tomllib.loads((local + desired).decode()),
                )

    def test_adding_a_table_beside_a_dotted_key_preserves_its_root_siblings(
        self,
    ) -> None:
        observed = b"app.editor = false # local preference\n"
        result = merge_documents(
            contract.ResourceKind.TOML,
            b"",
            b"",
            b"visible = true\n[app.font]\nsize = 12\n",
            observed,
        )
        self.assertIn(observed, result.content)
        self.assertEqual(
            tomllib.loads(result.content.decode()),
            {"visible": True, "app": {"editor": False, "font": {"size": 12}}},
        )

    def test_native_merge_and_withdrawal_preserve_local_precision_and_aot_history(
        self,
    ) -> None:
        fixture = target_fixture.TargetFixture()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        path = filesystem.DestinationPath(".config/app.toml")
        initial = source.DocumentResource(
            path,
            structured.Document(contract.ResourceKind.TOML, b"owned=1\n" + AOT),
            target_fixture.MODE,
        )
        fixture.deploy((initial,), "1")
        destination = fixture.home / str(path)
        local = b"local=07:32:00.123456789\ninline={ x=1 } # from the application\n"
        destination.write_bytes(b"owned=1\n" + local + AOT)
        changed = dataclasses.replace(
            initial,
            document=structured.Document(
                contract.ResourceKind.TOML, b"owned=2\n" + AOT
            ),
        )
        fixture.deploy((changed,), "2")
        content = destination.read_bytes()
        expected = {
            "owned": 2,
            "local": datetime.time(7, 32, 0, 123456),
            "inline": {"x": 1},
            "t": [{"a": 1, "sub": {"a": 3}}],
            "u": {"a": 2},
        }
        self.assertEqual(tomllib.loads(content.decode()), expected)
        self.assertIn(b"07:32:00.123456789", content)
        self.assertIn(b"# from the application", content)
        self.assertIsInstance(
            fixture.prepare((changed,), "3").reconciliation,
            transition.CleanReconciliation,
        )
        fixture.deploy((), "4")
        content = destination.read_bytes()
        self.assertEqual(
            tomllib.loads(content.decode()),
            {"local": datetime.time(7, 32, 0, 123456), "inline": {"x": 1}, "u": {}},
        )
        self.assertIn(b"07:32:00.123456789", content)
        self.assertIn(b"# from the application", content)
