"""Strictly non-interactive CLI entry point and exhaustive command dispatch."""

import collections.abc
import contextlib
import pathlib
import subprocess
import sys
import typing

from dotfleet import contract
from dotfleet.application import (
    access,
    check,
    compile_source,
    fleet,
    outcomes,
)
from dotfleet.application import controller as controller_app
from dotfleet.application import diff as diff_app
from dotfleet.application import plan as plan_app
from dotfleet.application import status as status_app
from dotfleet.cli import (
    json_format,
    parser,
    remedies,
    render_check,
    render_deploy,
    render_diff,
    render_plan,
    render_status,
    render_target,
    terminal,
)
from dotfleet.contract import accounts
from dotfleet.domain import policy, routing, selection


def main(
    argv: collections.abc.Sequence[str] | None = None,
    *,
    stdout: typing.TextIO | None = None,
    stderr: typing.TextIO | None = None,
    cwd: pathlib.Path | None = None,
    controller: controller_app.Controller | None = None,
    env: collections.abc.Mapping[str, str] | None = None,
) -> int:
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            command = parser.parse_command(argv)
        if isinstance(command, parser.CheckCommand):
            return _run_check(command, stdout=out, cwd=cwd)
        active_controller = (
            controller
            if controller is not None
            else controller_app.Controller(accounts.AccountLocation.resolve_local(env))
        )
        return _dispatch(command, active_controller, stdout=out, stderr=err, cwd=cwd)
    except SystemExit as exit_error:
        return exit_error.code if isinstance(exit_error.code, int) else 1
    except KeyboardInterrupt:
        print("interrupted", file=err)
        return contract.Interruption.SIGINT.exit_code
    except (
        OSError,
        ValueError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as error:
        print(
            f"error: {terminal.terminal_text(remedies.format_error(error))}",
            file=err,
        )
        return 1


def _dispatch(
    command: parser.ControllerCommand,
    controller: controller_app.Controller,
    *,
    stdout: typing.TextIO,
    stderr: typing.TextIO,
    cwd: pathlib.Path | None,
) -> int:
    match command:
        case parser.PlanCommand():
            return _run_plan(command, controller, stdout=stdout, stderr=stderr, cwd=cwd)
        case parser.DeployCommand():
            return _run_deploy(
                command, controller, stdout=stdout, stderr=stderr, cwd=cwd
            )
        case parser.DiffCommand():
            return _run_diff(command, controller, stdout=stdout, stderr=stderr, cwd=cwd)
        case parser.StatusCommand():
            return _run_status(command, controller, stdout=stdout, cwd=cwd)
        case parser.TargetAddCommand():
            return _run_target_add(command, controller, stdout=stdout)
        case parser.TargetListCommand():
            return _run_target_list(command, controller, stdout=stdout)
        case parser.TargetShowCommand():
            return _run_target_show(command, controller, stdout=stdout)
        case parser.TargetRenameCommand():
            return _run_target_rename(command, controller, stdout=stdout)
        case parser.TargetForgetCommand():
            return _run_target_forget(command, controller, stdout=stdout)
        case _:
            typing.assert_never(command)


def _warn_untracked_files(untracked: tuple[str, ...], stderr: typing.TextIO) -> None:
    if not untracked:
        return
    shown = terminal.path_summary(untracked)
    print(
        f"warning: untracked files will not be deployed: {shown}",
        file=stderr,
    )


def _inspect(
    controller: controller_app.Controller,
    committed_source: compile_source.CommittedSource,
    fleet_selection: selection.FleetSelection,
) -> fleet.FleetInspection:
    return fleet.inspect_fleet(
        committed_source,
        controller.select_targets(fleet_selection),
        access.AccessResolver(
            committed_source.source_revision.source_id,
            controller.location,
            transport_factory=controller.transport_factory,
        ),
    )


def _prepare_for_deployment(
    command: parser.PlanCommand | parser.DeployCommand,
    controller: controller_app.Controller,
    *,
    stderr: typing.TextIO,
    cwd: pathlib.Path | None,
) -> tuple[compile_source.SourceRepository, fleet.PreparedFleetDeployment]:
    repository = compile_source.open_repository(command.source_path, cwd=cwd)
    committed_source, untracked = compile_source.read_deployment_source(
        repository, command.commit
    )
    _warn_untracked_files(untracked, stderr)
    inspection = _inspect(controller, committed_source, command.selection)
    try:
        prepared = inspection.prepare(command.policy)
    except policy.InvalidChoice as error:
        (target,) = inspection.targets
        assert isinstance(target, fleet.TargetInputs)
        selector = target.desired.target_definition.selector
        plan = remedies.inspection_command(
            "plan",
            selector,
            committed_source.source_revision.commit_oid,
            source_path=repository.path,
        )
        raise ValueError(
            f"{selector}: {remedies.choice_option(error.rule)}: {error}. "
            f"Preview without choices: {plan}"
        ) from error
    return repository, prepared


def _run_plan(
    command: parser.PlanCommand,
    controller: controller_app.Controller,
    *,
    stdout: typing.TextIO,
    stderr: typing.TextIO,
    cwd: pathlib.Path | None,
) -> int:
    repository, prepared = _prepare_for_deployment(
        command, controller, stderr=stderr, cwd=cwd
    )
    view = plan_app.build_plan_report(
        prepared,
        fleet_selection=command.selection,
        source_path=repository.path,
    )
    if command.output_format is parser.OutputFormat.JSON:
        print(render_plan.render_plan_json(view), file=stdout)
    else:
        print(render_plan.render_plan_text(view), file=stdout)
    return 2 if view.has_blocks else 0


def _run_deploy(
    command: parser.DeployCommand,
    controller: controller_app.Controller,
    *,
    stdout: typing.TextIO,
    stderr: typing.TextIO,
    cwd: pathlib.Path | None,
) -> int:
    try:
        repository, prepared = _prepare_for_deployment(
            command, controller, stderr=stderr, cwd=cwd
        )
    except KeyboardInterrupt:
        if command.output_format is parser.OutputFormat.JSON:
            print(
                json_format.dump_json(
                    {
                        "interrupted": True,
                        "interrupted_signal": contract.Interruption.SIGINT.value,
                        "selection": command.selection.label,
                        "targets": [],
                    }
                ),
                file=stdout,
            )
            return contract.Interruption.SIGINT.exit_code
        raise

    return _execute_deploy(
        prepared,
        source_path=repository.path,
        output_format=command.output_format,
        fleet_selection=command.selection,
        stdout=stdout,
        stderr=stderr,
    )


def _execute_deploy(
    prepared: fleet.PreparedFleetDeployment,
    *,
    source_path: pathlib.Path,
    output_format: parser.OutputFormat,
    fleet_selection: selection.FleetSelection,
    stdout: typing.TextIO,
    stderr: typing.TextIO,
) -> int:
    def show(event: fleet.DeploymentProgress) -> None:
        lines = render_deploy.progress_lines(
            event, source_path, prepared.source_revision.commit_oid
        )
        print(*lines, sep="\n", file=stdout, flush=True)

    json_mode = output_format is parser.OutputFormat.JSON
    report = fleet.run_deployment(prepared, None if json_mode else show)
    if json_mode:
        print(render_deploy.render_deploy_json(report, fleet_selection), file=stdout)
    if report.interrupted is not None:
        if not json_mode:
            print(
                render_deploy.interruption_message(report, source_path),
                file=stderr,
                flush=True,
            )
        return report.interrupted.exit_code
    if any(isinstance(t, fleet.FailedTarget) for t in report.targets):
        return 1
    if any(
        isinstance(
            t, outcomes.BlockedTarget | fleet.ConflictedTarget | fleet.RejectedTarget
        )
        for t in report.targets
    ):
        return 2
    return 0


def _run_diff(
    command: parser.DiffCommand,
    controller: controller_app.Controller,
    *,
    stdout: typing.TextIO,
    stderr: typing.TextIO,
    cwd: pathlib.Path | None,
) -> int:
    repository = compile_source.open_repository(command.source_path, cwd=cwd)
    if command.commit is not None:
        committed_source = compile_source.read_committed_source(
            repository, command.commit
        )
    else:
        committed_source, worktree = compile_source.read_inspection_source(repository)
        if worktree.tracked_edits:
            print(
                "note: diff compares HEAD, ignoring uncommitted edits",
                file=stderr,
            )
    inspection = _inspect(controller, committed_source, command.selection)
    report = diff_app.build_diff(inspection, destinations=command.destinations)
    stdout_text, blocked_lines = render_diff.render_diff_text(report)
    if stdout_text:
        print(stdout_text, file=stdout)
    for line in blocked_lines:
        print(line, file=stderr)
    return 2 if (report.has_blocks or report.has_errors) else 0


def _run_status(
    command: parser.StatusCommand,
    controller: controller_app.Controller,
    *,
    stdout: typing.TextIO,
    cwd: pathlib.Path | None,
) -> int:
    repository = compile_source.open_repository(command.source_path, cwd=cwd)
    committed_source, worktree = compile_source.read_inspection_source(
        repository, command.commit
    )
    prepared = _inspect(controller, committed_source, command.selection).prepare()
    report = status_app.build_status(
        prepared,
        fleet_selection=command.selection,
        source_path=repository.path,
        worktree_dirty=bool(worktree.tracked_edits),
        committed_source=committed_source if command.explain else None,
    )
    if command.output_format is parser.OutputFormat.JSON:
        print(render_status.render_status_json(report), file=stdout)
    else:
        print(render_status.render_status_text(report), file=stdout)
    return 2 if report.has_blocks else 0


def _run_check(
    command: parser.CheckCommand,
    *,
    stdout: typing.TextIO,
    cwd: pathlib.Path | None,
) -> int:
    repository = compile_source.open_repository(command.source_path, cwd=cwd)
    worktree = compile_source.read_worktree_source(repository)
    report = check.check_worktree(worktree, explain=command.explain)
    print(render_check.render_check_text(report), file=stdout)
    return 2 if report.errors else 0


def _run_target_add(
    command: parser.TargetAddCommand,
    controller: controller_app.Controller,
    *,
    stdout: typing.TextIO,
) -> int:
    route = routing.SshAccessRoute(command.destination, command.python)
    registration, alias = controller.add_remote(
        route,
        command.name,
        no_python=command.no_python,
        expect_identity=command.expect_identity,
    )
    print(render_target.render_target_add_text(registration, alias), file=stdout)
    return 0


def _run_target_list(
    command: parser.TargetListCommand,
    controller: controller_app.Controller,
    *,
    stdout: typing.TextIO,
) -> int:
    remotes = controller.list_remotes()
    if command.output_format is parser.OutputFormat.JSON:
        print(render_target.render_target_list_json(remotes), file=stdout)
    else:
        print(render_target.render_target_list_text(remotes), file=stdout)
    return 0


def _run_target_show(
    command: parser.TargetShowCommand,
    controller: controller_app.Controller,
    *,
    stdout: typing.TextIO,
) -> int:
    inspected = controller.inspect_many(command.selection)
    if command.output_format is parser.OutputFormat.JSON:
        text, blocked = render_target.render_target_show_json(inspected)
    else:
        text, blocked = render_target.render_target_show_text(inspected)
    if text:
        print(text, file=stdout)
    return 2 if blocked else 0


def _run_target_rename(
    command: parser.TargetRenameCommand,
    controller: controller_app.Controller,
    *,
    stdout: typing.TextIO,
) -> int:
    controller.rename(command.target, command.new_name)
    print(
        render_target.render_target_rename_text(command.target, command.new_name),
        file=stdout,
    )
    return 0


def _run_target_forget(
    command: parser.TargetForgetCommand,
    controller: controller_app.Controller,
    *,
    stdout: typing.TextIO,
) -> int:
    controller.forget(command.target)
    print(render_target.render_target_forget_text(command.target), file=stdout)
    return 0
