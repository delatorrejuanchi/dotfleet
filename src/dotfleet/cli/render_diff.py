"""Text rendering for `dotfleet diff`."""

from dotfleet.application import diff as diff_app
from dotfleet.application import outcomes
from dotfleet.cli import remedies, terminal
from dotfleet.contract import filesystem
from dotfleet.domain import permissions


def render_diff_text(report: diff_app.DiffReport) -> tuple[str, tuple[str, ...]]:
    """Return `(stdout_text, blocked_stderr_lines)` for a DiffReport."""
    sections: list[str] = []
    blocked_lines: list[str] = []
    multi = len(report.targets) > 1

    for target in report.targets:
        if isinstance(target, outcomes.BlockedTarget):
            label = terminal.account_label(target.selector, target.route)
            blocked_lines.append(
                f"{label} blocked {target.reason.value}: "
                f"{terminal.terminal_text(target.detail)}"
            )
            remedy = remedies.blocked_target_remedy(target)
            if remedy is not None:
                blocked_lines.append(f"  {remedy}")
            continue
        target_lines: list[str] = []
        for resource in target.resources:
            target_lines.extend(_render_resource_diff(resource))
        if target_lines:
            if multi:
                defn = target.target_definition
                label = terminal.account_label(defn.selector, defn.access_route)
                header = f"=== {label} ==="
                sections.append("\n".join((header, *target_lines)))
            else:
                sections.append("\n".join(target_lines))

    return "\n\n".join(sections), tuple(blocked_lines)


def _render_resource_diff(resource: diff_app.ResourceDiff) -> list[str]:
    match resource:
        case diff_app.InvalidStructuredDiff():
            label = terminal.resource_label(resource.resource_kind)
            return [
                f"diff {terminal.terminal_data(resource.destination)} ({label})",
                f"  installed: invalid {label} document (content omitted)",
            ]
        case diff_app.ScopeChangeDiff(previous, desired):
            old = terminal.resource_label(previous)
            new = terminal.resource_label(desired.resource_kind)
            return [
                f"diff {terminal.terminal_data(desired.destination)} ({old} -> {new})",
                "  comparison unavailable until the previous rule is withdrawn",
            ]
        case diff_app.WholeFileDiff():
            return _render_whole_file_diff(resource)
        case diff_app.StructuredNonFileDiff():
            label = terminal.resource_label(resource.resource_kind)
            return [
                f"diff {terminal.terminal_data(resource.destination)} ({label})",
                f"  installed: {resource.observed_kind}",
                "  source: "
                + ("absent (withdrawn)" if resource.withdrawn else f"{label} document"),
            ]
        case diff_app.StructuredKeyDiff():
            return _render_structured_key_diff(resource)


def _render_whole_file_diff(resource: diff_app.WholeFileDiff) -> list[str]:
    dest = resource.destination
    installed, requested = resource.installed, resource.source
    title = f"diff {terminal.terminal_data(dest)}"
    details: list[str] = []
    match installed, requested:
        case filesystem.FileContent(old), filesystem.FileContent(new):
            if isinstance(mode := resource.mode_diff, permissions.ModeComparison):
                details.append(
                    f"mode: installed {mode.installed} -> source {mode.source}"
                )
        case filesystem.MissingContent(), filesystem.FileContent(new):
            details.append("  installed: absent")
            item = "file" if new else "empty file"
            details.append(f"  source: {item} (mode {resource.mode_diff})")
            old = b""
        case filesystem.FileContent(old), filesystem.MissingContent():
            if not old:
                details.append("  installed: empty file")
            details.append("  source: absent (withdrawn)")
            new = b""
        case _:
            before = (
                "absent"
                if isinstance(installed, filesystem.MissingContent)
                else terminal.content_summary(installed)
            )
            after = (
                "absent (withdrawn)"
                if isinstance(requested, filesystem.MissingContent)
                else terminal.content_summary(requested)
            )
            return [title, f"  installed: {before}", f"  source: {after}"]
    header = [title, *details] if details else []
    return header + terminal.unified_diff_lines(
        dest, old, new, "installed", "source", indent=""
    )


def _render_structured_key_diff(resource: diff_app.StructuredKeyDiff) -> list[str]:
    dest = resource.destination
    kind = resource.resource_kind
    lines = [f"diff {terminal.terminal_data(dest)} ({terminal.resource_label(kind)})"]
    if isinstance(resource.mode_diff, filesystem.FileMode):
        item = (
            "document"
            if resource.values
            else f"empty {terminal.resource_label(kind)} document"
        )
        lines.extend(
            ("  installed: absent", f"  source: {item} (mode {resource.mode_diff})")
        )
    elif resource.mode_diff is not None:
        mode = resource.mode_diff
        detail = (
            f"unsupported {mode.issue}, bound {mode.source}"
            if mode.issue
            else f"exceeds bound {mode.source}"
        )
        lines.append(f"  mode: installed {mode.installed} ({detail})")
    for owned in resource.values:
        lines.append(f"  {terminal.structured_path(owned.path)}")
        lines.append("    - installed: " + terminal.value_summary(owned.facts[0].value))
        lines.append("    + source:    " + terminal.value_summary(owned.facts[1].value))
    return lines
