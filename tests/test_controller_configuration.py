"""Stored SSH routes follow the account's private-state and lock rules."""

import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import uuid

from dotfleet import contract
from dotfleet.adapters.controller_configuration import (
    ControllerConfigurationStore,
    parse_remotes_document,
)
from dotfleet.contract import accounts
from dotfleet.domain import failure, routing, selection
from dotfleet.target_runtime import account


def _definition(name: str, number: int, destination: str) -> routing.RemoteTarget:
    return routing.RemoteTarget(
        selection.RemoteAlias(name),
        contract.TargetIdentity(uuid.UUID(int=number)),
        routing.SshAccessRoute(routing.SshDestination(destination)),
    )


class ControllerConfigurationTests(unittest.TestCase):
    def test_only_regular_inventory_is_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = pathlib.Path(tmp)
            path = directory / "remotes.toml"
            original = "schema_version = 1\n"
            path.write_text(original)
            path.chmod(0o600)
            store = ControllerConfigurationStore(path)
            self.assertEqual(store.remotes(), {})
            path.rename(directory / "other")
            path.symlink_to(directory / "other")
            with self.assertRaises(ValueError):
                store.remotes()
            self.assertEqual((directory / "other").read_text(), original)

    def test_route_storage_allows_user_links_only_above_the_private_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            shared = home / "shared"
            shared.mkdir()
            shared.chmod(0o755)
            (home / ".local").symlink_to(shared)
            location = accounts.AccountLocation.from_home(home, system="linux")
            store = ControllerConfigurationStore(location.remotes_path)
            definition = _definition("alpha", 1, "alpha-host")
            store.save_verified(definition, previous=None)
            self.assertEqual(stat.S_IMODE(shared.stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE((shared / "state").stat().st_mode), 0o700)
            self.assertEqual(list(store.remotes()), [definition.alias])

            root = location.state_root
            moved = root.rename(home / "moved")
            root.symlink_to(moved)
            with self.assertRaises(ValueError):
                store.forget(definition.alias)
            self.assertTrue((moved / "remotes.toml").exists())
            (moved / "remotes.toml").unlink()
            with self.assertRaises(ValueError):
                store.remotes()

    def test_malformed_inventory_cannot_fall_back_to_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "remotes.toml"
            store = ControllerConfigurationStore(path)
            self.assertEqual(store.remotes(), {})
            for bad in ("", "schema_version = 22", "schema_version = 1\nextra = true"):
                path.write_text(bad)
                path.chmod(0o600)
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    store.remotes()

    def test_save_verified_enforces_ssh_destination_uniqueness_under_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ControllerConfigurationStore(pathlib.Path(tmp) / "remotes.toml")
            store.save_verified(_definition("alpha", 1, "shared-host"), previous=None)
            with self.assertRaisesRegex(ValueError, "already used"):
                store.save_verified(
                    _definition("beta", 2, "shared-host"), previous=None
                )

    def test_owner_only_modes_are_accepted_and_group_or_other_bits_rejected(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = pathlib.Path(tmp) / "cfg"
            parent.mkdir(mode=0o700)
            path = parent / "remotes.toml"
            path.write_text("schema_version = 1\n")
            store = ControllerConfigurationStore(path)

            # Any owner-only file mode reads, including read-only 0400.
            for mode in (0o400, 0o600):
                path.chmod(mode)
                with self.subTest(file_mode=oct(mode)):
                    self.assertEqual(store.remotes(), {})
            for mode in (0o640, 0o604):
                path.chmod(mode)
                with (
                    self.subTest(file_mode=oct(mode)),
                    self.assertRaisesRegex(ValueError, "unsafe permissions"),
                ):
                    store.remotes()
            path.chmod(0o600)

            # An existing file requires an owner-only directory, and one that
            # cannot be searched fails instead of reading as empty.
            for mode, message in (
                (0o750, "unsafe permissions"),
                (0o755, "unsafe permissions"),
                (0o600, "Permission denied"),
            ):
                parent.chmod(mode)
                try:
                    with (
                        self.subTest(directory_mode=oct(mode)),
                        self.assertRaisesRegex(ValueError, message),
                    ):
                        store.remotes()
                finally:
                    parent.chmod(0o700)

            # An owner-only 0700 directory takes writes.
            store.save_verified(_definition("alpha", 1, "alpha-host"), previous=None)
            self.assertEqual(list(store.remotes()), [selection.RemoteAlias("alpha")])
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(
                sorted(child.name for child in parent.iterdir()), [path.name]
            )

            # A writer refuses a shared directory instead of tightening it.
            parent.chmod(0o750)
            try:
                with self.assertRaisesRegex(ValueError, "unsafe permissions"):
                    store.forget(selection.RemoteAlias("alpha"))
            finally:
                parent.chmod(0o700)
            self.assertEqual(list(store.remotes()), [selection.RemoteAlias("alpha")])

            # An absent file under an ordinary shared directory still reads empty.
            path.unlink()
            parent.chmod(0o755)
            try:
                self.assertEqual(store.remotes(), {})
            finally:
                parent.chmod(0o700)

            # A FIFO at remotes.toml fails immediately without blocking.
            os.mkfifo(path, 0o600)
            with self.assertRaisesRegex(ValueError, "regular file"):
                store.remotes()

    def test_writers_contend_on_the_state_root_lock_across_processes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = pathlib.Path(tmp) / "state"
            state.mkdir(mode=0o700)
            store = ControllerConfigurationStore(state / "remotes.toml")
            holder = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import fcntl, os, sys\n"
                    "fd = os.open(sys.argv[1], os.O_RDONLY)\n"
                    "fcntl.flock(fd, fcntl.LOCK_EX)\n"
                    "print('locked', flush=True)\n"
                    "sys.stdin.read()\n",
                    str(state),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )
            self.addCleanup(holder.wait)
            self.addCleanup(holder.kill)
            assert holder.stdout is not None and holder.stdin is not None
            self.addCleanup(holder.stdout.close)
            self.addCleanup(holder.stdin.close)
            self.assertEqual(holder.stdout.readline(), "locked\n")
            definition = _definition("alpha", 1, "alpha-host")
            with (
                unittest.mock.patch.object(account, "_LOCK_WAIT_SECONDS", 0.1),
                self.assertRaisesRegex(failure.TargetBusy, "lock"),
            ):
                store.save_verified(definition, previous=None)
            self.assertFalse((state / "remotes.toml").exists())

            holder.stdin.close()
            holder.wait(timeout=10)
            self.assertEqual(
                store.save_verified(definition, previous=None),
                routing.Registration.ADDED,
            )

    def test_parse_remotes_rejects_reserved_names_and_duplicates(self) -> None:
        def entry(
            *,
            alias: str,
            identity: str,
            destination: str,
        ) -> str:
            return (
                "[[target]]\n"
                f'alias = "{alias}"\n'
                f'target_identity = "{identity}"\n'
                f'destination = "{destination}"\n'
            )

        uuid_a = "11111111-1111-4111-8111-111111111111"
        uuid_b = "22222222-2222-4222-8222-222222222222"
        cases = (
            (
                "reserved-self",
                "schema_version = 1\n\n"
                + entry(alias="self", identity=uuid_a, destination="box-a"),
                "self is reserved",
            ),
            (
                "reserved-all",
                "schema_version = 1\n\n"
                + entry(alias="all", identity=uuid_a, destination="box-a"),
                "all is reserved",
            ),
            (
                "duplicate-name",
                "schema_version = 1\n\n"
                + entry(alias="box", identity=uuid_a, destination="box-a")
                + "\n"
                + entry(alias="box", identity=uuid_b, destination="box-b"),
                "names must be unique",
            ),
            (
                "duplicate-identity",
                "schema_version = 1\n\n"
                + entry(alias="box-a", identity=uuid_a, destination="box-a")
                + "\n"
                + entry(alias="box-b", identity=uuid_a, destination="box-b"),
                "identities must be unique",
            ),
            (
                "invalid-toml-syntax",
                "schema_version =",
                r"^remotes\.toml: ",
            ),
            (
                "duplicate-destination",
                "schema_version = 1\n\n"
                + entry(alias="box-a", identity=uuid_a, destination="shared")
                + "\n"
                + entry(alias="box-b", identity=uuid_b, destination="shared"),
                "destinations must be unique",
            ),
        )
        for label, doc, pattern in cases:
            with (
                self.subTest(case=label),
                self.assertRaisesRegex(ValueError, pattern),
            ):
                parse_remotes_document(doc)


if __name__ == "__main__":
    unittest.main()
