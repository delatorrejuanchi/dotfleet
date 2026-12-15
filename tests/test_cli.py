"""Core non-interactive CLI workflows and operational errors."""

import contextlib
import importlib.metadata
import io
import json
import os
import pathlib
import shlex
import signal
import stat
import subprocess
import tomllib
import typing
import unittest
import unittest.mock

from dotfleet import contract
from dotfleet.adapters import target_client, target_transport
from dotfleet.application import fleet, outcomes
from dotfleet.application.controller import Controller
from dotfleet.cli import commands
from dotfleet.contract import accounts, claims
from dotfleet.domain import deployment, failure
from dotfleet.target_runtime import account as runtime_account
from tests import fleet_fixture
from tests.cli_fixture import CliFixture
from tests.source_fixture import RepositoryFixture


def _reject_host_key(
    _command: list[str], errors: typing.BinaryIO
) -> subprocess.Popen[bytes]:
    errors.write(b"Host key verification failed.\n")
    errors.flush()
    return subprocess.Popen(
        ["/bin/sh", "-c", "exit 255"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=errors,
    )


def _tree_snapshot(
    root: pathlib.Path,
) -> dict[str, tuple[str, int, bytes | str | None]]:
    if not root.exists():
        return {}
    result: dict[str, tuple[str, int, bytes | str | None]] = {}
    for path in (root, *root.rglob("*")):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            kind, content = "symbolic-link", str(path.readlink())
        elif stat.S_ISREG(info.st_mode):
            kind, content = "file", path.read_bytes()
        elif stat.S_ISDIR(info.st_mode):
            kind, content = "directory", None
        else:
            kind, content = "special", None
        result[str(path.relative_to(root))] = (
            kind,
            stat.S_IMODE(info.st_mode),
            content,
        )
    return result


def _account_snapshot(
    fixture: CliFixture,
) -> tuple[
    dict[str, tuple[str, int, bytes | str | None]],
    dict[str, tuple[str, int, bytes | str | None]],
]:
    return _tree_snapshot(fixture.home), _tree_snapshot(fixture.state)


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = CliFixture()
        self.addCleanup(self.fixture.close)

    def test_version_and_help_are_available_without_touching_accounts(self) -> None:
        before = _account_snapshot(self.fixture)
        version = importlib.metadata.version("dotfleet")
        code, output, error = self.fixture.run(["--version"])
        self.assertEqual((code, output.strip(), error), (0, f"dotfleet {version}", ""))
        for command, option in (
            ([], "--version"),
            (["check"], "--explain"),
            (["diff"], "--path"),
            (["plan"], "--use-source"),
            (["deploy"], "--keep-installed"),
            (["target", "add"], "--expect-identity"),
        ):
            with self.subTest(command=command):
                code, output, error = self.fixture.run([*command, "--help"])
                self.assertEqual((code, error), (0, ""))
                self.assertIn(option, output)
        self.assertEqual(_account_snapshot(self.fixture), before)

    def test_managed_link_cannot_redirect_the_home_used_to_reach_the_account(
        self,
    ) -> None:
        fixture = self.fixture
        home = fixture.home
        access = home.parent / "current"
        access.symlink_to(home.name)
        (home / "profiles").symlink_to("..")
        (home.parent / "new").mkdir()
        fixture.home = access
        fixture.controller = Controller(
            accounts.AccountLocation.resolve_local({"HOME": str(access)})
        )

        self.assertEqual(fixture.run(["deploy"])[0], 0)

        fixture.write("managed", "changed\n")
        link = fixture.repository / "profiles/current"
        link.parent.mkdir()
        link.symlink_to("new")
        fixture.commit("Change the home selector")
        before = _tree_snapshot(home)
        for command in ("plan", "deploy"):
            with self.subTest(command=command):
                code, output, error = fixture.run(
                    [command, "--use-source", "profiles/current"]
                )
                self.assertEqual(code, 2)
                self.assertIn("target-observation-unsupported", output + error)
                self.assertTrue(access.samefile(home))
                self.assertEqual(_tree_snapshot(home), before)

        self.assertEqual(fixture.run(["deploy", "--commit", "HEAD^"])[0], 0)
        self.assertEqual((access / "managed").read_text(), "desired\n")

    def test_link_to_state_parent_is_managed_as_a_leaf_only(self) -> None:
        fixture = self.fixture
        location = accounts.AccountLocation.from_home(fixture.home, system="darwin")
        fixture.controller = Controller(location)
        link = fixture.repository / "cfg/lib"
        link.parent.mkdir()
        link.symlink_to("../Library")
        fixture.commit("Add Library link")
        self.assertEqual(fixture.run(["deploy"])[0], 0)
        self.assertEqual(fixture.run(["status"])[0], 0)

        link.unlink()
        fixture.commit("Release Library link")
        self.assertEqual(fixture.run(["deploy", "--keep-installed", "cfg/lib"])[0], 0)
        self.assertTrue((fixture.home / "cfg/lib").is_symlink())

        fixture.write("cfg/lib/Application Support/dotfleet/other", "blocked")
        fixture.commit("Attempt to write into state through a link")
        before = _tree_snapshot(fixture.home)
        code, output, error = fixture.run(["deploy"])
        self.assertEqual(code, 2)
        self.assertIn("target-observation-unsupported", output + error)
        self.assertEqual(_tree_snapshot(fixture.home), before)

    def test_invalid_arguments_leave_accounts_untouched(self) -> None:
        # The fixture also rejects any attempt to reach the peer via SSH.
        self.fixture.add_ssh_peer()
        before = _account_snapshot(self.fixture)
        for arguments, detail in (
            (["plan", "--all", "self"], "cannot combine --all"),
            (["plan", "--all", "--use-source", "managed"], "single account"),
            (
                ["deploy", "self", "peer", "--keep-installed", "managed"],
                "single account",
            ),
            (["deploy", "peer", "--use-source=a", "--use-source=a"], "duplicate"),
            (["deploy", "peer", "--use-source=a", "--keep-installed=a#/x"], "file"),
            (["target", "forget", "self"], "cannot be forgotten"),
            (["status", "self", "self"], "must be unique"),
            (["plan", "--comm", "HEAD"], "--comm"),
            (["deploy", "--comm", "HEAD"], "--comm"),
            (["deploy", "--commit=HEAD^", "--commit", "HEAD"], "only once"),
            (
                ["deploy", "--source=other", "--source", str(self.fixture.repository)],
                "only once",
            ),
            (
                ["target", "add", "peer", "--expect-identity=x", "--expect-identity=y"],
                "only once",
            ),
            (
                ["target", "add", "peer", "--expect-identity", "invalid"],
                "--expect-identity",
            ),
            (
                ["deploy", "peer", "--use-source=a", "--keep-installed=a"],
                "conflicting choices",
            ),
            (["deploy", "peer", "--use-source", "../outside"], "relative"),
            (["deploy", "peer", "--use-source", "a#/bad~2escape"], "escape"),
            (
                ["deploy", "peer", "--use-source=a#/x", "--keep-installed=a#/x/y"],
                "overlapping",
            ),
            (["plan", "--use-source", "managed#bad"], "PATH#/key/subkey"),
            (
                ["deploy", "--use-source", "unknown"],
                "no current or previous declaration",
            ),
        ):
            with self.subTest(arguments=arguments):
                code, output, error = self.fixture.run(arguments)
                self.assertEqual((code, output), (1, ""))
                self.assertIn(detail, error)
                self.assertNotIn("target-state-invalid", error)
                self.assertEqual(_account_snapshot(self.fixture), before)

    def test_usage_error_escapes_terminal_controls(self) -> None:
        code, out, error = self.fixture.run(["plan", "--bad-\x1b[31m"])
        self.assertEqual((code, out), (1, ""))
        self.assertNotIn("\x1b", error)
        self.assertIn(r"--bad-\u001b[31m", error)

    def test_target_show_json_keeps_typed_reason_and_detail_for_each_blocker(
        self,
    ) -> None:
        for reason in ("trust-failure", "target-state-invalid"):
            with self.subTest(reason=reason):
                fixture = CliFixture()
                self.addCleanup(fixture.close)
                if reason == "trust-failure":
                    fixture.add_ssh_peer()
                    with unittest.mock.patch.object(
                        target_transport, "_open_session", side_effect=_reject_host_key
                    ):
                        code, output, error = fixture.run(
                            ["target", "show", "--all", "--format", "json"]
                        )
                    rows = {
                        row["selector"]: row for row in json.loads(output)["targets"]
                    }
                    self.assertEqual(rows["self"]["status"], "ok")
                    blocked = rows["peer"]
                else:
                    fixture.state.chmod(0o755)
                    try:
                        code, output, error = fixture.run(
                            ["target", "show", "--format", "json"]
                        )
                    finally:
                        fixture.state.chmod(0o700)
                    [blocked] = json.loads(output)["targets"]
                    self.assertEqual(blocked["selector"], "self")
                self.assertEqual((code, error), (2, ""))
                self.assertEqual(blocked["status"], "blocked")
                self.assertEqual(blocked["reason"], reason)
                self.assertTrue(blocked["detail"])

    def test_interrupt_during_submission_reports_unknown_outcome_and_rechecks(
        self,
    ) -> None:
        for output_format in ("text", "json"):
            with (
                self.subTest(format=output_format),
                unittest.mock.patch.object(
                    target_client.TargetClient, "apply", side_effect=KeyboardInterrupt
                ),
            ):
                code, output, error = self.fixture.run(
                    ["deploy", "--format", output_format]
                )
                self.assertEqual(code, 130)
                if output_format == "json":
                    document = json.loads(output)
                    self.assertEqual(document["interrupted_signal"], "SIGINT")
                    self.assertEqual(document["targets"][0]["status"], "interrupted")
                else:
                    self.assertIn("self: interrupted", error)
                    self.assertIn("dotfleet diff self", error)
                    self.assertIn("dotfleet plan self", error)
                self.assertFalse((self.fixture.home / "managed").exists())

    def test_interrupt_during_write_marks_the_completed_account_applied(self) -> None:
        write = runtime_account.write_ledger

        def interrupt(root: pathlib.Path, ledger: claims.Ledger) -> None:
            os.kill(os.getpid(), signal.SIGINT)
            write(root, ledger)

        with unittest.mock.patch.object(runtime_account, "write_ledger", interrupt):
            code, output, error = self.fixture.run(["deploy", "--format", "json"])
        self.assertEqual((code, error), (130, ""))
        document = json.loads(output)
        self.assertEqual(document["interrupted_signal"], "SIGINT")
        [target] = document["targets"]
        self.assertEqual(target["status"], "applied")
        self.assertEqual(target["interrupted_signal"], "SIGINT")
        self.assertEqual((self.fixture.home / "managed").read_text(), "desired\n")
        self.assertIn("clean", self.fixture.run(["status"])[1])

    def test_read_only_commands_preserve_installed_content_and_private_state(
        self,
    ) -> None:
        before = _account_snapshot(self.fixture)
        for arguments, phrases in (
            (["plan", "self"], ("applicable", "create managed")),
            (["status", "self", "--format", "json"], ()),
            (
                ["check", "--explain"],
                ("managed (replace, mode 0644)",),
            ),
        ):
            with self.subTest(arguments=arguments):
                code, output, error = self.fixture.run(arguments)
                self.assertEqual((code, error), (0, ""))
                for phrase in phrases:
                    self.assertIn(phrase, output)
                if arguments[0] == "status":
                    self.assertEqual(
                        json.loads(output)["targets"][0]["status"], "applicable"
                    )
                self.assertEqual(_account_snapshot(self.fixture), before)
                self.assertFalse((self.fixture.home / "managed").exists())

    def test_bare_commands_select_self_and_all_deploy_continues_past_blocked_peer(
        self,
    ) -> None:
        for deploy_format in ("text", "json"):
            with self.subTest(deploy_format=deploy_format):
                fixture = CliFixture()
                self.addCleanup(fixture.close)
                fixture.add_ssh_peer()
                with unittest.mock.patch.object(
                    target_transport, "_open_session", side_effect=_reject_host_key
                ) as ssh:
                    for arguments in (
                        ["check"],
                        ["status", "--format", "json"],
                        ["diff"],
                        ["plan", "--format", "json"],
                        ["deploy", "--format", deploy_format],
                    ):
                        with self.subTest(arguments=arguments):
                            code, output, error = fixture.run(arguments)
                            self.assertEqual((code, error), (0, ""))
                            self.assertEqual(ssh.call_count, 0)
                            if "json" in arguments:
                                document = json.loads(output)
                                self.assertEqual(document["selection"], "self")
                                [target] = document["targets"]
                                self.assertEqual(target["selector"], "self")
                                if arguments[0] == "deploy":
                                    self.assertEqual(target["status"], "applied")
                                    self.assertIsNone(target["interrupted_signal"])
                            elif arguments[0] == "deploy":
                                self.assertIn("self: applied", output)
                    self.assertEqual(
                        (fixture.home / "managed").read_text(), "desired\n"
                    )
                    (fixture.home / "managed").chmod(0o600)
                    code, output, error = fixture.run(["diff", "--all"])
                    self.assertEqual(code, 2)
                    self.assertIn("self [local]", output)
                    self.assertIn("installed 0600 -> source 0644", output)
                    self.assertNotIn("trust-failure", output)
                    self.assertIn("peer [ssh] blocked trust-failure", error)
                    code, _, error = fixture.run(["diff", "--all", "--path", "typo"])
                    self.assertEqual(code, 1)
                    self.assertIn("matched no destination", error)
                    self.assertIn("peer (trust-failure)", error)
                    (fixture.home / "managed").chmod(0o644)
                    code, output, error = fixture.run(["deploy", "--all"])
                self.assertEqual((code, error), (2, ""))
                self.assertIn("peer: blocked (trust-failure)", output)
                self.assertIn("self: clean", output)
                self.assertGreater(ssh.call_count, 0)

    def test_damaged_history_blocks_this_source_but_keeps_identity_visible(
        self,
    ) -> None:
        self.assertEqual(self.fixture.run(["deploy"])[0], 0)
        ledger = next(self.fixture.state.glob("sources/*.json"))
        ledger.write_text("{")
        before = _account_snapshot(self.fixture)
        for verb in ("plan", "deploy"):
            code, output, error = self.fixture.run([verb])
            self.assertEqual((code, error), (2, ""))
            self.assertIn("blocked", output)
        code, text, error = self.fixture.run(["target", "show"])
        self.assertEqual((code, error), (2, ""))
        self.assertIn("source inventory incomplete", text)
        self.assertIn(str(self.fixture.identity), text)
        code, raw, error = self.fixture.run(["target", "show", "--format", "json"])
        self.assertEqual((code, error), (2, ""))
        [target] = json.loads(raw)["targets"]
        self.assertEqual(target["status"], "incomplete")
        self.assertTrue(target["inventory_error"])
        self.assertEqual(target["target_identity"], str(self.fixture.identity))
        self.assertTrue(target["operating_system"])
        self.assertEqual(before, _account_snapshot(self.fixture))

    def test_check_explanation_escapes_path_controls_and_literal_backslashes(
        self,
    ) -> None:
        path = "data\n\x1b[31m-literal\\u001b"
        self.fixture.write(path, "content")
        code, output, error = self.fixture.run(["check", "--explain"])
        self.assertEqual((code, error), (0, ""))
        self.assertNotIn("\x1b", output)
        self.assertNotIn(path, output)
        self.assertIn(r"data\n\u001b[31m-literal\\u001b", output)

    def test_status_identifies_an_unknown_commit_in_the_selected_checkout(self) -> None:
        status, output, error = self.fixture.run(
            ["status", "self", "--commit", "missing-review-revision"]
        )
        self.assertEqual((status, output), (1, ""))
        self.assertIn("cannot resolve 'missing-review-revision' to a commit", error)

    def test_deploy_applies_non_interactively_with_concise_summary(self) -> None:
        status, stdout, stderr = self.fixture.run(["deploy", "self"])
        self.assertEqual((status, stderr), (0, ""))
        self.assertIn("self: applying", stdout)
        self.assertIn("self: applied", stdout)
        self.assertNotIn("Plan for ", stdout)
        self.assertEqual((self.fixture.home / "managed").read_text(), "desired\n")

    def test_operational_errors_escape_terminal_control_characters(self) -> None:
        with unittest.mock.patch.object(
            self.fixture.controller,
            "list_remotes",
            side_effect=OSError("failure\n\x1b[31mspoof"),
        ):
            code, output, error = self.fixture.run(["target", "list"])
        self.assertEqual((code, output), (1, ""))
        self.assertNotIn("\x1b", error)
        self.assertIn(r"failure\n\u001b[31mspoof", error)

    def test_tracked_dirty_worktree_refused_while_untracked_warns(self) -> None:
        for name in ("untracked", "raw\nname", r"literal\nname"):
            self.fixture.write(name, "ambient\n")
        status, stdout, stderr = self.fixture.run(["plan", "self"])
        self.assertEqual(status, 0)
        self.assertIn("applicable", stdout)
        self.assertIn("untracked files will not be deployed", stderr)
        self.assertIn(r"raw\nname", stderr)
        self.assertIn(r"literal\\nname", stderr)
        self.assertNotIn("raw\nname", stderr)

        self.fixture.git("add", "--", "raw\nname", r"literal\nname")
        self.fixture.write("managed", "dirty tracked\n")
        for command in ("plan", "deploy"):
            with self.subTest(command=command):
                code, _, error = self.fixture.run([command, "self"])
                self.assertEqual(code, 1)
                self.assertIn("clean Git worktree", error)
                self.assertIn("managed", error)
                self.assertIn(r"raw\nname", error)
                self.assertIn(r"literal\\nname", error)
                self.assertFalse((self.fixture.home / "managed").exists())

        explicit_status, explicit_stdout, explicit_stderr = self.fixture.run(
            ["plan", "self", "--commit", "HEAD"]
        )
        self.assertEqual((explicit_status, explicit_stderr), (0, ""))
        self.assertIn("applicable", explicit_stdout)

    def test_empty_source_or_commit_cannot_fall_back_to_current_checkout(self) -> None:
        with contextlib.chdir(self.fixture.repository):
            for option, expected in (
                ("--commit", "commit selector must be nonempty"),
                ("--source", "--source"),
            ):
                with self.subTest(option=option):
                    status, stdout, stderr = self.fixture.run(["deploy", option, ""])
                    self.assertEqual((status, stdout), (1, ""))
                    self.assertIn(expected, stderr)
                    self.assertFalse((self.fixture.home / "managed").exists())

    def test_exclusions_precede_worktree_reads_and_untracked_warnings(self) -> None:
        self.fixture.write(
            ".dotfleet/source.toml",
            'schema_version = 1\nsource_id = "example/dotfiles"\n'
            'exclude = ["*nested", "pipe"]\n',
        )
        self.fixture.write("pipe", "")
        self.fixture.git("add", "pipe")
        self.fixture.git("commit", "-am", "exclude local entries")
        self.fixture.git("init", "-q", "my_nested")
        code, _, error = self.fixture.run(["plan", "self"])
        self.assertEqual((code, error), (0, ""))

        pipe = self.fixture.repository / "pipe"
        pipe.unlink()
        os.mkfifo(pipe)
        code, output, error = self.fixture.run(["check", "--explain"])
        self.assertEqual((code, error), (0, ""))
        self.assertIn("my_nested (excluded by *nested)", output)
        self.assertIn("pipe (excluded by pipe)", output)

    def test_explicit_non_repository_reports_the_source_path(self) -> None:
        path = self.fixture.home
        code, _, error = self.fixture.run(["check", "--source", str(path)])
        self.assertEqual(code, 1)
        self.assertIn(f"cannot open Git repository at {path.resolve()}", error)

    def test_checkout_hint_distinguishes_missing_manifest_from_bad_modifiers(
        self,
    ) -> None:
        self.fixture.write("source checkout##wrong", "")
        code, _, error = self.fixture.run(["check"])
        self.assertEqual(code, 1)
        self.assertIn("unknown source modifier", error)
        self.assertNotIn("--source", error)

        (self.fixture.repository / ".dotfleet/source.toml").unlink()
        code, _, error = self.fixture.run(["check"])
        self.assertEqual(code, 1)
        self.assertIn(".dotfleet/source.toml", error)
        self.assertIn("--source PATH", error)

    def test_worktree_check_includes_git_visible_untracked_content(self) -> None:
        self.fixture.write("untracked", "ambient\n")
        status, stdout, stderr = self.fixture.run(["check"])
        self.assertEqual((status, stderr), (0, ""))
        self.assertIn("2 resources", stdout)

    def test_two_sources_share_and_withdraw_keys_without_disclosing_private_values(
        self,
    ) -> None:
        private = RepositoryFixture()
        self.addCleanup(private.close)
        rule = (
            '[[rule]]\npaths = ["tool.toml", "settings.json"]\n'
            'strategy = "merge"\nmode = "0600"\n'
        )
        for repo, source_id, toml_text, json_text in (
            (
                self.fixture.repository,
                "example/dotfiles",
                'theme = "light"\n',
                '{"theme": "light"}\n',
            ),
            (
                private.path,
                "example/private",
                'profile = "private-value"\n',
                '{"secret": "private-json-value"}\n',
            ),
        ):
            (repo / ".dotfleet/source.toml").write_text(
                f'schema_version = 1\nsource_id = "{source_id}"\n' + rule
            )
            (repo / "tool.toml").write_text(toml_text)
            (repo / "settings.json").write_text(json_text)
        private.commit()
        self.fixture.git("add", ".")
        self.fixture.git("commit", "-m", "Manage the shared theme")
        installed = self.fixture.home / "tool.toml"
        installed.write_text('font = "local"\n')
        installed.chmod(0o600)
        installed_json = self.fixture.home / "settings.json"
        installed_json.write_text('{"app": "local-app"}\n')
        installed_json.chmod(0o600)
        for checkout in (self.fixture.repository, private.path):
            code, out, err = self.fixture.run(
                ["deploy", "self", "--source", str(checkout)]
            )
            self.assertEqual(code, 0, out + err)
        self.assertEqual(
            tomllib.loads(installed.read_text()),
            {"font": "local", "theme": "light", "profile": "private-value"},
        )
        self.assertEqual(
            json.loads(installed_json.read_text()),
            {"app": "local-app", "theme": "light", "secret": "private-json-value"},
        )
        self.fixture.write("tool.toml", 'theme = "dark"\n')
        self.fixture.write("settings.json", '{"theme": "dark"}\n')
        self.fixture.git("commit", "-am", "Change the shared theme")
        for subcmd in (["status", "self"], ["plan", "self"], ["diff", "self"]):
            code, out, err = self.fixture.run(subcmd)
            self.assertEqual(code, 0, out + err)
            for secret in ("private-value", "private-json-value", "local-app"):
                self.assertNotIn(secret, out + err, f"{subcmd} leaked {secret}")
        code, out, err = self.fixture.run(["deploy", "self"])
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("private-value", out + err)
        self.assertNotIn("private-json-value", out + err)
        (private.path / "tool.toml").unlink()
        (private.path / "settings.json").unlink()
        private.write(
            ".dotfleet/source.toml",
            b'schema_version = 1\nsource_id = "example/private"\n',
        )
        private.commit()
        code, out, err = self.fixture.run(
            ["deploy", "self", "--source", str(private.path)]
        )
        self.assertEqual(code, 0, out + err)
        self.assertEqual(
            tomllib.loads(installed.read_text()), {"theme": "dark", "font": "local"}
        )
        self.assertEqual(
            json.loads(installed_json.read_text()),
            {"app": "local-app", "theme": "dark"},
        )

    def test_blocked_status_points_back_to_the_same_account_and_commit(self) -> None:
        (self.fixture.home / "managed").write_text("local edit")
        commit = self.fixture.git("rev-parse", "HEAD")
        code, out, _ = self.fixture.run(["status", "--commit", commit])
        self.assertEqual(code, 2)
        hint = next(
            line.split(": ", 1)[1]
            for line in out.splitlines()
            if "inspect the plan:" in line
        )
        command = shlex.split(hint)
        self.assertEqual(
            command,
            [
                "dotfleet",
                "plan",
                "self",
                "--source",
                str(self.fixture.repository.resolve()),
                "--commit",
                commit,
            ],
        )
        code, out, _ = self.fixture.run(command[1:])
        self.assertEqual(code, 2)
        self.assertIn("--keep-installed managed", out)

    def test_unmatched_rule_path_blocks_check_plan_and_deploy(self) -> None:
        self.fixture.write("keys##template", "{}")
        self.fixture.write(
            ".dotfleet/source.toml",
            'schema_version = 1\nsource_id = "example/dotfiles"\n'
            '[[rule]]\npaths = ["keys", "profile-typo"]\nmode = "0600"\n',
        )
        self.fixture.commit("add rules")
        for cmd in ("check", "plan", "deploy"):
            with self.subTest(cmd=cmd):
                code, _, error = self.fixture.run([cmd])
                self.assertEqual(code, 1)
                self.assertIn("match no included regular file: 'profile-typo'", error)
                self.assertNotIn("'keys'", error)
        self.assertFalse((self.fixture.home / "managed").exists())

    def test_check_renders_both_systems_without_a_local_account(self) -> None:
        self.fixture.write(
            ".dotfleet/source.toml",
            'schema_version = 1\nsource_id = "example/dotfiles"\n'
            '[[rule]]\npaths = ["app/"]\nstrategy = "merge"\n'
            '[[rule]]\npaths = ["app/conf.json"]\nmode = "0600"\n'
            '[[rule]]\npaths = ["managed"]\nstrategy = "replace"\nmode = "0600"\n',
        )
        self.fixture.write(
            "app/conf.json##template",
            '{% if operating_system == "linux" %}{}{% else %}invalid{% endif %}',
        )
        stdout, stderr = io.StringIO(), io.StringIO()
        status = commands.main(
            ["check", "--explain"],
            cwd=self.fixture.repository,
            env={"HOME": ""},
            stdout=stdout,
            stderr=stderr,
        )
        self.assertEqual((status, stderr.getvalue()), (2, ""))
        output = stdout.getvalue()
        self.assertIn("darwin: invalid app/conf.json##template", output)
        self.assertIn("linux: 2 resources", output)
        self.assertIn("managed (rule managed: replace, mode 0600)", output)
        self.assertIn(
            "app/conf.json##template -> app/conf.json "
            "(merge JSON from rule app/, mode 0600 from rule app/conf.json)",
            output,
        )
        for selector in ("self", "--all"):
            self.assertEqual(self.fixture.run(["check", selector])[0], 1)

    def test_confirmed_rejection_is_distinct_from_an_apply_failure(self) -> None:
        for error, expected_status, expected_phrase in (
            (failure.DeploymentRejected("precondition changed"), 2, "rejected before"),
            (failure.TargetNotEnrolled("absent"), 2, "rejected before"),
            (failure.TargetIdentityMismatch("UUID changed"), 2, "rejected before"),
            (OSError("response lost"), 1, "apply failed:"),
        ):
            with (
                self.subTest(error=type(error).__name__),
                unittest.mock.patch.object(
                    target_client.TargetClient, "apply", side_effect=error
                ),
            ):
                status, stdout, stderr = self.fixture.run(["deploy", "self"])
                self.assertEqual((status, stderr), (expected_status, ""))
                self.assertIn(expected_phrase, stdout)
                self.assertEqual(
                    "Changes may be partial" in stdout, expected_status == 1
                )
                self.assertFalse((self.fixture.home / "managed").exists())

    def test_uncertain_release_suggests_only_read_only_inspection(self) -> None:
        fixture = self.fixture
        self.assertEqual(fixture.run(["deploy"])[0], 0)
        (fixture.repository / "managed").unlink()
        fixture.commit("withdraw managed")
        commit = fixture.git("rev-parse", "HEAD")
        with unittest.mock.patch.object(
            target_client.TargetClient, "apply", side_effect=OSError("connection lost")
        ):
            code, text, _ = fixture.run(["deploy", "--keep-installed", "managed"])
        self.assertEqual(code, 1)
        self.assertNotIn("dotfleet deploy", text)
        self.assertNotIn("--keep-installed", text)
        for verb in ("status", "diff", "plan"):
            expected = shlex.join(
                [
                    "dotfleet",
                    verb,
                    "self",
                    "--source",
                    str(fixture.repository.resolve()),
                    "--commit",
                    commit,
                ]
            )
            self.assertIn(expected, text)
        # This failed attempt never saved the keep. Review before retrying.
        self.assertIn("remove managed", fixture.run(["plan"])[1])
        self.assertEqual(fixture.run(["deploy", "--keep-installed", "managed"])[0], 0)
        self.assertEqual((fixture.home / "managed").read_bytes(), b"desired\n")

    def test_preview_exposes_blocked_context_and_explicit_resolutions(self) -> None:
        self.fixture.run(["deploy", "self"])
        (self.fixture.home / "managed").write_text("target drift\n")

        blocked_status, blocked_stdout, _ = self.fixture.run(["status", "self"])
        blocked_json_status, blocked_json_stdout, _ = self.fixture.run(
            ["status", "self", "--format", "json"]
        )
        dry_run_status, dry_run_stdout, dry_run_stderr = self.fixture.run(
            ["plan", "self"]
        )
        resolved_status, resolved_stdout, _ = self.fixture.run(
            ["deploy", "self", "--keep-installed", "managed"]
        )

        self.assertEqual(blocked_status, 2)
        self.assertEqual(blocked_json_status, 2)
        self.assertEqual((dry_run_status, dry_run_stderr), (2, ""))
        self.assertIn("-target drift", dry_run_stdout)
        self.assertIn("+desired", dry_run_stdout)
        blocked_record = json.loads(blocked_json_stdout)["targets"][0]
        self.assertEqual(blocked_record["reason"], "reconciliation-conflict")
        self.assertEqual(blocked_record["conflicts"][0]["destination"], "managed")
        self.assertEqual(blocked_record["conflicts"][0]["reason"], "local-edit")
        self.assertIn("managed", blocked_stdout)
        self.assertIn("local-edit", blocked_stdout)
        self.assertIn("deployment is blocked", blocked_stdout)
        self.assertNotIn("Plan for ", blocked_stdout)
        self.assertEqual(resolved_status, 0)
        self.assertIn("self: applied", resolved_stdout)
        self.assertEqual((self.fixture.home / "managed").read_text(), "target drift\n")

    def test_new_private_parent_permissions_are_previewed_and_applied(self) -> None:
        self.fixture.write(".ssh/config", "Host example\n")
        self.fixture.commit("ssh configuration")

        plan_code, plan_out, plan_err = self.fixture.run(["plan", "self"])
        self.assertEqual((plan_code, plan_err), (0, ""))
        self.assertIn("create parent .ssh (mode 0700)", plan_out)

        status, _, error = self.fixture.run(["deploy", "self"])
        self.assertEqual((status, error), (0, ""))
        self.assertEqual((self.fixture.home / ".ssh").stat().st_mode & 0o777, 0o700)

    def test_deferred_signal_reports_committed_skipped_and_blocked_in_order(
        self,
    ) -> None:
        first, last = fleet_fixture.FakeConnection(), fleet_fixture.FakeConnection()
        prepared = fleet_fixture.prepared_fleet(
            fleet_fixture.prepared_target("one", first),
            fleet_fixture.prepared_target("two", last),
            fleet_fixture.blocked_target("offline"),
        )
        with (
            unittest.mock.patch.object(
                fleet.FleetInspection, "prepare", return_value=prepared
            ),
            unittest.mock.patch.object(
                first,
                "apply",
                return_value=deployment.ApplyOutcome(
                    interrupted=contract.Interruption.SIGHUP
                ),
            ),
        ):
            code, output, error = self.fixture.run(
                ["deploy", "--all", "--format", "json"]
            )
        self.assertEqual((code, error), (129, ""))
        self.assertIsNone(last.submitted)
        document = json.loads(output)
        self.assertEqual(document["interrupted_signal"], "SIGHUP")
        self.assertEqual(
            [(t["selector"], t["status"]) for t in document["targets"]],
            [("one", "applied"), ("two", "skipped"), ("offline", "blocked")],
        )

    def test_deploy_json_interrupt_after_applied_preserves_applied_status(self) -> None:
        self.fixture.write("managed", "applied-then-interrupt\n")
        self.fixture.commit("v4")
        real_apply_fleet = fleet.apply_fleet

        def interrupt_after_applied(
            prepared: fleet.PreparedFleetDeployment,
        ) -> object:
            for event in real_apply_fleet(prepared):
                yield event
                if isinstance(event, fleet.AppliedTarget):
                    raise KeyboardInterrupt

        with unittest.mock.patch.object(
            fleet, "apply_fleet", side_effect=interrupt_after_applied
        ):
            code, stdout, _ = self.fixture.run(["deploy", "self", "--format", "json"])
        self.assertEqual(code, 130)
        payload = json.loads(stdout)
        self.assertTrue(payload["interrupted"])
        self.assertEqual(payload["targets"][0]["status"], "applied")
        self.assertEqual(
            (self.fixture.home / "managed").read_text(), "applied-then-interrupt\n"
        )

    def test_interruption_during_target_selection_has_no_deployment_results(
        self,
    ) -> None:
        before = _account_snapshot(self.fixture)
        with unittest.mock.patch.object(
            self.fixture.controller, "select_targets", side_effect=KeyboardInterrupt
        ):
            code, output, error = self.fixture.run(
                ["deploy", "--all", "--format", "json"]
            )
        self.assertEqual((code, error), (130, ""))
        self.assertEqual(
            json.loads(output),
            {
                "selection": "all",
                "interrupted": True,
                "interrupted_signal": "SIGINT",
                "targets": [],
            },
        )
        self.assertEqual(_account_snapshot(self.fixture), before)

    def test_interruption_after_preparation_reports_unsubmitted_target_as_skipped(
        self,
    ) -> None:
        self.fixture.write("managed", "pre-dispatch-interrupt\n")
        self.fixture.commit("v5")
        with unittest.mock.patch.object(
            outcomes.OperationRef, "from_operation", side_effect=KeyboardInterrupt
        ):
            code, stdout, _ = self.fixture.run(["deploy", "self", "--format", "json"])
        self.assertEqual(code, 130)
        payload = json.loads(stdout)
        self.assertTrue(payload["interrupted"])
        self.assertEqual(payload["targets"][0]["status"], "skipped")
        self.assertFalse((self.fixture.home / "managed").exists())


class InvalidHomeTests(unittest.TestCase):
    def test_cli_exits_1_on_empty_home_without_touching_real_home(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with unittest.mock.patch.object(
            accounts,
            "passwd_home",
            side_effect=AssertionError("invalid HOME consulted account fallback"),
        ):
            code = commands.main(
                ["status"], stdout=stdout, stderr=stderr, env={"HOME": ""}
            )
        self.assertEqual(code, 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("HOME", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
