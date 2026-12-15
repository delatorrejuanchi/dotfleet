"""Controller setup, native SSH attachment, local aliases, and self/--all selection."""

import concurrent.futures
import io
import itertools
import json
import os
import pathlib
import shlex
import tempfile
import threading
import unittest
import unittest.mock

from dotfleet import contract, target_runtime
from dotfleet.adapters import (
    cancellation,
    controller_configuration,
    target_client,
    target_transport,
)
from dotfleet.application import controller, outcomes
from dotfleet.cli import commands
from dotfleet.contract import accounts
from dotfleet.domain import failure, routing, selection
from tests.source_fixture import RepositoryFixture


class _RecordingTransport:
    def __init__(
        self, remote: target_client.RuntimeTransport, calls: list[str]
    ) -> None:
        self.remote = remote
        self.calls = calls

    def invoke(self, request: target_client.JsonObject) -> target_client.JsonObject:
        self.calls.append(str(request["command"]))
        return self.remote.invoke(request)


class ControllerInventoryTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = pathlib.Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.peer = self.root / "peer"
        self.peer.mkdir()
        self.source = RepositoryFixture()
        self.addCleanup(self.source.close)
        self.source.write(
            ".dotfleet/source.toml",
            b'schema_version = 1\nsource_id = "example/dotfiles"\n',
        )
        self.source.write("managed", b"from source\n")
        self.source.commit()
        self.active_location = accounts.AccountLocation.from_home(self.home)
        self.ssh_calls: list[str] = []
        peer_transport = target_transport.LocalRuntimeTransport(
            accounts.AccountLocation.from_home(self.peer)
        )
        self.ssh_hosts: dict[str, target_transport.LocalRuntimeTransport] = {
            "desktop": peer_transport,
            "owner@peer.example": peer_transport,
            "peer.example": peer_transport,
        }
        self.enterContext(
            unittest.mock.patch.dict(
                os.environ,
                {
                    "HOME": str(self.home),
                    "XDG_CONFIG_HOME": str(self.root / "xdg-config"),
                    "XDG_STATE_HOME": str(self.root / "xdg-state"),
                },
            )
        )

    def transport(
        self,
        route: routing.SshAccessRoute,
        *,
        cancellation: cancellation.Cancellation | None = None,
    ) -> target_client.RuntimeTransport:
        remote = self.ssh_hosts.get(str(route.destination))
        if remote is None:
            raise failure.HostKeyVerificationError(
                route.destination, "Host key verification failed."
            )
        return _RecordingTransport(remote, self.ssh_calls)

    @property
    def store(self) -> controller_configuration.ControllerConfigurationStore:
        return controller_configuration.ControllerConfigurationStore(
            self.active_location.remotes_path
        )

    def controller_location(self, name: str) -> accounts.AccountLocation:
        home = self.root / f"controller-{name}"
        home.mkdir(exist_ok=True)
        return accounts.AccountLocation.from_home(home)

    def command(
        self, *arguments: str, code: int = 0, home: pathlib.Path | None = None
    ) -> str:
        output, errors = io.StringIO(), io.StringIO()
        location = (
            self.active_location
            if home is None
            else accounts.AccountLocation.from_home(home)
        )
        actual = commands.main(
            arguments,
            stdout=output,
            stderr=errors,
            controller=controller.Controller(
                location, transport_factory=self.transport
            ),
        )
        self.assertEqual(actual, code, output.getvalue() + errors.getvalue())
        if code == 0:
            self.assertEqual(errors.getvalue(), "")
        return output.getvalue() + errors.getvalue()

    def test_choice_preview_cannot_follow_an_alias_to_another_account(self) -> None:
        self.command("target", "add", "desktop")
        (self.peer / "managed").write_text("installed")
        text = self.command(
            "plan", "desktop", "--source", str(self.source.path), code=2
        )
        preview = next(
            line.split("preview source: ")[1]
            for line in text.splitlines()
            if "preview source: " in line
        )
        executable, command, *args = shlex.split(preview)
        self.assertEqual((executable, command), ("dotfleet", "plan"))
        self.assertIn("--expect-identity", args)
        self.command("plan", *args)
        self.command("target", "forget", "desktop")
        self.ssh_hosts["desktop"] = target_transport.LocalRuntimeTransport(
            self.controller_location("replacement")
        )
        self.command("target", "add", "desktop")
        self.ssh_calls.clear()
        for verb in ("plan", "deploy"):
            message = self.command(verb, *args, code=1)
            self.assertIn("registered to a different account", message)
        self.assertFalse(self.ssh_calls)

    def test_invalid_add_options_fail_before_transport_dispatch(self) -> None:
        for flags in (
            ("--name", ""),
            ("--expect-identity", ""),
            ("--python", ""),
            ("--python", "/usr/bin/python3", "--no-python"),
        ):
            with self.subTest(flags=flags):
                message = self.command("target", "add", "desktop", *flags, code=1)
                self.assertTrue(message.strip())
                self.assertEqual(self.ssh_calls, [])
                self.assertFalse(self.store.path.exists())

    def test_rename_accepts_only_remote_aliases(self) -> None:
        for old, new in (("self", "desk"), ("desk", "self"), ("unknown", "desk")):
            self.command("target", "rename", old, new, code=1)
        self.assertFalse(self.active_location.state_root.exists())
        self.assertEqual(self.ssh_calls, [])

    def test_first_use_is_local_and_plan_leaves_no_state(self) -> None:
        before = list(self.home.iterdir())
        args = ["--source", str(self.source.path)]
        plan = self.command("plan", *args)
        status_out = self.command("status", *args)
        diff_out = self.command("diff", *args)
        self.assertIn("enroll source", plan)
        self.assertIn("applicable", status_out)
        self.assertIn("+++ source/managed", diff_out)
        self.assertEqual(list(self.home.iterdir()), before)
        self.assertFalse(accounts.state_root_for_home(self.home).exists())
        self.assertFalse(self.store.path.exists())
        self.assertEqual(self.ssh_calls, [])
        self.command("deploy", *args)
        self.assertEqual((self.home / "managed").read_bytes(), b"from source\n")
        self.assertIn("clean", self.command("status", *args))
        self.assertFalse(self.store.path.exists())

    def test_matching_existing_file_needs_a_claim_without_a_rewrite(self) -> None:
        args = ["--source", str(self.source.path)]
        existing = self.home / "managed"
        desired = (self.source.path / "managed").read_bytes()
        existing.write_bytes(desired)
        existing.chmod(0o644)
        original = existing.stat()

        self.assertEqual(self.command("diff", *args), "")
        [preview] = json.loads(self.command("plan", *args, "--format", "json"))[
            "targets"
        ]
        self.assertEqual((preview["status"], preview["operations"]), ("applicable", []))
        [action] = preview["ownership_actions"]
        self.assertEqual(
            (action["destination"], action["action"]), ("managed", "claim-ownership")
        )
        self.command("deploy", *args)
        self.assertTrue(os.path.samestat(existing.stat(), original))
        self.assertEqual(existing.read_bytes(), desired)
        self.assertIn("clean", self.command("status", *args))

    def test_bare_plan_and_deploy_target_self_while_all_selects_fleet(
        self,
    ) -> None:
        args = ["--source", str(self.source.path)]
        # --all with zero saved remotes selects [self] cleanly.
        plan_all_empty = json.loads(
            self.command("plan", "--all", "--format", "json", *args)
        )
        self.assertEqual(plan_all_empty["selection"], "all")
        self.assertEqual([t["selector"] for t in plan_all_empty["targets"]], ["self"])

        self.command("target", "add", "desktop", "--python", "/opt/python3")
        self.command("target", "add", "desktop")
        self.assertIn("/opt/python3", self.command("target", "list"))
        self.assertFalse((self.peer / "managed").exists())
        info = self.command("target", "show", "desktop")
        self.assertIn("accepted sources: none", info)
        self.assertIn("desktop [ssh] desktop", self.command("target", "list"))
        self.command("target", "add", "desktop", "--no-python")
        self.assertNotIn("/opt/python3", self.command("target", "list"))

        # Bare `plan` and `deploy` act on `self` only (zero SSH calls)!
        self.ssh_calls.clear()
        bare_plan = json.loads(self.command("plan", "--format", "json", *args))
        self.assertEqual(bare_plan["selection"], "self")
        self.assertEqual([t["selector"] for t in bare_plan["targets"]], ["self"])
        self.assertEqual(self.ssh_calls, [])

        self.command("deploy", *args)
        self.assertEqual(self.ssh_calls, [])
        self.assertEqual((self.home / "managed").read_bytes(), b"from source\n")
        self.assertFalse((self.peer / "managed").exists())

        # `deploy --all` targets all known accounts ([self, desktop])!
        self.command("deploy", "--all", *args)
        self.assertEqual((self.peer / "managed").read_bytes(), b"from source\n")
        self.assertIn("example/dotfiles", self.command("target", "show", "desktop"))
        self.assertIn("clean", self.command("status", "self", *args, home=self.peer))

    def test_all_is_an_option_and_cannot_be_combined_with_names(self) -> None:
        args = ["--source", str(self.source.path)]
        for bad_cmd in (
            ("deploy", "--all", "self", *args),
            ("plan", "--all", "desktop", *args),
            ("status", "--all", "self", *args),
            ("diff", "--all", "self", *args),
            ("target", "show", "--all", "self"),
        ):
            self.assertIn("cannot combine --all", self.command(*bad_cmd, code=1))

        # Only selection commands accept --all.
        for reserved_cmd in (
            ("status", "all", *args),
            ("deploy", "all", *args),
            ("target", "show", "all"),
            ("target", "add", "desktop", "--name", "all"),
            ("target", "rename", "desktop", "all"),
            ("target", "forget", "all"),
        ):
            msg = self.command(*reserved_cmd, code=1)
            self.assertIn("all is reserved", msg)
            if reserved_cmd[0] != "target" or reserved_cmd[1] == "show":
                self.assertIn("--all", msg)
            else:
                self.assertNotIn("--all", msg)

    def test_all_deploys_self_then_remotes_by_name_until_interrupted(self) -> None:
        office = target_transport.LocalRuntimeTransport(
            self.controller_location("office")
        )
        self.ssh_hosts["office"] = office
        self.command("target", "add", "desktop")
        self.command("target", "add", "office", "--name", "alpha")
        invoke = office.invoke

        def interrupt(request: target_client.JsonObject) -> target_client.JsonObject:
            if request["command"] == "apply":
                raise KeyboardInterrupt
            return invoke(request)

        with unittest.mock.patch.object(office, "invoke", interrupt):
            report = self.command(
                "deploy", "--all", "--source", str(self.source.path), code=130
            )
        self.assertEqual((self.home / "managed").read_bytes(), b"from source\n")
        self.assertIn("alpha: interrupted", report)
        self.assertIn("desktop: skipped", report)
        self.assertNotIn("desktop: applying", report)
        self.assertFalse((self.peer / "managed").exists())

    def test_forgetting_an_unknown_route_leaves_a_fresh_home_untouched(self) -> None:
        self.command("target", "forget", "unknown", code=1)
        self.assertFalse(self.active_location.state_root.exists())

    def test_target_add_expect_identity_guards_against_wrong_or_fresh_host(
        self,
    ) -> None:
        expected = "22222222-2222-4222-8222-222222222222"
        # Fresh (unenrolled) remote MUST be refused without creating state!
        refused = self.command(
            "target", "add", "desktop", "--expect-identity", expected, code=1
        )
        self.assertIn("not enrolled", refused)
        self.assertFalse(accounts.state_root_for_home(self.peer).exists())

        # Enroll remote, then check mismatched and matching --expect-identity.
        self.command("target", "add", "desktop")
        actual_uuid = str(
            self.store.remotes()[selection.RemoteAlias("desktop")].target_identity
        )
        wrong = self.command(
            "target", "add", "desktop", "--expect-identity", expected, code=1
        )
        self.assertIn("does not match expected", wrong)
        self.command("target", "add", "desktop", "--expect-identity", actual_uuid)

    def test_route_save_failure_reports_enrollment_and_retry_preserves_route(
        self,
    ) -> None:
        custom = "/opt/my python/bin/python3"
        name = selection.RemoteAlias("office")
        for flags, expected in (
            (("--python", custom), custom),
            (("--no-python",), None),
        ):
            with (
                self.subTest(flags=flags),
                unittest.mock.patch.object(
                    controller_configuration.ControllerConfigurationStore,
                    "save_verified",
                    side_effect=OSError("disk full"),
                ),
            ):
                error = self.command(
                    "target",
                    "add",
                    "owner@peer.example",
                    "--name",
                    str(name),
                    *flags,
                    code=1,
                )
            self.assertIn("could not confirm the route as 'office'", error)
            self.assertIn("disk full", error)
            if expected is not None:
                self.assertEqual(self.store.remotes(), {})
            enrollment = (
                accounts.state_root_for_home(self.peer) / "target-enrollment.json"
            )
            identity = json.loads(enrollment.read_text())["target_identity"]
            retry = shlex.split(error.split("Retry with: ")[1])
            self.assertEqual(
                retry[:4], ["dotfleet", "target", "add", "owner@peer.example"]
            )
            self.assertEqual(retry[retry.index("--expect-identity") + 1], identity)
            self.assertEqual(retry[retry.index("--name") + 1], str(name))
            self.ssh_calls.clear()
            self.command(*retry[1:])
            self.assertEqual(self.ssh_calls, ["probe"])
            saved = self.store.remotes()[name]
            self.assertEqual(str(saved.target_identity), identity)
            self.assertEqual(
                saved.access_route,
                routing.SshAccessRoute(
                    routing.SshDestination("owner@peer.example"), expected
                ),
            )

    def test_registration_checks_alias_and_destination_before_connecting(self) -> None:
        host = "owner@peer.example"
        refused = self.command(
            "target",
            "add",
            host,
            "--expect-identity",
            str(contract.TargetIdentity.generate()),
            code=1,
        )
        self.assertIn("--name NAME", refused)
        self.assertNotIn("dotfleet target add", refused)
        self.assertEqual(self.ssh_calls, [])
        self.assertFalse(accounts.state_root_for_home(self.peer).exists())

        self.command("target", "add", host, "--name", "desk")
        self.command("target", "add", host)
        self.assertEqual(self.ssh_calls, ["attach", "probe"])
        [remote] = self.store.remotes().values()
        self.assertEqual(str(remote.alias), "desk")
        self.ssh_calls.clear()
        self.command("target", "add", host, "--name", "other", code=1)
        self.command(
            "target",
            "add",
            "desktop",
            "--name",
            "other",
            "--expect-identity",
            str(remote.target_identity),
            code=1,
        )
        self.assertEqual(self.ssh_calls, [])
        self.assertEqual([remote], list(self.store.remotes().values()))

    def test_refresh_checks_the_saved_uuid_at_a_changed_destination(self) -> None:
        self.command("target", "add", "desktop", "--python", "/custom/python")
        [original] = self.store.remotes().values()
        fresh = self.controller_location("fresh")
        self.ssh_hosts["new"] = target_transport.LocalRuntimeTransport(fresh)
        self.command("target", "add", "new", "--name", "desktop", code=1)
        self.assertFalse(fresh.state_root.exists())
        target_client.attach(self.ssh_hosts["new"])
        self.command("target", "add", "new", "--name", "desktop", code=1)
        self.assertEqual([original], list(self.store.remotes().values()))

        self.command("target", "add", "peer.example", "--name", "desktop")
        [updated] = self.store.remotes().values()
        self.assertEqual(updated.target_identity, original.target_identity)
        self.assertEqual(str(updated.access_route.destination), "peer.example")
        self.assertEqual(updated.access_route.python, "/custom/python")

    def test_duplicate_rule_paths_reject_the_source_before_inspection(self) -> None:
        self.command("target", "add", "desktop")
        self.ssh_calls.clear()
        self.source.write(
            ".dotfleet/source.toml",
            b'schema_version = 1\nsource_id = "example/dotfiles"\n'
            b'[[rule]]\npaths = ["settings.json"]\nstrategy = "merge"\n'
            b'[[rule]]\npaths = ["settings.json"]\nmode = "0600"\n',
        )
        self.source.write("settings.json##template", b'{"os":"{{ operating_system }}"}')
        args = ["desktop", "--source", str(self.source.path)]
        draft = self.command("check", "--source", str(self.source.path), code=1)
        self.source.commit()
        committed = self.command("plan", *args, code=1)
        for error in (draft, committed):
            self.assertIn("duplicate rule path 'settings.json'", error)
        self.assertEqual(self.ssh_calls, [])

    def test_failed_apply_sets_the_exit_code_even_after_a_block(self) -> None:
        self.ssh_hosts["offline"] = target_transport.LocalRuntimeTransport(
            self.controller_location("offline")
        )
        for name in ("desktop", "offline"):
            self.command("target", "add", name)
        del self.ssh_hosts["offline"]
        desktop = self.ssh_hosts["desktop"]
        invoke = desktop.invoke

        def fail_apply(request: target_client.JsonObject) -> target_client.JsonObject:
            if request["command"] == "apply":
                raise OSError("response lost")
            return invoke(request)

        with unittest.mock.patch.object(desktop, "invoke", side_effect=fail_apply):
            output = self.command(
                "deploy",
                "offline",
                "desktop",
                "self",
                "--source",
                str(self.source.path),
                "--format",
                "json",
                code=1,
            )
        self.assertEqual(
            [(t["selector"], t["status"]) for t in json.loads(output)["targets"]],
            [("offline", "blocked"), ("desktop", "failed"), ("self", "applied")],
        )
        self.assertEqual((self.home / "managed").read_bytes(), b"from source\n")

    def test_a_known_permission_failure_holds_the_account_before_writes(self) -> None:
        self.source.write("z/blocked", b"new")
        self.source.commit()
        parent = self.home / "z"
        parent.mkdir()
        parent.chmod(0o500)
        self.addCleanup(parent.chmod, 0o700)
        for verb in ("plan", "deploy"):
            report = self.command(verb, "--source", str(self.source.path), code=2)
            self.assertIn("z/blocked" if verb == "plan" else "self: blocked", report)
            self.assertFalse((self.home / "managed").exists())
        parent.chmod(0o700)
        self.command("deploy", "--source", str(self.source.path))
        self.assertEqual((parent / "blocked").read_bytes(), b"new")

    def test_a_choice_applies_to_one_account_and_the_other_can_still_deploy(
        self,
    ) -> None:
        self.command("target", "add", "desktop")
        self.source.write(
            ".dotfleet/source.toml",
            b'schema_version = 1\nsource_id = "example/dotfiles"\n'
            b'[[rule]]\npaths = ["settings.json"]\n'
            b'strategy = "merge"\nmode = "0600"\n',
        )
        self.source.write("settings.json", b'{"theme":"dark"}\n')
        revision = self.source.commit()
        args = ["--source", str(self.source.path)]
        local = self.home / "settings.json"
        peer = self.peer / "settings.json"
        local.write_text('{"theme":"light"}\n')
        keep = ["--keep-installed", "settings.json#/theme"]

        for selectors in (["--all"], ["self", "desktop"]):
            error = self.command("deploy", *selectors, *args, *keep, code=1)
            self.assertIn("single account", error)
            if "--all" not in selectors:
                self.assertNotIn("--all", error)
            self.assertFalse(peer.exists())
        report = self.command("deploy", "--all", *args, code=2)
        self.assertIn("self: blocked", report)
        self.assertFalse((self.home / "managed").exists())
        self.assertEqual(json.loads(peer.read_bytes()), {"theme": "dark"})
        self.command("deploy", "self", *args, *keep)
        self.assertEqual(json.loads(local.read_bytes()), {"theme": "light"})

        peer.unlink()
        self.command("plan", "desktop", *args, code=2)
        use = ["--use-source", "settings.json"]
        self.command("plan", "desktop", *args, *use)
        peer.write_text('{"theme":"private"}\n')
        error = self.command("deploy", "desktop", *args, *use, code=1)
        self.assertIn(f"--commit {revision}", error)
        self.assertEqual(json.loads(peer.read_bytes()), {"theme": "private"})

    def test_a_scope_change_requires_an_intervening_withdrawal_per_account(
        self,
    ) -> None:
        self.command("target", "add", "desktop")
        args = ["--source", str(self.source.path)]
        self.source.write("settings.json", b'{"theme":"dark"}\n')
        self.source.commit()
        self.command("deploy", "--all", *args)
        manifest = b'schema_version = 1\nsource_id = "example/dotfiles"\n'
        self.source.write(
            ".dotfleet/source.toml", manifest + b'exclude=["settings.json"]\n'
        )
        self.source.commit()
        self.command("deploy", "self", *args, "--keep-installed", "settings.json")
        self.source.write(
            ".dotfleet/source.toml",
            manifest + b'[[rule]]\npaths = ["settings.json"]\nstrategy = "merge"\n',
        )
        self.source.commit()
        report = self.command("deploy", "--all", *args, code=2)
        self.assertIn("desktop: blocked", report)
        self.command("status", "self", *args)
        for home in (self.home, self.peer):
            self.assertEqual(
                json.loads((home / "settings.json").read_bytes()), {"theme": "dark"}
            )

    def test_unknown_host_key_suggests_native_verification(self) -> None:
        error = self.command("target", "add", "unknown", code=1)
        self.assertIn("ssh unknown true", error)
        self.assertEqual(self.store.remotes(), {})

    def test_fresh_loopback_enrollment_does_not_duplicate_self(self) -> None:
        self.ssh_hosts["loopback"] = target_transport.LocalRuntimeTransport(
            self.active_location
        )
        message = self.command("target", "add", "loopback", code=1)
        self.assertIn("reached self", message)
        self.assertEqual(self.store.remotes(), {})
        [shown] = json.loads(
            self.command("target", "show", "self", "--format", "json")
        )["targets"]
        self.assertIn(shown["target_identity"], message)
        self.assertEqual(shown["accepted_sources"], [])

    def test_adding_local_account_as_remote_is_rejected_by_uuid(self) -> None:
        self.command("deploy", "self", "--source", str(self.source.path))
        self.ssh_hosts["loopback"] = target_transport.LocalRuntimeTransport(
            accounts.AccountLocation.from_home(self.home)
        )
        message = self.command("target", "add", "loopback", code=1)
        self.assertIn("cannot add the local account as a remote target", message)
        self.assertEqual(self.store.remotes(), {})

    def test_two_controllers_share_one_identity_and_history_under_independent_aliases(
        self,
    ) -> None:
        args = ["--source", str(self.source.path)]
        self.source.write("platform##template", b"{{ operating_system }}")
        self.source.commit()
        other = self.controller_location("other")
        peer = self.ssh_hosts["desktop"]
        invoke = peer.invoke
        start = threading.Barrier(2, timeout=5)

        def concurrent_attach(
            request: target_client.JsonObject,
        ) -> target_client.JsonObject:
            start.wait()
            return invoke(request)

        with (
            unittest.mock.patch.object(peer, "invoke", concurrent_attach),
            concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool,
        ):
            first = pool.submit(self.command, "target", "add", "desktop")
            second = pool.submit(
                self.command,
                "target",
                "add",
                "desktop",
                "--name",
                "office",
                home=other.home,
            )
            first.result()
            second.result()

        [local] = self.store.remotes().values()
        [remote] = json.loads(
            self.command("target", "list", "--format", "json", home=other.home)
        )["targets"][1:]
        self.assertEqual(remote["target_identity"], str(local.target_identity))
        self.assertEqual(remote["selector"], "office")
        self.command("deploy", "office", *args, home=other.home)
        self.assertIn("clean", self.command("status", "desktop", *args))

        self.ssh_calls.clear()
        self.command("target", "rename", "desktop", "desk")
        self.assertEqual(self.ssh_calls, [])
        self.assertEqual(self.command("diff", "desk", *args), "")
        self.assertIn("clean", self.command("status", "office", *args, home=other.home))
        [entry] = json.loads(self.command("plan", "desk", *args, "--format", "json"))[
            "targets"
        ]
        self.assertEqual(entry["target_identity"], str(local.target_identity))
        self.assertEqual(entry["selector"], "desk")
        self.assertNotIn("target_id", entry)

    def test_rename_preserves_routes_on_a_collision_or_failed_save(self) -> None:
        self.ssh_hosts["second"] = target_transport.LocalRuntimeTransport(
            self.controller_location("second")
        )
        for destination in ("desktop", "second"):
            self.command("target", "add", destination)
        before = self.store.path.read_bytes()
        self.ssh_calls.clear()
        self.command("target", "rename", "desktop", "second", code=1)
        with unittest.mock.patch.object(
            controller_configuration.files,
            "atomic_write_bytes",
            side_effect=OSError("disk full"),
        ):
            error = self.command("target", "rename", "desktop", "desk", code=1)
            self.assertIn("disk full", error)
        self.assertEqual(self.ssh_calls, [])
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_hostname_changes_do_not_invalidate_verified_identity_or_plan(self) -> None:
        names = (f"dhcp-{i}" for i in itertools.count())
        with unittest.mock.patch.object(
            target_runtime.socket, "gethostname", side_effect=names
        ):
            self.command("target", "add", "desktop")
            first = self.command("target", "show", "desktop")
            self.command("deploy", "desktop", "--source", str(self.source.path))
            last = self.command("target", "show", "desktop")
            self.assertNotEqual(first.splitlines()[0], last.splitlines()[0])
            self.assertIn("dhcp-", last)
            self.assertIn(
                "clean",
                self.command("status", "desktop", "--source", str(self.source.path)),
            )
        self.assertEqual((self.peer / "managed").read_bytes(), b"from source\n")

    def test_rendering_rejects_controller_aliases_on_every_account(
        self,
    ) -> None:
        self.command("target", "add", "desktop")
        self.source.write("invalid##template", b"{{ target_id }}")
        self.source.commit()
        for command in ("plan", "diff", "status"):
            with self.subTest(command=command):
                text = self.command(
                    command, "--source", str(self.source.path), "--all", code=2
                )
                self.assertIn("self [local] blocked", text)
                self.assertIn("desktop [ssh] blocked", text)

    def test_empty_source_can_be_approved_once(self) -> None:
        (self.source.path / "managed").unlink()
        self.source.commit()
        args = ["--source", str(self.source.path)]
        self.assertIn("enroll source", self.command("plan", *args))
        self.command("deploy", *args)
        self.assertIn("example/dotfiles", self.command("target", "show", "self"))
        self.assertIn("clean", self.command("plan", *args))

    def test_unavailable_self_leaves_remote_eligible_in_either_selection_order(
        self,
    ) -> None:
        self.command("target", "add", "desktop")
        account = self.active_location.state_root / "target-enrollment.json"
        account.write_text("{")
        account.chmod(0o600)
        args = ["--source", str(self.source.path)]
        for index, names in enumerate((("self", "desktop"), ("desktop", "self"))):
            with self.subTest(names=names):
                self.source.write("managed", f"revision {index}".encode())
                self.source.commit()
                report = self.command("status", *names, *args, code=2)
                self.assertIn("self [local] blocked", report)
                self.assertIn("desktop", report)
                self.command("deploy", *names, *args, code=2)
                self.assertEqual(
                    (self.peer / "managed").read_text(), f"revision {index}"
                )

    def test_retargeted_route_blocks_inspection_and_deployment(self) -> None:
        self.command("target", "add", "desktop")
        replacement = self.controller_location("replacement")
        self.ssh_hosts["desktop"] = target_transport.LocalRuntimeTransport(replacement)
        target_client.attach(self.ssh_hosts["desktop"])
        # Inventory errors on another account must not suggest repairs there.
        (replacement.state_root / "sources").mkdir(mode=0o700)
        (replacement.state_root / "sources" / "incomplete.json").write_text("{")
        [shown] = json.loads(
            self.command("target", "show", "desktop", "--format", "json", code=2)
        )["targets"]
        self.assertEqual(shown["reason"], "trust-failure")
        self.ssh_calls.clear()
        report = self.command(
            "deploy", "desktop", "--source", str(self.source.path), code=2
        )
        self.assertIn("trust-failure", report)
        self.assertNotIn("apply", self.ssh_calls)
        self.assertFalse((replacement.home / "managed").exists())

    def test_lost_attachment_reply_reuses_the_remote_identity(self) -> None:
        remote = self.ssh_hosts["desktop"]
        invoke = remote.invoke

        def lose_reply(request: target_client.JsonObject) -> target_client.JsonObject:
            result = invoke(request)
            if request["command"] == "attach":
                raise OSError("connection closed after attachment")
            return result

        with unittest.mock.patch.object(remote, "invoke", lose_reply):
            self.command("target", "add", "desktop", code=1)
        path = accounts.state_root_for_home(self.peer) / "target-enrollment.json"
        before = path.read_bytes()
        self.assertEqual(self.store.remotes(), {})
        self.command("target", "add", "desktop")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(
            str(self.store.remotes()[selection.RemoteAlias("desktop")].target_identity),
            json.loads(before)["target_identity"],
        )

    def test_a_reinstalled_account_needs_explicit_reattachment(self) -> None:
        self.command("target", "add", "desktop")
        binding = self.store.path.read_bytes()
        state = accounts.state_root_for_home(self.peer)
        state.rename(state.with_name("withdrawn-state"))
        [shown] = json.loads(
            self.command("target", "show", "desktop", "--format", "json", code=2)
        )["targets"]
        self.assertEqual(shown["reason"], "not-enrolled")
        self.assertIn(
            "lost its identity",
            self.command(
                "deploy", "desktop", "--source", str(self.source.path), code=2
            ),
        )
        self.assertIn(
            "not enrolled",
            self.command("target", "add", "desktop", code=1),
        )
        self.assertEqual(self.store.path.read_bytes(), binding)
        self.assertFalse(state.exists())
        self.command("target", "forget", "desktop")
        self.command("target", "add", "desktop")
        self.assertNotEqual(self.store.path.read_bytes(), binding)

    def test_forget_while_ssh_verification_runs_is_respected(self) -> None:
        self.command("target", "add", "desktop")
        remote = self.ssh_hosts["desktop"]
        invoke = remote.invoke

        def forget_during_verification(
            request: target_client.JsonObject,
        ) -> target_client.JsonObject:
            if request["command"] == "probe":
                self.command("target", "forget", "desktop")
            return invoke(request)

        with unittest.mock.patch.object(remote, "invoke", forget_during_verification):
            report = self.command("target", "add", "desktop", code=1)
        self.assertIn("registration for desktop changed; retry", report)
        self.assertEqual(self.store.remotes(), {})

    def test_forgetting_one_controllers_route_preserves_the_other_and_the_files(
        self,
    ) -> None:
        args = ["--source", str(self.source.path)]
        self.command("target", "add", "desktop")
        self.command("deploy", "desktop", *args)
        first = self.active_location
        self.active_location = self.controller_location("second")
        self.assertNotIn("desktop", self.command("target", "list"))
        self.command("target", "add", "desktop")
        self.assertIn("clean", self.command("status", "desktop", *args))
        self.command("target", "forget", "desktop")
        self.active_location = first
        self.assertIn("clean", self.command("status", "desktop", *args))
        self.assertEqual((self.peer / "managed").read_bytes(), b"from source\n")

    def test_target_list_and_show_json_and_bare_show_self_vs_all(self) -> None:
        self.command("target", "add", "desktop")
        list_json = json.loads(self.command("target", "list", "--format", "json"))
        self.assertEqual(
            [t["selector"] for t in list_json["targets"]], ["self", "desktop"]
        )
        bare_show = json.loads(self.command("target", "show", "--format", "json"))
        self.assertEqual([t["selector"] for t in bare_show["targets"]], ["self"])
        show_json = json.loads(
            self.command("target", "show", "--all", "--format", "json")
        )
        self.assertEqual(
            [t["selector"] for t in show_json["targets"]], ["self", "desktop"]
        )
        remote = show_json["targets"][1]
        self.assertEqual(
            remote["target_identity"], list_json["targets"][1]["target_identity"]
        )
        self.assertIn(remote["operating_system"], {"linux", "darwin"})
        self.assertNotIn("target_id", remote)
        self.assertNotIn("facts", remote)
        self.assertNotIn("operating_system", self.store.path.read_text())


class LocalSelectionTests(unittest.TestCase):
    def test_bare_self_selection_ignores_malformed_remotes_toml(self) -> None:
        from dotfleet.application import controller
        from dotfleet.contract import accounts
        from dotfleet.domain import routing

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / "home"
            state = root / "state"
            home.mkdir()
            state.mkdir(mode=0o700)
            state.chmod(0o700)
            remotes_path = state / "remotes.toml"
            remotes_path.write_text("schema_version = 999\nnot valid\n")
            remotes_path.chmod(0o600)
            location = accounts.AccountLocation(home.resolve(), state.resolve())
            ctrl = controller.Controller(location)

            selected = ctrl.select_targets(selection.DEFAULT_SELECTION)
            self.assertEqual(len(selected), 1)
            self.assertIsInstance(selected[0], routing.LocalTarget)

            inspected = ctrl.inspect_many(selection.DEFAULT_SELECTION)
            self.assertEqual(len(inspected), 1)
            self.assertIsInstance(inspected[0], outcomes.InspectedTarget)

            with self.assertRaises(ValueError):
                ctrl.select_targets(selection.ALL_TARGETS)
            with self.assertRaises(ValueError):
                ctrl.inspect_many(selection.ALL_TARGETS)
