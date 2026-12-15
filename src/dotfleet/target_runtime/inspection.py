"""Read-only inspection: what the controller needs to plan a deployment."""

from __future__ import annotations

import pathlib

from dotfleet import contract
from dotfleet.contract import accounts, claims, filesystem

from . import account, errors, observe

type JsonObject = dict[str, object]


def describe(root: pathlib.Path) -> JsonObject:
    """Summarize account identity and report any incomplete inventory."""
    with account.lock_if_present(root) as present:
        record = account.read_enrollment(root) if present else None
        accepted, error = (
            ([], None) if record is None else account.source_inventory(root, record)
        )
        return {
            "target_identity": None if record is None else str(record),
            "accepted_sources": accepted,
            "inventory_error": error,
        }


def inspect(
    location: accounts.AccountLocation,
    enrollment: accounts.TargetEnrollment,
    desired: tuple[filesystem.DestinationPath, ...],
    *,
    self_target: bool,
) -> JsonObject:
    """Accepted history and observations for `desired`.

    Only a local account may be inspected before enrollment.
    """
    root = location.state_root
    try:
        filesystem.require_distinct_destinations(desired)
    except ValueError as error:
        raise errors.TargetObservationUnsupportedError(str(error)) from error
    with account.lock_if_present(root) as present:
        record = account.read_enrollment(root) if present else None
        if record is None:
            if not self_target:
                raise errors.TargetNotEnrolledError(
                    "registered target has lost its identity. Verify the account "
                    "before reattaching it"
                )
            membership = contract.SourceMembership.NEW_ACCOUNT
            prior = None
        else:
            account.verify_account(record, enrollment.target_identity)
            membership = account.source_membership(root, enrollment)
            prior = account.read_ledger(root, enrollment, membership)
        ledger = prior or claims.Ledger.empty(enrollment)
        guard = observe.LayoutGuard()
        destinations = sorted({*desired, *ledger.destinations})
        layout = observe.check_layout(location, destinations, guard=guard)
        resources = [
            observe.observe(location.home, destination).observation.to_json()
            for destination in destinations
        ]
        if not guard.intact():
            raise errors.TargetObservationUnsupportedError(
                "parent directory or link changed during inspection. Retry the command"
            )
        return {
            "enrollment": ledger.enrollment.to_json(),
            "layout_digest": str(guard.digest),
            "operating_system": observe.operating_system().value,
            "ownership_ledger": ledger.to_json(),
            "resources": resources,
            "missing_parents": sorted(
                {
                    parent
                    for destination in desired
                    for parent in layout.paths[destination].missing_parents
                }
            ),
            "membership": membership.value,
        }
