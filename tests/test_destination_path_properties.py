import dataclasses
import unittest

import hypothesis
import hypothesis.strategies as st

from dotfleet import contract
from dotfleet.contract import filesystem
from dotfleet.domain import policy, routing, source, transition
from dotfleet.domain.key_path import KeyPath
from tests import reconciliation_fixture


class DestinationPathProperties(unittest.TestCase):
    @hypothesis.given(
        parts=st.lists(
            st.text(alphabet="-a?*[]#ü ", min_size=1, max_size=9),
            min_size=1,
            max_size=3,
        ),
        segments=st.lists(
            st.text(alphabet="~/a#*ü", max_size=5), min_size=1, max_size=3
        ),
    )
    def test_suggested_choices_target_exactly_one_file_or_key(
        self, parts: list[str], segments: list[str]
    ) -> None:
        destination = filesystem.DestinationPath("/".join(parts))
        key = KeyPath(tuple(segments))
        for path in (None, key):
            rule = policy.ChoiceRule(destination, path, policy.ContentChoice.SOURCE)
            self.assertFalse(rule.spec.startswith("-"))
            self.assertEqual(policy.parse_choice_rule(rule.spec, rule.choice), rule)

    def test_uniform_alias_checks_cover_every_parent_and_allow_shared_parents(
        self,
    ) -> None:
        for first, second in (
            ("Foo/one", "foo/two"),
            ("parent/Foo/one", "parent/foo/two"),
            ("café/one", "cafe\u0301/two"),
            ("parent/café/one", "parent/cafe\u0301/two"),
            ("έ", "ϵ\u0301"),
            ("parent/Ϋ\u0301/one", "parent/ϋ\u0301/two"),
        ):
            with self.subTest(first=first, second=second):
                paths = tuple(map(filesystem.DestinationPath, (first, second)))
                with self.assertRaisesRegex(ValueError, "collide"):
                    filesystem.require_distinct_destinations(paths)
                with self.assertRaisesRegex(ValueError, "collide"):
                    filesystem.require_distinct_destinations((first, second))
        paths = tuple(
            map(filesystem.DestinationPath, ("same/one", "same/two", "other/three"))
        )
        filesystem.require_distinct_destinations(paths)
        filesystem.require_distinct_destinations(path.value for path in paths)

    def test_ledgers_reject_portable_aliases_even_with_distinct_leaves(self) -> None:
        content = filesystem.FileContent(b"owned")
        template = reconciliation_fixture.ledger(
            content, content, contract.ResourceKind.WHOLE_FILE
        )
        for first, second in (
            ("Foo", "foo"),
            ("café", "cafe\u0301"),
            ("Foo/a", "foo/b"),
            ("café/a", "cafe\u0301/b"),
        ):
            for pair in ((first, second), (second, first)):
                entries = tuple(
                    sorted(
                        (
                            dataclasses.replace(
                                template.entries[0],
                                destination=filesystem.DestinationPath(path),
                            )
                            for path in pair
                        ),
                        key=lambda entry: entry.destination,
                    )
                )
                with (
                    self.subTest(pair=pair),
                    self.assertRaisesRegex(ValueError, "collide"),
                ):
                    dataclasses.replace(template, entries=entries)
        with self.assertRaises(ValueError):
            dataclasses.replace(
                template, entries=(template.entries[0], template.entries[0])
            )
        entries = tuple(
            dataclasses.replace(
                template.entries[0], destination=filesystem.DestinationPath(path)
            )
            for path in ("same/a", "same/b")
        )
        self.assertEqual(len(dataclasses.replace(template, entries=entries).entries), 2)

    def test_desired_history_union_rejects_split_aliases_in_either_direction(
        self,
    ) -> None:
        content = filesystem.FileContent(b"owned")
        template = reconciliation_fixture.ledger(
            content, content, contract.ResourceKind.WHOLE_FILE
        )
        for first, second in (
            ("Foo", "foo"),
            ("café", "cafe\u0301"),
            ("Foo/a", "foo/b"),
            ("café/a", "cafe\u0301/b"),
        ):
            for desired_path, prior_path in ((first, second), (second, first)):
                desired = reconciliation_fixture.resource_set(
                    source.WholeFileResource(
                        filesystem.DestinationPath(desired_path),
                        b"owned",
                        reconciliation_fixture.MODE,
                    )
                )
                previous = dataclasses.replace(
                    template,
                    entries=(
                        dataclasses.replace(
                            template.entries[0],
                            destination=filesystem.DestinationPath(prior_path),
                        ),
                    ),
                )
                current = dataclasses.replace(
                    reconciliation_fixture.observed(content),
                    resources=tuple(
                        filesystem.ObservedResource(
                            path,
                            content,
                            filesystem.ObservedMode(reconciliation_fixture.MODE.value),
                        )
                        for path in sorted(
                            (
                                desired.resources[0].destination,
                                previous.entries[0].destination,
                            )
                        )
                    ),
                )
                with (
                    self.subTest(desired=desired_path, prior=prior_path),
                    self.assertRaisesRegex(ValueError, "collide"),
                ):
                    reconciliation_fixture.reconcile(desired, current, previous)

    def test_exact_overlap_and_identically_spelled_shared_parents_are_admitted(
        self,
    ) -> None:
        content = filesystem.FileContent(b"owned")
        template = reconciliation_fixture.ledger(
            content, content, contract.ResourceKind.WHOLE_FILE
        )
        for desired_path, prior_path in (
            ("same/a", "same/a"),
            ("same/a", "same/b"),
            ("same/b", "same/a"),
        ):
            desired = reconciliation_fixture.resource_set(
                source.WholeFileResource(
                    filesystem.DestinationPath(desired_path),
                    b"owned",
                    reconciliation_fixture.MODE,
                )
            )
            previous = dataclasses.replace(
                template,
                entries=(
                    dataclasses.replace(
                        template.entries[0],
                        destination=filesystem.DestinationPath(prior_path),
                    ),
                ),
            )
            current = dataclasses.replace(
                reconciliation_fixture.observed(content),
                resources=tuple(
                    filesystem.ObservedResource(
                        path,
                        content,
                        filesystem.ObservedMode(reconciliation_fixture.MODE.value),
                    )
                    for path in sorted(
                        {
                            desired.resources[0].destination,
                            previous.entries[0].destination,
                        }
                    )
                ),
            )
            result = reconciliation_fixture.reconcile(desired, current, previous)
            self.assertNotIsInstance(result, transition.BlockedReconciliation)

    def test_destination_paths_are_home_relative_and_canonical(self) -> None:
        for path in (
            "",
            ".",
            "..",
            "/absolute",
            "a/",
            "a//b",
            "a/./b",
            "a/../b",
            "a\x00b",
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                filesystem.DestinationPath(path)
            with self.subTest(path=path), self.assertRaises(ValueError):
                filesystem.destination_path(path)


class DesiredDestinationTests(unittest.TestCase):
    def test_case_insensitive_parent_child_destinations_are_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "collide"):
            source.DesiredResourceSet(
                reconciliation_fixture.source_revision(),
                routing.LocalTarget(reconciliation_fixture.TARGET_IDENTITY),
                reconciliation_fixture.SYSTEM,
                (
                    source.WholeFileResource(
                        filesystem.DestinationPath(".Config"),
                        b"parent",
                        reconciliation_fixture.MODE,
                    ),
                    source.WholeFileResource(
                        filesystem.DestinationPath(".config/child"),
                        b"child",
                        reconciliation_fixture.MODE,
                    ),
                ),
            )


if __name__ == "__main__":
    unittest.main()
