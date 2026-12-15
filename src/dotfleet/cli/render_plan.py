"""Text and JSON formatting of admitted deployment-plan views."""

import typing

from dotfleet.application import outcomes
from dotfleet.application import plan as plan_app
from dotfleet.cli import json_format, remedies, terminal
from dotfleet.contract import filesystem
from dotfleet.domain import deployment, policy, routing, transition
from dotfleet.domain.resolution import DisputedKey, StructuredResolution, Unresolved

_MAX_HELD_OPERATIONS = 20


def render_plan_text(report: plan_app.PlanReport) -> str:
    revision = report.source_revision
    lines = [f"Plan for {revision.source_id} at {str(revision.commit_oid)[:12]}"]
    if len(report.targets) > 1 and report.has_blocks:
        lines.append("Blocked accounts will be skipped on deploy.")
    lines.append("")
    for target in report.targets:
        lines.extend(_render_account(report, target))
    return "\n".join(lines)


def render_plan_json(report: plan_app.PlanReport) -> str:
    targets: list[dict[str, object]] = []
    for target in report.targets:
        if isinstance(target, outcomes.BlockedTarget):
            targets.append(json_format.blocked_target_to_json(target))
            continue
        state = target.state
        entry: dict[str, object] = {
            **json_format.target_fields(
                target.selector, target.route, target.target_identity
            ),
            "needs_enrollment": target.needs_enrollment,
        }
        if isinstance(state, plan_app.ConflictedPlanView):
            entry.update(
                json_format.conflict_fields(c.metadata for c in state.conflicts),
                held_operations=[
                    json_format.operation_to_json(op) for op in state.held_operations
                ],
            )
        elif isinstance(state, plan_app.ApplicablePlanView):
            entry.update(
                status="applicable",
                operations=[
                    json_format.operation_to_json(op.ref) for op in state.operations
                ],
                ownership_actions=[
                    _ownership_json(row.destination, row.ownership)
                    for row in state.resources
                    if row.ownership
                ],
                resolutions=[
                    _resolution_json(row.destination, r)
                    for row in state.resources
                    for r in row.resolutions
                ],
            )
        elif isinstance(state, plan_app.CleanPlanView):
            entry.update(
                status="clean", operations=[], ownership_actions=[], resolutions=[]
            )
        else:
            typing.assert_never(state)
        targets.append(entry)
    return json_format.dump_json(
        json_format.fleet_report(report.source_revision, report.selection, targets)
    )


def _resolution_json(
    destination: filesystem.DestinationPath, view: plan_app.ResolutionView
) -> dict[str, object]:
    decision = view.decision
    record: dict[str, object] = {
        "destination": str(destination),
        "choice": decision.content_choice.value,
        "pointers": [p.to_pointer() for p in decision.paths],
    }
    if decision.permissions_only:
        record["permissions_only"] = True
    if view.overridden:
        record["overridden_keys"] = [p.to_pointer() for p in view.overridden]
    return record


def _ownership_json(
    destination: filesystem.DestinationPath, change: plan_app.OwnershipChangeView
) -> dict[str, object]:
    record: dict[str, object] = {
        "destination": str(destination),
        "action": change.action.value,
        **json_format.key_change_fields(change.key_changes),
    }
    if change.adoption_kind:
        record["adoption"] = change.adoption_kind.value
    if release := change.release:
        record["released_keys_present"] = [p.to_pointer() for p in release.present]
        if release.empty_parents:
            record["empty_parents"] = [p.to_pointer() for p in release.empty_parents]
    return record


def _held_lines(operations: tuple[outcomes.OperationRef, ...]) -> list[str]:
    if not operations:
        return []
    lines = [
        "  waiting until the conflicts above are resolved: "
        + terminal.operation_summary(operations)
    ]
    for op in operations[:_MAX_HELD_OPERATIONS]:
        lines.append(f"    {op.action.value} {terminal.terminal_data(op.destination)}")
        lines.extend(_operation_effects(op))
    if len(operations) > _MAX_HELD_OPERATIONS:
        lines.append(
            f"    ... {len(operations) - _MAX_HELD_OPERATIONS} more "
            "(see --format json for all operations)"
        )
    return lines


def _render_account(
    report: plan_app.PlanReport, target: plan_app.TargetPlanView
) -> list[str]:
    if isinstance(target, outcomes.BlockedTarget):
        label = terminal.account_label(target.selector, target.route)
        lines = [
            f"{label} blocked {target.reason.value}: "
            f"{terminal.terminal_text(target.detail)}"
        ]
        if isinstance(target.route, routing.SshAccessRoute):
            lines.append(f"  connect {target.selector} via {target.route.destination}")
        remedy = remedies.blocked_target_remedy(target)
        if remedy is not None:
            lines.append(f"  {remedy}")
        return lines
    route, state = target.route, target.state
    label = terminal.account_label(target.selector, route)
    lines = [_account_header(label, state)]
    if isinstance(route, routing.SshAccessRoute):
        lines.append(f"  connect {target.selector} via {route.destination}")
    if target.needs_enrollment:
        lines.append(
            f"  enroll source {report.source_revision.source_id} on {target.selector}"
        )
    if isinstance(state, plan_app.ConflictedPlanView):
        for conflict in state.conflicts:
            lines.extend(_conflict_lines(conflict))
        lines.extend(_preview_commands(report, target, state))
        lines.extend(_held_lines(state.held_operations))
    elif isinstance(state, plan_app.ApplicablePlanView):
        lines.extend(
            f"  create parent {terminal.terminal_data(parent)} (mode 0700)"
            for parent in state.missing_parents
        )
        keeps: list[policy.ChoiceRule] = []
        for row in state.resources:
            if row.ownership:
                lines.extend(_ownership_lines(row.destination, row.ownership))
            for resolution in row.resolutions:
                lines.extend(_resolution_lines(row.destination, resolution))
            if operation := row.operation:
                lines.extend(_operation_lines(operation))
                lines.extend(_operation_effects(operation.ref))
                keeps.extend(_keep_options(operation.ref, row.ownership))
        if keeps:
            lines.append("  To leave the listed removals in place, preview:")
            lines.append("    " + _preview_command(report, target, tuple(keeps)))
    return lines


def _resolution_lines(
    destination: filesystem.DestinationPath, view: plan_app.ResolutionView
) -> list[str]:
    resolution = view.decision
    suffix = ": " + terminal.paths_summary(resolution.paths) if resolution.paths else ""
    if resolution.permissions_only:
        suffix = " (permissions only)"
    lines = [
        f"  resolve {terminal.terminal_data(destination)} "
        f"choice={resolution.content_choice.value}{suffix}"
    ]
    if view.overridden:
        lines.append(
            "    replaces earlier local choices for "
            + terminal.paths_summary(view.overridden)
        )
    lines.extend(
        f"    keep installed parent {terminal.structured_path(change.path)}; "
        f"{terminal.plural(change.unmanaged_key_count, 'unmanaged key')} "
        f"{'stays' if change.unmanaged_key_count == 1 else 'stay'} in place"
        for change in resolution.scope_changes
    )
    lines.extend(terminal.preview_lines(view.preview))
    return lines


def _account_header(label: str, state: plan_app.PlanStateView) -> str:
    match state:
        case plan_app.CleanPlanView():
            return f"{label} clean"
        case plan_app.ConflictedPlanView():
            return f"{label} {terminal.blocked_conflicts(len(state.conflicts))}"
        case plan_app.ApplicablePlanView():
            operations = tuple(op.ref for op in state.operations)
            summary = terminal.operation_summary(operations)
            if not operations:
                summary = f"({summary})"
            return f"{label} applicable {summary}"


def _preview_command(
    report: plan_app.PlanReport,
    target: plan_app.EvaluatedTargetPlanView,
    answers: tuple[policy.ChoiceRule, ...],
) -> str:
    return remedies.inspection_command(
        "plan",
        target.selector,
        report.source_revision.commit_oid,
        source_path=report.source_path,
        choices=target.resolution_policy.replacing(answers),
    )


def _preview_commands(
    report: plan_app.PlanReport,
    target: plan_app.EvaluatedTargetPlanView,
    state: plan_app.ConflictedPlanView,
) -> list[str]:
    options: list[tuple[policy.ChoiceRule, ...]] = []
    for conflict in state.conflicts:
        meta = conflict.metadata
        match meta.resolution:
            case transition.NoResolution():
                continue
            case transition.WholeContentResolution(choices):
                options.append(
                    tuple(
                        policy.ChoiceRule(meta.destination, None, side)
                        for side in choices
                    )
                )
            case StructuredResolution(items):
                options.extend(
                    tuple(
                        policy.ChoiceRule(meta.destination, item.path, side)
                        for side in item.allowed_sides
                    )
                    for item in items
                )
    if not options:
        return []
    lines = []
    if len(options) > 1:
        lines.append("  Mix choices by changing the option before each item.")
    for side in policy.ContentChoice:
        # Include a protected key's only safe choice in both previews.
        answers = tuple(
            next((rule for rule in choices if rule.choice is side), choices[0])
            for choices in options
        )
        if not any(rule.choice is side for rule in answers):
            continue
        label = side.value
        if any(rule.choice is not side for rule in answers):
            label += " where allowed"
        command = _preview_command(report, target, answers)
        lines.append(f"    preview {label}: {command}")
    return lines


def _choice_meaning(conflict: plan_app.ConflictView) -> str:
    offers = conflict.metadata.resolution
    assert isinstance(offers, transition.WholeContentResolution)
    if conflict.missing:
        return (
            "--use-source recreates only what the source defines. "
            "--keep-installed leaves the path missing."
        )
    if conflict.withdrawn:
        removal = (
            "--use-source removes the item. "
            if policy.ContentChoice.SOURCE in offers.allowed_sides
            else ""
        )
        return removal + "--keep-installed leaves it in place and stops managing it."
    return "--use-source can permanently replace local changes."


_KEY_REASON = {
    Unresolved.NEW_TO_SOURCE: "new to this source",
    Unresolved.LOCAL_EDIT: "changed locally",
    Unresolved.SOURCE_CHANGED: "source changed since you kept this value",
}


def _conflict_lines(
    conflict: plan_app.ConflictView,
) -> list[str]:
    meta = conflict.metadata
    lines = [f"  {terminal.terminal_data(meta.destination)}: {meta.reason.value}"]
    reason = meta.reason
    if reason is transition.ConflictReason.NEW_TO_SOURCE:
        lines.append("    the installed path is new to this source")
    elif reason in (
        transition.ConflictReason.LOCAL_EDIT,
        transition.ConflictReason.LOCAL_EDIT_ON_WITHDRAWAL,
    ):
        lines.append("    the installed item changed since the last decision")
    elif reason is transition.ConflictReason.SOURCE_CHANGED:
        lines.append("    the source changed an item you chose to keep")
    if meta.scope_changes:
        lines.extend(
            f"    replacing "
            f"{terminal.structured_path(change.path)} would affect "
            f"{terminal.plural(change.unmanaged_key_count, 'unmanaged key')}"
            for change in meta.scope_changes
        )
        lines.append("    keep the installed parent or move the local keys first")
    elif reason is transition.ConflictReason.RESOURCE_KIND and isinstance(
        meta.resolution, transition.NoResolution
    ):
        lines.append(
            "    inspect the installed path and move it aside before deploying"
        )
    elif reason is transition.ConflictReason.INVALID_STRUCTURED_CONTENT:
        if conflict.withdrawn:
            lines.append("    removing individual keys requires a valid document")
        else:
            lines.append("    review the installed document before merging its keys")
    elif reason is transition.ConflictReason.UNSUPPORTED_OBSERVED_MODE:
        lines.append(
            f"    installed mode: {conflict.installed_mode}; review the "
            "permissions on this account before deploying"
        )
    if conflict.creation_mode is not None:
        lines.append(f"    source mode: {conflict.creation_mode}")
    if meta.detail is not None:
        lines.append(f"    detail: {terminal.terminal_text(meta.detail)}")
    reasons = {}
    if isinstance(meta.resolution, StructuredResolution):
        if meta.resolution.can_keep_document:
            keep = policy.ChoiceRule(
                meta.destination, None, policy.ContentChoice.INSTALLED
            )
            lines.append(
                f"    use {remedies.choice_option(keep)} to keep the entire document"
            )
        for item in meta.resolution.items:
            if isinstance(item, DisputedKey):
                label = _KEY_REASON[item.reason]
                if item.source_removes:
                    label += ", --use-source removes it"
                reasons[item.path] = label
    lines.extend(terminal.preview_lines(conflict.preview, reasons=reasons))
    if (
        isinstance(meta.resolution, transition.WholeContentResolution)
        and reason is not transition.ConflictReason.FILE_PERMISSIONS
    ):
        lines.append("    " + _choice_meaning(conflict))
    return lines


def _ownership_lines(
    destination: filesystem.DestinationPath, change: plan_app.OwnershipChangeView
) -> list[str]:
    if change.implied_by_operation:
        return []
    label = {
        deployment.OwnershipAction.CLAIM_OWNERSHIP: "start managing",
        deployment.OwnershipAction.RELEASE_OWNERSHIP: "stop managing",
        deployment.OwnershipAction.UPDATE_HISTORY: "update history for",
    }[change.action]
    lines = [f"  {label} {terminal.terminal_data(destination)}"]
    changes = change.key_changes
    for verb, paths in (
        ("manage", changes.claimed),
        ("stop managing", changes.released),
    ):
        if paths:
            lines.append(f"    {verb} keys {terminal.paths_summary(paths)}")
    if max(len(changes.claimed), len(changes.released)) > terminal.MAX_SUMMARY_PATHS:
        lines.append("    see --format json for all changes in managed keys")
    if release := change.release:
        if release.present:
            lines.append(
                "    released keys present after deployment: "
                + terminal.paths_summary(release.present)
            )
            if release.overlaps(changes.claimed):
                lines.append(
                    "    move the released values before switching to the "
                    "source with --use-source"
                )
        if release.empty_parents:
            lines.append(
                "    empty after deployment: "
                + terminal.paths_summary(release.empty_parents)
            )
            lines.append(
                "    check that the application accepts an empty table or object"
            )
    if change.adoption_kind is not None:
        subject = (
            "matching keys" if change.adoption_kind.is_document else "a matching item"
        )
        lines.append(f"    a later withdrawal can remove {subject}")
    mode = change.permission_change
    if isinstance(mode, plan_app.ForgetKeptMode):
        lines.append(f"    end the exception for permissions {mode.accepted_mode}")
    elif mode is not None:
        qualifier = f" (source specifies {mode.source_mode})" if mode.is_kept else ""
        lines.append(
            f"    accept installed permissions {mode.accepted_mode}{qualifier}"
        )
    installed = change.installed_choice
    if installed is not None:
        if installed.installed_kind == "missing":
            lines.append("    the path stays absent")
        elif installed.installed_kind == "unsupported":
            lines.append("    leave the unsupported path in place")
        elif installed.retained:
            lines.append(f"    keep the installed {installed.installed_kind} unchanged")
        else:
            lines.append(f"    leave the installed {installed.installed_kind} in place")
        lines.extend(terminal.preview_lines(installed.preview))
    return lines


def _keep_options(
    operation: outcomes.OperationRef, ownership: plan_app.OwnershipChangeView | None
) -> list[policy.ChoiceRule]:
    """Offer only removals which the plan would actually apply."""
    if ownership and ownership.action is deployment.OwnershipAction.RELEASE_OWNERSHIP:
        return [
            policy.ChoiceRule(
                operation.destination, None, policy.ContentChoice.INSTALLED
            )
        ]
    return [
        policy.ChoiceRule(operation.destination, path, policy.ContentChoice.INSTALLED)
        for path in operation.removed_paths
    ]


def _operation_effects(operation: outcomes.OperationRef) -> list[str]:
    paths = operation.removed_paths
    if not paths:
        return []
    return ["    remove keys " + ", ".join(map(terminal.structured_path, paths))]


def _operation_lines(operation: plan_app.OperationView) -> list[str]:
    destination = terminal.terminal_data(operation.ref.destination)
    match operation:
        case plan_app.RemoveView():
            return [
                f"  remove {destination}",
                "    installed: " + terminal.fact_summary(operation.installed),
            ]
        case plan_app.ModeView(ref):
            return [f"  mode {destination} {ref.installed_mode} -> {ref.new_mode}"]
        case plan_app.LinkWriteView():
            return [
                (
                    f"  link {destination} -> "
                    f"{terminal.terminal_data(operation.target)} (installed: "
                    f"{terminal.fact_summary(operation.installed)})"
                )
            ]
        case plan_app.FileWriteView(ref):
            installed, mode = ref.installed_mode, ref.new_mode
            preview = operation.preview
            if isinstance(preview, plan_app.NewFileSummary):
                description = (
                    "binary"
                    if preview.line_count is None
                    else terminal.plural(preview.line_count, "line")
                )
                if preview.resource_kind.is_document:
                    label = terminal.resource_label(preview.resource_kind)
                    description = f"{label}, {description}"
                return [
                    (
                        f"  create {destination} (mode {mode}, "
                        f"{description}, "
                        f"{terminal.human_size(preview.byte_count)})"
                    )
                ]
            detail = f"  write {destination}"
            if installed is None:
                detail += f" ({operation.old_kind} -> file, mode {mode})"
            elif installed.value != mode.value:
                detail += f" (mode {installed} -> {mode})"
            else:
                detail += f" (mode {mode})"
            return [detail, *terminal.preview_lines(preview)]
