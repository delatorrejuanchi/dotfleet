"""Text and JSON rendering for `dotfleet target {list, show, add, rename, forget}`."""

import collections.abc

from dotfleet.application import outcomes
from dotfleet.cli import json_format, remedies, terminal
from dotfleet.domain import routing, selection

_REGISTRATION_OUTCOMES = {
    routing.Registration.ADDED: "saved the verified SSH route",
    routing.Registration.UNCHANGED: "verified SSH route already saved",
    routing.Registration.REFRESHED: "updated the verified SSH route",
}


def render_target_list_text(
    remotes: collections.abc.Sequence[routing.RemoteTarget],
) -> str:
    lines = ["self [local]"]
    for target in remotes:
        route = target.access_route
        lines.append(
            f"{target.alias} [ssh] {route.destination} "
            f"(account {target.target_identity})"
        )
        if route.python is not None:
            lines.append("  remote Python: " + remedies.shell_command([route.python]))
    return "\n".join(lines)


def render_target_list_json(
    remotes: collections.abc.Sequence[routing.RemoteTarget],
) -> str:
    entries: list[dict[str, object]] = [{"selector": "self", "route": "local"}]
    for target in remotes:
        route = target.access_route
        entries.append(
            {
                "selector": str(target.alias),
                "target_identity": str(target.target_identity),
                "route": "ssh",
                "destination": str(route.destination),
                "python": route.python,
            }
        )
    return json_format.dump_json({"targets": entries})


def render_target_show_text(
    inspected: collections.abc.Sequence[outcomes.TargetInspectionOutcome],
) -> tuple[str, bool]:
    lines: list[str] = []
    blocked = False
    for item in inspected:
        if isinstance(item, outcomes.BlockedTarget):
            blocked = True
            lines.append(
                f"{item.selector}: blocked ({item.reason.value}): "
                f"{terminal.terminal_text(item.detail)}"
            )
            remedy = remedies.blocked_target_remedy(item)
            if remedy is not None:
                lines.append(f"  {remedy}")
            continue
        description = item.description
        identity = description.target_identity
        hostname = terminal.terminal_data(description.hostname)
        if identity is None:
            lines.append(f"{item.selector} [local] {hostname}: not enrolled")
        else:
            lines.append(
                f"{item.selector}: identity {identity} [{item.route.kind}] {hostname}"
            )
            names = ", ".join(
                repr(str(source)) for source in description.accepted_sources
            )
            lines.append(f"  accepted sources: {names or 'none'}")
        lines.append(f"  system: {description.operating_system.value}")
        if description.inventory_error is not None:
            blocked = True
            lines.append(
                "  source inventory incomplete: "
                + terminal.terminal_text(description.inventory_error)
            )
    return "\n".join(lines), blocked


def render_target_show_json(
    inspected: collections.abc.Sequence[outcomes.TargetInspectionOutcome],
) -> tuple[str, bool]:
    rows: list[dict[str, object]] = []
    blocked = False
    for item in inspected:
        if isinstance(item, outcomes.BlockedTarget):
            blocked = True
            rows.append(json_format.blocked_target_to_json(item))
            continue
        description = item.description
        identity = description.target_identity
        if description.inventory_error is not None:
            blocked = True
        rows.append(
            {
                "selector": str(item.selector),
                "status": "incomplete"
                if description.inventory_error is not None
                else "ok",
                "route": item.route.kind,
                "hostname": description.hostname,
                "target_identity": None if identity is None else str(identity),
                "accepted_sources": list(map(str, description.accepted_sources)),
                "inventory_error": description.inventory_error,
                "operating_system": description.operating_system.value,
            }
        )
    return json_format.dump_json({"targets": rows}), blocked


def render_target_add_text(
    registration: routing.Registration, alias: selection.RemoteAlias
) -> str:
    return f"{alias}: {_REGISTRATION_OUTCOMES[registration]}"


def render_target_rename_text(
    name: selection.RemoteAlias, new_name: selection.RemoteAlias
) -> str:
    if name == new_name:
        return f"{name}: unchanged"
    return f"{name}: renamed to {new_name} on this controller"


def render_target_forget_text(alias: selection.RemoteAlias) -> str:
    return f"{alias}: removed the saved route from this controller"
