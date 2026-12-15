"""Conflict resolution policies, shared mapping merges, diffs, and JSON output."""

import json
import unittest

from tests.cli_fixture import CliFixture


class ChoiceAndDiffTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = CliFixture()

    def tearDown(self) -> None:
        self.fixture.close()

    def test_json_offers_both_file_choices_when_each_side_changed(self) -> None:
        self.assertEqual(self.fixture.run(["deploy"])[0], 0)
        (self.fixture.home / "managed").write_text("installed drift\n")
        self.fixture.write("managed", "source update\n")
        self.fixture.commit("change source after installed drift")
        for command in ("status", "plan", "deploy"):
            with self.subTest(command=command):
                code, output, error = self.fixture.run([command, "--format", "json"])
                self.assertEqual((code, error), (2, ""))
                [target] = json.loads(output)["targets"]
                self.assertEqual(target["status"], "blocked")
                self.assertEqual(target["reason"], "reconciliation-conflict")
                [conflict] = target["conflicts"]
                self.assertEqual(conflict["destination"], "managed")
                self.assertEqual(conflict["reason"], "local-edit")
                self.assertCountEqual(conflict["choices"], ["source", "installed"])

    def test_file_and_key_choices_leave_unrelated_accepted_differences(self) -> None:
        self.fixture.configure_merge(".config/settings.json", mode="0600")
        self.fixture.write(
            ".config/settings.json",
            '{"theme":"dark","font":14,"sub":{"a":1,"b":2}}\n',
        )
        self.fixture.write(".config/a.txt", "a-v1\n")
        self.fixture.write(".config/b.txt", "b-v1\n")
        self.fixture.commit("initial")
        self.assertEqual(self.fixture.run(["deploy", "self"])[0], 0)

        # Keep deleted key (`font`), deleted sub-mapping (`sub`), and `a.txt`.
        installed_json = self.fixture.home / ".config/settings.json"
        installed_json.write_text('{"theme":"light","app":"private"}\n')
        (self.fixture.home / ".config/a.txt").write_text("a-kept\n")
        self.assertEqual(
            self.fixture.run(
                [
                    "deploy",
                    "self",
                    "--keep-installed",
                    ".config/a.txt",
                    "--keep-installed",
                    ".config/settings.json#/font",
                    "--keep-installed",
                    ".config/settings.json#/theme",
                    "--keep-installed",
                    ".config/settings.json#/sub/a",
                    "--keep-installed",
                    ".config/settings.json#/sub/b",
                ]
            )[0],
            0,
        )

        (self.fixture.home / "managed").write_text("managed-drift\n")
        (self.fixture.home / ".config/b.txt").write_text("b-drift\n")
        code, _, err = self.fixture.run(
            [
                "deploy",
                "self",
                "--use-source",
                "managed",
                "--use-source",
                ".config/b.txt",
            ]
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual((self.fixture.home / "managed").read_text(), "desired\n")
        self.assertEqual((self.fixture.home / ".config/b.txt").read_text(), "b-v1\n")
        self.assertEqual((self.fixture.home / ".config/a.txt").read_text(), "a-kept\n")
        self.assertEqual(
            json.loads(installed_json.read_text()),
            {"theme": "light", "app": "private"},
        )

        # Restore three specific keys while retaining the accepted theme.
        code, _, err = self.fixture.run(
            [
                "deploy",
                "self",
                "--use-source",
                ".config/settings.json#/font",
                "--use-source",
                ".config/settings.json#/sub/a",
                "--use-source",
                ".config/settings.json#/sub/b",
            ]
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(
            json.loads(installed_json.read_text()),
            {"theme": "light", "font": 14, "sub": {"a": 1, "b": 2}, "app": "private"},
        )

    def test_keep_stops_an_ordinary_update_until_overridden(self) -> None:
        self.assertEqual(self.fixture.run(["deploy"])[0], 0)
        self.fixture.write("managed", "clean-update\n")
        self.fixture.commit("clean update")

        self.assertEqual(
            self.fixture.run(["deploy", "--keep-installed", "managed"])[0], 0
        )
        installed = self.fixture.home / "managed"
        self.assertEqual(installed.read_text(), "desired\n")
        self.assertIn("clean", self.fixture.run(["status"])[1])
        self.assertIn("+clean-update", self.fixture.run(["diff"])[1])
        self.assertEqual(self.fixture.run(["deploy", "--use-source", "managed"])[0], 0)
        self.assertEqual(installed.read_text(), "clean-update\n")

    def test_key_choice_cannot_target_a_whole_file(self) -> None:
        code, output, error = self.fixture.run(
            ["deploy", "--use-source", "managed#/key"]
        )
        self.assertEqual((code, output), (1, ""))
        self.assertIn("existing merged document", error)
        self.assertIn("managed", error)
        self.assertFalse((self.fixture.home / "managed").exists())

    def test_diff_compares_installed_vs_source_and_hides_unmanaged_structured_keys(
        self,
    ) -> None:
        self.fixture.configure_merge("settings.json", mode="0600")
        self.fixture.write("settings.json", '{"theme":"dark","font":14}\n')
        self.fixture.commit("add keys")
        self.assertEqual(self.fixture.run(["deploy", "self"])[0], 0)

        # Clean state -> silent exit 0.
        code, out, err = self.fixture.run(["diff", "self"])
        self.assertEqual((code, out, err), (0, "", ""))

        # Drift whole file + edit owned and unmanaged JSON keys + dirty worktree.
        (self.fixture.home / "managed").write_text("local-change\n")
        (self.fixture.home / "settings.json").write_text(
            '{"theme":"light","font":14,"secret_app_key":"DO-NOT-LEAK"}\n'
        )
        self.fixture.write("managed", "uncommitted-draft\n")

        code, out, err = self.fixture.run(["diff", "self"])
        self.assertEqual(code, 0)
        self.assertIn("diff compares HEAD, ignoring uncommitted edits", err)
        self.assertIn("--- installed/managed", out)
        self.assertIn("+++ source/managed", out)
        self.assertIn("-local-change", out)
        self.assertIn("+desired", out)
        self.assertIn("#/theme", out)
        self.assertIn('"light"', out)
        self.assertIn('"dark"', out)
        self.assertNotIn("DO-NOT-LEAK", out)
        self.assertNotIn("secret_app_key", out)
        self.assertNotIn("uncommitted-draft", out)

        # --path filter restricts output; unmatched --path exits 1.
        code, filtered, _ = self.fixture.run(
            ["diff", "self", "--path", "settings.json"]
        )
        self.assertEqual(code, 0)
        self.assertIn("#/theme", filtered)
        self.assertNotIn("installed/managed", filtered)

        code, _, err = self.fixture.run(["diff", "self", "--path", "./-a##b"])
        self.assertEqual(code, 1)
        self.assertIn("--path './-a##b' matched no destination", err)
        code, _, err = self.fixture.run(["diff", "--path", "settings.toml#/theme"])
        self.assertEqual(code, 1)
        self.assertIn("not a key", err)

    def test_plan_deploy_and_status_json_expose_only_public_schema_and_owned_keys(
        self,
    ) -> None:
        self.fixture.configure_merge("settings.json", mode="0600")
        self.fixture.write("settings.json", '{"theme":"dark"}\n')
        self.fixture.commit("structured keys")
        envelope = {"selection", "source_id", "source_commit_oid", "targets"}
        identity = {"selector", "route", "status"}
        plan_fields = {"needs_enrollment"}
        for command in ("plan", "deploy"):
            code, out, err = self.fixture.run([command, "self", "--format", "json"])
            self.assertEqual((code, err), (0, ""))
            data = json.loads(out)
            self.assertEqual(set(data), envelope)
            [target] = data["targets"]
            expected = (
                plan_fields | {"ownership_actions", "resolutions"}
                if command == "plan"
                else {"interrupted_signal"}
            )
            self.assertEqual(set(target), identity | {"operations"} | expected)
            self.assertEqual(
                target["status"], "applicable" if command == "plan" else "applied"
            )
            self.assertEqual(
                target["operations"],
                [
                    {"action": "create", "destination": "managed", "new_mode": "0644"},
                    {
                        "action": "create",
                        "destination": "settings.json",
                        "new_mode": "0600",
                    },
                ],
            )
            if command == "plan":
                self.assertEqual(
                    target["ownership_actions"],
                    [
                        {"action": "claim-ownership", "destination": "managed"},
                        {
                            "action": "claim-ownership",
                            "destination": "settings.json",
                            "key_changes": {
                                "claimed_pointers": ["#/theme"],
                                "released_pointers": [],
                            },
                        },
                    ],
                )
                self.assertEqual(target["resolutions"], [])

        (self.fixture.home / "managed").write_text("drift\n")
        (self.fixture.home / "settings.json").write_text(
            '{"theme":"light","secret_app_key":"EXACT-PRIVATE-SENTINEL"}\n'
        )
        for command in ("status", "plan", "deploy"):
            for output_format in ("text", "json"):
                with self.subTest(command=command, output_format=output_format):
                    code, out, err = self.fixture.run(
                        [command, "self", "--format", output_format]
                    )
                    self.assertEqual((code, err), (2, ""))
                    for secret in ("secret_app_key", "EXACT-PRIVATE-SENTINEL"):
                        self.assertNotIn(secret, out + err)
                    if output_format != "json":
                        continue
                    data = json.loads(out)
                    self.assertEqual(
                        set(data),
                        envelope
                        | (
                            {"source_path", "worktree_dirty"}
                            if command == "status"
                            else set()
                        ),
                    )
                    [target] = data["targets"]
                    extra = {"reason", "detail", "conflicts"}
                    if command == "plan":
                        extra |= plan_fields | {"held_operations"}
                        self.assertEqual(target["held_operations"], [])
                    elif command == "status":
                        extra |= plan_fields | {
                            "resources",
                            "operation_count",
                            "conflict_count",
                            "plan_detail",
                        }
                    self.assertEqual(set(target), identity | extra)
                    self.assertEqual(target["detail"], "2 reconciliation conflicts")
                    self.assertEqual(len(target["conflicts"]), 2)
                    for conflict in target["conflicts"]:
                        structured_conflict = conflict["destination"] == "settings.json"
                        self.assertEqual(
                            set(conflict),
                            {"destination", "reason", "detail", "pointers"}
                            | ({"key_options"} if structured_conflict else {"choices"}),
                        )
                        if structured_conflict:
                            self.assertEqual(
                                conflict["key_options"],
                                [
                                    {
                                        "pointer": "#/theme",
                                        "reason": "local-edit",
                                        "choices": ["source", "installed"],
                                    }
                                ],
                            )
                    if command == "status":
                        self.assertEqual(len(target["resources"]), 2)
                        for resource in target["resources"]:
                            self.assertEqual(
                                set(resource),
                                {
                                    "destination",
                                    "ownership",
                                    "resource_kind",
                                    "kept_difference",
                                    "current_source_difference",
                                    "source_change",
                                    "installed_change",
                                    "mode_difference",
                                    "actions",
                                },
                            )
                            for field in (
                                "kept_difference",
                                "current_source_difference",
                                "source_change",
                                "installed_change",
                            ):
                                self.assertEqual(
                                    set(resource[field]), {"state", "pointers"}
                                )
                            self.assertEqual(
                                set(resource["mode_difference"]),
                                {"state", "installed", "source"},
                            )

    def test_choice_and_diff_accept_a_literal_star_in_a_filename(self) -> None:
        for path in ("*.txt", "other.txt"):
            self.fixture.write(path, "source")
            (self.fixture.home / path).write_text("installed")
        self.fixture.commit("literal wildcard")
        code, out, err = self.fixture.run(["diff", "--path", "*.txt"])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("installed/*.txt", out)
        self.assertNotIn("other.txt", out)
        code, out, err = self.fixture.run(["plan", "--use-source", "*.txt"])
        self.assertEqual((code, err), (2, ""))
        self.assertIn("other.txt: new-to-source", out)
        self.assertNotIn("*.txt: unowned-destination", out)

    def test_incompatible_parent_is_not_a_declared_value(self) -> None:
        self.fixture.configure_merge("settings.json")
        self.fixture.write("settings.json", '{"auth":{"endpoint":"example"},"ui":{}}')
        self.fixture.commit("manage a nested key and require a mapping")
        (self.fixture.home / "settings.json").write_text(
            '{"auth":"PRIVATE_PARENT","ui":["PRIVATE_ARRAY"]}'
        )
        for verb in ("status", "plan", "diff"):
            with self.subTest(verb=verb):
                code, out, error = self.fixture.run([verb])
                self.assertEqual((code, error), (0 if verb == "diff" else 2, ""), out)
                self.assertNotIn("PRIVATE_PARENT", out)
                self.assertNotIn("PRIVATE_ARRAY", out)
                if verb == "plan":
                    self.assertIn("--keep-installed 'settings.json#/auth'", out)
                    self.assertIn("--keep-installed 'settings.json#/ui'", out)
                    self.assertNotIn("--use-source", out)
                if verb == "diff":
                    self.assertIn("no value is declared at this path", out)

    def test_a_kept_scalar_does_not_make_its_value_visible_after_git_declares_children(
        self,
    ) -> None:
        fixture = self.fixture
        fixture.configure_merge("settings.json")
        fixture.write("settings.json", '{"auth":0}')
        fixture.commit("declare one scalar")
        self.assertEqual(fixture.run(["deploy"])[0], 0)
        local = fixture.home / "settings.json"
        local.write_text('{"auth":"PRIVATE_PARENT"}')
        fixture.write("settings.json", '{"auth":{"endpoint":"example"}}')
        fixture.commit("manage only a nested key")
        choice = "settings.json#/auth"
        code, out, error = fixture.run(["deploy", "--keep-installed", choice])
        self.assertEqual((code, error), (0, ""), out)
        code, out, error = fixture.run(["diff"])
        self.assertEqual((code, error), (0, ""), out)
        self.assertIn("no value is declared at this path", out)
        self.assertNotIn("PRIVATE_PARENT", out)
        local.write_text('{"auth":"OTHER_PRIVATE_PARENT"}')
        for args in (
            ["plan"],
            ["plan", "--use-source", choice],
            ["plan", "--keep-installed", choice],
        ):
            with self.subTest(args=args):
                code, out, error = fixture.run(args)
                self.assertEqual(
                    (code, error), (0 if "--keep-installed" in args else 2, ""), out
                )
                self.assertIn("no value is declared at this path", out)
                self.assertNotIn("PRIVATE_PARENT", out)

    def test_scope_migration_requires_release_before_adoption(self) -> None:
        fixture = self.fixture
        fixture.write("config.toml", 'theme = "dark"\nprivate = "SENTINEL"\n')
        fixture.commit("manage a whole file")
        self.assertEqual(fixture.run(["deploy"])[0], 0)
        manifest = 'schema_version = 1\nsource_id = "example/dotfiles"\n'
        as_keys = manifest + '[[rule]]\npaths = ["config.toml"]\nstrategy = "merge"\n'
        fixture.write(".dotfleet/source.toml", as_keys)
        fixture.write("config.toml", 'theme = "dark"\n')
        fixture.commit("try to switch directly to keys")
        installed = fixture.home / "config.toml"

        def blocked() -> None:
            for cmd in ("diff", "plan", "deploy"):
                code, out, err = fixture.run([cmd])
                self.assertEqual((code, err), (2, ""), out)
                self.assertNotIn("SENTINEL", out)
                self.assertNotIn("--use-source", out)
                if cmd == "diff":
                    self.assertIn("comparison unavailable", out)
                else:
                    self.assertIn("blocked", out)
            self.assertIn("SENTINEL", installed.read_text())

        blocked()

        fixture.write(".dotfleet/source.toml", manifest + 'exclude = ["config.toml"]\n')
        fixture.commit("release the path")
        self.assertEqual(
            fixture.run(["deploy", "--keep-installed", "config.toml"])[0], 0
        )
        fixture.write(".dotfleet/source.toml", as_keys)
        fixture.commit("adopt individual keys")
        self.assertEqual(fixture.run(["deploy"])[0], 0)
        fixture.write(".dotfleet/source.toml", manifest)
        fixture.commit("try to switch directly to a whole file")
        blocked()

    def test_declaration_with_nul_cannot_offer_a_truncated_key_choice(self) -> None:
        self.fixture.configure_merge("app.json")
        self.fixture.write("app.json", r'{"alpha":1,"alpha\u0000beta":1}')
        self.fixture.commit("distinguish a key from its prefix")
        code, text, err = self.fixture.run(["plan"])
        self.assertEqual((code, err), (2, ""))
        self.assertIn("NUL", text)
        self.assertNotIn("--use-source", text)
        self.assertNotIn("--keep-installed", text)

    def test_literal_bracket_paths_roundtrip_whole_file_and_key_remedies(self) -> None:
        self.fixture.configure_merge("settings[local].json", mode="0600")
        self.fixture.write("settings[local].json", '{"theme":"dark"}\n')
        self.fixture.write("keysl.json", "from-source\n")
        self.fixture.commit("bracket files")
        (self.fixture.home / "settings[local].json").write_text('{"theme":"light"}\n')
        (self.fixture.home / "settings[local].json").chmod(0o600)
        (self.fixture.home / "keysl.json").write_text("from-local\n")

        literal = "settings[local].json"
        code, diff, err = self.fixture.run(["diff", "--path", literal])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("#/theme", diff)
        self.assertNotIn("keysl.json", diff)

        code, _, err = self.fixture.run(
            [
                "plan",
                "self",
                "--use-source",
                literal + "#/theme",
                "--keep-installed",
                "keysl.json",
            ]
        )
        self.assertEqual((code, err), (0, ""))

        # Resolving only the key leaves `keysl.json` blocked.
        code, plan_out, err = self.fixture.run(
            ["plan", "self", "--use-source", literal + "#/theme"]
        )
        self.assertEqual((code, err), (2, ""))
        self.assertIn("keysl.json: new-to-source", plan_out)

        self.fixture.write("foo#/bar", "desired-hash\n")
        self.fixture.commit("hash-slash file")
        (self.fixture.home / "foo#").mkdir(exist_ok=True)
        (self.fixture.home / "foo#/bar").write_text("installed-hash\n")
        code, blocked_out, _ = self.fixture.run(["plan", "self"])
        self.assertEqual(code, 2)
        self.assertIn("--use-source 'foo##/bar'", blocked_out)
        code, _, err = self.fixture.run(
            [
                "deploy",
                "self",
                "--use-source",
                literal + "#/theme",
                "--use-source",
                "keysl.json",
                "--use-source",
                "foo##/bar",
            ]
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual((self.fixture.home / "foo#/bar").read_text(), "desired-hash\n")

    def test_first_adoption_blocks_stripping_execute_bits_while_tightening_rw(
        self,
    ) -> None:
        self.fixture.write("run.sh", "#!/bin/sh\necho hi\n")
        self.fixture.write("notes.txt", "hello\n")
        self.fixture.write(
            ".dotfleet/source.toml",
            'schema_version = 1\nsource_id = "example/dotfiles"\n'
            '[defaults]\nmode = "0600"\n',
        )
        self.fixture.commit("modes")
        # Same content on disk: run.sh is 0755 (+x!), notes.txt is 0644 (rw only).
        (self.fixture.home / "run.sh").write_text("#!/bin/sh\necho hi\n")
        (self.fixture.home / "run.sh").chmod(0o755)
        (self.fixture.home / "notes.txt").write_text("hello\n")
        (self.fixture.home / "notes.txt").chmod(0o644)

        code, out, err = self.fixture.run(["plan", "self"])
        self.assertEqual((code, err), (2, ""))
        self.assertIn("run.sh: file-permissions", out)
        self.assertIn("Installed mode 0755, source mode 0600", out)
        self.assertIn("covers content and permissions", out)
        self.assertNotIn("permanently replace local changes", out)
        self.assertNotIn("notes.txt: file-permissions", out)
        self.assertIn("set-mode notes.txt", out)

    def test_diff_distinguishes_absence_from_an_empty_file(self) -> None:
        def diff() -> str:
            code, output, error = self.fixture.run(["diff", "--path", "managed"])
            self.assertEqual((code, error), (0, ""))
            return output

        added = diff()
        self.assertIn("installed: absent", added.partition("@@")[0])
        self.assertIn("source: file (mode 0644)", added)
        installed = self.fixture.home / "managed"
        installed.write_text("")
        self.assertNotIn("installed: absent", diff())

        self.assertEqual(self.fixture.run(["deploy", "--use-source", "managed"])[0], 0)
        self.fixture.write("managed", "")
        self.fixture.commit("keep the file but clear its contents")
        emptied = diff()
        self.assertIn("-desired", emptied)
        self.assertNotIn("source: absent", emptied)

        (self.fixture.repository / "managed").unlink()
        self.fixture.commit("withdraw the file")
        withdrawn = diff()
        self.assertIn("-desired", withdrawn)
        self.assertIn("source: absent", withdrawn.partition("@@")[0])

    def test_diff_identifies_a_link_in_place_of_a_managed_file(self) -> None:
        self.assertEqual(self.fixture.run(["deploy"])[0], 0)
        path = self.fixture.home / "managed"
        path.unlink()
        path.symlink_to("local")

        def check_source(expected: str) -> None:
            code, output, error = self.fixture.run(["diff"])
            self.assertEqual((code, error), (0, ""))
            self.assertIn("installed: symbolic-link -> local", output)
            self.assertEqual(output.count("source: "), 1)
            self.assertIn(f"source: {expected}", output)

        check_source("file")
        (self.fixture.repository / "managed").unlink()
        self.fixture.commit("withdraw the replaced file")
        check_source("absent")

    def test_diff_shows_empty_file_creation_and_exits_2_on_malformed_json(self) -> None:
        self.fixture.configure_merge("settings.json", mode="0600")
        self.fixture.write(".empty-marker", "")
        self.fixture.write("settings.json", '{"theme":"dark"}\n')
        self.fixture.commit("empty and keys")

        # Creating an empty file produces explicit non-blank diff output.
        code, out, err = self.fixture.run(["diff", "self", "--path", ".empty-marker"])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("diff .empty-marker", out)
        self.assertIn("installed: absent", out)
        self.assertIn("source: empty file", out)

        self.assertEqual(self.fixture.run(["deploy"])[0], 0)
        (self.fixture.repository / ".empty-marker").unlink()
        self.fixture.commit("withdraw empty marker")
        code, out, err = self.fixture.run(["diff"])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("installed: empty file", out)
        self.assertIn("source: absent (withdrawn)", out)

        # Malformed installed JSON causes `diff` to exit 2 (not 0!).
        (self.fixture.home / "settings.json").write_text("{not-json\n")
        (self.fixture.home / "settings.json").chmod(0o600)
        code, out, err = self.fixture.run(["diff", "self", "--path", "settings.json"])
        self.assertEqual((code, err), (2, ""))
        self.assertIn("invalid JSON document", out)

    def test_plan_json_includes_ownership_actions_and_selection(self) -> None:
        (self.fixture.home / "managed").write_text("desired\n")
        (self.fixture.home / "managed").chmod(0o644)
        code, out, err = self.fixture.run(["plan", "--format", "json"])
        self.assertEqual((code, err), (0, ""))
        data = json.loads(out)
        self.assertEqual(data["selection"], "self")
        target = data["targets"][0]
        self.assertEqual(target["operations"], [])
        self.assertEqual(
            target["ownership_actions"],
            [
                {
                    "action": "claim-ownership",
                    "destination": "managed",
                    "adoption": "whole-file",
                }
            ],
        )
        self.assertIn("later withdrawal", self.fixture.run(["plan"])[1])

    def test_diff_reports_document_mode_without_disclosing_a_replacement_link(
        self,
    ) -> None:
        self.fixture.configure_merge("settings.json", mode="0600")
        self.fixture.write("settings.json", '{"theme":"dark"}')
        self.fixture.commit("shared keys")
        self.assertEqual(self.fixture.run(["deploy"])[0], 0)
        installed = self.fixture.home / "settings.json"
        installed.chmod(0o644)
        code, output, error = self.fixture.run(["diff"])
        self.assertEqual((code, error), (0, ""))
        self.assertIn("installed 0644 (exceeds bound 0600)", output)
        self.assertNotIn("#/theme", output)
        installed.chmod(0o1600)
        code, output, error = self.fixture.run(["diff"])
        self.assertEqual((code, error), (0, ""))
        self.assertIn("installed 1600 (unsupported special mode bits", output)
        self.assertNotIn("exceeds bound", output)
        installed.unlink()
        installed.symlink_to("PRIVATE-LINK-TARGET")
        code, output, error = self.fixture.run(["diff"])
        self.assertEqual((code, error), (0, ""))
        self.assertIn("installed: symbolic-link", output)
        self.assertNotIn("PRIVATE-LINK-TARGET", output)

    def test_first_shared_creation_is_compact_and_restoration_stays_explicit(
        self,
    ) -> None:
        self.fixture.configure_merge("prefs.json")
        self.fixture.write("prefs.json", '{"alias":{"co":"checkout","st":"status"}}\n')
        self.fixture.commit("declare a JSON key")
        code, preview, error = self.fixture.run(["plan"])
        self.assertEqual((code, error), (0, ""))
        self.assertIn("create prefs.json (mode", preview)
        self.assertIn("JSON", preview)
        self.assertNotIn("start managing prefs.json", preview)
        self.assertNotIn("installed: absent", preview)
        code, diff, error = self.fixture.run(["diff", "--path", "prefs.json"])
        self.assertEqual((code, error), (0, ""))
        self.assertIn("#/alias/co", diff)
        self.assertIn('"checkout"', diff)
        self.assertIn("#/alias/st", diff)
        self.assertIn('"status"', diff)
        self.assertIn("absent (file missing)", diff)
        (self.fixture.home / "prefs.json").write_text("{}")
        code, empty, error = self.fixture.run(["diff", "--path", "prefs.json"])
        self.assertEqual((code, error), (0, ""))
        self.assertIn("#/alias/co", empty)
        self.assertNotIn("file missing", empty)
        (self.fixture.home / "prefs.json").unlink()

        self.assertEqual(self.fixture.run(["deploy"])[0], 0)
        (self.fixture.home / "prefs.json").unlink()
        code, preview, error = self.fixture.run(["plan", "--use-source", "prefs.json"])
        self.assertEqual((code, error), (0, ""))
        self.assertIn("#/alias/co", preview)
        self.assertIn('new: "checkout"', preview)
        self.assertIn("#/alias/st", preview)
        self.assertIn('new: "status"', preview)

    def test_diff_shows_empty_structured_document_creation(self) -> None:
        self.fixture.configure_merge("empty.json")
        self.fixture.write("empty.json", "{}\n")
        self.fixture.commit("add empty json")
        code, stdout, stderr = self.fixture.run(
            ["diff", "self", "--path", "empty.json"]
        )
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("diff empty.json (JSON)", stdout)
        self.assertIn("installed: absent", stdout)
        self.assertIn("empty JSON document", stdout)


if __name__ == "__main__":
    unittest.main()
