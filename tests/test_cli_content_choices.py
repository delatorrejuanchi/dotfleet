"""Deliberate destination and key choices through the controller/runtime boundary."""

import json
import pathlib
import stat
import subprocess
import tomllib
import unittest
import unittest.mock

from tests.cli_fixture import CliFixture


def _state_files(root: pathlib.Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def _argv(command: str) -> list[str]:
    return (
        subprocess.check_output(
            ["bash", "-c", "dotfleet() { printf '%s\\0' \"$@\"; }\n" + command],
        )
        .decode()
        .split("\0")[:-1]
    )


def _preview_arguments(output: str, side: str) -> list[list[str]]:
    prefix = f"    preview {side}: "
    return [
        _argv(line[len(prefix) :])
        for line in output.splitlines()
        if line.startswith(prefix)
    ]


class CliContentChoiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = CliFixture()

    def tearDown(self) -> None:
        self.fixture.close()

    def deploy(self, *arguments: str) -> str:
        code, output, error = self.fixture.run(["deploy", "self", *arguments])
        self.assertEqual((code, error), (0, ""), output + error)
        return output

    def test_status_shows_kept_key_beside_an_update_to_the_same_document(self) -> None:
        self.fixture.configure_merge("doc.json", mode="0600")
        self.fixture.write("doc.json", '{"a":1}')
        self.fixture.commit("declare a key")
        self.deploy()
        (self.fixture.home / "doc.json").write_text('{"a":2}')
        self.deploy("--keep-installed", "doc.json#/a")
        self.fixture.write("doc.json", '{"a":1,"b":3}')
        self.fixture.commit("add a sibling")
        code, text, error = self.fixture.run(["status"])
        self.assertEqual((code, error), (0, ""))
        self.assertIn("kept difference in doc.json: #/a", text)

    def test_status_keeps_accepted_differences_visible_when_another_file_blocks(
        self,
    ) -> None:
        self.fixture.write("other", "source")
        self.fixture.commit("add another file")
        self.deploy()
        (self.fixture.home / "other").write_text("installed")
        self.deploy("--keep-installed", "other")
        (self.fixture.home / "managed").write_text("edited")
        code, text, error = self.fixture.run(["status"])
        self.assertEqual((code, error), (2, ""))
        self.assertIn("conflict managed", text)
        self.assertIn("kept difference in other", text)

    def test_expanding_a_scalar_shows_both_values_without_releasing_the_parent(
        self,
    ) -> None:
        self.fixture.configure_merge("prefs.json", mode="0600")
        self.fixture.write("prefs.json", '{"editor":"nano"}')
        self.fixture.commit("declare a scalar")
        self.deploy()
        self.fixture.write("prefs.json", '{"editor":{"name":"vim"}}')
        self.fixture.commit("expand to a table")
        for command in ("plan", "diff"):
            code, text, error = self.fixture.run([command])
            self.assertEqual((code, error), (0, ""))
            self.assertIn('installed: "nano"', text)
            self.assertIn("#/editor/name", text)
            self.assertIn('"vim"', text)
        code, output, error = self.fixture.run(["plan", "--format", "json"])
        self.assertEqual((code, error), (0, ""))
        [target] = json.loads(output)["targets"]
        [action] = target["ownership_actions"]
        self.assertEqual(action["released_keys_present"], [])
        code, text, error = self.fixture.run(
            ["plan", "--keep-installed", "prefs.json#/editor"]
        )
        self.assertEqual((code, error), (0, ""))
        self.assertIn("move the released values", text)

    def test_structured_pointers_distinguish_controls_from_literal_escape_text(
        self,
    ) -> None:
        key = "raw\n\x1b[31m-literal\\u001b"
        self.fixture.configure_merge("settings.json", mode="0600")
        self.fixture.write("settings.json", json.dumps({key: 1}))
        self.fixture.commit("declare a structured key with control characters")
        (self.fixture.home / "settings.json").write_text(json.dumps({key: 2}))
        (self.fixture.home / "settings.json").chmod(0o600)
        code, output, error = self.fixture.run(["plan"])
        self.assertEqual((code, error), (2, ""))
        self.assertNotIn("\x1b", output)
        self.assertIn(r"#/raw\n\u001b[31m-literal\\u001b", output)
        code, output, error = self.fixture.run(["plan", "--format", "json"])
        self.assertEqual((code, error), (2, ""))
        [conflict] = json.loads(output)["targets"][0]["conflicts"]
        self.assertEqual(conflict["pointers"], ["#/" + key])

    def test_adopting_keys_preserves_private_values_and_tightens_permissions(
        self,
    ) -> None:
        self.fixture.configure_merge("settings.json", "settings.toml", mode="0600")
        self.fixture.write("settings.json", '{"owned":1,"added":2}\n')
        self.fixture.write("settings.toml", "owned = 1\nadded = 2\n")
        self.fixture.commit("adopt two merged documents")
        original = '{"owned":0,"PRIVATE_KEY":"PRIVATE_VALUE"}\n'
        installed = self.fixture.home / "settings.json"
        kept = self.fixture.home / "settings.toml"
        installed.write_text(original)
        kept.write_text('owned = 0\nPRIVATE_KEY = "PRIVATE_VALUE"\n')
        installed.chmod(0o444)
        kept.chmod(0o600)

        code, blocked, error = self.fixture.run(["plan"])
        self.assertEqual((code, error), (2, ""))
        self.assertIn("#/owned", blocked)
        self.assertIn("source: 1", blocked)
        self.assertIn("installed: 0", blocked)
        self.assertNotIn("--- installed/", blocked)

        choices = [
            "--use-source",
            "settings.json#/owned",
            "--keep-installed",
            "settings.toml#/owned",
        ]
        code, text, error = self.fixture.run(["plan", *choices])
        self.assertEqual((code, error), (0, ""))
        self.assertIn("mode 0444 -> 0400", text)
        code, record, error = self.fixture.run(["plan", *choices, "--format", "json"])
        self.assertEqual((code, error), (0, ""))
        [target] = json.loads(record)["targets"]
        self.assertEqual(
            [op for op in target["operations"] if op["destination"] == "settings.json"],
            [
                {
                    "action": "update",
                    "destination": "settings.json",
                    "installed_mode": "0444",
                    "new_mode": "0400",
                },
            ],
        )
        deployed = self.deploy(*choices)
        self.assertNotIn("PRIVATE_", blocked + text + record + deployed)
        for content in _state_files(self.fixture.state).values():
            self.assertNotIn(b"PRIVATE_", content)
        self.assertEqual(installed.stat().st_mode & 0o777, 0o400)
        common = {"added": 2, "PRIVATE_KEY": "PRIVATE_VALUE"}
        self.assertEqual(json.loads(installed.read_bytes()), common | {"owned": 1})
        self.assertEqual(tomllib.loads(kept.read_text()), common | {"owned": 0})
        code, status, error = self.fixture.run(["status"])
        self.assertEqual((code, error), (0, ""))
        self.assertIn("clean", status)

    def test_opaque_document_requires_repair_even_when_other_files_can_be_adopted(
        self,
    ) -> None:
        self.fixture.configure_merge("settings.json", mode="0600")
        self.fixture.write("settings.json", '{"theme":"dark"}')
        self.fixture.commit("declare keys")
        (self.fixture.home / "managed").write_text("already here")
        local = self.fixture.home / "settings.json"
        local.mkdir(mode=0o755)
        code, output, _ = self.fixture.run(["plan"])
        self.assertEqual(code, 2, output)
        self.assertIn("settings.json: resource-kind", output)
        self.assertNotIn("chmod", output)
        local.rmdir()
        local.write_text('{"app":"private"}')
        local.chmod(0o644)
        # Overly permissive mode on a merged document auto-tightens instead of blocking.
        code, output, error = self.fixture.run(["plan", "--use-source", "managed"])
        self.assertEqual((code, error), (0, ""), output)
        self.assertNotIn('"private"', output)
        local.write_text("application-private-value")
        local.chmod(0o600)
        code, output, error = self.fixture.run(["plan"])
        self.assertEqual((code, error), (2, ""))
        self.assertIn("invalid-structured-content", output)
        self.assertNotIn("--use-source settings.json", output)
        self.assertNotIn("application-private-value", output)
        self.assertIn("--use-source managed", output)
        local.write_text("{}")
        planned = self.fixture.run(["plan", "--use-source", "managed"])
        self.assertEqual(planned[0], 0, planned)
        self.assertEqual(local.read_text(), "{}")

    def test_only_whole_path_withdrawal_can_leave_an_invalid_document(self) -> None:
        fixture = self.fixture
        name = "settings.json"
        fixture.configure_merge(name)
        fixture.write(name, '{"owned": 1}')
        fixture.commit("declare a merged document")
        self.deploy()
        installed = fixture.home / name
        installed.write_text("invalid private sentinel")
        before = installed.stat()
        keep = ["--keep-installed", name]
        self.assertEqual(fixture.run(["plan", *keep])[0], 1)
        (fixture.repository / name).unlink()
        fixture.write(
            ".dotfleet/source.toml",
            f'schema_version = 1\nsource_id = "{fixture.source_id}"\n',
        )
        fixture.commit("withdraw the merged document")

        self.assertEqual(fixture.run(["plan", "--use-source", name])[0], 1)
        for args in ([], ["--keep-installed", name + "#/owned"]):
            code, output, error = fixture.run(["plan", *args])
            self.assertEqual((code, error), (2, ""))
            self.assertIn("invalid-structured-content", output)
            self.assertNotIn("sentinel", output)
            self.assertFalse(_preview_arguments(output, "source"))
            [preview] = _preview_arguments(output, "installed")
            self.assertEqual(preview[-2:], keep)
            self.assertNotIn(name + "#/owned", preview)

        code, text, error = fixture.run(preview)
        self.assertEqual((code, error), (0, ""), text)
        self.assertIn("leave the installed file in place", text)
        code, raw, error = fixture.run([*preview, "--format", "json"])
        self.assertEqual((code, error), (0, ""), raw)
        self.assertNotIn("sentinel", text + raw)
        [target] = json.loads(raw)["targets"]
        self.assertEqual(target["operations"], [])
        [release] = target["ownership_actions"]
        self.assertEqual(release["action"], "release-ownership")
        self.assertNotIn("released_keys_present", release)
        self.assertEqual(
            target["resolutions"],
            [{"choice": "installed", "destination": name, "pointers": []}],
        )
        self.deploy(*keep)
        self.assertEqual(installed.read_text(), "invalid private sentinel")
        self.assertEqual(installed.stat().st_ino, before.st_ino)
        self.assertEqual(installed.stat().st_mode, before.st_mode)
        self.assertEqual(fixture.run(["diff"]), (0, "", ""))
        self.assertEqual(fixture.run(["plan", *keep])[0], 1)

    def test_withdrawal_can_only_release_incompatible_occupants(self) -> None:
        fixture = self.fixture
        fixture.configure_merge("settings.json")
        fixture.write("settings.json", '{"owned": 1}')
        fixture.commit("declare shared keys")
        self.deploy()

        keys = fixture.home / "settings.json"
        keys.unlink()
        outside = fixture.home.parent / "local"
        outside.write_text("private")
        keys.symlink_to("../local")
        alias = fixture.home / "alias"
        alias.hardlink_to(fixture.home / "managed")
        for name in ("managed", "settings.json"):
            (fixture.repository / name).unlink()
        fixture.write(
            ".dotfleet/source.toml",
            'schema_version = 1\nsource_id = "example/dotfiles"\n',
        )
        fixture.commit("withdraw both paths")

        code, output, error = fixture.run(["plan"])
        self.assertEqual((code, error), (2, ""))
        self.assertNotIn("--use-source", output)
        denied = ["deploy", "--use-source", "managed", "--use-source", "settings.json"]
        self.assertEqual(fixture.run(denied)[0], 2)
        [keep] = _preview_arguments(output, "installed")
        code, output, error = fixture.run(keep)
        self.assertEqual((code, error), (0, ""))
        self.assertIn("no managed file changes", output)
        self.assertIn("stop managing keys #/owned", output)
        self.assertEqual(fixture.run(["deploy", *keep[1:]])[0], 0)
        self.assertEqual(keys.readlink(), pathlib.Path("../local"))
        self.assertEqual(outside.read_text(), "private")
        self.assertTrue(alias.samefile(fixture.home / "managed"))
        self.assertEqual(alias.read_text(), "desired\n")
        _, output, _ = fixture.run(["status", "--format", "json"])
        self.assertEqual(json.loads(output)["targets"][0]["resources"], [])

    def test_link_climbing_above_home_must_be_moved_aside(self) -> None:
        link = self.fixture.home / "managed"
        link.symlink_to("../shared/app")
        code, output, error = self.fixture.run(["plan"])
        self.assertEqual((code, error), (2, ""))
        self.assertIn("external-symbolic-link", output)
        self.assertNotIn("--keep-installed", output)
        self.assertNotIn("--use-source", output)
        code, _, _ = self.fixture.run(["deploy", "--use-source", "managed"])
        self.assertEqual(code, 2)
        self.assertEqual(link.readlink(), pathlib.Path("../shared/app"))

    def test_adoption_hint_preserves_key_choices_and_shell_path_spelling(self) -> None:
        self.fixture.configure_merge("settings.json", mode="0600")
        self.fixture.write("settings.json", '{"café":1}')
        names = ("-café's keys", "line\nwith\\escapes\t")
        for name in names:
            self.fixture.write(name, "source")
            (self.fixture.home / name).write_text("device")
        self.fixture.commit("declare keys and existing files")
        (self.fixture.home / "settings.json").write_text('{"café":2}')
        (self.fixture.home / "settings.json").chmod(0o600)
        key_choice = ["--keep-installed", "settings.json#/café"]
        result = self.fixture.run(["plan", "self", *key_choice])
        self.assertEqual(result[0], 2, result)
        [together] = _preview_arguments(result[1], "source")
        self.assertEqual(together.count("--use-source"), 2)
        self.assertEqual(self.fixture.run(together)[0], 0)
        [keep] = _preview_arguments(result[1], "installed")
        self.assertEqual(keep.count("--keep-installed"), 3)
        result = self.fixture.run(keep)
        self.assertEqual(result[0], 0, result)
        self.assertIn("self [local] applicable", result[1])
        self.assertIn("resolve settings.json choice=installed: #/café", result[1])

    def test_foreign_mapping_is_protected_even_with_a_content_choice(self) -> None:
        self.fixture.configure_merge("settings.json", mode="0600")
        self.fixture.write("settings.json", '{"theme":1}')
        self.fixture.commit("declare an atomic key")
        local = self.fixture.home / "settings.json"
        local.write_text('{"theme":{"unmanaged_secret_key":"device-secret"}}')
        local.chmod(0o600)
        for args in (
            [],
            ["--use-source", "settings.json#/theme"],
        ):
            with self.subTest(args=args):
                code, output, error = self.fixture.run(["plan", *args])
                self.assertEqual((code, error), (2, ""))
                self.assertIn("would affect 1 unmanaged key", output)
                self.assertNotIn("unmanaged_secret_key", output)
                self.assertIn("ownership-scope", output)
                self.assertNotIn("device-secret", output)
                [keep] = _preview_arguments(output, "installed")
                self.assertEqual(self.fixture.run(keep)[0], 0, keep)
                self.assertEqual(_preview_arguments(output, "source"), [])
        self.assertEqual(
            json.loads(local.read_bytes()),
            {"theme": {"unmanaged_secret_key": "device-secret"}},
        )

    def test_missing_document_choice_stops_if_the_file_reappears(self) -> None:
        self.fixture.configure_merge("settings.json")
        self.fixture.write("settings.json", '{"ui":{"zoom":1}}')
        self.fixture.commit("manage a key")
        self.deploy()
        local = self.fixture.home / "settings.json"
        local.unlink()
        code, output, error = self.fixture.run(["plan"])
        self.assertEqual((code, error), (2, ""))
        [take] = _preview_arguments(output, "source")
        [keep] = _preview_arguments(output, "installed")
        self.assertEqual(keep[-2:], ["--keep-installed", "settings.json"])
        self.deploy(*keep[2:])
        self.assertFalse(local.exists())
        self.assertIn("clean", self.fixture.run(["status"])[1])
        self.assertEqual(self.fixture.run(take)[0], 0)

        content = '{"ui":{"zoom":9},"private":"KEEP"}'
        local.write_text(content)
        revision = self.fixture.git("rev-parse", "HEAD")
        self.fixture.write("managed", "newer\n")
        self.fixture.commit("advance checkout")
        for stale in (take, keep):
            code, output, error = self.fixture.run(["deploy", *stale[1:]])
            self.assertEqual((code, output), (1, ""))
            retry = _argv(error.split("Preview without choices: ")[1])
            self.assertEqual(
                retry,
                [
                    "plan",
                    "self",
                    "--source",
                    str(self.fixture.repository.resolve()),
                    "--commit",
                    revision,
                ],
            )
            code, report, err = self.fixture.run(retry)
            self.assertEqual((code, err), (2, ""))
            self.assertIn("settings.json#/ui/zoom", report)
            self.assertEqual(local.read_text(), content)

    def test_missing_table_offers_keys_separately(self) -> None:
        self.fixture.configure_merge("settings.json")
        self.fixture.write("settings.json", '{"ui":{"zoom":1,"theme":2}}')
        self.fixture.commit("manage a table")
        self.deploy()
        path = self.fixture.home / "settings.json"
        path.write_text('{"local":true}')
        code, output, error = self.fixture.run(["plan"])
        self.assertEqual((code, error), (2, ""))
        [take] = _preview_arguments(output, "source")
        self.assertEqual(
            take[-4:],
            [
                "--use-source",
                "settings.json#/ui/theme",
                "--use-source",
                "settings.json#/ui/zoom",
            ],
        )
        code, _, error = self.fixture.run(
            ["deploy", "--use-source", "settings.json#/ui"]
        )
        self.assertEqual(code, 1)
        self.assertIn("Name a key", error)
        self.deploy(
            "--use-source",
            "settings.json#/ui/theme",
            "--keep-installed",
            "settings.json#/ui/zoom",
        )
        self.assertEqual(
            json.loads(path.read_text()), {"ui": {"theme": 2}, "local": True}
        )

    def test_a_withdrawn_file_that_is_already_absent_needs_no_keep(self) -> None:
        self.deploy()
        (self.fixture.home / "managed").unlink()
        (self.fixture.repository / "managed").unlink()
        self.fixture.commit("withdraw the file")
        code, output, error = self.fixture.run(["status"])
        self.assertEqual((code, error), (0, ""), output)
        self.assertIn("managed: stop managing (already absent)", output)
        self.assertNotIn("matches source", output)
        self.assertIn("already absent", self.fixture.run(["status", "--explain"])[1])
        self.deploy()
        self.assertFalse((self.fixture.home / "managed").exists())
        code, output, error = self.fixture.run(["status", "--format", "json"])
        self.assertEqual((code, error), (0, ""))
        [account] = json.loads(output)["targets"]
        self.assertEqual((account["status"], account["resources"]), ("clean", []))

    def test_changed_defaults_reach_managed_files_and_widen_only_with_approval(
        self,
    ) -> None:
        manifest = ".dotfleet/source.toml"
        header = 'schema_version = 1\nsource_id = "example/dotfiles"\n'
        path = self.fixture.home / "managed"
        self.deploy()
        self.fixture.write(manifest, header + '[defaults]\nmode = "0600"\n')
        self.fixture.commit("tighten permissions")
        self.assertIn(
            "replace, mode 0600 from [defaults]",
            self.fixture.run(["check", "--explain"])[1],
        )
        self.assertIn("installed 0644 -> source 0600", self.fixture.run(["diff"])[1])
        self.deploy()
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

        self.fixture.write(manifest, header)
        self.fixture.commit("restore the built-in mode")
        code, raw, error = self.fixture.run(["status", "--format", "json"])
        self.assertEqual((code, error), (2, ""), raw)
        [resource] = json.loads(raw)["targets"][0]["resources"]
        self.assertEqual(resource["source_change"]["state"], "different")
        self.assertEqual(resource["installed_change"]["state"], "equal")
        self.assertIn("installed 0600 -> source 0644", self.fixture.run(["diff"])[1])
        self.assertEqual(self.fixture.run(["deploy"])[0], 2)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.deploy("--keep-installed", "managed")
        self.assertIn("clean", self.fixture.run(["plan"])[1])
        self.deploy("--use-source", "managed")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)

    def test_kept_mode_withdrawal_and_explicit_restoration_on_a_real_account(
        self,
    ) -> None:
        path = self.fixture.home / "managed"
        path.write_bytes(b"desired\n")
        path.chmod(0o600)
        code, explanation, _ = self.fixture.run(["status", "--explain"])
        self.assertEqual(code, 2)
        self.assertIn("installed content matches source", explanation)
        self.assertIn("permissions: installed 0600, source 0644", explanation)
        self.deploy("--keep-installed", "managed")
        code, summary, _ = self.fixture.run(["status"])
        self.assertEqual(code, 0, summary)
        self.assertIn("kept permissions for managed", summary)
        self.assertNotIn("kept difference in managed", summary)
        source = self.fixture.repository / "managed"
        source.unlink()
        self.fixture.commit("withdraw the file")
        code, output, _ = self.fixture.run(["plan"])
        self.assertEqual(code, 0, output)
        self.assertIn("stop managing managed", output)
        self.assertNotIn("  remove managed", output)
        self.assertIn("leave the installed file in place", output)
        path.chmod(0o640)
        code, output, _ = self.fixture.run(["plan"])
        self.assertEqual(code, 2, output)
        self.assertIn("local-edit-on-withdrawal", output)
        [restore] = _preview_arguments(output, "source")
        self.assertIn("  remove managed", self.fixture.run(restore)[1])
        self.assertEqual(path.read_bytes(), b"desired\n")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)

        source.write_bytes(b"desired\n")
        source.chmod(0o755)
        self.fixture.commit("declare executable mode")
        code, raw, _ = self.fixture.run(["status", "--format", "json"])
        self.assertEqual(code, 2)
        [resource] = json.loads(raw)["targets"][0]["resources"]
        for field in (
            "kept_difference",
            "current_source_difference",
            "installed_change",
            "source_change",
        ):
            self.assertEqual(resource[field]["state"], "different", field)
        self.assertEqual(
            resource["kept_mode"], {"accepted": "0600", "previous_source": "0644"}
        )
        self.assertEqual(
            resource["mode_difference"],
            {"state": "different", "installed": "0640", "source": "0755"},
        )
        code, output, _ = self.fixture.run(["plan"])
        self.assertEqual(code, 2, output)
        self.assertIn("file-permissions", output)
        [restore] = _preview_arguments(output, "source")
        code, reviewed, _ = self.fixture.run(restore)
        self.assertEqual(code, 0, reviewed)
        self.assertIn("mode managed 0640 -> 0755", reviewed)
        self.assertIn("end the exception for permissions", reviewed)
        self.deploy(*restore[2:])
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o755)
        self.assertIn("clean", self.fixture.run(["plan"])[1])

    def test_keeping_a_whole_file_protects_its_permissions_and_contents(self) -> None:
        self.deploy()
        path = self.fixture.home / "managed"
        path.chmod(0o600)
        self.fixture.write("managed", "updated\n")
        self.fixture.commit("update content while permissions drift")

        code, blocked, error = self.fixture.run(["plan"])
        self.assertEqual((code, error), (2, ""), blocked)
        self.assertIn("Installed mode 0600", blocked)
        [keep] = _preview_arguments(blocked, "installed")
        code, plan, error = self.fixture.run(keep)
        self.assertEqual((code, error), (0, ""), plan)
        self.assertIn("accept installed permissions 0600", plan)
        self.assertIn("unchanged", plan)
        self.assertIn("declined-source", plan)
        code, raw, error = self.fixture.run([*keep, "--format", "json"])
        self.assertEqual((code, error), (0, ""))
        [target] = json.loads(raw)["targets"]
        self.assertEqual(target["operations"], [])
        [decision] = target["resolutions"]
        self.assertEqual(decision["choice"], "installed")
        self.assertNotIn("permissions_only", decision)
        self.deploy(*keep[2:])
        self.assertEqual(path.read_text(), "desired\n")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_fresh_chmod_blocks_withdrawal_of_an_ordinary_whole_file(self) -> None:
        self.deploy()
        path = self.fixture.home / "managed"
        path.chmod(0o600)
        (self.fixture.repository / "managed").unlink()
        self.fixture.commit("withdraw the unchanged file")
        code, output, _ = self.fixture.run(["plan"])
        self.assertEqual(code, 2, output)
        self.assertIn("Installed mode 0600", output)
        self.assertIn("0644", output)
        [keep] = _preview_arguments(output, "installed")
        self.deploy(*keep[2:])
        self.assertEqual(path.read_bytes(), b"desired\n")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertIn("clean", self.fixture.run(["plan"])[1])

    def test_resolve_only_named_keys_in_a_shared_document(self) -> None:
        self.fixture.configure_merge("settings.json", mode="0600")
        self.fixture.write("settings.json", '{"ui":{"font":"a","theme":"b"}}')
        self.fixture.commit("enroll the shared keys")
        self.deploy()
        installed = self.fixture.home / "settings.json"
        installed.write_text('{"ui":{"theme":"device","font":"local"},"unowned":42}')
        self.fixture.write(
            "settings.json", '{"ui":{"font":"next","theme":"dark"},"added":true}'
        )
        self.fixture.commit("change two owned keys and add one")
        theme = ["--keep-installed", "settings.json#/ui/theme"]
        font = ["--use-source", "settings.json#/ui/font"]
        before = _state_files(self.fixture.state)
        code, output, error = self.fixture.run(["plan", "self", *theme])
        self.assertEqual((code, error), (2, ""), output)
        self.assertIn("#/ui/font (changed locally)", output)
        self.assertEqual(_state_files(self.fixture.state), before)
        self.assertEqual(json.loads(installed.read_bytes())["ui"]["font"], "local")

        self.deploy(*theme, *font)
        kept = {"ui": {"theme": "device", "font": "next"}, "unowned": 42}
        self.assertEqual(json.loads(installed.read_bytes()), kept | {"added": True})
        status, text, error = self.fixture.run(["status", "self"])
        self.assertEqual((status, error), (0, ""), text)
        self.assertIn("clean", text)

        # Keep a second key, then return only that one to the source.
        installed.write_text(json.dumps(kept | {"added": False}))
        self.deploy("--keep-installed", "settings.json#/added")
        self.assertIn(
            "kept difference in settings.json: #/added, #/ui/theme",
            self.fixture.run(["status", "self"])[1],
        )
        before = _state_files(self.fixture.state)
        for refused in ("#/unowned", "#/absent"):
            with self.subTest(refused=refused):
                code, _, error = self.fixture.run(
                    ["plan", "self", "--use-source", "settings.json" + refused]
                )
                self.assertEqual(code, 1)
                self.assertIn("declares no such key", error)
        # Overly permissive merged document mode auto-tightens during deploy.
        installed.chmod(0o644)
        self.assertEqual(_state_files(self.fixture.state), before)

        broad = self.fixture.run(["plan", "--use-source", "settings.json"])
        narrow = self.fixture.run(["plan", "--use-source", "settings.json#/added"])
        self.assertEqual(broad[0], 1)
        self.assertIn("choose individual keys", broad[2])
        self.assertIn("replaces earlier local choices for #/added", narrow[1])
        self.assertNotIn("#/ui/theme", narrow[1])
        code, raw, error = self.fixture.run(
            ["plan", "--use-source", "settings.json#/added", "--format", "json"]
        )
        self.assertEqual((code, error), (0, ""))
        [decision] = json.loads(raw)["targets"][0]["resolutions"]
        self.assertEqual(decision["overridden_keys"], ["#/added"])
        self.deploy("--use-source", "settings.json#/added")
        self.assertEqual(json.loads(installed.read_bytes()), kept | {"added": True})
        self.assertEqual(stat.S_IMODE(installed.stat().st_mode), 0o600)
        text = self.fixture.run(["status", "self"])[1]
        self.assertIn("clean", text)
        self.assertIn("kept difference in settings.json: #/ui/theme\n", text)
        self.assertNotIn("#/added", text)
        detail = self.fixture.run(["status", "--explain"])[1]
        self.assertIn("previous source): different: #/ui/theme\n", detail)
        self.assertIn("clean", self.deploy("--use-source", "settings.json#/added"))

    def test_preview_includes_every_key_and_leaves_protected_children_intact(
        self,
    ) -> None:
        self.fixture.configure_merge("prefs.json")
        keys = [f"key{i}" for i in range(12)]
        self.fixture.write("prefs.json", json.dumps(dict.fromkeys(keys, 1)))
        self.fixture.commit("declare twelve keys")
        path = self.fixture.home / "prefs.json"
        protected = {"key11": {"private_preference": "PRIVATE_SENTINEL"}}
        local = dict.fromkeys(keys, 0) | protected
        path.write_text(json.dumps(local))
        code, text, error = self.fixture.run(["plan"])
        self.assertEqual((code, error), (2, ""))
        self.assertIn("replacing #/key11", text)
        code, raw, error = self.fixture.run(["plan", "--format", "json"])
        self.assertEqual((code, error), (2, ""))
        [conflict] = json.loads(raw)["targets"][0]["conflicts"]
        self.assertEqual(len(conflict["key_options"]), len(keys))
        self.assertNotIn("PRIVATE_SENTINEL", text + raw)
        self.assertNotIn("private_preference", text + raw)
        [keep] = _preview_arguments(text, "installed")
        self.assertEqual(keep.count("--keep-installed"), 12)
        self.assertEqual(self.fixture.run(keep)[0], 0)
        [take] = _preview_arguments(text, "source where allowed")
        self.assertEqual(take.count("--use-source"), 11)
        self.assertEqual(take.count("--keep-installed"), 1)
        self.assertEqual(self.fixture.run(take)[0], 0)
        self.deploy(*take[2:])
        self.assertEqual(
            json.loads(path.read_text()),
            dict.fromkeys(keys, 1) | protected,
        )

    def test_combined_preview_cannot_settle_a_new_conflict_elsewhere(self) -> None:
        for index in range(9):
            name = f"f{index}"
            self.fixture.write(name, "source")
            (self.fixture.home / name).write_text("local")
        self.fixture.commit("add nine files")
        code, out, err = self.fixture.run(["plan"])
        self.assertEqual((code, err), (2, ""))
        [preview] = _preview_arguments(out, "source")
        self.assertEqual(self.fixture.run(preview)[0], 0)
        late = self.fixture.home / "managed"
        late.write_text("new local file")
        code, out, err = self.fixture.run(["deploy", *preview[1:]])
        self.assertEqual((code, err), (2, ""), out)
        self.assertEqual(late.read_text(), "new local file")
        self.assertEqual((self.fixture.home / "f1").read_text(), "local")

    def test_blocked_plan_names_waiting_changes_and_previews_listed_choices(
        self,
    ) -> None:
        self.fixture.configure_merge("locked.json", mode="0600")
        for name in ("a", "b"):
            self.fixture.write(name, f"source {name}\n")
            (self.fixture.home / name).write_text(f"device {name}\n")
        self.fixture.write("fresh", "source\n")
        self.fixture.write("locked.json", '{"owned":1}')
        self.fixture.commit("add new files and two that already exist on the account")
        locked = self.fixture.home / "locked.json"
        locked.write_text("{invalid")
        locked.chmod(0o600)

        code, output, error = self.fixture.run(["plan"])
        self.assertEqual((code, error), (2, ""), output)
        self.assertIn("blocked (conflicts in 3 destinations)", output)
        self.assertIn("waiting until", output)
        self.assertIn("create fresh", output)
        self.assertIn("create managed", output)
        [keep] = _preview_arguments(output, "installed")
        [use] = _preview_arguments(output, "source")
        self.assertLess(output.index("device b"), output.index("dotfleet plan"))
        pinned = [
            *("plan", "self", "--source", str(self.fixture.repository.resolve())),
            *("--commit", self.fixture.git("rev-parse", "HEAD")),
        ]
        self.assertEqual(
            keep, [*pinned, "--keep-installed", "a", "--keep-installed", "b"]
        )
        self.assertEqual(use, [*pinned, "--use-source", "a", "--use-source", "b"])

        code, output, error = self.fixture.run(use)
        self.assertEqual((code, error), (2, ""), output)
        self.assertIn("blocked (conflicts in 1 destination)", output)
        self.assertIn("locked.json: invalid-structured-content", output)
        self.assertIn("2 create 2 update 0 remove", output)
        self.assertEqual((self.fixture.home / "a").read_text(), "device a\n")

        locked.write_text("{}")
        self.assertEqual(self.fixture.run(use)[0], 0)
        self.deploy(*use[2:])
        self.assertEqual((self.fixture.home / "a").read_text(), "source a\n")
        self.assertEqual((self.fixture.home / "b").read_text(), "source b\n")

    def test_withdrawal_offers_only_keep_when_an_application_added_children(
        self,
    ) -> None:
        self.fixture.configure_merge("settings.json", mode="0600")
        self.fixture.write("settings.json", '{"group":1}')
        self.fixture.commit("declare an atomic key")
        self.deploy()
        path = self.fixture.home / "settings.json"
        installed = b'{"group":{"localOnly":7}}'
        path.write_bytes(installed)
        (self.fixture.repository / "settings.json").unlink()
        self.fixture.configure_merge()
        self.fixture.commit("withdraw the document")

        code, output, error = self.fixture.run(["plan"])
        self.assertEqual(code, 2)
        self.assertEqual(error, "")
        self.assertEqual(_preview_arguments(output, "source"), [])
        [keep] = _preview_arguments(output, "installed")
        self.assertEqual(keep[-2:], ["--keep-installed", "settings.json#/group"])
        code, raw, error = self.fixture.run(["plan", "--format", "json"])
        self.assertEqual((code, error), (2, ""))
        [conflict] = json.loads(raw)["targets"][0]["conflicts"]
        self.assertEqual(conflict["choices"], ["installed"])
        self.assertEqual(conflict["key_options"][0]["pointer"], "#/group")
        self.assertEqual(self.fixture.run(keep)[0], 0)
        code, _, deploy_err = self.fixture.run(["deploy", "self", *keep[2:]])
        self.assertEqual(code, 0)
        self.assertEqual(deploy_err, "")
        self.assertEqual(path.read_bytes(), installed)
        self.assertIn("clean", self.fixture.run(["plan"])[1])

    def test_plan_and_deploy_name_key_removals_beyond_preview_limits(self) -> None:
        self.fixture.configure_merge("settings.json")
        keys = {f"a{i}": None for i in range(9)}
        initial = keys | {"keep": 1, "gone": 2}
        self.fixture.write("settings.json", json.dumps(initial))
        self.fixture.commit("manage the keys")
        self.deploy()
        self.fixture.write("settings.json", "{}")
        self.fixture.commit("withdraw all keys")
        installed = self.fixture.home / "settings.json"
        choice = ["--keep-installed", "settings.json#/keep"]
        for size in (1, 70_000):
            with self.subTest(size=size):
                local = {"HIDDEN_FIELD": "x" * size, "keep": 1}
                installed.write_text(json.dumps(keys | local))
                code, text, error = self.fixture.run(["plan", *choice])
                self.assertEqual((code, error), (0, ""))
                self.assertIn("1 update 0 remove", text)
                self.assertIn("9 key removals", text)
                self.assertIn("remove keys #/a0", text)
                self.assertIn("kept installed: 1", text)
                self.assertIn("installed: null", text)
                self.assertIn("released keys present after deployment: #/keep", text)
                [command] = [
                    line.strip()
                    for line in text.splitlines()
                    if line.strip().startswith("dotfleet plan")
                ]
                self.assertEqual(_argv(command).count("--keep-installed"), 10)
                self.assertNotIn("HIDDEN_FIELD", text)
        for command in ("plan", "deploy"):
            code, raw, error = self.fixture.run([command, *choice, "--format", "json"])
            self.assertEqual((code, error), (0, ""))
            [target] = json.loads(raw)["targets"]
            [operation] = target["operations"]
            self.assertEqual(operation["removed_keys"], [f"#/{k}" for k in keys])
            if command == "plan":
                [action] = target["ownership_actions"]
                self.assertEqual(action["released_keys_present"], ["#/keep"])
                self.assertEqual(
                    action["key_changes"]["released_pointers"],
                    [f"#/{key}" for key in sorted(initial)],
                )
            self.assertNotIn("HIDDEN_FIELD", raw)
        self.assertEqual(json.loads(installed.read_bytes()), local)

    def test_withdrawing_a_required_field_can_leave_an_empty_table(self) -> None:
        self.fixture.configure_merge("settings.toml")
        self.fixture.write(
            "settings.toml", '[servers.docs]\nurl = "example"\n[other]\nx = 1\n'
        )
        self.fixture.commit("declare two tables")
        self.deploy()
        installed = self.fixture.home / "settings.toml"
        installed.write_text(installed.read_text() + 'private = "sentinel"\n')
        self.fixture.write("settings.toml", "zoom = 1\n")
        self.fixture.commit("withdraw the table fields")
        code, out, error = self.fixture.run(["plan"])
        self.assertEqual((code, error), (0, ""), out)
        self.assertIn("empty after deployment: #/servers/docs", out)
        code, raw, error = self.fixture.run(["plan", "--format", "json"])
        self.assertEqual((code, error), (0, ""), raw)
        [action] = json.loads(raw)["targets"][0]["ownership_actions"]
        self.assertEqual(action["empty_parents"], ["#/servers/docs"])
        self.assertNotIn("sentinel", out + raw)
        [command] = [
            line.strip()
            for line in out.splitlines()
            if line.strip().startswith("dotfleet plan")
        ]
        keep = _argv(command)
        self.assertIn("settings.toml#/servers/docs/url", keep)
        code, out, error = self.fixture.run(keep)
        self.assertEqual((code, error), (0, ""), out)
        self.assertNotIn("empty after deployment", out)

        # The application already removed both fields. Only ownership changes.
        content = 'zoom = 1\n[servers.docs]\n[other]\nprivate = "sentinel"\n'
        installed.write_text(content)
        code, out, error = self.fixture.run(["plan"])
        self.assertEqual((code, error), (0, ""), out)
        self.assertIn("empty after deployment: #/servers/docs", out)
        code, raw, error = self.fixture.run(["plan", "--format", "json"])
        self.assertEqual((code, error), (0, ""), raw)
        [target] = json.loads(raw)["targets"]
        self.assertEqual(target["operations"], [])
        self.assertNotIn("--keep-installed", out)
        [action] = target["ownership_actions"]
        self.assertEqual(action["empty_parents"], ["#/servers/docs"])
        keys = action["key_changes"]
        self.assertEqual(keys["claimed_pointers"], ["#/zoom"])
        self.assertEqual(keys["released_pointers"], ["#/other/x", "#/servers/docs/url"])
        self.assertNotIn("sentinel", out + raw)
        self.deploy()
        self.assertEqual(installed.read_text(), content)

    def test_releasing_one_key_shows_its_installed_value_after_withdrawal(self) -> None:
        self.fixture.configure_merge("settings.json")
        self.fixture.write("settings.json", '{"theme":"dark","font":12}')
        self.fixture.commit("declare two keys")
        self.deploy()
        installed = self.fixture.home / "settings.json"
        local = '{"theme":"dark","font":12,"other":"private-sentinel"}'
        installed.write_text(local)
        self.fixture.write("settings.json", '{"font":12}')
        self.fixture.commit("withdraw the theme")

        keep = ["--keep-installed", "settings.json#/theme"]
        code, plan, error = self.fixture.run(["plan", *keep])
        self.assertEqual((code, error), (0, ""), plan)
        self.assertIn("stop managing keys #/theme", plan)
        self.assertIn('kept installed: "dark"', plan)
        self.assertNotIn("private-sentinel", plan)
        self.deploy(*keep)
        self.assertEqual(installed.read_text(), local)
        self.assertEqual(self.fixture.run(["diff"]), (0, "", ""))

    def test_key_withdrawal_confirms_retained_and_absent_values(self) -> None:
        self.fixture.configure_merge("settings.json", mode="0600")
        self.fixture.write("settings.json", '{"keep":1,"drop":1}')
        self.fixture.commit("declare both keys")
        self.deploy()
        installed = self.fixture.home / "settings.json"
        installed.write_text('{"keep":2,"drop":3,"local":"private-sentinel"}')
        (self.fixture.repository / "settings.json").unlink()
        self.fixture.configure_merge()
        self.fixture.commit("withdraw the document")
        choices = [
            "--keep-installed",
            "settings.json#/keep",
            "--use-source",
            "settings.json#/drop",
        ]
        for command in ("plan", "deploy"):
            code, out, error = self.fixture.run([command, *choices])
            self.assertEqual(code, 0, out + error)
            self.assertEqual(error, "")
            self.assertNotIn("private-sentinel", out + error)
            self.assertIn("1 key removal", out)
            if command == "plan":
                self.assertIn("remove keys #/drop", out)
                self.assertIn("kept installed: 2", out)
                self.assertIn("new: absent", out)
        self.assertEqual(
            json.loads(installed.read_bytes()), {"keep": 2, "local": "private-sentinel"}
        )

    def test_two_sources_share_keys_and_either_checkout_can_be_offline(
        self,
    ) -> None:
        private = CliFixture()
        self.addCleanup(private.close)
        rules = (
            '[[rule]]\npaths = ["settings.json"]\nstrategy = "merge"\nmode = "0600"\n'
        )
        for fixture, name, keys in (
            (self.fixture, "dotfiles", {"theme": "light", "font": 12}),
            (private, "private", {"workspace": "example"}),
        ):
            fixture.write(
                ".dotfleet/source.toml",
                f'schema_version = 1\nsource_id = "example/{name}"\n' + rules,
            )
            fixture.write("settings.json", json.dumps(keys))
            if fixture is private:
                (fixture.repository / "managed").unlink()
                fixture.write("work-only", "private configuration\n")
            fixture.commit("configure keys")
        self.deploy()
        document = self.fixture.home / "settings.json"
        document.write_text('{"theme":"light","font":12,"device":42}')
        private_args = ["--source", str(private.repository)]
        self.deploy(*private_args)
        self.assertEqual(
            json.loads(document.read_bytes()),
            {"theme": "light", "font": 12, "device": 42, "workspace": "example"},
        )

        hidden = private.repository.with_name("offline")
        private.repository.rename(hidden)
        self.fixture.write("settings.json", '{"theme":"dark","font":14}')
        self.fixture.commit("update public keys without the private checkout")
        self.deploy()
        self.assertEqual(
            (self.fixture.home / "work-only").read_text(), "private configuration\n"
        )
        hidden.rename(private.repository)
        self.assertIn("clean", self.fixture.run(["status", *private_args])[1])
        private.write("settings.json", '{"workspace":"example","font":14}')
        private.git("commit", "-am", "accept the same font")
        self.deploy(*private_args)
        private.write("settings.json", '{"workspace":"example","font":16}')
        private.git("commit", "-am", "change the font")
        self.deploy(*private_args)
        code, out, error = self.fixture.run(["plan"])
        self.assertEqual(code, 2, out + error)
        self.assertIn("#/font", out)
        self.assertNotIn("workspace", out)
        self.assertNotIn("device", out)
        self.deploy("--keep-installed", "settings.json#/font")
        self.assertEqual(
            json.loads(document.read_bytes()),
            {"theme": "dark", "font": 16, "device": 42, "workspace": "example"},
        )
        self.assertIn("clean", self.fixture.run(["status"])[1])

    def test_unspecified_conflict_blocks_the_complete_target(self) -> None:
        self.fixture.write("other", "desired other\n")
        self.fixture.commit("add resource")
        self.deploy()
        (self.fixture.home / "managed").write_text("local managed\n")
        (self.fixture.home / "other").write_text("local other\n")
        before = _state_files(self.fixture.state)
        code, _, error = self.fixture.run(["deploy", "self", "--use-source", "managed"])
        self.assertEqual((code, error), (2, ""))
        self.assertEqual(_state_files(self.fixture.state), before)
        self.assertEqual((self.fixture.home / "managed").read_text(), "local managed\n")
