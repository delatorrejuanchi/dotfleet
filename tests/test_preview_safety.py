import json
import tomllib
import unittest

from dotfleet import contract
from dotfleet.application import content_preview, fleet, status
from dotfleet.application import plan as plan_app
from dotfleet.cli import render_plan, render_status, terminal
from dotfleet.contract import filesystem
from dotfleet.domain import (
    key_path,
    ownership,
    policy,
    routing,
    selection,
    source,
    structured,
    transition,
)
from tests import fleet_fixture, reconciliation_fixture


class PreviewSafetyTests(unittest.TestCase):
    def test_automatic_additions_do_not_hide_the_reviewed_source_choice(self) -> None:
        additions = {f"add{i}": True for i in range(terminal.MAX_SUMMARY_PATHS)}
        prior = filesystem.FileContent(b'{"editor":{"theme":"dark"}}')
        history = reconciliation_fixture.ledger(prior, prior).entries[0]
        for key, value, installed, previous in (
            ("theme", "dark", {"theme": "light"}, None),
            ("editor", {"theme": "dark"}, {}, history),
        ):
            with self.subTest(key=key):
                desired = reconciliation_fixture.resource(
                    json.dumps(additions | {key: value}).encode()
                )
                prepared = self._preparation(
                    desired,
                    filesystem.FileContent(
                        json.dumps(installed | {"private": "sentinel"}).encode()
                    ),
                    previous,
                    resolution_policy=reconciliation_fixture.policy_for(
                        policy.ContentChoice.SOURCE,
                        desired.destination,
                        (key, "theme") if isinstance(value, dict) else (key,),
                    ),
                )
                text = render_plan.render_plan_text(
                    plan_app.build_plan_report(
                        prepared, fleet_selection=selection.DEFAULT_SELECTION
                    )
                )
                self.assertIn('new: "dark"', text)
                self.assertIn("path #/add0", text)
                self.assertNotIn("sentinel", text)

    def test_write_preview_discloses_mode_and_final_newline_changes(self) -> None:
        path = filesystem.DestinationPath("config")
        operation = transition.WriteFile(
            path,
            filesystem.ObservedResource(
                path, filesystem.FileContent(b"old\n"), filesystem.ObservedMode(0o600)
            ),
            b"old",
            filesystem.FileMode(0o644),
        )
        rendered = self._render_operation(operation)
        self.assertIn("0600 -> 0644", rendered)
        self.assertIn("+old\n    " + r"\ No newline at end of file", rendered)
        self.assertNotIn("unmanaged keys", rendered)

    def test_account_notices_follow_their_own_header(self) -> None:
        def missing_file(
            name: str, route: routing.AccessRoute | None = None
        ) -> fleet.PreparedTarget:
            path = filesystem.DestinationPath("config")
            return fleet_fixture.prepare_resources(
                (source.WholeFileResource(path, b"new\n", filesystem.FileMode(0o600)),),
                {path.value: filesystem.MissingContent()},
                name=name,
                route=route,
            )

        remote = missing_file(
            "remote", routing.SshAccessRoute(routing.SshDestination("remote.example"))
        )
        lines = render_plan.render_plan_text(
            plan_app.build_plan_report(
                fleet_fixture.prepared_fleet(missing_file("local"), remote),
                fleet_selection=selection.DEFAULT_SELECTION,
            )
        ).splitlines()
        header = lines.index("remote [ssh] applicable 1 create 0 update 0 remove")
        self.assertLess(
            lines.index("self [local] applicable 1 create 0 update 0 remove"),
            header,
        )
        self.assertEqual(lines[header + 1], "  connect remote via remote.example")

    def _preparation(
        self,
        desired: source.DesiredResource,
        observed: filesystem.ContentSnapshot,
        previous: ownership.OwnershipEntry | None,
        *,
        resolution_policy: policy.ResolutionPolicy = policy.DEFAULT_POLICY,
    ) -> fleet.PreparedFleetDeployment:
        target = fleet_fixture.prepare_resources(
            (desired,),
            {desired.destination.value: observed},
            histories=() if previous is None else (previous,),
            resolution_policy=resolution_policy,
        )
        return fleet_fixture.prepared_fleet(target)

    def _render_operation(self, operation: transition.FilesystemOperation) -> str:
        if isinstance(operation, transition.WriteSymbolicLink):
            desired = source.SymbolicLinkResource(
                operation.destination, operation.target
            )
        else:
            assert isinstance(operation, transition.WriteFile | transition.SetFileMode)
            if isinstance(operation, transition.WriteFile):
                content = operation.content
            else:
                assert isinstance(operation.expected.content, filesystem.FileContent)
                content = operation.expected.content.content
            desired = source.WholeFileResource(
                operation.destination, content, operation.mode
            )
        path = desired.destination.value
        selected = policy.ResolutionPolicy.parse(use_source=(path,))
        target = fleet_fixture.prepare_resources(
            (desired,),
            {path: operation.expected.content},
            modes={path: operation.expected.mode} if operation.expected.mode else {},
            resolution_policy=selected,
        )
        prepared = fleet_fixture.prepared_fleet(target)
        return render_plan.render_plan_text(
            plan_app.build_plan_report(
                prepared, fleet_selection=selection.DEFAULT_SELECTION
            )
        )

    def test_key_confirmation_bounds_current_and_selected_values(self) -> None:
        destination = filesystem.DestinationPath("settings.json")
        source_bytes = b'{"owned":"source"}'
        desired = source.DocumentResource(
            destination,
            structured.Document(contract.ResourceKind.JSON, source_bytes),
            filesystem.FileMode(0o600),
        )
        previous = ownership.document_agreement(desired, desired.document)
        key_policy = reconciliation_fixture.policy_for(
            policy.ContentChoice.INSTALLED, destination, ("owned",)
        )
        for value, marker in (
            ("x" * 512, "truncated; value-sha256:"),
            ("x" * 70_000, "path value omitted: value exceeds preview limit"),
            (
                {"private": "private-sentinel"},
                "kept installed: mapping",
            ),
        ):
            with self.subTest(marker=marker):
                observed = filesystem.FileContent(json.dumps({"owned": value}).encode())
                prepared = self._preparation(
                    desired, observed, previous, resolution_policy=key_policy
                )
                rendered = render_plan.render_plan_text(
                    plan_app.build_plan_report(
                        prepared, fleet_selection=selection.DEFAULT_SELECTION
                    )
                )
                self.assertIn(
                    "resolve settings.json choice=installed: #/owned", rendered
                )
                self.assertIn(marker, rendered)
                self.assertNotIn(
                    value if isinstance(value, str) else "private-sentinel", rendered
                )

    def test_owned_content_writes_omit_unchanged_target_only_values(self) -> None:
        for kind, original, observed, desired_content, expected_path in (
            (
                contract.ResourceKind.JSON,
                b'{"owned":1,"section":{}}',
                b'{"owned":1,"local":"private-sibling-value",'
                b'"section":{"local":"private-nested-value"}}',
                b'{"owned":2,"section":{}}',
                "#/owned",
            ),
            (
                contract.ResourceKind.TOML,
                b"section.owned = 1\n",
                b"section = {owned=1, local='private-nested-value'}\n"
                b"local = 'private-sibling-value'\n",
                b"[section]\nowned = 2\n",
                "#/section/owned",
            ),
        ):
            with self.subTest(kind=kind):
                destination = filesystem.DestinationPath("keys")
                desired = source.DocumentResource(
                    destination,
                    structured.Document(kind, desired_content),
                    filesystem.FileMode(0o600),
                )
                previous = fleet_fixture.history(destination.value, original, kind=kind)
                prepared = self._preparation(
                    desired, filesystem.FileContent(observed), previous
                )
                rendered = render_plan.render_plan_text(
                    plan_app.build_plan_report(
                        prepared, fleet_selection=selection.DEFAULT_SELECTION
                    )
                )
                self.assertIn("write keys", rendered)
                self.assertIn(f"path {expected_path}", rendered)
                self.assertIn("installed: 1", rendered)
                self.assertIn("new: 2", rendered)
                self.assertNotIn("private-sibling-value", rendered)
                self.assertNotIn("private-nested-value", rendered)
                self.assertNotIn("--- installed/settings", rendered)

    def test_writes_show_keys_added_under_a_mapping_the_account_lacks(
        self,
    ) -> None:
        destination = filesystem.DestinationPath("settings.json")
        desired = source.DocumentResource(
            destination,
            structured.Document(
                contract.ResourceKind.JSON,
                b'{"alias":{"co":"checkout","st":"status"}}',
            ),
            filesystem.FileMode(0o600),
        )
        observed = filesystem.FileContent(
            b'{"local":{"private":"private-sentinel"},"other":"private-value"}'
        )
        rendered = render_plan.render_plan_text(
            plan_app.build_plan_report(
                self._preparation(desired, observed, None),
                fleet_selection=selection.DEFAULT_SELECTION,
            )
        )
        self.assertIn("path #/alias/co", rendered)
        self.assertIn('new: "checkout"', rendered)
        self.assertIn("path #/alias/st", rendered)
        self.assertIn('new: "status"', rendered)
        self.assertNotIn("private-sentinel", rendered)
        self.assertNotIn("private-value", rendered)

        local = filesystem.FileContent(b'{"alias":{"private":"private-sentinel"}}')
        replaced = source.DocumentResource(
            destination,
            structured.Document(contract.ResourceKind.JSON, b'{"alias":2}'),
            filesystem.FileMode(0o600),
        )
        rendered = render_plan.render_plan_text(
            plan_app.build_plan_report(
                self._preparation(replaced, local, None),
                fleet_selection=selection.DEFAULT_SELECTION,
            )
        )
        self.assertNotIn("private-sentinel", rendered)

    def test_withdrawn_edited_file_reports_drift_without_inventing_a_baseline(
        self,
    ) -> None:
        destination = filesystem.DestinationPath("keys")
        installed = b"managed line\n"
        previous = fleet_fixture.history(destination.value, installed)
        withdrawn = fleet_fixture.prepare_resources(
            (),
            {destination.value: filesystem.FileContent(installed + b"local edit\n")},
            histories=(previous,),
        )
        rendered = render_plan.render_plan_text(
            plan_app.build_plan_report(
                fleet_fixture.prepared_fleet(withdrawn),
                fleet_selection=selection.DEFAULT_SELECTION,
            )
        )
        self.assertIn("keys: local-edit-on-withdrawal", rendered)
        self.assertIn("--use-source removes the item", rendered)
        self.assertIn("--keep-installed leaves it in place", rendered)
        self.assertNotIn("--- accepted", rendered)
        self.assertIn("sha256:", rendered)

    def test_structured_withdrawal_omits_surviving_local_values(self) -> None:
        destination = filesystem.DestinationPath("keys")
        original = filesystem.FileContent(b'{"owned":1}')
        previous = fleet_fixture.history(
            destination.value,
            original.content,
            kind=contract.ResourceKind.JSON,
        )
        withdrawn = fleet_fixture.prepare_resources(
            (),
            {
                destination.value: filesystem.FileContent(
                    b'{"owned":1,"local":"private-value"}'
                )
            },
            histories=(previous,),
        )
        rendered = render_plan.render_plan_text(
            plan_app.build_plan_report(
                fleet_fixture.prepared_fleet(withdrawn),
                fleet_selection=selection.DEFAULT_SELECTION,
            )
        )
        self.assertIn("stop managing keys", rendered)
        self.assertIn("path #/owned", rendered)
        self.assertIn("new: absent", rendered)
        self.assertNotIn("private-value", rendered)

    def test_absent_keys_do_not_hide_the_retained_value_on_withdrawal(self) -> None:
        missing = {f"gone{i}": 1 for i in range(terminal.MAX_SUMMARY_PATHS)}
        original = filesystem.FileContent(json.dumps(missing | {"zoom": 1}).encode())
        history = reconciliation_fixture.ledger(original, original).entries[0]
        installed = filesystem.FileContent(b'{"zoom":42,"other":"private"}')
        choice = reconciliation_fixture.policy_for(
            policy.ContentChoice.INSTALLED, history.destination, ("zoom",)
        )
        target = fleet_fixture.prepare_resources(
            (),
            {history.destination.value: installed},
            histories=(history,),
            resolution_policy=choice,
        )
        plan = plan_app.build_plan_report(
            fleet_fixture.prepared_fleet(target),
            fleet_selection=selection.DEFAULT_SELECTION,
        )
        text = render_plan.render_plan_text(plan)
        self.assertIn("path #/zoom", text)
        self.assertIn("installed: 42", text)
        self.assertNotIn("path #/gone", text)
        self.assertNotIn("private", text)

    def test_source_removal_hint_names_only_selectable_withdrawals(self) -> None:
        original = filesystem.FileContent(b'{"old":1,"active":1,"protected":1}')
        history = reconciliation_fixture.ledger(original, original).entries[0]
        wanted = reconciliation_fixture.resource(b'{"active":null}')
        local = filesystem.FileContent(
            b'{"old":2,"active":2,"protected":{"unmanaged":true}}'
        )
        report = plan_app.build_plan_report(
            self._preparation(wanted, local, history),
            fleet_selection=selection.DEFAULT_SELECTION,
        )
        text = render_plan.render_plan_text(report)
        self.assertIn("#/old (changed locally, --use-source removes it)", text)
        self.assertEqual(text.count("--use-source removes"), 1)
        raw = render_plan.render_plan_json(report)
        [conflict] = json.loads(raw)["targets"][0]["conflicts"]
        self.assertEqual(conflict["source_removals"], ["#/old"])

    def test_conflict_reasons_and_removals_survive_omitted_values(self) -> None:
        # Each group exceeds the limit for a path summary.
        count = terminal.MAX_SUMMARY_PATHS + 1
        kept = {f"a{i}" for i in range(count)}
        edited = {f"b{i}" for i in range(count)}
        removed = {f"c{i}" for i in range(count)}
        keys = kept | edited | removed

        def document(values: dict[str, int]) -> filesystem.FileContent:
            return filesystem.FileContent(json.dumps(values).encode())

        previous = document(dict.fromkeys(keys, 60))
        accepted = document({k: 30 if k in kept else 60 for k in keys})
        desired = reconciliation_fixture.resource(
            json.dumps(
                dict.fromkeys(kept | edited, 90)
                | {"b0": "x" * content_preview.MAX_PREVIEW_BYTES}
            ).encode()
        )
        report = plan_app.build_plan_report(
            self._preparation(
                desired,
                document(dict.fromkeys(keys, 30)),
                reconciliation_fixture.ledger(previous, accepted).entries[0],
            ),
            fleet_selection=selection.DEFAULT_SELECTION,
        )
        text = render_plan.render_plan_text(report)
        self.assertIn("value exceeds preview limit", text)
        for key in kept:
            self.assertIn(f"#/{key} (source changed since you kept this value)", text)
        for key in edited:
            self.assertIn(f"#/{key} (changed locally)", text)
        for key in removed:
            self.assertIn(f"#/{key} (changed locally, --use-source removes it)", text)

    def test_scope_conflicts_redact_unmanaged_child_names_and_values(
        self,
    ) -> None:
        destination = filesystem.DestinationPath("keys")
        original = filesystem.FileContent(b'{"section":{"owned":1}}')
        observed = filesystem.FileContent(
            b'{"section":{"owned":1,"/secret/client/repo":"collateral-private-value"}}'
        )
        desired = source.DocumentResource(
            destination,
            structured.Document(contract.ResourceKind.JSON, b'{"section":2}'),
            filesystem.FileMode(0o600),
        )
        previous = fleet_fixture.history(
            destination.value, original.content, kind=desired.resource_kind
        )
        for choice, effect in (
            (None, "would affect 1 unmanaged key"),
            (policy.ContentChoice.INSTALLED, "1 unmanaged key stays in place"),
        ):
            with self.subTest(choice=choice):
                report = plan_app.build_plan_report(
                    self._preparation(
                        desired,
                        observed,
                        previous,
                        resolution_policy=reconciliation_fixture.policy_for(
                            choice, desired.destination, ("section",)
                        ),
                    ),
                    fleet_selection=selection.DEFAULT_SELECTION,
                )
                rendered = render_plan.render_plan_text(report)
                projected = render_plan.render_plan_json(report)
                self.assertIn(effect, rendered)
                self.assertIn("installed: 1", rendered)
                if choice is None:
                    [conflict] = json.loads(projected)["targets"][0]["conflicts"]
                    [change] = conflict["scope_changes"]
                    self.assertEqual(change["unmanaged_key_count"], 1)
                else:
                    self.assertIn("path #/section", rendered)
                    self.assertIn("kept installed: mapping", rendered)
                self.assertNotIn("/secret/client/repo", rendered + projected)
                self.assertNotIn("collateral-private-value", rendered + projected)

    def test_editing_a_split_toml_table_never_names_unmanaged_siblings(self) -> None:
        resource = source.DocumentResource(
            filesystem.DestinationPath("settings.toml"),
            structured.Document(contract.ResourceKind.TOML, b"a.owned=1"),
            filesystem.FileMode(0o600),
        )
        # Some editors report the unrelated array's key in a layout error.
        local = filesystem.FileContent(
            b'[[a."private-label"]]\ng=2\n[u]\nb=1\n[a."private-label".t]\nx=1\n'
        )
        report = plan_app.build_plan_report(
            self._preparation(resource, local, None),
            fleet_selection=selection.DEFAULT_SELECTION,
        )
        self.assertNotIn("private-label", render_plan.render_plan_text(report))
        self.assertNotIn("private-label", render_plan.render_plan_json(report))

    def test_precision_in_a_contested_numeric_key_is_visible(self) -> None:
        path = filesystem.DestinationPath("settings.json")
        desired = source.DocumentResource(
            path,
            structured.Document(
                contract.ResourceKind.JSON, b'{"size":2.123456789123456789}'
            ),
            filesystem.FileMode(0o600),
        )
        local = filesystem.FileContent(b'{"size":2.123456789123456788}')
        rendered = render_plan.render_plan_text(
            plan_app.build_plan_report(
                self._preparation(desired, local, None),
                fleet_selection=selection.DEFAULT_SELECTION,
            )
        )
        self.assertIn("source: 2.123456789123456789", rendered)
        self.assertIn("installed: 2.123456789123456788", rendered)

    def test_equal_adoption_names_the_claim_without_disclosing_neighbouring_values(
        self,
    ) -> None:
        desired = source.DocumentResource(
            filesystem.DestinationPath("settings.json"),
            structured.Document(contract.ResourceKind.JSON, b'{"theme":"dark"}'),
            filesystem.FileMode(0o600),
        )
        current = filesystem.FileContent(
            b'{"theme":"dark","unrelated":"private-value"}'
        )
        prepared = self._preparation(desired, current, None)
        rendered = render_plan.render_plan_text(
            plan_app.build_plan_report(
                prepared, fleet_selection=selection.DEFAULT_SELECTION
            )
        )
        report = status.build_status(
            prepared, fleet_selection=selection.DEFAULT_SELECTION
        )
        encoded = render_status.render_status_json(report)
        [target] = json.loads(encoded)["targets"]
        [row] = target["resources"]
        self.assertEqual(
            row["key_changes"],
            {
                "claimed_pointers": ["#/theme"],
                "released_pointers": [],
            },
        )
        self.assertIn("manage keys #/theme", rendered)
        self.assertIn("no managed file changes", rendered)
        self.assertNotIn("private-value", rendered)
        self.assertNotIn("private-value", encoded)

    def test_mode_only_preview_shows_the_permission_change(self) -> None:
        destination = filesystem.DestinationPath("config")
        operation = transition.SetFileMode(
            destination,
            filesystem.ObservedResource(
                destination,
                filesystem.FileContent(b"unchanged\n"),
                filesystem.ObservedMode(0o644),
            ),
            filesystem.FileMode(0o600),
        )
        rendered = self._render_operation(operation)
        self.assertIn("  mode config 0644 -> 0600", rendered)
        self.assertNotIn("write config", rendered)

    def test_compact_create_summary_and_literal_tab_preservation_in_diffs(self) -> None:
        destination = filesystem.DestinationPath(".zshrc")
        create_op = transition.WriteFile(
            destination,
            filesystem.ObservedResource(destination, filesystem.MissingContent()),
            b"line1\nline2\n",
            filesystem.FileMode(0o600),
        )
        self.assertIn(
            "  create .zshrc (mode 0600, 2 lines, 12 B)",
            self._render_operation(create_op),
        )
        rendered = "\n".join(
            terminal.unified_diff_lines(
                filesystem.DestinationPath("Makefile"),
                b"all:\n\techo old\n",
                b"all:\n\techo new\n",
                "installed",
                "source",
            )
        )
        self.assertIn("-\techo old", rendered)
        self.assertIn("+\techo new", rendered)

    def test_invalid_observed_document_displays_parser_detail_safely(self) -> None:
        destination = filesystem.DestinationPath("settings.toml")
        desired = source.DocumentResource(
            destination,
            structured.Document(contract.ResourceKind.TOML, b"owned = 1\n"),
            filesystem.FileMode(0o600),
        )
        previous = ownership.document_agreement(desired, desired.document)
        target = fleet_fixture.prepare_resources(
            (desired,),
            {
                destination.value: filesystem.FileContent(
                    b'"unsafe\\u001b[31m" = 1\n"unsafe\\u001b[31m" = 2\n'
                )
            },
            histories=(previous,),
        )
        result = target.plan.reconciliation
        assert isinstance(result, transition.BlockedReconciliation)
        detail = result.conflicts[0].detail
        assert detail is not None
        rendered = render_plan.render_plan_text(
            plan_app.build_plan_report(
                fleet_fixture.prepared_fleet(target),
                fleet_selection=selection.DEFAULT_SELECTION,
            )
        )
        self.assertIn("    detail: " + terminal.terminal_text(detail), rendered)
        self.assertIn("    installed: ", rendered)
        self.assertNotIn("\x1b", rendered)
        self.assertNotIn("unsafe", rendered)

    def test_invalid_observed_json_duplicate_key_does_not_leak_key_name(self) -> None:
        destination = filesystem.DestinationPath("settings.json")
        desired = source.DocumentResource(
            destination,
            structured.Document(contract.ResourceKind.JSON, b'{"owned":1}'),
            filesystem.FileMode(0o600),
        )
        observed = filesystem.FileContent(
            b'{"owned":1,"/secret/client/key":1,"/secret/client/key":2}\n'
        )
        rendered = render_plan.render_plan_text(
            plan_app.build_plan_report(
                self._preparation(desired, observed, None),
                fleet_selection=selection.DEFAULT_SELECTION,
            )
        )
        self.assertIn("invalid-structured-content", rendered)
        self.assertIn("duplicate key", rendered)
        self.assertNotIn("/secret/client/key", rendered)

    def test_toml_preview_distinguishes_dates_and_times_from_strings(self) -> None:
        path = filesystem.DestinationPath("settings.toml")
        source_bytes = b"when = [2024-05-06, {time = 11:12:00.123456789}]"
        installed = b'when = ["2024-05-06", {time = "11:12:00.123456789"}]'
        resource = source.DocumentResource(
            path,
            structured.Document(contract.ResourceKind.TOML, source_bytes),
            filesystem.FileMode(0o600),
        )
        report = plan_app.build_plan_report(
            self._preparation(resource, filesystem.FileContent(installed), None),
            fleet_selection=selection.DEFAULT_SELECTION,
        )
        text = render_plan.render_plan_text(report)
        for label, content in (("installed", installed), ("source", source_bytes)):
            literal = text.split(f"      {label}: ")[1].splitlines()[0]
            self.assertEqual(
                tomllib.loads("when = " + literal), tomllib.loads(content.decode())
            )
            self.assertIn("11:12:00.123456789", literal)

    def test_non_newline_unicode_separator_is_a_visible_content_change(self) -> None:
        destination = filesystem.DestinationPath("config")
        rendered = "\n".join(
            terminal.unified_diff_lines(
                destination,
                "café\u2028b\n".encode(),
                b"a\nb\n",
                "installed",
                "source",
            )
        )
        self.assertIn(r"-café\u2028b", rendered)
        self.assertIn("+a", rendered)
        self.assertIn("+b", rendered)

    def test_truncated_diff_identifies_the_full_contents(self) -> None:
        destination = filesystem.DestinationPath("config")
        old = b"old\n" * 300
        new = b"new\n" * 300
        rendered = "\n".join(
            terminal.unified_diff_lines(destination, old, new, "installed", "source")
        )
        self.assertIn("diff truncated", rendered)
        self.assertIn(str(contract.Digest.of_bytes(old)), rendered)
        self.assertIn(str(contract.Digest.of_bytes(new)), rendered)

    def test_binary_and_oversized_diffs_identify_the_omitted_content(self) -> None:
        for content, reason in (
            (b"sentinel\xff", "binary content"),
            (b"sentinel" * 8193, "diff omitted"),
        ):
            with self.subTest(reason=reason):
                lines = terminal.unified_diff_lines(
                    filesystem.DestinationPath("keys\nfile"),
                    b"old",
                    content,
                    "installed",
                    "source",
                )
                [summary] = lines
                self.assertIn(reason, summary)
                self.assertIn(r"keys\nfile", summary)
                self.assertNotIn("sentinel", summary)
                self.assertIn(str(contract.Digest.of_bytes(content)), summary)

    def test_plain_text_diff_preserves_literal_shell_escapes(self) -> None:
        operation = transition.WriteFile(
            filesystem.DestinationPath(".bashrc"),
            filesystem.ObservedResource(
                filesystem.DestinationPath(".bashrc"),
                filesystem.FileContent(b"old\n"),
                filesystem.ObservedMode(0o600),
            ),
            b"printf '%s\\n' one\n",
            filesystem.FileMode(0o600),
        )
        self.assertIn(r"+printf '%s\n' one", self._render_operation(operation))

    def test_file_diff_escapes_terminal_controls_in_paths_and_content(self) -> None:
        destination = filesystem.DestinationPath("unsafe\n\x1b[31m-path")
        operation = transition.WriteFile(
            destination,
            filesystem.ObservedResource(
                destination,
                filesystem.FileContent(b"old\n"),
                filesystem.ObservedMode(0o600),
            ),
            b'ordinary "quote" \\path\n\x1b[31mspoof\n\\u001b[31mspoof\n',
            filesystem.FileMode(0o600),
        )
        rendered = self._render_operation(operation)
        self.assertNotIn("\x1b", rendered)
        self.assertIn(r"unsafe\n\u001b[31m-path", rendered)
        self.assertIn(r"\u001b[31mspoof", rendered)
        self.assertIn('ordinary "quote" \\\\path', rendered)
        self.assertIn("    +" + r"\u001b[31mspoof", rendered)
        self.assertIn("    +" + r"\\u001b[31mspoof", rendered)

    def test_symbolic_link_and_structured_paths_use_the_same_safe_encoding(
        self,
    ) -> None:
        destination = filesystem.DestinationPath("link\npath")
        operation = transition.WriteSymbolicLink(
            destination,
            filesystem.ObservedResource(destination, filesystem.MissingContent()),
            filesystem.RelativeLinkTarget("target\x1b[2J"),
        )
        rendered = self._render_operation(operation)
        self.assertNotIn("\x1b", rendered)
        self.assertIn(r"link\npath", rendered)
        self.assertIn(r"target\u001b[2J", rendered)
        self.assertEqual(
            terminal.structured_path(key_path.KeyPath(("key\nname", "\x1b[31m"))),
            r"#/key\nname/\u001b[31m",
        )


if __name__ == "__main__":
    unittest.main()
