"""Portable POSIX behavior: symlinked ancestors, aliases, and cross-mount state."""

import os
import pathlib
import tempfile
import unittest

from dotfleet.adapters import target_client, target_transport
from dotfleet.contract import accounts, filesystem
from dotfleet.domain import (
    deployment,
    failure,
    routing,
    source,
    transition,
)
from dotfleet.target_runtime import observe
from tests.account_fixture import seed_source
from tests.target_fixture import (
    ENROLLMENT,
    MODE,
    source_revision,
)


def local_client(
    home: pathlib.Path,
    state: pathlib.Path,
    enrollment: accounts.TargetEnrollment = ENROLLMENT,
) -> target_client.TargetClient:
    location = accounts.AccountLocation(home.resolve(), state.resolve())
    return target_client.TargetClient(
        target_transport.LocalRuntimeTransport(location), enrollment
    )


class PortableFilesystemsTests(unittest.TestCase):
    def test_symlinked_home_ancestor_supported_for_deploy_and_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / "home"
            state = root / "state"
            external = root / "external_config"
            home.mkdir()
            external.mkdir()
            # ~/.config is a symlink to an external dir (common on NixOS/ZFS).
            (home / ".config").symlink_to(external)
            seed_source(state, ENROLLMENT)
            client = local_client(home, state)
            system = observe.operating_system()
            dest = filesystem.DestinationPath(".config/app/config.ini")
            res1 = source.WholeFileResource(dest, b"k = 1\n", MODE)
            desired1 = source.DesiredResourceSet(
                source_revision("1"),
                routing.LocalTarget(ENROLLMENT.target_identity),
                system,
                (res1,),
            )
            insp = client.inspect((dest,))
            prep = deployment.TargetPlan(desired1, insp)
            client.apply(prep)
            self.assertEqual((external / "app" / "config.ini").read_bytes(), b"k = 1\n")

            # A second revision replaces the owned file through the same ancestor.
            res2 = source.WholeFileResource(dest, b"k = 2\n", MODE)
            desired2 = source.DesiredResourceSet(
                source_revision("2"),
                routing.LocalTarget(ENROLLMENT.target_identity),
                system,
                (res2,),
            )
            insp = client.inspect((dest,))
            prep = deployment.TargetPlan(desired2, insp)
            client.apply(prep)
            self.assertEqual((external / "app" / "config.ini").read_bytes(), b"k = 2\n")
            self.assertTrue((home / ".config").is_symlink())
            self.assertEqual(list(external.rglob(".dotfleet-tmp-*")), [])

            # Once the ancestor link breaks, inspection refuses the destination.
            external.rename(root / "moved_config")
            with self.assertRaisesRegex(
                failure.TargetObservationUnsupported, "broken symbolic link at ancestor"
            ):
                client.inspect((dest,))

    def test_aliased_destinations_and_case_variant_state_overlap_are_rejected(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / "home"
            state = home / "Library" / "Application Support" / "dotfleet"
            home.mkdir()
            (home / ".config").mkdir()
            (home / ".aliases").symlink_to(".config")
            seed_source(state, ENROLLMENT)
            client = local_client(home, state)
            with self.assertRaisesRegex(
                failure.TargetObservationUnsupported, "resolve to the same path"
            ):
                client.inspect(
                    (
                        filesystem.DestinationPath(".aliases/editor"),
                        filesystem.DestinationPath(".config/editor"),
                    ),
                )
            with self.assertRaisesRegex(
                failure.TargetObservationUnsupported, "overlaps the target state"
            ):
                client.inspect(
                    (
                        filesystem.DestinationPath(
                            "Library/application support/Dotfleet/x"
                        ),
                    ),
                )

    def test_cross_mount_writes_use_siblings(self) -> None:
        env_home = os.environ.get("DOTFLEET_CROSS_HOME")
        env_state = os.environ.get("DOTFLEET_CROSS_STATE")
        if not env_home and not env_state:
            self.skipTest("cross-mount check requires separate home and state mounts")
        self.assertTrue(env_home and env_state, "configure both cross-mount roots")
        with (
            tempfile.TemporaryDirectory(dir=env_home) as home_dir,
            tempfile.TemporaryDirectory(dir=env_state) as state_dir,
        ):
            home = pathlib.Path(home_dir)
            state = pathlib.Path(state_dir) / "state"
            self.assertNotEqual(home.stat().st_dev, state.parent.stat().st_dev)
            seed_source(state, ENROLLMENT)
            client = local_client(home, state)
            system = observe.operating_system()
            d1 = filesystem.DestinationPath(".cross-a")
            d2 = filesystem.DestinationPath(".cross-b")
            desired = source.DesiredResourceSet(
                source_revision("1"),
                routing.LocalTarget(ENROLLMENT.target_identity),
                system,
                (
                    source.WholeFileResource(d1, b"a\n", MODE),
                    source.WholeFileResource(d2, b"b\n", MODE),
                ),
            )
            insp1 = client.inspect((d1, d2))
            prep1 = deployment.TargetPlan(desired, insp1)
            client.apply(prep1)
            current = deployment.TargetPlan(desired, client.inspect((d1, d2)))
            self.assertIsInstance(
                current.reconciliation, transition.CleanReconciliation
            )
            self.assertEqual((home / ".cross-a").read_bytes(), b"a\n")
            self.assertEqual((home / ".cross-b").read_bytes(), b"b\n")
            self.assertEqual(
                [p.name for p in home.iterdir() if p.name.startswith(".dotfleet-tmp-")],
                [],
            )
