"""Application plan projection owns disclosure, effects and choices."""

import json
import unittest

from dotfleet import contract
from dotfleet.application import content_preview, fleet
from dotfleet.application import plan as plan_app
from dotfleet.contract import filesystem
from dotfleet.domain import (
    key_path,
    policy,
    selection,
    source,
    structured,
    transition,
)
from tests import fleet_fixture
from tests.fleet_fixture import prepare_resources

MODE = filesystem.FileMode(0o600)


def _whole(path: str, content: bytes = b"desired\n") -> source.WholeFileResource:
    return source.WholeFileResource(filesystem.DestinationPath(path), content, MODE)


def _json(path: str, value: object) -> source.DocumentResource:
    return source.DocumentResource(
        filesystem.DestinationPath(path),
        structured.Document(contract.ResourceKind.JSON, json.dumps(value).encode()),
        MODE,
    )


def _report(*targets: fleet.PreparedTarget) -> plan_app.PlanReport:
    prepared = fleet_fixture.prepared_fleet(*targets)
    return plan_app.build_plan_report(
        prepared, fleet_selection=selection.DEFAULT_SELECTION
    )


def _state(report: plan_app.PlanReport) -> plan_app.PlanStateView:
    [target] = report.targets
    assert isinstance(target, plan_app.EvaluatedTargetPlanView)
    return target.state


class PlanReportTests(unittest.TestCase):
    def test_structured_object_conflict_discloses_only_installed_kind(self) -> None:
        for installed in (
            filesystem.SymbolicLinkContent(
                filesystem.RelativeLinkTarget("local-private-target")
            ),
            filesystem.UnsupportedContent(filesystem.UnsupportedPathKind.FIFO),
            filesystem.FileContent(b"invalid private document"),
        ):
            with self.subTest(kind=installed.kind):
                state = _state(
                    _report(
                        prepare_resources(
                            (_json("settings.json", {"owned": 1}),),
                            {"settings.json": installed},
                        )
                    )
                )
                assert isinstance(state, plan_app.ConflictedPlanView)
                [conflict] = state.conflicts
                self.assertEqual(
                    conflict.preview,
                    content_preview.ContentFactsView(
                        (("installed", content_preview.ContentFact(installed.kind)),)
                    ),
                )

    def test_structured_to_whole_file_widening_withholds_installed_values(self) -> None:
        path = "settings.json"
        previous = fleet_fixture.history(
            path, b'{"owned":1}', kind=contract.ResourceKind.JSON
        )
        for choice in (
            policy.DEFAULT_POLICY,
            policy.ResolutionPolicy.parse(use_source=(path,)),
        ):
            with self.subTest(policy=choice):
                target = prepare_resources(
                    (_whole(path, b"new whole-file bytes"),),
                    {
                        path: filesystem.FileContent(
                            b'{"owned":1,"PRIVATE_KEY":"PRIVATE_VALUE"}'
                        )
                    },
                    histories=(previous,),
                    resolution_policy=choice,
                )
                report = _report(target)
                state = _state(report)
                assert isinstance(state, plan_app.ConflictedPlanView)
                [conflict] = state.conflicts
                self.assertIsInstance(
                    conflict.preview, content_preview.NoContentPreview
                )
                self.assertNotIn("PRIVATE_KEY", repr(report))
                self.assertNotIn("PRIVATE_VALUE", repr(report))

    def test_withdrawn_owned_path_is_shown_while_local_scope_values_are_withheld(
        self,
    ) -> None:
        path = "settings.json"
        previous = fleet_fixture.history(
            path, b'{"withdrawn":1}', kind=contract.ResourceKind.JSON
        )
        target = prepare_resources(
            (_json(path, {}),),
            {
                path: filesystem.FileContent(
                    b'{"withdrawn":2,"unmanaged":"PRIVATE_LOCAL_VALUE"}'
                )
            },
            histories=(previous,),
        )
        report = _report(target)
        state = _state(report)
        assert isinstance(state, plan_app.ConflictedPlanView)
        [conflict] = state.conflicts
        preview = conflict.preview
        assert isinstance(preview, content_preview.OwnedKeyEffectsView)
        [withdrawn] = preview.paths
        self.assertEqual(withdrawn.path, key_path.KeyPath(("withdrawn",)))
        self.assertIn(
            content_preview.ScalarValue(contract.ResourceKind.JSON, "2"),
            tuple(fact.value for fact in withdrawn.facts),
        )
        self.assertNotIn("PRIVATE_LOCAL_VALUE", repr(report))

    def test_structured_preview_charges_only_displayed_values(self) -> None:
        path = "settings.json"
        kind = contract.ResourceKind.JSON
        huge = "é" * content_preview.MAX_PREVIEW_BYTES
        desired = _json(path, {"owned": huge})
        installed = filesystem.FileContent(
            json.dumps({"owned": "before", "private": huge}).encode()
        )
        prior = fleet_fixture.history(path, b'{"owned":"before"}', kind=kind)
        for histories in ((), (prior,)):
            with self.subTest(has_history=bool(histories)):
                target = prepare_resources(
                    (desired,), {path: installed}, histories=histories
                )
                report = _report(target)
                state = _state(report)
                if histories:
                    assert isinstance(state, plan_app.ApplicablePlanView)
                    [operation] = state.operations
                    assert isinstance(operation, plan_app.FileWriteView)
                    preview = operation.preview
                else:
                    assert isinstance(state, plan_app.ConflictedPlanView)
                    [conflict] = state.conflicts
                    preview = conflict.preview
                assert isinstance(preview, content_preview.OwnedKeyEffectsView)
                [owned] = preview.paths
                old, new = owned.facts
                self.assertEqual(
                    old.value, content_preview.ScalarValue(kind, '"before"')
                )
                self.assertIsInstance(new.value, content_preview.OmittedValue)
                self.assertNotIn("é", repr(report))
                self.assertNotIn("private", repr(report))

    def test_preview_bounds_the_sum_of_declared_literal_bytes(self) -> None:
        half = "é" * (content_preview.MAX_PREVIEW_BYTES // 4)
        target = prepare_resources(
            (_json("document", {"owned": half}),),
            {
                "document": filesystem.FileContent(
                    json.dumps({"owned": half + "!"}).encode()
                )
            },
        )
        state = _state(_report(target))
        assert isinstance(state, plan_app.ConflictedPlanView)
        [conflict] = state.conflicts
        assert isinstance(conflict.preview, content_preview.OwnedKeyEffectsView)
        [owned] = conflict.preview.paths
        old, new = owned.facts
        self.assertIsInstance(old.value, content_preview.ScalarValue)
        self.assertIsInstance(new.value, content_preview.OmittedValue)

    def test_only_creates_report_missing_parent_directories(self) -> None:
        path = ".config/app/value"
        parents = tuple(
            filesystem.DestinationPath(value) for value in (".config", ".config/app")
        )
        for label, installed, desired, modes, expected_action in (
            (
                "write missing file",
                filesystem.MissingContent(),
                _whole(path),
                {},
                transition.FilesystemAction.CREATE,
            ),
            (
                "replace file",
                filesystem.FileContent(b"installed"),
                _whole(path),
                {},
                transition.FilesystemAction.UPDATE,
            ),
            (
                "chmod file",
                filesystem.FileContent(b"desired\n"),
                _whole(path),
                {path: filesystem.ObservedMode(0o640)},
                transition.FilesystemAction.SET_MODE,
            ),
            (
                "write missing link",
                filesystem.MissingContent(),
                source.SymbolicLinkResource(
                    filesystem.DestinationPath(path),
                    filesystem.RelativeLinkTarget("target"),
                ),
                {},
                transition.FilesystemAction.CREATE,
            ),
        ):
            with self.subTest(case=label):
                target = prepare_resources(
                    (desired,),
                    {path: installed},
                    modes=modes,
                    missing_parents=parents,
                    resolution_policy=policy.ResolutionPolicy.parse(use_source=(path,)),
                )
                state = _state(_report(target))
                assert isinstance(state, plan_app.ApplicablePlanView)
                [operation] = state.operations
                self.assertEqual(operation.ref.action, expected_action)
                self.assertEqual(
                    state.missing_parents,
                    parents
                    if expected_action is transition.FilesystemAction.CREATE
                    else (),
                )
        target = prepare_resources(
            (_whole("blocking"), _whole(path)),
            {
                "blocking": filesystem.FileContent(b"local"),
                path: filesystem.MissingContent(),
            },
            missing_parents=parents,
        )
        state = _state(_report(target))
        assert isinstance(state, plan_app.ConflictedPlanView)
        self.assertEqual(
            [operation.destination for operation in state.held_operations],
            [filesystem.DestinationPath(path)],
        )
