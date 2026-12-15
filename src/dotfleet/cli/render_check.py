"""Text rendering for `dotfleet check`."""

from dotfleet.application import check, compile_source
from dotfleet.cli import terminal
from dotfleet.contract import accounts


def render_check_text(report: check.WorktreeCheckReport) -> str:
    lines: list[str] = []
    for entry in report.explanations:
        path = terminal.terminal_data(entry.source_path)
        if isinstance(entry, compile_source.SkippedSource):
            detail = terminal.terminal_data(entry.reason)
        else:
            if entry.source_path != entry.destination.value:
                path += " -> " + terminal.terminal_data(entry.destination)
            detail = terminal.file_policy(entry.policy)
        lines.append(f"  {path} ({detail})")
    success = terminal.plural(report.resource_count, "resource")
    for system in accounts.OperatingSystem:
        outcome = report.errors.get(system, success)
        lines.append(f"{system.value}: {terminal.terminal_text(outcome)}")
    return "\n".join(lines)
