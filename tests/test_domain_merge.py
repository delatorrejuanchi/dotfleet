import datetime
import json
import math
import tomllib
import typing
import unittest

import tomlkit

from dotfleet import contract
from dotfleet.domain import document_keys, merge, policy, structured
from dotfleet.domain.key_path import KeyPath
from dotfleet.domain.resolution import (
    DisputedKey,
    ProtectedParent,
    StructuredResolution,
    Unresolved,
)
from tests.reconciliation_fixture import merge_documents


def key_choice(
    path: tuple[str, ...], choice: policy.ContentChoice
) -> dict[KeyPath, policy.ContentChoice]:
    return {KeyPath(path): choice}


def merge_json(
    base: object,
    desired: object,
    observed: object,
    choice: dict[KeyPath, policy.ContentChoice] | None = None,
) -> tuple[object, tuple[KeyPath, ...], tuple[KeyPath, ...]]:
    result = merge_documents(
        contract.ResourceKind.JSON,
        json.dumps(base).encode(),
        json.dumps(base).encode(),
        json.dumps(desired).encode(),
        json.dumps(observed).encode(),
        key_choices=choice,
    )
    return json.loads(result.content), result.conflicts, result.resolved_paths


class StructuredMergeTests(unittest.TestCase):
    def test_json_null_can_be_added_and_removed_like_any_other_value(self) -> None:
        empty, present = {}, {"theme": None}
        for old, new in ((empty, present), (present, empty)):
            with self.subTest(desired=new):
                installed, conflicts, _ = merge_json(old, new, old)
                self.assertEqual(conflicts, ())
                self.assertEqual(installed, new)

    def test_toml_special_floats_preserve_spelling_and_real_changes(self) -> None:
        observed = b"# retained\nvalue = -nan\ninfinite = +inf\n"
        cases = (
            (
                "respelling",
                b"value = nan\ninfinite = inf\n",
                b"value = +nan\ninfinite = inf\n",
                b"value = nan\ninfinite = +inf\n",
                observed,
                True,
                math.inf,
            ),
            (
                "real infinity change",
                observed,
                observed,
                b"value = nan\ninfinite = -inf\n",
                observed,
                False,
                -math.inf,
            ),
            (
                "unchanged nan",
                b"value = nan\n",
                b"value = nan\n",
                b"value = nan\n",
                b"value = nan\n",
                True,
                None,
            ),
        )
        for label, previous, accepted, desired, current, unchanged, infinite in cases:
            with self.subTest(case=label):
                result = merge_documents(
                    contract.ResourceKind.TOML,
                    previous,
                    accepted,
                    desired,
                    current,
                )
                self.assertEqual(result.conflicts, ())
                parsed = tomllib.loads(result.content.decode())
                self.assertTrue(math.isnan(parsed["value"]))
                if infinite is not None:
                    self.assertEqual(parsed["infinite"], infinite)
                if unchanged:
                    self.assertEqual(result.content, current)

    def test_owned_value_merge_decisions(self) -> None:
        cases = (
            (
                "independent nested edits",
                {"editor": {"font": 12, "theme": "dark"}},
                {"editor": {"font": 14, "theme": "dark"}},
                {"editor": {"font": 12, "theme": "light"}},
                key_choice(("editor", "theme"), policy.ContentChoice.INSTALLED),
                {"editor": {"font": 14, "theme": "light"}},
                (),
                (("editor", "theme"),),
            ),
            (
                "target-only key",
                {"source": 1},
                {"source": 2},
                {"source": 1, "target": True},
                None,
                {"source": 2, "target": True},
                (),
                (),
            ),
            (
                "source deletes unchanged key",
                {"drop": 1, "keep": 2},
                {"keep": 2},
                {"drop": 1, "keep": 2},
                None,
                {"keep": 2},
                (),
                (),
            ),
            (
                "contested scalar blocks",
                {"value": 1},
                {"value": 2},
                {"value": 3},
                None,
                {"value": 3},
                (("value",),),
                (),
            ),
            (
                "contested scalar takes source",
                {"value": 1},
                {"value": 2},
                {"value": 3},
                key_choice(("value",), policy.ContentChoice.SOURCE),
                {"value": 2},
                (),
                (("value",),),
            ),
            (
                "contested scalar keeps installed",
                {"value": 1},
                {"value": 2},
                {"value": 3},
                key_choice(("value",), policy.ContentChoice.INSTALLED),
                {"value": 3},
                (),
                (("value",),),
            ),
            (
                "atomic array",
                {"items": [1]},
                {"items": [1, 2]},
                {"items": [1, 3]},
                None,
                {"items": [1, 3]},
                (("items",),),
                (),
            ),
            (
                "accepted target deletion",
                {"value": 1},
                {"value": 1},
                {},
                key_choice(("value",), policy.ContentChoice.INSTALLED),
                {},
                (),
                (("value",),),
            ),
            (
                "unowned empty mapping survives",
                {"section": {"owned": 1}},
                {},
                {"section": {"owned": 1, "local": {}}},
                None,
                {"section": {"local": {}}},
                (),
                (),
            ),
            (
                "withdrawn child keeps parent",
                {"section": {"owned": 1}},
                {},
                {"section": {"owned": 1}},
                None,
                {"section": {}},
                (),
                (),
            ),
        )
        for (
            label,
            previous,
            desired,
            installed,
            choices,
            expected,
            conflicts,
            resolutions,
        ) in cases:
            with self.subTest(case=label):
                actual, actual_conflicts, actual_resolutions = merge_json(
                    previous, desired, installed, choices
                )
                self.assertEqual(actual, expected)
                self.assertEqual(
                    actual_conflicts, tuple(KeyPath(path) for path in conflicts)
                )
                self.assertEqual(
                    actual_resolutions, tuple(KeyPath(path) for path in resolutions)
                )

    def test_structured_outcomes_require_canonical_consistent_decisions(self) -> None:
        path = KeyPath(("key",))
        scope = ProtectedParent(path, 1)
        first = DisputedKey(
            KeyPath(("a",)), source_removes=False, reason=Unresolved.LOCAL_EDIT
        )
        last = DisputedKey(
            KeyPath(("z",)), source_removes=True, reason=Unresolved.LOCAL_EDIT
        )
        mixed = StructuredResolution((last, first, scope))
        self.assertEqual(mixed.items, (scope, first, last))
        self.assertEqual(mixed.source_removals, (last.path,))
        unresolved = StructuredResolution((scope,))
        for fields in (
            {
                "resolutions": (
                    (path, policy.ContentChoice.SOURCE),
                    (path, policy.ContentChoice.INSTALLED),
                )
            },
            {
                "resolutions": ((path, policy.ContentChoice.SOURCE),),
                "unresolved": unresolved,
            },
            {"scope_changes": (scope,)},
            {"unresolved": unresolved, "scope_changes": (scope, scope)},
            {
                "resolutions": ((path, policy.ContentChoice.SOURCE),),
                "scope_changes": (scope,),
            },
        ):
            arguments: dict[str, typing.Any] = {
                "document": structured.Document(contract.ResourceKind.JSON, b"{}"),
                "unresolved": None,
                "resolutions": (),
                **fields,
            }
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                merge.StructuredMerge(**arguments)
        merge.StructuredMerge(
            structured.Document(contract.ResourceKind.JSON, b"{}"),
            None,
            ((KeyPath(("",)), policy.ContentChoice.INSTALLED),),
        )

    def test_dotted_steady_state_keeps_exact_observed_bytes(self) -> None:
        content = (
            b'# user comment\nservers.alpha.ip = "10.0.0.1"\n'
            b'servers.alpha.role = "frontend"\n'
            b'servers.beta.ip = "10.0.0.2"\n'
        )
        result = merge_documents(
            contract.ResourceKind.TOML,
            content,
            content,
            content,
            content,
        )
        self.assertEqual(result.content, content)
        self.assertEqual(result.conflicts, ())

    def test_inline_table_addition_renders_the_intended_value(self) -> None:
        result = merge_documents(
            contract.ResourceKind.TOML,
            b"table = {a = 1, b = 3}\n",
            b"table = {a = 1, b = 3}\n",
            b"table = {a = 1, b = 3, c = 2}\n",
            b"table = {a = 1, b = 3}\n",
        )
        self.assertEqual(
            tomllib.loads(result.content.decode()), {"table": {"a": 1, "b": 3, "c": 2}}
        )
        self.assertEqual(result.conflicts, ())

    def test_source_respelling_preserves_an_accepted_atomic_value(self) -> None:
        previous = b"[b]\na = 1\nx = 2\n"
        accepted = b"# accepted local shape\nb = 5\nmine = true\n"
        result = merge_documents(
            contract.ResourceKind.TOML,
            previous,
            accepted,
            b"b.a = 1\nb.x = 2\n",
            accepted,
        )
        self.assertEqual(result.content, accepted)
        self.assertEqual(result.conflicts, ())

    def test_target_respelling_does_not_discard_a_real_source_change(self) -> None:
        result = merge_documents(
            contract.ResourceKind.TOML,
            b"[b]\na = 1\nx = 2\n",
            b"[b]\na = 1\nx = 2\n",
            b"b = 5\n",
            b"b.a = 1\nb.x = 2\n",
        )
        self.assertEqual(tomllib.loads(result.content.decode()), {"b": 5})
        self.assertEqual(result.resolutions, ())

    def test_toml_temporal_values_are_preserved_during_a_real_change(self) -> None:
        previous = (
            b"offset = 1979-05-27T07:32:00-03:00\n"
            b"local = 1979-05-27T07:32:00\n"
            b"date = 1979-05-27\ntime = 07:32:00.123\nowned = 1\n"
        )
        observed = b"# temporal keys\n" + previous
        result = merge_documents(
            contract.ResourceKind.TOML,
            previous,
            previous,
            previous.replace(b"owned = 1", b"owned = 2"),
            observed,
        )
        self.assertEqual(
            tomllib.loads(result.content.decode()),
            {
                "offset": datetime.datetime.fromisoformat("1979-05-27T07:32:00-03:00"),
                "local": datetime.datetime(1979, 5, 27, 7, 32),
                "date": datetime.date(1979, 5, 27),
                "time": datetime.time(7, 32, 0, 123000),
                "owned": 2,
            },
        )
        self.assertTrue(result.content.startswith(b"# temporal keys\n"))

    def test_toml_arrays_of_tables_are_atomic_and_preserve_unowned_siblings(
        self,
    ) -> None:
        previous = b'[[servers]]\nname = "alpha"\n'
        desired = previous + b'\n[[servers]]\nname = "beta"\n'
        observed = b"local = true\n" + previous
        result = merge_documents(
            contract.ResourceKind.TOML,
            previous,
            previous,
            desired,
            observed,
        )
        self.assertEqual(
            tomllib.loads(result.content.decode()),
            {"local": True, "servers": [{"name": "alpha"}, {"name": "beta"}]},
        )
        changed_locally = b'local = true\n[[servers]]\nname = "local"\n'
        blocked = merge_documents(
            contract.ResourceKind.TOML,
            previous,
            previous,
            desired,
            changed_locally,
        )
        self.assertEqual(blocked.content, changed_locally)
        self.assertEqual(blocked.conflicts, (KeyPath(("servers",)),))

    def test_boolean_and_integer_source_values_are_distinct(self) -> None:
        actual, conflicts, resolutions = merge_json(
            {"owned": 1}, {"owned": True}, {"owned": 1}
        )
        self.assertEqual(json.dumps(actual), '{"owned": true}')
        self.assertEqual(conflicts, ())
        self.assertEqual(resolutions, ())
        result = merge_documents(
            contract.ResourceKind.TOML,
            b"owned = false\n",
            b"owned = false\n",
            b"owned = 0\n",
            b"owned = false\n",
        )
        self.assertIs(type(tomllib.loads(result.content.decode())["owned"]), int)

    def test_toml_root_scalar_replacing_table_keeps_its_semantic_path(self) -> None:
        first = merge_documents(
            contract.ResourceKind.TOML,
            b"",
            b"",
            b"b = false\n\n[aa]\n",
            b"[a]\n\n[b]\n",
            key_choices=key_choice(("b",), policy.ContentChoice.SOURCE),
        )
        second = merge_documents(
            contract.ResourceKind.TOML,
            b"",
            b"",
            b"b = false\n\n[aa]\n",
            first.content,
            key_choices=key_choice(("b",), policy.ContentChoice.SOURCE),
        )

        self.assertEqual(
            tomlkit.parse(first.content.decode()).unwrap(),
            {"a": {}, "aa": {}, "b": False},
        )
        self.assertEqual(
            tomlkit.parse(second.content.decode()).unwrap(),
            {"a": {}, "aa": {}, "b": False},
        )

    def test_json_scalar_unicode_roundtrips_through_merge(self) -> None:
        content = b'{"\\ud83d\\ude00": "\\u00f1"}'
        structured.Document(contract.ResourceKind.JSON, content)
        result = merge_documents(
            contract.ResourceKind.JSON,
            b"{}",
            b"{}",
            content,
            b"{}",
        )
        self.assertEqual(json.loads(result.content), {"\U0001f600": "\u00f1"})
        self.assertIn("\U0001f600".encode(), result.content)

    def test_key_choice_repeats_harmlessly_and_returns_only_a_named_kept_value(
        self,
    ) -> None:
        declared: dict[str, object] = {"font": 14, "theme": "dark", "ui": {"zoom": 1}}
        kept: dict[str, object] = declared | {"font": 16, "theme": "light"}
        installed: dict[str, object] = kept | {
            "ui": {"zoom": 1, "local": 2},
            "private": 3,
        }

        def merged(
            choice: dict[KeyPath, policy.ContentChoice],
            source_now: dict[str, object] = declared,
            installed_now: dict[str, object] = installed,
        ) -> merge.StructuredMerge:
            return merge_documents(
                contract.ResourceKind.JSON,
                json.dumps(declared).encode(),
                json.dumps(kept).encode(),
                json.dumps(source_now).encode(),
                json.dumps(installed_now).encode(),
                key_choices=choice,
            )

        keep_font = key_choice(("font",), policy.ContentChoice.INSTALLED)
        result = merged(keep_font)
        self.assertEqual(json.loads(result.content), installed)
        self.assertFalse(result.conflicts)
        # Naming one kept value returns that value and nothing beside it.
        result = merged(key_choice(("font",), policy.ContentChoice.SOURCE))
        self.assertEqual(json.loads(result.content), installed | {"font": 14})
        self.assertEqual(
            (result.conflicts, result.resolved_paths), ((), (KeyPath(("font",)),))
        )
        # A conflict that appears elsewhere in the document is still reported.
        result = merged(keep_font, installed_now=installed | {"theme": "blue"})
        self.assertEqual(result.conflicts, (KeyPath(("theme",)),))
        newer_source: dict[str, object] = declared | {"ui": {"zoom": 9}}
        update = merged(
            key_choice(("ui", "zoom"), policy.ContentChoice.INSTALLED), newer_source
        )
        self.assertIn(KeyPath(("ui", "zoom")), update.resolved_paths)
        self.assertEqual(json.loads(update.content)["ui"]["zoom"], 1)
        for key in ("fonts", "private"):
            with self.subTest(key=key):
                refused = key_choice((key,), policy.ContentChoice.SOURCE)
                with self.assertRaisesRegex(
                    merge.InvalidKeyChoice, "declares no such"
                ) as error:
                    merged(refused)
                self.assertEqual(error.exception.path, KeyPath((key,)))

    def test_rejected_scope_choice_stays_a_conflict_without_credit(self) -> None:
        path = KeyPath(("owned",))
        result = merge_documents(
            contract.ResourceKind.JSON,
            b"{}",
            b"{}",
            b'{"owned":1}',
            b'{"owned":{"private":5}}',
            key_choices={path: policy.ContentChoice.SOURCE},
        )
        self.assertEqual(result.conflicts, (path,))
        self.assertEqual(result.resolved_paths, ())

    def test_a_parent_choice_cannot_replace_a_table_even_when_missing(
        self,
    ) -> None:
        declared = b'{"editor":{"theme/color":"dark"}}'
        table = KeyPath(("editor",))

        def choose(
            observed: bytes, side: policy.ContentChoice
        ) -> merge.StructuredMerge:
            return merge_documents(
                contract.ResourceKind.JSON,
                declared,
                declared,
                declared,
                observed,
                key_choices={table: side},
            )

        for side in policy.ContentChoice:
            for installed in (
                b'{"editor":{"theme/color":"light"}}',
                b'{"editor":{"theme/color":"dark","private":1}}',
            ):
                with self.subTest(side=side, installed=installed):
                    with self.assertRaises(merge.InvalidKeyChoice) as error:
                        choose(installed, side)
                    self.assertEqual(error.exception.path, table)
                    self.assertIn("#/editor/theme~1color", str(error.exception))
                    self.assertNotIn("private", str(error.exception))

            with self.assertRaises(merge.InvalidKeyChoice):
                choose(b"{}", side)

    def test_a_parent_choice_cannot_override_its_child_withdrawals(self) -> None:
        previous = {"editor": {"theme": "dark"}}
        desired = {"editor": {}}
        for installed in (previous, {"editor": {"theme": "dark", "private": 1}}):
            for side in policy.ContentChoice:
                with (
                    self.subTest(installed=installed, side=side),
                    self.assertRaisesRegex(merge.InvalidKeyChoice, "#/editor/theme"),
                ):
                    merge_json(
                        previous, desired, installed, key_choice(("editor",), side)
                    )

        keep = key_choice(("editor", "theme"), policy.ContentChoice.INSTALLED)
        result, conflicts, _ = merge_json(previous, desired, previous, keep)
        self.assertEqual((result, conflicts), (previous, ()))
        # A missing table still needs its own decision about presence.
        restore = key_choice(("editor",), policy.ContentChoice.SOURCE)
        result, conflicts, _ = merge_json(previous, desired, {}, restore)
        self.assertEqual((result, conflicts), (desired, ()))

    def test_a_scalar_blocks_editing_descendant_keys(self) -> None:
        declared = b'{"editor":{"theme":"dark"}}'
        with self.assertRaisesRegex(merge.InvalidKeyChoice, "its parent"):
            merge_documents(
                contract.ResourceKind.JSON,
                declared,
                declared,
                declared,
                b'{"editor":false}',
                key_choices=key_choice(
                    ("editor", "theme"), policy.ContentChoice.SOURCE
                ),
            )

    def test_explicit_empty_table_owns_presence_only(self) -> None:
        declared = b'{"editor":{}}'
        installed = b'{"editor":{"private":1}}'
        for side in policy.ContentChoice:
            result = merge_documents(
                contract.ResourceKind.JSON,
                declared,
                declared,
                declared,
                installed,
                key_choices=key_choice(("editor",), side),
            )
            self.assertEqual(result.content, installed)
            self.assertFalse(result.resolved_paths)

    def test_exact_choices_can_restore_part_of_a_deliberately_absent_table(
        self,
    ) -> None:
        declared = b'{"group":{"nested":{"one":1,"two":2},"other":3}}'
        installed = b'{"private":4}'
        path = KeyPath(("group", "nested", "one"))
        result = merge_documents(
            contract.ResourceKind.JSON,
            declared,
            b"{}",
            declared,
            installed,
            key_choices={path: policy.ContentChoice.SOURCE},
        )
        self.assertEqual(
            json.loads(result.content), {"group": {"nested": {"one": 1}}, "private": 4}
        )

    def test_choosing_one_child_of_a_missing_table_leaves_other_drift_blocked(
        self,
    ) -> None:
        prior = b'{"group":{"one":1,"two":2}}'
        named = KeyPath(("group", "one"))
        for accepted, desired, second in (
            (prior, prior, 2),
            (b"{}", b'{"group":{"one":3,"two":4}}', 4),
        ):
            choices = {named: policy.ContentChoice.INSTALLED}
            with self.subTest(accepted=accepted):
                result = merge_documents(
                    contract.ResourceKind.JSON,
                    prior,
                    accepted,
                    desired,
                    b"{}",
                    key_choices=choices,
                )
                self.assertEqual(result.conflicts, (KeyPath(("group", "two")),))
                self.assertEqual(result.resolved_paths, (named,))
                restore = merge_documents(
                    contract.ResourceKind.JSON,
                    prior,
                    accepted,
                    desired,
                    b"{}",
                    key_choices=choices
                    | key_choice(("group", "two"), policy.ContentChoice.SOURCE),
                )
                self.assertEqual(restore.conflicts, ())
                self.assertEqual(
                    json.loads(restore.content), {"group": {"two": second}}
                )

    def test_toml_merge_preserves_comments_and_target_keys(self) -> None:
        result = merge_documents(
            contract.ResourceKind.TOML,
            b"# preference\nsource = 1\n",
            b"# preference\nsource = 1\n",
            b"# preference\nsource = 2\n",
            b"# preference\nsource = 1\ntarget = true\n",
        )

        self.assertEqual(result.content, b"# preference\nsource = 2\ntarget = true\n")
        self.assertEqual(result.conflicts, ())

    def test_toml_merge_preserves_an_explicitly_empty_desired_table(self) -> None:
        result = merge_documents(
            contract.ResourceKind.TOML,
            b"[outer.inner]\n",
            b"[outer.inner]\n",
            b"[outer]\n",
            b"[outer.inner]\n",
        )

        self.assertEqual(tomlkit.parse(result.content).unwrap(), {"outer": {}})
        self.assertEqual(result.conflicts, ())

    def test_new_toml_table_renders_as_standard_section_header(self) -> None:
        observed = b'# user header\nname = "box"\n'
        desired = b"[editor]\ntab_size = 4\n\n[editor.fmt]\non_save = true\n"
        result = merge_documents(
            contract.ResourceKind.TOML,
            b"",
            b"",
            desired,
            observed,
        )
        text = result.content.decode()
        self.assertEqual(result.conflicts, ())
        self.assertIn("# user header", text)
        self.assertIn("[editor]", text)
        self.assertIn("[editor.fmt]", text)
        self.assertNotIn("editor = {", text)
        self.assertEqual(
            tomllib.loads(text),
            {"name": "box", "editor": {"tab_size": 4, "fmt": {"on_save": True}}},
        )

    def test_json_rewrite_formatting_contract_preserves_unmanaged_and_numbers(
        self,
    ) -> None:
        observed = (
            b'{"owned":1,"unmanaged":{"keep":true},'
            b'"bigInt":9007199254740993,"ratio":1.25}'
        )
        result = merge_documents(
            contract.ResourceKind.JSON,
            b'{"owned":1}',
            b'{"owned":1}',
            b'{"owned":2}',
            observed,
        )
        text = result.content.decode()
        self.assertEqual(result.conflicts, ())
        # Canonical 2-space indent with trailing newline.
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(
            text,
            "{\n"
            '  "owned": 2,\n'
            '  "unmanaged": {\n'
            '    "keep": true\n'
            "  },\n"
            '  "bigInt": 9007199254740993,\n'
            '  "ratio": 1.25\n'
            "}\n",
        )


class OwnedDifferenceTests(unittest.TestCase):
    def test_owned_diagnostics_share_canonical_number_and_presence_meanings(
        self,
    ) -> None:
        for scope, left, right, expected in (
            (b'{"owned":1}', b'{"owned":1}', b'{"owned":1.0}', ()),
            (b'{"owned":1}', b'{"owned":true}', b'{"owned":1}', (("owned",),)),
            (b'{"owned":0}', b'{"owned":0}', b'{"owned":-0.0}', (("owned",),)),
            (
                b'{"editor":{"theme":"dark"}}',
                b"{}",
                b'{"editor":{"theme":"dark","private":"local"}}',
                (("editor", "theme"),),
            ),
            (b'{"empty":{}}', b'{"empty":{"local":"private"}}', b'{"empty":{}}', ()),
            (b'{"empty":{}}', b'{"empty":{}}', b"{}", (("empty",),)),
        ):
            with self.subTest(scope=scope, left=left, right=right):
                kind = contract.ResourceKind.JSON
                declaration = structured.Document(kind, scope)
                for before, after in ((left, right), (right, left)):
                    paths = document_keys.changed_paths(
                        kind,
                        scopes=(declaration.values,),
                        before=structured.Document(kind, before).values,
                        after=structured.Document(kind, after).values,
                    )
                    self.assertEqual(paths, tuple(KeyPath(path) for path in expected))


if __name__ == "__main__":
    unittest.main()
