import copy
import dataclasses
import json
import unittest

from dotfleet import contract
from dotfleet.application import fleet, status
from dotfleet.cli import render_status
from dotfleet.contract import filesystem
from dotfleet.domain import (
    selection,
    source,
    structured,
)
from tests import fleet_fixture
from tests.cli_fixture import CliFixture


def _whole(path: str, content: bytes) -> source.WholeFileResource:
    return source.WholeFileResource(
        filesystem.DestinationPath(path), content, filesystem.FileMode(0o600)
    )


class StatusTests(unittest.TestCase):
    def _prepared(
        self,
        *,
        previous_source: bytes,
        accepted: bytes,
        observed: bytes | None,
        desired: bytes | None,
        kind: contract.ResourceKind = contract.ResourceKind.WHOLE_FILE,
        observed_mode: int = 0o600,
    ) -> fleet.PreparedFleetDeployment:
        destination = filesystem.DestinationPath("keys")
        if desired is None:
            resources: tuple[source.DesiredResource, ...] = ()
        elif kind.is_document:
            resources = (
                source.DocumentResource(
                    destination,
                    structured.Document(kind, desired),
                    filesystem.FileMode(0o600),
                ),
            )
        else:
            resources = (_whole("keys", desired),)
        target = fleet_fixture.prepare_resources(
            resources,
            {
                "keys": filesystem.FileContent(observed)
                if observed is not None
                else filesystem.MissingContent()
            },
            histories=(fleet_fixture.history("keys", previous_source, accepted, kind),),
            modes={"keys": filesystem.ObservedMode(observed_mode)},
        )
        return fleet_fixture.prepared_fleet(target)

    def _target(self, report: status.StatusReport) -> contract.JsonObject:
        [target] = json.loads(render_status.render_status_json(report))["targets"]
        return target

    def _row(self, report: status.StatusReport) -> contract.JsonObject:
        [row] = self._target(report)["resources"]
        return row

    def _states(self, row: contract.JsonObject) -> tuple[object, ...]:
        return tuple(
            row[key]["state"]
            for key in (
                "kept_difference",
                "current_source_difference",
                "source_change",
                "installed_change",
            )
        )

    def test_four_inputs_describe_history_and_current_facts_independently(self) -> None:
        for p, a, o, d, expected_status, expected_states in (
            (
                b"source",
                b"source",
                b"source",
                b"source",
                "clean",
                ("equal", "equal", "equal", "equal"),
            ),
            (
                b"source",
                b"accepted",
                b"accepted",
                b"source",
                "clean",
                ("different", "different", "equal", "equal"),
            ),
            (
                b"source",
                b"source",
                b"fresh",
                b"source",
                "blocked",
                ("equal", "different", "equal", "different"),
            ),
            (
                b"old",
                b"old",
                b"old",
                b"new",
                "applicable",
                ("equal", "different", "different", "equal"),
            ),
            (
                b"old",
                b"accepted",
                b"accepted",
                b"new",
                "blocked",
                ("different", "different", "different", "equal"),
            ),
        ):
            with self.subTest(p=p, a=a, o=o, d=d):
                prepared = self._prepared(
                    previous_source=p, accepted=a, observed=o, desired=d
                )
                report = status.build_status(
                    prepared, fleet_selection=selection.DEFAULT_SELECTION
                )
                target = self._target(report)
                self.assertEqual(target["status"], expected_status)
                [row] = target["resources"]
                self.assertEqual(self._states(row), expected_states)

    def test_status_does_not_display_local_content_or_authorization(self) -> None:
        prepared = self._prepared(
            previous_source=b"source-intent",
            accepted=b"accepted-private-value",
            observed=b"accepted-private-value",
            desired=b"source-intent",
        )
        target = prepared.targets[0]
        assert isinstance(target, fleet.PreparedTarget)
        before = copy.deepcopy(target.plan)
        report = status.build_status(
            prepared, fleet_selection=selection.DEFAULT_SELECTION
        )
        rendered = render_status.render_status_text(report)
        encoded = render_status.render_status_json(report)
        self.assertIn("clean", rendered)
        self.assertIn("kept difference", rendered)
        self.assertNotIn("installed vs source", rendered)
        for content in (rendered, encoded):
            self.assertNotIn("accepted-private-value", content)
            self.assertNotIn("source-intent", content)
            self.assertNotIn("sha256", content)
            self.assertNotIn("Plan for ", content)
        self.assertEqual(before, target.plan)

    def test_structured_spelling_and_unowned_values_are_not_differences(self) -> None:
        for kind, p, a, o, d in (
            (
                contract.ResourceKind.JSON,
                b'{"owned":1,"section":{}}',
                b'{"owned":1,"section":{}}',
                b'{"local":"private-value","section":{"local":"private-nested"},'
                b'"owned":1}',
                b'{ "section": {}, "owned": 1.0 }',
            ),
            (
                contract.ResourceKind.TOML,
                b"section.owned = 1\n",
                b"section.owned = 1\n",
                b"[section]\nlocal = 'private-value'\nowned = 1\n",
                b"section = { owned = 1 }\n",
            ),
        ):
            with self.subTest(kind=kind):
                report = status.build_status(
                    self._prepared(
                        previous_source=p,
                        accepted=a,
                        observed=o,
                        desired=d,
                        kind=kind,
                    ),
                    fleet_selection=selection.DEFAULT_SELECTION,
                )
                self.assertEqual(self._states(self._row(report)), ("equal",) * 4)
                self.assertNotIn(
                    "private-value", render_status.render_status_text(report)
                )
                self.assertNotIn(
                    "private-nested", render_status.render_status_json(report)
                )

    def test_whole_file_whitespace_remains_an_exact_difference(self) -> None:
        report = status.build_status(
            self._prepared(
                previous_source=b"same\n",
                accepted=b"same \n",
                observed=b"same \n",
                desired=b"same\n",
            ),
            fleet_selection=selection.DEFAULT_SELECTION,
        )
        self.assertEqual(
            self._states(self._row(report)),
            ("different", "different", "equal", "equal"),
        )

    def test_text_hides_identical_resources_and_retains_kept_differences(
        self,
    ) -> None:
        for applied, visible in ((b"source", False), (b"accepted", True)):
            with self.subTest(applied=applied):
                target = fleet_fixture.prepare_resources(
                    (_whole("quiet", b"equal"), _whole("keys", b"source")),
                    {
                        "quiet": filesystem.FileContent(b"equal"),
                        "keys": filesystem.FileContent(applied),
                    },
                    histories=(
                        fleet_fixture.history("quiet", b"equal", b"equal"),
                        fleet_fixture.history("keys", b"source", applied),
                    ),
                )
                report = status.build_status(
                    fleet_fixture.prepared_fleet(target),
                    fleet_selection=selection.DEFAULT_SELECTION,
                )
                record = self._target(report)
                self.assertEqual(record["status"], "clean")
                self.assertEqual(len(record["resources"]), 2)
                rendered = render_status.render_status_text(report)
                self.assertNotIn("quiet", rendered)
                self.assertEqual("keys" in rendered, visible)
                self.assertEqual("kept difference" in rendered, visible)

    def test_current_difference_includes_withdrawn_owned_keys(self) -> None:
        report = status.build_status(
            self._prepared(
                previous_source=b'{"old":1}',
                accepted=b'{"old":1}',
                observed=b'{"old":1,"local":"private-value"}',
                desired=b"{}",
                kind=contract.ResourceKind.JSON,
            ),
            fleet_selection=selection.DEFAULT_SELECTION,
        )
        row = self._row(report)
        self.assertEqual(
            row["current_source_difference"],
            {"state": "different", "pointers": ["#/old"]},
        )
        self.assertEqual(
            row["kept_difference"],
            {"state": "equal", "pointers": []},
        )
        self.assertEqual(row["actions"], ["update", "update-history"])

    def test_withdrawal_releases_keys_without_claiming_whole_document_absence(
        self,
    ) -> None:
        report = status.build_status(
            self._prepared(
                previous_source=b'{"old":1}',
                accepted=b'{"old":1}',
                observed=b'{"old":1,"local":"private-value"}',
                desired=None,
                kind=contract.ResourceKind.JSON,
            ),
            fleet_selection=selection.DEFAULT_SELECTION,
        )
        row = self._row(report)
        self.assertEqual(row["ownership"], "withdrawn")
        self.assertEqual(row["source_change"]["pointers"], ["#/old"])
        self.assertEqual(
            row["current_source_difference"],
            {"state": "different", "pointers": ["#/old"]},
        )
        self.assertEqual(row["actions"], ["update", "release-ownership"])
        self.assertNotIn("private-value", render_status.render_status_text(report))
        self.assertNotIn("private-value", repr(dataclasses.asdict(report)))

    def test_withdrawing_an_empty_document_changes_only_the_declaration(self) -> None:
        report = status.build_status(
            self._prepared(
                previous_source=b"{}",
                accepted=b"{}",
                observed=b'{"local":1}',
                desired=None,
                kind=contract.ResourceKind.JSON,
            ),
            fleet_selection=selection.DEFAULT_SELECTION,
        )
        row = self._row(report)
        self.assertEqual(row["source_change"], {"state": "different", "pointers": []})
        self.assertEqual(row["installed_change"]["state"], "equal")
        self.assertEqual(row["actions"], ["release-ownership"])

    def test_absent_withdrawn_document_needs_only_ownership_release(self) -> None:
        report = status.build_status(
            self._prepared(
                previous_source=b'{"old":1}',
                accepted=b'{"old":1}',
                observed=None,
                desired=None,
                kind=contract.ResourceKind.JSON,
            ),
            fleet_selection=selection.DEFAULT_SELECTION,
        )
        row = self._row(report)
        self.assertEqual(row["actions"], ["release-ownership"])
        self.assertEqual(
            row["mode_difference"],
            {"state": "not-applicable", "detail": "no current source file mode"},
        )
        self.assertEqual(
            row["current_source_difference"],
            {"state": "equal", "pointers": []},
        )

    def test_opaque_observed_document_stays_explicitly_unexplainable(self) -> None:
        report = status.build_status(
            self._prepared(
                previous_source=b"{}",
                accepted=b"{}",
                observed=b"opaque-private-value",
                desired=b"{}",
                kind=contract.ResourceKind.JSON,
            ),
            fleet_selection=selection.DEFAULT_SELECTION,
        )
        row = self._row(report)
        self.assertEqual(row["installed_change"]["state"], "unavailable")
        self.assertNotIn(
            "opaque-private-value", render_status.render_status_json(report)
        )

    def test_blocked_target_count_is_unavailable_even_with_an_automatic_update(
        self,
    ) -> None:
        target = fleet_fixture.prepare_resources(
            (_whole("another", b"held-file-content"), _whole("keys", b"old")),
            {
                "another": filesystem.FileContent(b"old"),
                "keys": filesystem.FileContent(b"local"),
            },
            histories=(
                fleet_fixture.history("another", b"old", b"old"),
                fleet_fixture.history("keys", b"old", b"old"),
            ),
        )
        report = status.build_status(
            fleet_fixture.prepared_fleet(target),
            fleet_selection=selection.DEFAULT_SELECTION,
        )
        record = self._target(report)
        self.assertNotIn("held-file-content", repr(dataclasses.asdict(report)))
        self.assertIsNone(record["operation_count"])
        self.assertEqual(record["conflict_count"], 1)
        self.assertIn(
            "deployment is blocked",
            render_status.render_status_text(report),
        )
        self.assertIn("another", render_status.render_status_text(report))

    def test_chmod_is_a_local_edit_to_a_whole_file(self) -> None:
        report = status.build_status(
            self._prepared(
                previous_source=b"same",
                accepted=b"same",
                observed=b"same",
                desired=b"same",
                observed_mode=0o644,
            ),
            fleet_selection=selection.DEFAULT_SELECTION,
        )
        row = self._row(report)
        self.assertEqual(self._target(report)["status"], "blocked")
        self.assertEqual(
            self._states(row), ("equal", "different", "equal", "different")
        )
        self.assertEqual(
            row["mode_difference"],
            {"state": "different", "installed": "0644", "source": "0600"},
        )
        text = render_status.render_status_text(report)
        self.assertIn("Installed mode 0644, source mode 0600", text)
        self.assertNotIn("installed matches source", text)

    def test_shared_file_mode_is_within_bound_only_while_owner_readable(
        self,
    ) -> None:
        for observed_mode, expected in ((0o400, "within-bound"), (0o200, "different")):
            with self.subTest(mode=oct(observed_mode)):
                report = status.build_status(
                    self._prepared(
                        previous_source=b"{}",
                        accepted=b"{}",
                        observed=b"{}",
                        desired=b"{}",
                        kind=contract.ResourceKind.JSON,
                        observed_mode=observed_mode,
                    ),
                    fleet_selection=selection.DEFAULT_SELECTION,
                )
                self.assertEqual(
                    self._row(report)["mode_difference"]["state"], expected
                )

    def test_explanation_uses_the_committed_template_despite_worktree_changes(
        self,
    ) -> None:
        fixture = CliFixture()
        self.addCleanup(fixture.close)
        selected_path = "profile##template"
        fixture.write(selected_path, "committed {{ operating_system }}")
        fixture.write(
            ".dotfleet/source.toml",
            'schema_version = 1\nsource_id = "example/dotfiles"\n'
            '[defaults]\nstrategy = "replace"\n'
            '[[rule]]\npaths = ["profile"]\nmode = "0600"\n',
        )
        fixture.git("add", "--all")
        fixture.git("commit", "-m", "select a profile")
        self.assertEqual(fixture.run(["deploy"])[0], 0)
        (fixture.repository / selected_path).unlink()
        fixture.write("profile", "uncommitted value")
        code, text, error = fixture.run(["status", "--explain"])
        self.assertEqual((code, error), (0, ""))
        self.assertIn("clean", text)
        self.assertIn(selected_path, text)
        code, encoded, error = fixture.run(["status", "--explain", "--format", "json"])
        self.assertEqual((code, error), (0, ""))
        [target] = json.loads(encoded)["targets"]
        selected = {
            row["destination"]: row["selected_source"] for row in target["resources"]
        }
        self.assertEqual(
            selected["profile"],
            {
                "source_path": selected_path,
                "strategy_origin": "[defaults]",
                "mode_origin": "rule profile",
            },
        )
        self.assertNotIn("uncommitted value", encoded)


if __name__ == "__main__":
    unittest.main()
