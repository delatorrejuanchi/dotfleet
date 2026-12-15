"""Shared values, routing, target selection, and failure categories."""

import unittest

from dotfleet import contract
from dotfleet.contract import filesystem
from dotfleet.domain import (
    failure,
    routing,
    selection,
    source,
)
from dotfleet.domain.key_path import KeyPath


class AccountSelectionTests(unittest.TestCase):
    def test_source_namespaces_remain_hierarchical_but_targets_are_flat(self) -> None:
        self.assertEqual(str(contract.SourceId("team/dotfiles")), "team/dotfiles")
        for value in ("workstation", "mac-pro", "mac_1", "mac.1"):
            self.assertEqual(str(selection.RemoteAlias(value)), value)
        for invalid in ("team/workstation", "self", "all", "", None, 4, b"desk"):
            with self.subTest(invalid=invalid), self.assertRaises(contract.RecordError):
                selection.RemoteAlias.parse(invalid)

    def test_selection_preserves_order_and_distinguishes_names(self) -> None:
        named = selection.NamedTarget(selection.RemoteAlias("desk"))
        self.assertEqual(str(named), "desk")
        self.assertEqual(str(selection.SelfTarget()), "self")
        self.assertEqual(selection.parse_target_selector("self"), selection.SELF)
        self.assertEqual(selection.parse_target_selector("desk"), named)
        with self.assertRaisesRegex(ValueError, "fleet-wide selection"):
            selection.parse_target_selector("all")
        for targets in ((), (selection.SELF, selection.SelfTarget()), (named, named)):
            with self.assertRaises(ValueError):
                selection.ExplicitTargets(targets)
        chosen = selection.ExplicitTargets((named, selection.SELF))
        self.assertEqual(chosen.selectors, (named, selection.SELF))
        self.assertEqual(chosen.label, "explicit")
        self.assertFalse(chosen.is_self_only)
        self.assertTrue(selection.DEFAULT_SELECTION.is_self_only)
        self.assertEqual(selection.DEFAULT_SELECTION.label, "self")
        self.assertFalse(selection.ALL_TARGETS.is_self_only)
        self.assertEqual(selection.ALL_TARGETS.label, "all")


class SourceValueAdmissionTests(unittest.TestCase):
    def test_exclusions_use_relative_case_sensitive_globs(self) -> None:
        for invalid in (
            "",
            "/absolute",
            "./relative",
            "a/../b",
            "a//b",
            "a/",
            "a\\b",
            "bad\x00",
            "bad\ud800",
        ):
            with self.subTest(pattern=repr(invalid)), self.assertRaises(ValueError):
                source.RelativeGlob(invalid)
        pattern = source.RelativeGlob(".config/**/*.json")
        self.assertTrue(pattern.excludes(".config/ui/settings.json"))
        self.assertFalse(pattern.excludes(".config/ui/settings.JSON"))


class TargetFailureTests(unittest.TestCase):
    def test_classifier_preserves_actionable_target_failures(self) -> None:
        for error, expected in (
            (
                failure.HostKeyVerificationError(
                    routing.SshDestination("desk"), "key changed"
                ),
                failure.BlockReason.TRUST_FAILURE,
            ),
            (
                failure.SshCommandTimeout("timeout"),
                failure.BlockReason.TARGET_EXECUTION_FAILED,
            ),
            (failure.TargetIdentityMismatch("UUID"), failure.BlockReason.TRUST_FAILURE),
            (failure.TargetNotEnrolled("absent"), failure.BlockReason.NOT_ENROLLED),
            (
                failure.TargetObservationUnsupported("directory"),
                failure.BlockReason.TARGET_OBSERVATION_UNSUPPORTED,
            ),
            (
                failure.TargetAuthenticationFailed("authentication"),
                failure.BlockReason.AUTHENTICATION_FAILURE,
            ),
            (failure.TargetBusy("lock"), failure.BlockReason.TARGET_BUSY),
            (failure.TargetUnreachable("network"), failure.BlockReason.UNREACHABLE),
            (
                failure.TargetCommandNotStarted("transport"),
                failure.BlockReason.UNREACHABLE,
            ),
            (
                OSError("local filesystem failure"),
                failure.BlockReason.TARGET_EXECUTION_FAILED,
            ),
            (
                failure.TargetStateInvalid("ledger"),
                failure.BlockReason.TARGET_STATE_INVALID,
            ),
            (
                ValueError("invalid observation"),
                failure.BlockReason.TARGET_STATE_INVALID,
            ),
            (
                failure.DeploymentUncertain("publication"),
                failure.BlockReason.TARGET_EXECUTION_FAILED,
            ),
            (
                failure.TargetProtocolError("response"),
                failure.BlockReason.TARGET_EXECUTION_FAILED,
            ),
        ):
            with self.subTest(error=type(error)):
                self.assertEqual(
                    failure.classify_target_error(error), (expected, str(error))
                )


class FilesystemValueTests(unittest.TestCase):
    def test_destination_paths_require_utf8(self) -> None:
        for invalid in ("bad\udcff", "bad\ud800"):
            with self.subTest(invalid=repr(invalid)), self.assertRaises(ValueError):
                filesystem.DestinationPath(invalid)
        value = "caf\u00e9/\U0001f600"
        path = filesystem.DestinationPath(value)
        self.assertEqual(path.path.as_posix(), value)

    def test_symbolic_link_targets_require_utf8_and_preserve_unicode(self) -> None:
        for invalid in ("bad\udcff", "bad\ud800"):
            with (
                self.subTest(invalid=repr(invalid)),
                self.assertRaises(ValueError),
            ):
                filesystem.RelativeLinkTarget(invalid)
        value = "caf\u00e9/\U0001f600"
        target = filesystem.RelativeLinkTarget(value)
        target.require_within_home(filesystem.DestinationPath("config"))
        self.assertEqual(target.value, value)

    def test_observed_mode_records_target_facts_without_publication_policy(
        self,
    ) -> None:
        for mode in (0o000, 0o200, 0o1444, 0o1777, 0o7777):
            with self.subTest(mode=mode):
                self.assertEqual(filesystem.ObservedMode(mode).value, mode)
        with self.assertRaises(ValueError):
            filesystem.ObservedMode(0o10000)

    def test_file_modes_must_remain_owner_readable(self) -> None:
        for mode in (0o000, 0o077, 0o200, 0o377):
            with (
                self.subTest(mode=mode),
                self.assertRaises(ValueError),
            ):
                filesystem.FileMode(mode)


class KeyPathTests(unittest.TestCase):
    def test_paths_are_nonempty_ordered_and_overlap_by_segments(self) -> None:
        with self.assertRaises(ValueError):
            KeyPath(())
        parent = KeyPath(("app",))
        child = KeyPath(("app", "theme"))
        self.assertTrue(parent.overlaps(child))
        self.assertTrue(child.overlaps(parent))
        self.assertFalse(parent.overlaps(KeyPath(("application",))))
        self.assertLess(parent, child)

    def test_rfc6901_pointer_roundtrip_and_escaping(self) -> None:
        cases = (
            (("theme",), "#/theme"),
            (("a/b", "c~d"), "#/a~1b/c~0d"),
            (("%20", "#\x00"), "#/%20/#\x00"),
            (("",), "#/"),
            (("a", "", "b"), "#/a//b"),
        )
        for path, expected in cases:
            self.assertEqual(KeyPath(path).to_pointer(), expected)
            self.assertEqual(KeyPath.from_pointer(expected), KeyPath(path))
        for bad in ("theme", "#theme", "#/a~2b", "#/a~"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                KeyPath.from_pointer(bad)
