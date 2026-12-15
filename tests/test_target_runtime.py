"""Core target runtime behavior: apply, overlap, locks and account state."""

import dataclasses
import errno
import fcntl
import json
import os
import pathlib
import stat
import tempfile
import time
import unittest
import unittest.mock
import uuid

from dotfleet import contract, target_runtime
from dotfleet.adapters import target_client, target_protocol, target_transport
from dotfleet.contract import accounts, filesystem
from dotfleet.domain import (
    base,
    deployment,
    failure,
    policy,
    routing,
    source,
    transition,
)
from dotfleet.target_runtime import account as runtime_account
from dotfleet.target_runtime import errors as runtime_errors
from dotfleet.target_runtime import files as runtime_files
from dotfleet.target_runtime import observe as runtime_observe
from tests import runtime_fixture
from tests.account_fixture import seed_source
from tests.target_fixture import (
    ENROLLMENT,
    MODE,
    SOURCE_ID,
    TARGET_IDENTITY,
    TargetFixture,
)


def fixture_ledger(state: pathlib.Path) -> pathlib.Path:
    return runtime_account.ledger_path(state, SOURCE_ID)


def local_client(
    home: pathlib.Path, state: pathlib.Path, enrollment: accounts.TargetEnrollment
) -> target_client.TargetClient:
    return target_client.TargetClient(
        target_transport.LocalRuntimeTransport(
            accounts.AccountLocation(home.resolve(), state.resolve())
        ),
        enrollment,
        local=True,
    )


# Each history destination with a portable alias: same text under case folding,
# under Unicode normalization, or through a differently cased shared parent.
PORTABLE_ALIASES = (
    (".Zshrc", ".zshrc"),
    ("caf\u00e9", "cafe\u0301"),
    (".config/a", ".Config/b"),
)


class TargetRuntimeTests(TargetFixture, unittest.TestCase):
    def invoke(self, request: target_protocol.JsonObject) -> target_protocol.JsonObject:
        return target_transport.LocalRuntimeTransport(self.location).invoke(request)

    def assert_account_unchanged(
        self, ledger: bytes, contents: dict[str, bytes]
    ) -> None:
        self.assertEqual(fixture_ledger(self.state).read_bytes(), ledger)
        for path, content in contents.items():
            self.assertEqual((self.home / path).read_bytes(), content)
        self.assertEqual(list(self.home.rglob(".dotfleet-tmp-*")), [])

    def test_portable_aliases_within_one_ledger_are_refused_before_effects(
        self,
    ) -> None:
        history = tuple(original for original, _ in PORTABLE_ALIASES)
        self.deploy(tuple(self.whole_file(b"kept\n", path) for path in history), "1")
        ledger_path = fixture_ledger(self.state)
        stored = ledger_path.read_bytes()
        contents = dict.fromkeys(history, b"kept\n")
        plan = self.prepare(
            tuple(self.whole_file(b"next\n", path) for path in history), "2"
        )
        request = target_protocol.apply_request(plan.deployment_request())

        for original, alias in PORTABLE_ALIASES:
            with self.subTest(original=original, alias=alias):
                raw = json.loads(stored)
                entry = next(e for e in raw["entries"] if e["destination"] == original)
                raw["entries"] = sorted(
                    [*raw["entries"], {**entry, "destination": alias}],
                    key=lambda item: item["destination"],
                )
                runtime_files.atomic_write_json(
                    ledger_path.parent, ledger_path.name, raw
                )
                with self.assertRaisesRegex(failure.TargetStateInvalid, "collide"):
                    self.target.inspect(())
                ledger_path.write_bytes(stored)

                forged = json.loads(json.dumps(request))
                next_ledger = forged["payload"]["next_ownership_ledger"]
                entry = next(
                    e for e in next_ledger["entries"] if e["destination"] == original
                )
                next_ledger["entries"] = sorted(
                    [*next_ledger["entries"], {**entry, "destination": alias}],
                    key=lambda item: item["destination"],
                )
                with self.assertRaisesRegex(failure.TargetStateInvalid, "collide"):
                    self.invoke(forged)
                self.assert_account_unchanged(stored, contents)

    def test_desired_aliases_of_owned_history_are_refused_before_effects(
        self,
    ) -> None:
        history = tuple(original for original, _ in PORTABLE_ALIASES)
        self.deploy(tuple(self.whole_file(b"kept\n", path) for path in history), "1")
        stored = (fixture_ledger(self.state)).read_bytes()
        contents = dict.fromkeys(history, b"kept\n")
        # A valid plan that releases all history. Forging a create of an alias
        # into it leaves the next ledger itself free of aliases.
        release = target_protocol.apply_request(
            self.prepare((), "2").deployment_request()
        )

        for original, alias in PORTABLE_ALIASES:
            with self.subTest(original=original, alias=alias):
                destination = filesystem.DestinationPath(alias)
                with self.assertRaises(failure.TargetObservationUnsupported):
                    self.target.inspect((destination,))
                # The runtime refuses on its own, whatever the filesystem folds.
                with self.assertRaises(
                    runtime_errors.TargetObservationUnsupportedError
                ):
                    target_runtime.handle(
                        target_protocol.inspect_request(ENROLLMENT, (destination,)),
                        location=self.location,
                    )

                forged = json.loads(json.dumps(release))
                payload = forged["payload"]
                entry = next(
                    e
                    for e in json.loads(stored)["entries"]
                    if e["destination"] == original
                )
                missing = {"destination": alias, "content": {"kind": "missing"}}
                missing["mode"] = None
                missing["parent_writable"] = True
                payload["resources"].append(
                    {
                        "expected": missing,
                        "operation": {
                            "kind": "write-file",
                            "content_base64": "YWxpYXMK",
                            "mode": 0o600,
                        },
                    }
                )
                payload["next_ownership_ledger"]["entries"] = [
                    {**entry, "destination": alias}
                ]
                with self.assertRaises(failure.TargetObservationUnsupported):
                    self.invoke(forged)
                self.assert_account_unchanged(stored, contents)

        # Exact spellings and a shared same-spelling parent stay deployable.
        self.deploy(
            tuple(self.whole_file(b"next\n", path) for path in (*history, ".config/b")),
            "3",
        )
        self.assertEqual((self.home / ".config/b").read_bytes(), b"next\n")

    def test_missing_parents_reports_only_absent_parent_directories(self) -> None:
        (self.home / ".existing").mkdir()
        inspection = self.target.inspect(
            (
                filesystem.DestinationPath(".absent/nested/file"),
                filesystem.DestinationPath(".existing/file"),
            ),
        )
        self.assertEqual(
            inspection.target_observation.missing_parents,
            (
                filesystem.DestinationPath(".absent"),
                filesystem.DestinationPath(".absent/nested"),
            ),
        )

    def test_first_use_rejects_a_new_parent_link_during_state_creation(self) -> None:
        client = local_client(
            self.home, self.home / ".local/state/dotfleet", ENROLLMENT
        )
        plan = self.prepare((self.whole_file(b"content", "profile/app"),), "1", client)
        other = self.home / "other"
        other.mkdir()
        ensure = runtime_files.ensure_private_dir

        def redirect(path: pathlib.Path) -> None:
            ensure(path)
            (self.home / "profile").symlink_to("other")

        with (
            unittest.mock.patch.object(runtime_files, "ensure_private_dir", redirect),
            self.assertRaises(failure.DeploymentRejected),
        ):
            client.apply(plan)
        self.assertFalse((other / "app").exists())

    def test_redirected_withdrawal_rejects_an_identical_file_in_a_new_parent(
        self,
    ) -> None:
        for name in ("old", "new"):
            (self.home / name).mkdir()
        link = self.home / "profile"
        link.symlink_to("old")
        self.deploy((self.whole_file(b"same", "profile/app"),), "1")
        old = self.home / "old/app"
        new = self.home / "new/app"
        new.write_bytes(old.read_bytes())
        new.chmod(old.stat().st_mode & 0o777)
        plan = self.prepare((), "2")
        link.unlink()
        link.symlink_to("new")
        with self.assertRaisesRegex(failure.DeploymentRejected, "parent directory"):
            self.target.apply(plan)
        self.assertEqual(old.read_bytes(), b"same")
        self.assertEqual(new.read_bytes(), b"same")

    def test_changed_ancestor_cannot_redirect_preflight_into_private_state(
        self,
    ) -> None:
        observe = runtime_observe.observe

        def redirect(
            home: pathlib.Path,
            destination: filesystem.DestinationPath,
            *,
            stable: bool = False,
        ) -> runtime_observe.Observed:
            parent = home / "profile"
            if parent.exists():
                parent.rmdir()
            parent.symlink_to(self.state)
            return observe(home, destination, stable=stable)

        for path, existing in (
            ("profile/app", False),
            ("profile/nested/app", False),
            ("profile/nested/app", True),
        ):
            with self.subTest(path=path, existing=existing):
                self.new_account()
                if existing:
                    (self.home / "profile").mkdir()
                plan = self.prepare((self.whole_file(b"managed", path),), "1")
                ledger = (fixture_ledger(self.state)).read_bytes()
                with (
                    unittest.mock.patch.object(
                        runtime_observe, "observe", side_effect=redirect
                    ),
                    self.assertRaisesRegex(
                        failure.DeploymentRejected, "parent directory"
                    ),
                ):
                    self.target.apply(plan)
                self.assertFalse((self.state / "app").exists())
                self.assertFalse((self.state / "nested").exists())
                self.assert_account_unchanged(ledger, {})

    def test_indirect_managed_ancestor_blocks_inspection_and_an_earlier_plan(
        self,
    ) -> None:
        def resources(profile: str, data: bytes) -> tuple[source.DesiredResource, ...]:
            return (
                source.SymbolicLinkResource(
                    filesystem.DestinationPath("active"),
                    filesystem.RelativeLinkTarget(profile),
                ),
                self.whole_file(data, ".config/app"),
            )

        old = self.home / "profiles/old"
        new = self.home / "profiles/new"
        old.mkdir(parents=True)
        new.mkdir()
        (new / "app").write_bytes(b"two")
        config = self.home / ".config"
        config.symlink_to("profiles/old")
        self.deploy(resources("profiles/old", b"one"), "1")
        plan = self.prepare(resources("profiles/new", b"two"), "2")
        # The same parent inode now depends on a link the plan would replace.
        aliases = self.home / "aliases"
        aliases.mkdir()
        (aliases / "selected").symlink_to("../active")
        config.unlink()
        config.symlink_to(aliases / "selected")
        with self.assertRaises(failure.TargetObservationUnsupported):
            self.target.inspect(())
        with self.assertRaises(failure.TargetObservationUnsupported):
            self.target.apply(plan)
        self.assertEqual((old / "app").read_bytes(), b"one")
        self.assertEqual((new / "app").read_bytes(), b"two")
        self.assertTrue(config.samefile(old))

    def test_state_parent_cannot_be_redirected_by_a_managed_link(self) -> None:
        location = accounts.AccountLocation.from_home(self.home, system="linux")
        (self.home / "volume/data").mkdir(parents=True)
        (self.home / "volume/config").mkdir()
        (self.home / "active").symlink_to("volume/data")
        (self.home / ".local").symlink_to("active/../config")
        request = target_protocol.inspect_request(
            ENROLLMENT, (filesystem.DestinationPath("active"),), local=True
        )
        with self.assertRaises(runtime_errors.TargetObservationUnsupportedError):
            target_runtime.handle(request, location=location)
        self.assertFalse(location.state_root.exists())

    def test_fresh_account_bidirectional_state_overlap_blocked_before_mkdir(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / "home"
            home.mkdir()
            state = home / ".local" / "state" / "dotfleet"
            self.assertFalse(state.exists())
            client = local_client(home, state, ENROLLMENT)

            # Both ancestors and descendants of state_root must fail before mkdir.
            for bad in (".local", ".local/state", ".local/state/dotfleet/oops"):
                with self.assertRaises(failure.TargetObservationUnsupported):
                    client.inspect((filesystem.DestinationPath(bad),))
            # Neither check may have created state_root.
            self.assertFalse((home / ".local").exists())

            # Sibling path (.local/bin/helper) is completely fine.
            insp = client.inspect((filesystem.DestinationPath(".local/bin/helper"),))
            self.assertEqual(
                insp.target_observation.membership,
                contract.SourceMembership.NEW_ACCOUNT,
            )
            self.assertFalse((home / ".local").exists())

    def test_first_deploy_creates_shared_state_and_destination_parents_privately(
        self,
    ) -> None:
        for system, parent in (("darwin", "Library"), ("linux", ".local")):
            with self.subTest(system=system):
                location = accounts.AccountLocation.from_home(self.home, system=system)
                client = local_client(self.home, location.state_root, ENROLLMENT)
                resource = self.whole_file(b"new", f"{parent}/app")
                plan = self.prepare((resource,), "1", target=client)
                self.assertEqual(
                    plan.inspection.target_observation.missing_parents,
                    (filesystem.DestinationPath(parent),),
                )
                self.assertFalse((self.home / parent).exists())
                # Some platforms lack chmod with follow_symlinks=False.
                with unittest.mock.patch.object(
                    pathlib.Path, "chmod", side_effect=NotImplementedError
                ):
                    client.apply(plan)
                self.assertEqual((self.home / parent / "app").read_bytes(), b"new")
                root = location.state_root
                for directory in (root.parent.parent, root.parent, root):
                    self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)

    def test_first_adoption_rechecks_the_file_after_enrollment(self) -> None:
        client = local_client(self.home, self.home / "new-state", ENROLLMENT)
        installed = self.home / "editor"
        installed.write_bytes(b"matching")
        installed.chmod(MODE.value)
        plan = self.prepare((self.whole_file(b"matching", "editor"),), "1", client)
        write = runtime_account.write_enrollment

        def enroll(root: pathlib.Path, record: contract.TargetIdentity) -> None:
            write(root, record)
            installed.write_bytes(b"edited")

        with (
            unittest.mock.patch.object(runtime_account, "write_enrollment", enroll),
            self.assertRaises(failure.DeploymentRejected) as rejected,
        ):
            client.apply(plan)
        self.assertIn(f"identity {TARGET_IDENTITY}", str(rejected.exception))
        self.assertEqual(client.inspect(()).ownership_ledger.entries, ())

    def test_another_account_rejects_a_pending_write(self) -> None:
        pending = self.prepare((self.whole_file(b"update", ".zshrc"),), "a")
        with tempfile.TemporaryDirectory() as root:
            home = pathlib.Path(root) / "home"
            home.mkdir()
            state = pathlib.Path(root) / "state"
            other = accounts.TargetEnrollment(
                SOURCE_ID, contract.TargetIdentity(uuid.uuid4())
            )
            seed_source(state, other)
            before = fixture_ledger(state).read_bytes()
            rerouted = local_client(home, state, ENROLLMENT)
            with self.assertRaises(failure.TargetIdentityMismatch):
                rerouted.apply(pending)
            self.assertFalse((home / ".zshrc").exists())
            self.assertEqual(fixture_ledger(state).read_bytes(), before)

    def test_leaf_changes_between_stat_and_precondition_read_reject_the_plan(
        self,
    ) -> None:
        real_lstat = os.lstat

        def check(original: str, replacement: str | None) -> None:
            self.new_account()
            app = self.home / "app"

            def install(kind: str | None) -> None:
                if kind == "file":
                    app.write_bytes(b"local")
                elif kind == "link":
                    app.symlink_to("local")
                elif kind == "directory":
                    app.mkdir()

            def race(path: str, *, dir_fd: int | None = None) -> os.stat_result:
                st = real_lstat(path, dir_fd=dir_fd)
                if path == "app" and dir_fd is not None:
                    app.unlink()
                    install(replacement)
                return st

            install(original)
            plan = self.prepare(
                (
                    source.SymbolicLinkResource(
                        filesystem.DestinationPath("app"),
                        filesystem.RelativeLinkTarget("new"),
                    )
                    if original == "link"
                    else self.whole_file(b"new", "app"),
                ),
                "1",
                policy=policy.ResolutionPolicy.parse(use_source=("app",)),
            )
            ledger = (fixture_ledger(self.state)).read_bytes()
            with (
                unittest.mock.patch.object(os, "lstat", race),
                self.assertRaisesRegex(failure.DeploymentRejected, "fresh plan"),
            ):
                self.target.apply(plan)
            self.assert_account_unchanged(ledger, {})

        for original, replacement in (
            ("file", None),
            ("file", "link"),
            ("file", "directory"),
            ("link", None),
            ("link", "file"),
        ):
            with self.subTest(original=original, replacement=replacement):
                check(original, replacement)

    def test_read_only_inspect_does_not_delete_leftover_temps(self) -> None:
        orphan = self.home / ".dotfleet-tmp-0123456789abcdef"
        orphan.write_bytes(b"leftover\n")
        self.target.inspect((filesystem.DestinationPath(".zshrc"),))
        self.assertTrue(orphan.exists())

    def test_inspection_rejects_an_overlong_parent_even_before_it_exists(self) -> None:
        limit = os.pathconf(self.home, "PC_PATH_MAX")
        if limit == -1:
            self.skipTest("filesystem has no fixed path limit")
        destination = ("d" * 128 + "/") * (limit // 128 + 1) + "app"
        with self.assertRaises(failure.TargetObservationUnsupported):
            self.prepare((self.whole_file(b"new", destination),), "1")

    def test_read_only_ancestor_blocks_plan_and_stale_apply_before_other_writes(
        self,
    ) -> None:
        parent = self.home / "locked"
        parent.mkdir()
        resources = (
            self.whole_file(b"first", "a"),
            self.whole_file(b"other", "locked/new/file"),
        )
        plan = self.prepare(resources, "1")
        parent.chmod(0o500)
        try:
            if os.access(parent, os.W_OK):
                self.skipTest("account can write through read-only directories")
            fresh = self.prepare(resources, "1")
            result = fresh.reconciliation
            assert isinstance(result, transition.BlockedReconciliation)
            self.assertEqual(
                [item.destination.value for item in result.conflicts],
                ["locked/new/file"],
            )
            with self.assertRaisesRegex(failure.DeploymentRejected, "locked/new/file"):
                self.target.apply(plan)
            self.assertFalse((self.home / "a").exists())
            self.assertFalse((parent / "new").exists())
        finally:
            parent.chmod(0o700)

    def test_read_only_parent_still_allows_keeps_matches_and_in_place_chmod(
        self,
    ) -> None:
        parent = self.home / "locked"
        parent.mkdir()
        for name, contents, mode in (
            ("adopt", b"same", 0o600),
            ("keep", b"local", 0o600),
            ("mode", b"same", 0o644),
        ):
            path = parent / name
            path.write_bytes(contents)
            path.chmod(mode)
        resources = tuple(
            self.whole_file(b"same", f"locked/{name}")
            for name in ("adopt", "keep", "mode")
        )
        parent.chmod(0o500)
        try:
            self.deploy(
                resources,
                "1",
                policy=policy.ResolutionPolicy.parse(keep_installed=("locked/keep",)),
            )
            self.assertEqual((parent / "keep").read_bytes(), b"local")
            self.assertEqual(stat.S_IMODE((parent / "mode").stat().st_mode), 0o600)
            self.assertIsInstance(
                self.prepare(resources, "1").reconciliation,
                transition.CleanReconciliation,
            )
        finally:
            parent.chmod(0o700)

    def test_io_failure_names_the_attempted_destination_after_an_earlier_write(
        self,
    ) -> None:
        public = dataclasses.replace(
            self.whole_file(b"second", "dir/b"), mode=filesystem.FileMode(0o644)
        )
        (self.home / "dir").mkdir(mode=0o755)
        (self.home / "dir").chmod(0o755)
        plan = self.prepare((self.whole_file(b"first", "a"), public), "1")
        rename = runtime_files.rename_exclusive

        def fail_second(private: int, old: str, parent: int, new: str) -> bool:
            if new == "b":
                # A kill here must not leave the unpublished bytes readable.
                self.assertEqual(os.fstat(private).st_mode & 0o077, 0)
                ready = os.lstat(old, dir_fd=private)
                self.assertEqual(stat.S_IMODE(ready.st_mode), 0o644)
                raise OSError(errno.ENOSPC, "out of space", "private-temporary-name")
            return rename(private, old, parent, new)

        with (
            unittest.mock.patch.object(runtime_files, "rename_exclusive", fail_second),
            self.assertRaises(failure.DeploymentUncertain) as raised,
        ):
            self.target.apply(plan)
        message = str(raised.exception)
        self.assertIn("dir/b", message)
        self.assertIn("out of space", message)
        self.assertNotIn("private-temporary-name", message)
        self.assertEqual((self.home / "a").read_bytes(), b"first")
        self.assertFalse((self.home / "dir/b").exists())
        self.assertEqual(list(self.home.rglob(".dotfleet-tmp-*")), [])

    def test_failed_cleanup_after_rename_reports_an_incomplete_deployment(self) -> None:
        plan = self.prepare((self.whole_file(b"new", "app"),), "1")
        with (
            unittest.mock.patch.object(
                os, "rmdir", side_effect=OSError(errno.EIO, "I/O error")
            ),
            self.assertRaisesRegex(failure.DeploymentUncertain, "I/O error"),
        ):
            self.target.apply(plan)
        self.assertEqual((self.home / "app").read_bytes(), b"new")
        self.assertEqual(self.target.inspect(()).ownership_ledger.entries, ())

    def test_concurrent_create_cannot_be_overwritten(self) -> None:
        plan = self.prepare((self.whole_file(b"new", "app"),), "1")
        leaf = self.home / "app"
        rename = runtime_files.rename_exclusive

        def race(private: int, old: str, parent: int, new: str) -> bool:
            leaf.write_bytes(b"concurrent")
            return rename(private, old, parent, new)

        with (
            unittest.mock.patch.object(runtime_files, "rename_exclusive", race),
            self.assertRaises(failure.DeploymentRejected),
        ):
            self.target.apply(plan)
        self.assertEqual(leaf.read_bytes(), b"concurrent")
        self.assertEqual(list(self.home.glob(".dotfleet-tmp-*")), [])
        self.assertEqual(self.target.inspect(()).ownership_ledger.entries, ())

    def test_mode_only_write_preserves_inode_and_refuses_hard_links(self) -> None:
        leaf = self.home / "app"
        leaf.write_bytes(b"content")
        leaf.chmod(0o644)
        before = leaf.stat()
        resource = self.whole_file(b"content", "app")
        self.deploy((resource,), "1")
        self.assertTrue(os.path.samestat(before, leaf.stat()))
        self.assertEqual(stat.S_IMODE(leaf.stat().st_mode), 0o600)

        next_mode = dataclasses.replace(resource, mode=filesystem.FileMode(0o400))
        plan = self.prepare((next_mode,), "2")
        alias = self.home / "other"
        alias.hardlink_to(leaf)
        with self.assertRaises(failure.DeploymentRejected):
            self.target.apply(plan)
        self.assertIsInstance(
            self.prepare((next_mode,), "2").reconciliation,
            transition.BlockedReconciliation,
        )
        self.assertEqual(stat.S_IMODE(alias.stat().st_mode), 0o600)
        self.assertTrue(leaf.samefile(alias))

    def test_a_failed_write_saves_only_explicit_exceptions(self) -> None:
        local = self.home / "kept"
        local.write_bytes(b"private edit")
        match = self.home / "matching"
        match.write_bytes(b"same")
        match.chmod(0o600)
        resources = (
            self.whole_file(b"changed", "kept"),
            self.whole_file(b"same", "matching"),
            self.whole_file(b"new", "new"),
        )
        plan = self.prepare(
            resources,
            "1",
            policy=policy.ResolutionPolicy.parse(keep_installed=("kept",)),
        )
        with (
            unittest.mock.patch.object(
                runtime_files, "rename_exclusive", return_value=False
            ),
            self.assertRaises(failure.DeploymentUncertain),
        ):
            self.target.apply(plan)
        self.assertFalse((self.home / "new").exists())
        self.assertEqual(local.read_bytes(), b"private edit")
        self.assertEqual(match.read_bytes(), b"same")
        self.assertEqual(
            self.target.inspect(()).ownership_ledger.destinations,
            (filesystem.DestinationPath("kept"),),
        )
        self.assertNotIn(b"private edit", fixture_ledger(self.state).read_bytes())
        self.assertEqual(list(self.home.glob(".dotfleet-tmp-*")), [])
        self.deploy(resources, "1")
        self.assertEqual(local.read_bytes(), b"private edit")
        self.assertEqual((self.home / "new").read_bytes(), b"new")

    def test_an_edit_to_a_later_file_leaves_partial_changes_and_old_history(
        self,
    ) -> None:
        second = self.home / "b"
        self.deploy(tuple(self.whole_file(b"old", path) for path in ("a", "b")), "1")
        prior = fixture_ledger(self.state).read_bytes()
        resources = tuple(self.whole_file(b"new", path) for path in ("a", "b"))
        plan = self.prepare(resources, "2")
        replace = os.replace

        def race(src: str, dst: str, *, src_dir_fd: int, dst_dir_fd: int) -> None:
            replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
            if dst == "a":
                second.write_bytes(b"local")

        with (
            unittest.mock.patch.object(os, "replace", race),
            self.assertRaises(failure.DeploymentUncertain),
        ):
            self.target.apply(plan)
        self.assert_account_unchanged(prior, {"a": b"new", "b": b"local"})
        result = self.prepare(resources, "2").reconciliation
        assert isinstance(result, transition.BlockedReconciliation)
        self.assertEqual([str(item.destination) for item in result.conflicts], ["b"])

    def test_parent_switch_between_writes_or_before_saving_cannot_claim_a_new_tree(
        self,
    ) -> None:
        for switch_after in ("first", "last"):
            with self.subTest(after=switch_after):
                self.assert_parent_switch_stops_writes(switch_after)

    def assert_parent_switch_stops_writes(self, switch_after: str) -> None:
        self.new_account()
        paths = ("first", "profile/last")
        self.deploy(tuple(self.whole_file(b"old", p) for p in paths), "1")
        prior = fixture_ledger(self.state).read_bytes()
        plan = self.prepare(tuple(self.whole_file(b"new", p) for p in paths), "2")
        profile = self.home / "profile"
        alternate = self.home / "alternate"
        alternate.mkdir()
        (alternate / "last").write_bytes(b"old")
        (alternate / "last").chmod(0o600)
        replace = os.replace

        def switch(src: str, dst: str, *, src_dir_fd: int, dst_dir_fd: int) -> None:
            replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
            if dst == switch_after:
                profile.rename(self.home / "original")
                alternate.rename(profile)

        with (
            unittest.mock.patch.object(os, "replace", switch),
            self.assertRaises(failure.DeploymentUncertain),
        ):
            self.target.apply(plan)
        self.assert_account_unchanged(
            prior,
            {
                "first": b"new",
                "profile/last": b"old",
                "original/last": b"new" if switch_after == "last" else b"old",
            },
        )

    def test_missing_file_and_written_sibling_share_an_aliased_new_parent(self) -> None:
        (self.home / "profile").mkdir()
        (self.home / "active").symlink_to("profile")
        kept = "profile/new/absent"
        resources = (
            self.whole_file(b"skip", kept),
            self.whole_file(b"write", "active/new/file"),
        )
        self.deploy(
            resources,
            "1",
            policy=policy.ResolutionPolicy.parse(keep_installed=(kept,)),
        )
        self.assertFalse((self.home / kept).exists())
        self.assertEqual((self.home / "profile/new/file").read_bytes(), b"write")
        self.assertIsInstance(
            self.prepare(resources, "1").reconciliation, transition.CleanReconciliation
        )

    def test_account_lock_blocks_inspection_and_an_already_prepared_write(
        self,
    ) -> None:
        self.deploy((self.whole_file(b"old", "app"),), "1")
        desired = (self.whole_file(b"new", "app"),)
        pending = self.prepare(desired, "2")
        prior = fixture_ledger(self.state).read_bytes()
        descriptor = os.open(self.state, os.O_RDONLY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            before = time.monotonic()
            with unittest.mock.patch.object(
                runtime_account, "_LOCK_WAIT_SECONDS", 0.02
            ):
                with self.assertRaises(failure.TargetBusy):
                    self.target.inspect(())
                with self.assertRaises(failure.DeploymentRejected):
                    self.target.apply(pending)
            self.assertLess(time.monotonic() - before, 1)
            self.assert_account_unchanged(prior, {"app": b"old"})
        finally:
            os.close(descriptor)
        self.target.apply(pending)
        self.assertEqual((self.home / "app").read_bytes(), b"new")
        self.assertIsInstance(
            self.prepare(desired, "2").reconciliation, transition.CleanReconciliation
        )

    def test_history_only_write_rechecks_prior_decisions(self) -> None:
        self.deploy((self.whole_file(b"old", "app"),), "1")
        stale = self.prepare((self.whole_file(b"new", "app"),), "2")
        self.deploy(
            (self.whole_file(b"new", "app"),),
            "2",
            policy=policy.ResolutionPolicy.parse(keep_installed=("app",)),
        )
        with self.assertRaisesRegex(failure.DeploymentRejected, "ledger changed"):
            self.target.apply(stale)
        self.assertEqual((self.home / "app").read_bytes(), b"old")

    def test_duplicate_ledger_fields_cannot_discard_prior_decisions(self) -> None:
        self.deploy((self.whole_file(b"prior", "file"),), "1")
        stale = self.prepare((self.whole_file(b"next", "file"),), "2")
        path = fixture_ledger(self.state)
        path.write_bytes(path.read_bytes().rstrip()[:-1] + b',"entries":[]}')
        with self.assertRaisesRegex(failure.TargetStateInvalid, "duplicate"):
            self.target.apply(stale)
        self.assertEqual((self.home / "file").read_bytes(), b"prior")

    def test_read_only_ledger_directory_blocks_only_changes_to_history(self) -> None:
        resources = (self.whole_file(b"owned", "app"),)
        self.deploy(resources, "1")
        ledger = fixture_ledger(self.state)
        prior = ledger.read_bytes()
        ledger.parent.chmod(0o500)
        try:
            if os.access(ledger.parent, os.W_OK):
                self.skipTest("account can write through read-only directories")
            with self.assertRaisesRegex(failure.DeploymentRejected, "sources"):
                self.deploy((), "2")
            self.assert_account_unchanged(prior, {"app": b"owned"})

            # Restoring the accepted file does not require a new ledger.
            (self.home / "app").write_bytes(b"edited")
            self.deploy(
                resources,
                "1",
                policy=policy.ResolutionPolicy.parse(use_source=("app",)),
            )
            self.assert_account_unchanged(prior, {"app": b"owned"})
        finally:
            ledger.parent.chmod(0o700)

    def test_private_state_permissions_and_partial_loss_are_refused(self) -> None:
        ledger_path = fixture_ledger(self.state)
        for directory in (self.state, ledger_path.parent):
            with self.subTest(directory=directory):
                directory.chmod(0o755)
                try:
                    with self.assertRaisesRegex(
                        failure.TargetStateInvalid, "chmod 0700"
                    ):
                        self.target.inspect(())
                finally:
                    directory.chmod(0o700)

        ledger_path.chmod(0o644)
        try:
            with self.assertRaisesRegex(failure.TargetStateInvalid, "chmod 0600"):
                self.target.inspect(())
        finally:
            ledger_path.chmod(0o600)

        saved_ledger = ledger_path.read_bytes()
        ledger_path.unlink()
        try:
            with self.assertRaisesRegex(
                failure.TargetStateInvalid, "ownership ledger is missing"
            ):
                self.target.inspect(())
        finally:
            ledger_path.write_bytes(saved_ledger)
            ledger_path.chmod(0o600)

        enr_path = self.state / "target-enrollment.json"
        saved_enr = enr_path.read_bytes()
        enr_path.unlink()
        try:
            with self.assertRaisesRegex(
                failure.TargetStateInvalid, "target-enrollment.json is missing"
            ):
                self.target.inspect(())
        finally:
            enr_path.write_bytes(saved_enr)
            enr_path.chmod(0o600)


class WireRuntimeTests(runtime_fixture.WireTestCase):
    """Runtime behavior driven through raw wire requests in process."""

    def test_registration_requires_a_writable_receipt_before_installing(self) -> None:
        receipts = self.account.state / "receipts"
        receipts.mkdir(mode=0o500)
        try:
            if os.access(receipts, os.W_OK):
                self.skipTest("account can write through read-only directories")
            with self.assertRaisesRegex(runtime_errors.ApplyRejectedError, "receipts"):
                self.account.apply({"app": runtime_fixture.File(b"new")})
            self.assertFalse((self.home / "app").exists())
            self.assertFalse(fixture_ledger(self.account.state).exists())
        finally:
            receipts.chmod(0o700)

    def test_interrupted_registration_keeps_the_ledger(self) -> None:
        with (
            unittest.mock.patch.object(
                runtime_account, "accept_source", side_effect=OSError("no space")
            ),
            self.assertRaises(runtime_errors.ApplyUncertainError),
        ):
            self.account.apply({"app": runtime_fixture.File(b"new")})
        summary = self.account.request({"command": "describe"})
        self.assertIn(runtime_fixture.SOURCE, summary["inventory_error"])
        self.assertEqual(summary["accepted_sources"], [])
        ledger = fixture_ledger(self.account.state)
        before = ledger.stat()
        self.account.apply({"app": runtime_fixture.File(b"new")})
        self.assertTrue(os.path.samestat(before, ledger.stat()))
        current = self.account.request({"command": "describe"})
        self.assertEqual(current["accepted_sources"], [runtime_fixture.SOURCE])
        self.assertIsNone(current["inventory_error"])

    def test_owner_umask_does_not_block_new_parents_or_files(self) -> None:
        masks = [0o277]
        if os.chmod in os.supports_follow_symlinks:
            masks.append(0o777)
        for mask in masks:
            with self.subTest(mask=oct(mask)):
                old = f"old-{mask}"
                name = f"new-{mask}/nested/file"
                self.account.apply({old: runtime_fixture.File(b"old")})
                previous = os.umask(mask)
                try:
                    self.account.apply(
                        {old: None, name: runtime_fixture.File(b"new", 0o600)}
                    )
                finally:
                    os.umask(previous)
                self.assertFalse((self.home / old).exists())
                target = self.home / name
                self.assertEqual(target.read_bytes(), b"new")
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
                for directory in (target.parent, target.parent.parent):
                    self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
                self.assertEqual(self.account.temps(), [])

    def test_symbolic_link_loop_ancestor_is_unsupported_for_inspect_and_apply(
        self,
    ) -> None:
        (self.home / "loop").symlink_to("loop")
        destination = "loop/x/file"
        with self.assertRaises(
            runtime_errors.TargetObservationUnsupportedError
        ) as raised:
            self.account.inspect([destination])
        self.assertIn(repr(destination), str(raised.exception))

        (self.home / "loop").unlink()
        payload = self.account.payload({destination: runtime_fixture.File(b"x")})
        (self.home / "loop").symlink_to("loop")
        with self.assertRaises(
            runtime_errors.TargetObservationUnsupportedError
        ) as raised:
            self.account.request({"command": "apply", "payload": payload})
        self.assertIn(repr(destination), str(raised.exception))
        self.assertEqual(self.account.inspect()["ownership_ledger"]["entries"], [])


class AccountStateTests(unittest.TestCase):
    """Account resolution, locking, enrollment strictness and host facts."""

    def test_unknown_enrollment_fields_are_refused_before_mutation(
        self,
    ) -> None:
        current = {
            "schema_version": 1,
            "target_identity": str(TARGET_IDENTITY),
        }
        for extra in (
            {"unexpected_sources": [str(SOURCE_ID)]},
            {"extra_metadata": "value"},
        ):
            with (
                self.subTest(extra=sorted(extra)),
                tempfile.TemporaryDirectory() as tmp,
            ):
                root = pathlib.Path(tmp)
                home = root / "home"
                state = root / "state"
                home.mkdir()
                seed_source(state, ENROLLMENT)
                dest = filesystem.DestinationPath(".second")
                second = contract.SourceId("example/second")
                enrollment = accounts.TargetEnrollment(second, TARGET_IDENTITY)
                client = local_client(home, state, enrollment)
                desired = source.DesiredResourceSet(
                    source.SourceRevision(second, base.CommitOid("1" * 40)),
                    routing.LocalTarget(TARGET_IDENTITY),
                    runtime_observe.operating_system(),
                    (source.WholeFileResource(dest, b"ok\n", MODE),),
                )
                plan = deployment.TargetPlan(
                    desired,
                    client.inspect((dest,)),
                )

                enrollment_path = state / runtime_account.ENROLLMENT_FILE
                enrollment_path.write_text(json.dumps({**current, **extra}) + "\n")
                enrollment_path.chmod(0o600)
                planted = enrollment_path.read_bytes()
                state_before = sorted(path for path in state.rglob("*"))

                with self.assertRaisesRegex(failure.TargetStateInvalid, "unknown"):
                    client.inspect((dest,))
                with self.assertRaisesRegex(failure.TargetStateInvalid, "unknown"):
                    target_client.attach(
                        target_transport.LocalRuntimeTransport(
                            accounts.AccountLocation(home.resolve(), state.resolve())
                        ),
                    )
                with self.assertRaisesRegex(failure.TargetStateInvalid, "unknown"):
                    client.apply(plan)

                self.assertEqual(enrollment_path.read_bytes(), planted)
                self.assertEqual(
                    sorted(path for path in state.rglob("*")), state_before
                )
                self.assertFalse((home / ".second").exists())

    def test_private_directory_creation_without_no_follow_chmod(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            readable = pathlib.Path(tmp) / "readable"
            inaccessible = pathlib.Path(tmp) / "inaccessible"
            with unittest.mock.patch.object(
                os, "chmod", side_effect=NotImplementedError
            ):
                previous = os.umask(0o277)
                try:
                    runtime_files.ensure_private_dir(readable)
                    self.assertEqual(stat.S_IMODE(readable.stat().st_mode), 0o700)
                    os.umask(0o777)
                    with self.assertRaisesRegex(
                        PermissionError, "Retry with umask 077"
                    ):
                        runtime_files.ensure_private_dir(inaccessible)
                    os.umask(0o077)
                    runtime_files.ensure_private_dir(inaccessible)
                    self.assertEqual(stat.S_IMODE(inaccessible.stat().st_mode), 0o700)
                finally:
                    os.umask(previous)

    def test_failed_attachment_keeps_the_directory_other_writers_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            location = accounts.AccountLocation.from_home(pathlib.Path(tmp))
            with (
                unittest.mock.patch.object(
                    runtime_account, "write_enrollment", side_effect=OSError("no space")
                ),
                self.assertRaises(OSError),
            ):
                runtime_account.attach(location)
            self.assertTrue(location.state_root.is_dir())
            self.assertIsNone(runtime_account.read_enrollment(location.state_root))

    def test_state_root_lock_requires_an_existing_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            absent = pathlib.Path(tmp) / "absent"
            with (
                self.assertRaises(FileNotFoundError),
                runtime_account.state_root_lock(absent),
            ):
                pass
            with (
                self.assertRaises(runtime_errors.TargetNotEnrolledError),
                runtime_account.account_lock(absent),
            ):
                pass
            self.assertFalse(absent.exists())

    def test_registration_checks_platform_support_before_creating_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            location = accounts.AccountLocation.from_home(pathlib.Path(tmp))
            transport = target_transport.LocalRuntimeTransport(location)
            for system, machine in (("Linux", "sparc"), ("Plan9", "arm64")):
                with (
                    self.subTest(system=system, machine=machine),
                    unittest.mock.patch.object(
                        runtime_observe.platform, "system", return_value=system
                    ),
                    unittest.mock.patch.object(
                        runtime_observe.platform, "machine", return_value=machine
                    ),
                    self.assertRaises(failure.TargetObservationUnsupported),
                ):
                    target_client.attach(transport)
                self.assertFalse(location.state_root.exists())

    def test_resolve_local_unset_and_valid_home(self) -> None:
        from_passwd = accounts.AccountLocation.resolve_local(env={})
        self.assertEqual(from_passwd.home, accounts.passwd_home().resolve())
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp) / "home"
            home.mkdir()
            darwin = accounts.AccountLocation.resolve_local(
                env={"HOME": str(home)}, system="darwin"
            )
            self.assertEqual(darwin.home, home.resolve())
            self.assertEqual(
                darwin.state_root,
                home.resolve() / "Library" / "Application Support" / "dotfleet",
            )
            linux = accounts.AccountLocation.resolve_local(
                env={"HOME": str(home)}, system="linux"
            )
            self.assertEqual(
                linux.state_root, home.resolve() / ".local" / "state" / "dotfleet"
            )

    def test_resolve_local_rejects_invalid_explicit_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            regular_file = pathlib.Path(tmp) / "not-a-dir"
            regular_file.write_text("file\n")
            missing = pathlib.Path(tmp) / "does-not-exist"
            cases = {
                "empty": ("", "empty"),
                "relative": ("relative/home", "absolute"),
                "missing": (str(missing), "accessible directory"),
                "file": (str(regular_file), "existing directory"),
            }
            if os.geteuid() != 0:
                cases["other owner"] = ("/", "not owned by the current user")
            for name, (home, message) in cases.items():
                with (
                    self.subTest(case=name),
                    self.assertRaisesRegex(ValueError, message),
                ):
                    accounts.AccountLocation.resolve_local(env={"HOME": home})


if __name__ == "__main__":
    unittest.main()
