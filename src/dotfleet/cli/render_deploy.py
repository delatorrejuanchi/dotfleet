"""Text progress and JSON results for `dotfleet deploy`."""

import pathlib
import typing

from dotfleet.application import fleet, outcomes
from dotfleet.cli import json_format, remedies, terminal
from dotfleet.domain import base, selection

_UNCERTAIN = (
    "Changes may be partial. Check the files and these results against your request, "
    "even if status is clean. Check for .dotfleet-tmp-* files and directories."
)


def _inspect(
    selector: selection.TargetSelector,
    source_path: pathlib.Path,
    commit: base.CommitOid,
) -> tuple[str, ...]:
    return (
        f"  {_UNCERTAIN}",
        *(
            "    "
            + remedies.inspection_command(
                verb, selector, commit, source_path=source_path
            )
            for verb in ("status", "diff", "plan")
        ),
    )


def progress_lines(
    event: fleet.DeploymentProgress,
    source_path: pathlib.Path,
    commit: base.CommitOid,
) -> tuple[str, ...]:
    if isinstance(event, outcomes.BlockedTarget):
        message = (
            f"{event.selector}: blocked ({event.reason.value}): "
            f"{terminal.terminal_text(event.detail)}"
        )
        remedy = remedies.blocked_target_remedy(event)
        return (message, f"  {remedy}") if remedy else (message,)

    selector = event.target.selector
    match event:
        case fleet.CleanTarget():
            return (f"{selector}: clean",)
        case fleet.ConflictedTarget():
            plan = remedies.inspection_command(
                "plan",
                selector,
                commit,
                source_path=source_path,
                choices=event.resolution_policy.rules,
            )
            blocked = terminal.blocked_conflicts(len(event.conflicts))
            return (f"{selector}: {blocked}", f"  inspect with: {plan}")
        case fleet.AttemptStarted():
            summary = terminal.operation_summary(event.operations)
            return (f"{selector}: applying {str(commit)[:12]} ({summary})",)
        case fleet.AppliedTarget():
            return (f"{selector}: applied",)
        case fleet.RejectedTarget():
            plan = remedies.inspection_command(
                "plan", selector, commit, source_path=source_path
            )
            return (
                f"{selector}: rejected before application: "
                f"{terminal.terminal_text(event.detail)}",
                f"  preview again: {plan}",
            )
        case fleet.FailedTarget():
            return (
                f"{selector}: apply failed: {terminal.terminal_text(event.detail)}",
                *_inspect(selector, source_path, commit),
            )
        case _:
            typing.assert_never(event)


def interruption_message(
    report: fleet.DeploymentReport, source_path: pathlib.Path
) -> str:
    assert report.interrupted is not None
    heading = f"interrupted ({report.interrupted.value})"
    lines: list[str] = []
    for result in report.targets:
        if isinstance(result, fleet.InterruptedTarget):
            selector = result.target.selector
            heading = f"{selector}: {heading}"
            lines.extend(
                _inspect(selector, source_path, report.source_revision.commit_oid)
            )
        elif isinstance(result, fleet.SkippedTarget):
            lines.append(f"{result.target.selector}: skipped")
    return "\n".join((heading, *lines))


def _result_json(result: fleet.DeploymentResult) -> dict[str, object]:
    if isinstance(result, outcomes.BlockedTarget):
        return json_format.blocked_target_to_json(result)
    target = result.target
    row = json_format.target_fields(
        target.selector, target.access_route, target.target_identity
    )
    match result:
        case fleet.CleanTarget():
            row.update(status="clean", operations=[])
        case fleet.ConflictedTarget():
            row.update(json_format.conflict_fields(result.conflicts))
        case fleet.AppliedTarget():
            signal = result.outcome.interrupted
            row.update(
                status="applied",
                operations=[
                    json_format.operation_to_json(op) for op in result.operations
                ],
                interrupted_signal=None if signal is None else signal.value,
            )
        case fleet.RejectedTarget():
            row.update(status="rejected", detail=result.detail)
        case fleet.FailedTarget():
            row.update(status="failed", detail=result.detail, warning=_UNCERTAIN)
        case fleet.InterruptedTarget():
            row.update(status="interrupted", detail=_UNCERTAIN)
        case fleet.SkippedTarget():
            row.update(status="skipped", detail=f"stopped after {result.signal.value}")
        case _:
            typing.assert_never(result)
    return row


def render_deploy_json(
    report: fleet.DeploymentReport,
    fleet_selection: selection.FleetSelection,
) -> str:
    payload = json_format.fleet_report(
        report.source_revision,
        fleet_selection,
        [_result_json(result) for result in report.targets],
    )
    if report.interrupted is not None:
        payload.update(interrupted=True, interrupted_signal=report.interrupted.value)
    return json_format.dump_json(payload)
