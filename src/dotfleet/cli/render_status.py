"""Text and JSON rendering for `dotfleet status`."""

from dotfleet import contract
from dotfleet.application import outcomes
from dotfleet.application import status as status_app
from dotfleet.cli import json_format, remedies, terminal
from dotfleet.domain import deployment, permissions

_OWNERSHIP_TEXT = {
    status_app.ResourceOwnership.OWNED: "managed",
    status_app.ResourceOwnership.NEW: "new to this source",
    status_app.ResourceOwnership.WITHDRAWN: "no longer in source",
}
_ACTION_TEXT = {
    "set-mode": "set permissions",
    "claim-ownership": "start managing",
    "release-ownership": "stop managing",
    "update-history": "update history",
}


def render_status_text(report: status_app.StatusReport) -> str:
    lines = [
        f"source  {terminal.terminal_data(report.source_revision.source_id)} "
        f"{str(report.source_revision.commit_oid)[:12]}",
        "",
    ]
    if report.worktree_dirty:
        lines.append(
            "  status compares the selected commit, ignoring uncommitted edits"
        )
    for target in report.targets:
        if isinstance(target, outcomes.BlockedTarget):
            label = terminal.account_label(target.selector, target.route)
            lines.append(f"{label} blocked")
            lines.append("  no plan is available until the blocker below is resolved")
            lines.append(
                f"  {target.reason.value}: {terminal.terminal_text(target.detail)}"
            )
            remedy = remedies.blocked_target_remedy(target)
            if remedy is not None:
                lines.append(f"  {remedy}")
            else:
                lines.append(
                    "  resolve the reported blocker, then preview a fresh deployment"
                )
            continue

        defn = target.target_definition
        result = target.reconciliation
        label = terminal.account_label(defn.selector, defn.access_route)
        lines.append(f"{label} {result.kind}")
        if target.needs_enrollment:
            lines.append("  deployment will enroll this source on the account")
        if isinstance(result, status_app.ConflictedStatus):
            lines.append("  deployment is blocked until these conflicts are resolved")
            for conflict in result.conflicts:
                paths = (
                    ": " + terminal.paths_summary(conflict.paths)
                    if conflict.paths
                    else ""
                )
                lines.append(
                    f"  conflict {terminal.terminal_data(conflict.destination)}: "
                    f"{conflict.reason.value}{paths}"
                )
                if conflict.detail:
                    lines.append(f"    {terminal.terminal_text(conflict.detail)}")
            if result.held_destinations:
                waiting = tuple(map(str, result.held_destinations))
                lines.append("  also waiting: " + terminal.path_summary(waiting))
        for resource in target.resources:
            if resource.has_explanation:
                lines.extend(_explanation(resource))
            else:
                lines.extend(_summary(resource))

        if result.kind != "clean":
            plan_cmd = remedies.inspection_command(
                "plan",
                defn.selector,
                report.source_revision.commit_oid,
                source_path=report.source_path,
            )
            lines.append("  inspect the plan: " + plan_cmd)
    return "\n".join(lines)


def _summary(resource: status_app.ResourceStatus) -> list[str]:
    path = terminal.terminal_data(resource.destination)
    action = resource.filesystem_action or resource.ownership_action
    lines: list[str] = []
    if action is not None:
        label = _ACTION_TEXT.get(action.value, action.value)
        if action is deployment.OwnershipAction.RELEASE_OWNERSHIP and isinstance(
            resource.current_source_difference, status_app.ComparisonEqual
        ):
            label += (
                " (managed keys absent)"
                if resource.resource_kind.is_document
                else " (already absent)"
            )
        lines = [f"  {path}: {label}"]
        if released := resource.key_changes.released:
            lines.append(f"    stops managing keys: {terminal.paths_summary(released)}")
    kept = resource.kept_difference
    if isinstance(kept, status_app.ComparisonDifferent):
        paths = ": " + terminal.paths_summary(kept.paths) if kept.paths else ""
        lines.append(f"  kept difference in {path}{paths}")
    if mode := resource.kept_mode:
        lines.append(
            f"  kept permissions for {path}: {mode.accepted_mode} "
            f"(previous source {mode.source_mode})"
        )
    return lines


def _explanation(resource: status_app.ResourceStatus) -> list[str]:
    actions = [_ACTION_TEXT.get(a, a) for a in _resource_actions(resource)]
    suffix = " " + ", ".join(actions) if actions else ""
    lines = [
        f"  {terminal.terminal_data(resource.destination)} "
        f"({_OWNERSHIP_TEXT[resource.ownership]}, "
        f"{terminal.resource_label(resource.resource_kind)}){suffix}"
    ]
    changes = resource.key_changes
    for verb, paths in (
        ("starts managing", changes.claimed),
        ("stops managing", changes.released),
    ):
        if paths:
            lines.append(f"    {verb} keys: {terminal.paths_summary(paths)}")
    for comp, label in (
        (resource.kept_difference, "kept difference (accepted vs previous source)"),
        (resource.current_source_difference, "installed vs source"),
        (resource.source_change, "source vs previous source"),
        (resource.installed_change, "installed vs accepted"),
    ):
        match comp:
            case status_app.ComparisonDifferent(paths, detail):
                paths_str = ": " + terminal.paths_summary(paths) if paths else ""
                detail_str = f" ({detail})" if detail else ""
                lines.append(f"    {label}: different{paths_str}{detail_str}")
            case status_app.ComparisonUnavailable(detail):
                lines.append(f"    {label}: unavailable ({detail})")
            case (
                status_app.ComparisonEqual()
                | status_app.ComparisonInapplicable()
                | status_app.PermissionsOnly()
            ):
                pass
    if isinstance(resource.source_change, status_app.PermissionsOnly):
        lines.append("    source permissions changed")
    if isinstance(resource.installed_change, status_app.PermissionsOnly):
        lines.append("    installed permissions changed since acceptance")
    if isinstance(
        resource.current_source_difference,
        status_app.ComparisonEqual | status_app.PermissionsOnly,
    ):
        lines.append(
            _withdrawn_match(resource.resource_kind)
            if resource.ownership is status_app.ResourceOwnership.WITHDRAWN
            else "    installed content matches source"
        )
    if mode := resource.kept_mode:
        lines.append(
            f"    accepted permissions {mode.accepted_mode} "
            f"(previous source {mode.source_mode})"
        )
    difference = resource.mode_difference
    if (
        isinstance(difference, permissions.ModeComparison)
        and difference.kind is permissions.ModeRelation.DIFFERENT
    ):
        lines.append(
            f"    permissions: installed {difference.installed}, "
            f"source {difference.source}"
        )
    selected = resource.selected_source
    if selected is None:
        lines.append("    selected source: none in current commit")
    else:
        lines.append(
            f"    selected source: {terminal.terminal_data(selected.source_path)} "
            f"({terminal.file_policy(selected.policy)})"
        )
    return lines


def _target_to_json(target: status_app.TargetStatus) -> dict[str, object]:
    unavailable = {
        "operation_count": None,
        "plan_detail": "no complete deployment plan is available",
    }
    if isinstance(target, outcomes.BlockedTarget):
        return {**json_format.blocked_target_to_json(target), **unavailable}

    defn = target.target_definition
    result = target.reconciliation
    record: dict[str, object] = {
        **json_format.target_fields(
            defn.selector, defn.access_route, defn.target_identity
        ),
        "needs_enrollment": target.needs_enrollment,
        "resources": [_resource_to_json(r) for r in target.resources],
    }
    if isinstance(result, status_app.ConflictedStatus):
        return {
            **record,
            **json_format.conflict_fields(result.conflicts),
            **unavailable,
            "conflict_count": len(result.conflicts),
        }
    return {
        **record,
        "status": result.kind,
        "operation_count": result.operation_count,
        "conflict_count": 0,
    }


def render_status_json(report: status_app.StatusReport) -> str:
    payload = json_format.fleet_report(
        report.source_revision,
        report.selection,
        [_target_to_json(target) for target in report.targets],
    )
    payload.update(
        source_path=None if report.source_path is None else str(report.source_path),
        worktree_dirty=report.worktree_dirty,
    )
    return json_format.dump_json(payload)


def _resource_actions(resource: status_app.ResourceStatus) -> list[str]:
    actions: list[str] = []
    if resource.filesystem_action is not None:
        actions.append(resource.filesystem_action.value)
    if resource.ownership_action is not None:
        actions.append(resource.ownership_action.value)
    return actions


def _comparison_to_json(comp: status_app.ComparisonState) -> dict[str, object]:
    match comp:
        case status_app.ComparisonEqual():
            return {"state": "equal", "pointers": []}
        case status_app.PermissionsOnly():
            return {"state": "different", "pointers": [], "detail": "permissions only"}
        case status_app.ComparisonDifferent():
            out: dict[str, object] = {
                "state": "different",
                "pointers": [path.to_pointer() for path in comp.paths],
            }
            if comp.detail is not None:
                out["detail"] = comp.detail
            return out
        case status_app.ComparisonInapplicable():
            return {
                "state": "not-applicable",
                "pointers": [],
                "detail": comp.detail,
            }
        case status_app.ComparisonUnavailable():
            return {
                "state": "unavailable",
                "pointers": [],
                "detail": comp.detail,
            }


def _mode_to_json(mode: status_app.ModeComparison) -> dict[str, object]:
    match mode:
        case permissions.ModeComparison():
            return {
                "state": mode.kind.value,
                "installed": str(mode.installed),
                "source": str(mode.source),
            }
        case status_app.ComparisonInapplicable():
            return {"state": "not-applicable", "detail": mode.detail}


def _resource_to_json(resource: status_app.ResourceStatus) -> dict[str, object]:
    row: dict[str, object] = {
        "destination": str(resource.destination),
        "ownership": resource.ownership.value,
        "resource_kind": resource.resource_kind.value,
        "kept_difference": _comparison_to_json(resource.kept_difference),
        "current_source_difference": _comparison_to_json(
            resource.current_source_difference
        ),
        "source_change": _comparison_to_json(resource.source_change),
        "installed_change": _comparison_to_json(resource.installed_change),
        "mode_difference": _mode_to_json(resource.mode_difference),
        "actions": _resource_actions(resource),
        **json_format.key_change_fields(resource.key_changes),
    }
    if resource.kept_mode is not None:
        row["kept_mode"] = {
            "previous_source": str(resource.kept_mode.source_mode),
            "accepted": str(resource.kept_mode.accepted_mode),
        }
    if resource.previous_resource_kind is not None:
        row["previous_resource_kind"] = resource.previous_resource_kind.value
    if resource.has_explanation:
        selected = resource.selected_source
        if selected is None:
            row["selected_source"] = None
        else:
            details: contract.JsonObject = {"source_path": selected.source_path}
            if selected.policy is not None:
                details.update(
                    strategy_origin=selected.policy.strategy_origin,
                    mode_origin=selected.policy.mode_origin,
                )
            row["selected_source"] = details
    return row


def _withdrawn_match(resource_kind: contract.ResourceKind) -> str:
    if resource_kind.is_document:
        return (
            "    the source's former keys are already absent; "
            "Dotfleet will stop managing them"
        )
    return "    already absent; Dotfleet will stop managing it"
