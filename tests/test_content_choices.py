"""Exact resolution choices at the plan and account boundaries."""

import dataclasses
import json
import stat
import unittest

from dotfleet import contract
from dotfleet.contract import filesystem
from dotfleet.domain import (
    deployment,
    observation,
    ownership,
    policy,
    source,
    structured,
    transition,
)
from dotfleet.domain.key_path import KeyPath
from tests import reconciliation_fixture, target_fixture
from tests.reconciliation_fixture import (
    PATH,
    ledger,
    observed,
    policy_for,
    prepare,
    resource,
    resource_set,
)


class ContentChoiceTests(unittest.TestCase):
    def test_choices_name_one_item_once(self) -> None:
        path = str(PATH)
        for keep, use in (
            ((path,), (path,)),
            ((path, "./" + path), ()),
            ((path,), (path + "#/theme",)),
            ((path + "#/ui",), (path + "#/ui/zoom",)),
            ((), (path + "#/", path + "#/")),
        ):
            with self.subTest(keep=keep, use=use), self.assertRaises(ValueError):
                policy.ResolutionPolicy.parse(use_source=use, keep_installed=keep)
        (empty_key,) = policy.ResolutionPolicy.parse(use_source=(path + "#/",)).rules
        self.assertEqual(empty_key.key_path, KeyPath(("",)))

    def test_stale_choice_cannot_apply_to_another_item(self) -> None:
        prior = filesystem.FileContent(b'{"source":1}')
        current = filesystem.FileContent(b'{"source":2,"local":7}')
        inspection = observation.TargetInspection(
            observed(current), ledger(prior, prior)
        )
        for spec in ("unknown", f"{PATH}#/local", f"{PATH}#/missing"):
            for desired in (resource_set(), resource_set(resource())):
                with (
                    self.subTest(spec=spec, desired=desired),
                    self.assertRaises(policy.InvalidChoice),
                ):
                    deployment.TargetPlan(
                        desired,
                        inspection,
                        policy.ResolutionPolicy.parse(keep_installed=(spec,)),
                    )

    def test_absent_document_allows_only_a_file_choice_until_it_reappears(self) -> None:
        item = filesystem.FileContent(b'{"source":1}')
        history = ledger(item, item)
        desired = resource_set(resource())
        absent = observed(filesystem.MissingContent())
        blocked = prepare(desired, absent, history)
        self.assertIsInstance(blocked.reconciliation, transition.BlockedReconciliation)
        with self.assertRaises(policy.InvalidChoice):
            dataclasses.replace(
                blocked,
                resolution_policy=policy_for(
                    policy.ContentChoice.SOURCE, path=("source",)
                ),
            )
        keep = prepare(desired, absent, history, policy.ContentChoice.INSTALLED)
        previous = keep.deployment_request().next_ownership_ledger
        unchanged = resource_set(resource(b'{ "source": 1.0 }'))
        self.assertIsInstance(
            prepare(unchanged, absent, previous).reconciliation,
            transition.CleanReconciliation,
        )
        revised = resource_set(resource(b'{"source":2}'))
        self.assertIsInstance(
            prepare(revised, absent, previous).reconciliation,
            transition.BlockedReconciliation,
        )
        restore = prepare(desired, absent, previous, policy.ContentChoice.SOURCE)
        self.assertIsInstance(
            restore.deployment_request().filesystem_operations[0], transition.WriteFile
        )
        private = observed(filesystem.FileContent(b'{"private":42}'))
        for choice in policy.ContentChoice:
            with self.assertRaises(policy.InvalidChoice):
                prepare(desired, private, previous, choice)
        # A private key re-created the document. The managed key stays absent.
        inspected = prepare(desired, private, previous).deployment_request()
        self.assertFalse(inspected.filesystem_operations)
        renewed = inspected.next_ownership_ledger
        self.assertIsInstance(
            prepare(desired, private, renewed).reconciliation,
            transition.CleanReconciliation,
        )
        self.assertIsInstance(
            prepare(revised, private, renewed).reconciliation,
            transition.BlockedReconciliation,
        )

    def test_mix_keep_override_release_and_removal_without_owning_siblings(
        self,
    ) -> None:
        old = filesystem.FileContent(
            b'{"theme":"dark","zoom":90,"shortcut":1,"legacy":1}'
        )
        installed = filesystem.FileContent(
            b'{"theme":"custom","zoom":75,"shortcut":1,"legacy":1,"private":42}'
        )
        desired = resource_set(resource(b'{"theme":"light","zoom":100}'))
        plan = deployment.TargetPlan(
            desired,
            observation.TargetInspection(observed(installed), ledger(old, old)),
            policy.ResolutionPolicy.parse(
                keep_installed=(f"{PATH}#/theme", f"{PATH}#/shortcut"),
                use_source=(f"{PATH}#/zoom",),
            ),
        )
        update = plan.deployment_request()
        (write,) = update.filesystem_operations
        assert isinstance(write, transition.WriteFile)
        self.assertEqual(
            json.loads(write.content),
            {"theme": "custom", "zoom": 100, "shortcut": 1, "private": 42},
        )
        again = prepare(
            desired,
            observed(filesystem.FileContent(write.content)),
            update.next_ownership_ledger,
        )
        self.assertIsInstance(again.reconciliation, transition.CleanReconciliation)
        with self.assertRaises(policy.InvalidChoice):
            dataclasses.replace(again, resolution_policy=plan.resolution_policy)

    def test_key_keep_cannot_widen_a_document_or_prevent_tightening(self) -> None:
        original = filesystem.FileContent(b'{"source":1}')
        edited = filesystem.FileContent(b'{"source":2}')
        history = ledger(original, original)
        for mode in (0o400, 0o644, 0o4600, 0o200):
            with self.subTest(mode=oct(mode)):
                plan = deployment.TargetPlan(
                    resource_set(resource()),
                    observation.TargetInspection(
                        observed(edited, filesystem.ObservedMode(mode)), history
                    ),
                    policy_for(policy.ContentChoice.INSTALLED, path=("source",)),
                )
                if mode in (0o4600, 0o200):
                    result = plan.reconciliation
                    assert isinstance(result, transition.BlockedReconciliation)
                    self.assertEqual(
                        result.conflicts[0].reason,
                        transition.ConflictReason.UNSUPPORTED_OBSERVED_MODE,
                    )
                elif mode == 0o400:
                    self.assertFalse(plan.deployment_request().filesystem_operations)
                else:
                    (operation,) = plan.deployment_request().filesystem_operations
                    assert isinstance(operation, transition.SetFileMode)
                    self.assertEqual(operation.mode, filesystem.FileMode(0o600))


class NativeContentChoiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.native = target_fixture.TargetFixture()
        self.native.setUp()
        self.addCleanup(self.native.tearDown)

    def test_keep_installed_preserves_bytes_and_mode_until_same_commit_source_alignment(
        self,
    ) -> None:
        resource = self.native.whole_file(b"\xff", "café")
        keep = reconciliation_fixture.policy_for(
            policy.ContentChoice.INSTALLED, resource.destination
        )
        use_source = reconciliation_fixture.policy_for(
            policy.ContentChoice.SOURCE, resource.destination
        )
        for mode in (resource.mode.value, 0o640):
            with self.subTest(mode=oct(mode)):
                self.native.new_account()
                self.native.deploy((resource,), "1")
                destination = self.native.home / str(resource.destination)
                destination.write_bytes(b"\xfe")
                destination.chmod(mode)

                self.native.deploy((resource,), "1", policy=keep)
                self.assertEqual(destination.read_bytes(), b"\xfe")
                self.assertEqual(stat.S_IMODE(destination.stat().st_mode), mode)
                loaded = self.native.prepare((resource,), "1")
                self.assertIsInstance(
                    loaded.reconciliation, transition.CleanReconciliation
                )
                entry = loaded.inspection.ownership_ledger.by_destination()[
                    resource.destination
                ]
                self.assertEqual(
                    ownership.accepted_permissions(entry),
                    ownership.FilePermissions(
                        resource.mode, filesystem.ObservedMode(mode)
                    ),
                )

                self.native.deploy((resource,), "1", policy=use_source)
                self.assertEqual(destination.read_bytes(), resource.content)
                self.assertEqual(
                    stat.S_IMODE(destination.stat().st_mode), resource.mode.value
                )

    def test_keep_installed_releases_the_directory_and_preserves_its_contents(
        self,
    ) -> None:
        resource = self.native.whole_file(b"old\n")
        self.native.deploy((resource,), "1")
        destination = self.native.home / str(resource.destination)
        destination.unlink()
        destination.mkdir(mode=0o700)
        child = destination / "application-data"
        child.write_bytes(b"private local data\n")
        identity = (destination.stat().st_ino, destination.stat().st_mode)
        self.assertIsInstance(
            self.native.prepare((), "2").reconciliation,
            transition.BlockedReconciliation,
        )
        prepared = self.native.prepare(
            (),
            "2",
            policy=reconciliation_fixture.policy_for(
                policy.ContentChoice.INSTALLED, resource.destination
            ),
        )
        release = prepared.deployment_request()
        self.assertEqual(release.filesystem_operations, ())
        self.assertEqual(release.next_ownership_ledger.entries, ())
        self.native.target.apply(prepared)
        self.assertEqual(child.read_bytes(), b"private local data\n")
        self.assertEqual(
            (destination.stat().st_ino, destination.stat().st_mode), identity
        )
        self.assertIsInstance(
            self.native.prepare((), "3").reconciliation,
            transition.CleanReconciliation,
        )

    def test_link_choice_compares_the_text_without_touching_its_target(self) -> None:
        link = source.SymbolicLinkResource(
            filesystem.DestinationPath("config"),
            filesystem.RelativeLinkTarget("source"),
        )
        destination = self.native.home / "config"
        referent = self.native.home / "local"
        referent.write_bytes(b"private")
        destination.symlink_to(referent.name)
        keep = policy_for(policy.ContentChoice.INSTALLED, link.destination)
        use = policy_for(policy.ContentChoice.SOURCE, link.destination)
        self.native.deploy((link,), "1", policy=keep)
        self.assertIsInstance(
            self.native.prepare((link,), "1").reconciliation,
            transition.CleanReconciliation,
        )
        self.native.deploy((), "2")
        self.assertEqual(str(destination.readlink()), referent.name)
        self.native.deploy((link,), "3", policy=use)
        self.assertEqual(str(destination.readlink()), "source")
        self.native.deploy((), "4")
        self.assertFalse(destination.is_symlink())
        self.assertEqual(referent.read_bytes(), b"private")


class MalformedDocumentTransactionTests(unittest.TestCase):
    def test_malformed_native_merge_document_is_preserved_without_disk_effects(
        self,
    ) -> None:
        for document, malformed in (
            (
                source.DocumentResource(
                    filesystem.DestinationPath("settings.json"),
                    structured.Document(contract.ResourceKind.JSON, b'{"owned":1}\n'),
                    target_fixture.MODE,
                ),
                b"{private JSON",
            ),
            (
                source.DocumentResource(
                    filesystem.DestinationPath("settings.toml"),
                    structured.Document(contract.ResourceKind.TOML, b"owned = 1\n"),
                    target_fixture.MODE,
                ),
                b"private = [ invalid TOML",
            ),
        ):
            with self.subTest(name=document.destination):
                fixture = target_fixture.TargetFixture()
                fixture.setUp()
                self.addCleanup(fixture.tearDown)
                fixture.deploy((document,), "1")
                destination = fixture.home / document.destination.value
                destination.write_bytes(malformed)
                before = destination.lstat()
                prepared = fixture.prepare(
                    (document,),
                    "2",
                    policy=reconciliation_fixture.policy_for(
                        policy.ContentChoice.INSTALLED, document.destination, ("owned",)
                    ),
                )
                result = prepared.reconciliation
                assert isinstance(result, transition.BlockedReconciliation)
                self.assertEqual(
                    result.conflicts[0].reason,
                    transition.ConflictReason.INVALID_STRUCTURED_CONTENT,
                )
                with self.assertRaises(ValueError):
                    fixture.target.apply(prepared)
                self.assertEqual(destination.read_bytes(), malformed)
                self.assertEqual(destination.lstat().st_ino, before.st_ino)
