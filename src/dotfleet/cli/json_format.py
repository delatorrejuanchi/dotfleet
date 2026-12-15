"""Canonical JSON encoders shared across CLI commands."""

import collections.abc
import json

from dotfleet import contract
from dotfleet.application import outcomes
from dotfleet.cli import terminal
from dotfleet.domain import deployment, policy, routing, selection, source, transition
from dotfleet.domain.resolution import DisputedKey, StructuredResolution


def dump_json(payload: object) -> str:
    return json.dumps(payload, indent=2, sort_keys=True)


def fleet_report(
    revision: source.SourceRevision,
    selected: selection.FleetSelection,
    targets: list[dict[str, object]],
) -> dict[str, object]:
    return {
        "selection": selected.label,
        "source_id": str(revision.source_id),
        "source_commit_oid": str(revision.commit_oid),
        "targets": targets,
    }


def target_fields(
    selector: selection.TargetSelector,
    route: routing.AccessRoute | None,
    identity: contract.TargetIdentity | None,
) -> dict[str, object]:
    fields: dict[str, object] = {"selector": str(selector)}
    if route is not None:
        fields["route"] = route.kind
    # A fresh local plan proposes a UUID that has not yet been saved.
    if isinstance(selector, selection.NamedTarget) and identity is not None:
        fields["target_identity"] = str(identity)
    return fields


def blocked_target_to_json(blocked: outcomes.BlockedTarget) -> dict[str, object]:
    return {
        **target_fields(blocked.selector, blocked.route, blocked.target_identity),
        "status": "blocked",
        "reason": blocked.reason.value,
        "detail": blocked.detail,
    }


def key_change_fields(changes: deployment.KeyChanges) -> dict[str, object]:
    if not changes.claimed and not changes.released:
        return {}
    return {
        "key_changes": {
            "claimed_pointers": [path.to_pointer() for path in changes.claimed],
            "released_pointers": [path.to_pointer() for path in changes.released],
        }
    }


def operation_to_json(operation: outcomes.OperationRef) -> dict[str, object]:
    record: dict[str, object] = {
        "action": operation.action.value,
        "destination": str(operation.destination),
    }
    if isinstance(operation, outcomes.FileOperationRef):
        record["new_mode"] = str(operation.new_mode)
        if operation.installed_mode is not None:
            record["installed_mode"] = str(operation.installed_mode)
    if operation.removed_paths:
        record["removed_keys"] = [p.to_pointer() for p in operation.removed_paths]
    return record


def conflict_fields(
    conflicts: collections.abc.Iterable[transition.Conflict],
) -> dict[str, object]:
    items = [_conflict_to_json(conflict) for conflict in conflicts]
    return {
        "status": "blocked",
        "reason": "reconciliation-conflict",
        "detail": terminal.plural(len(items), "reconciliation conflict"),
        "conflicts": items,
    }


def _conflict_to_json(conflict: transition.Conflict) -> dict[str, object]:
    record: dict[str, object] = {
        "destination": str(conflict.destination),
        "reason": conflict.reason.value,
        "detail": conflict.detail,
        "pointers": [path.to_pointer() for path in conflict.paths],
    }
    if isinstance(conflict.resolution, StructuredResolution):
        if conflict.resolution.can_keep_document:
            record["choices"] = [policy.ContentChoice.INSTALLED.value]
        record["key_options"] = [
            {
                "pointer": item.path.to_pointer(),
                "reason": item.reason.value
                if isinstance(item, DisputedKey)
                else transition.ConflictReason.OWNERSHIP_SCOPE.value,
                "choices": [side.value for side in item.allowed_sides],
            }
            for item in conflict.resolution.items
        ]
        if removals := conflict.resolution.source_removals:
            record["source_removals"] = [path.to_pointer() for path in removals]
    if conflict.scope_changes:
        record["scope_changes"] = [
            {
                "parent_pointer": change.path.to_pointer(),
                "unmanaged_key_count": change.unmanaged_key_count,
            }
            for change in conflict.scope_changes
        ]
    if isinstance(conflict.resolution, transition.WholeContentResolution):
        record["choices"] = [side.value for side in conflict.resolution.allowed_sides]
    return record
