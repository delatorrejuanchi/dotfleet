"""Verify the plan against the locked account before accepting any change."""

from __future__ import annotations

import dataclasses
import os
import pathlib

from dotfleet import contract
from dotfleet.contract import accounts, claims

from . import account, errors, files, observe, payload


@dataclasses.dataclass(frozen=True, slots=True)
class Prepared:
    """The inspected parents and leaves that a writer must recheck."""

    location: accounts.AccountLocation
    plan: payload.ApplyPayload
    prior: claims.Ledger | None
    guard: observe.LayoutGuard

    def recheck(self, *, before_writes: bool) -> None:
        """Never adopt a matching file or keep a choice based on a stale read."""
        for item in self.plan.resources:
            if before_writes or item.operation is None:
                _verify_resource(self.location, self.guard, item)
        if not self.guard.intact():
            raise errors.fresh_plan(
                "parent directory or link changed before saving decisions"
            )


def _verify_resource(
    location: accounts.AccountLocation,
    guard: observe.LayoutGuard,
    item: payload.Resource,
) -> None:
    expected = item.expected
    destination = expected.destination
    seen = observe.observe(location.home, destination, stable=True)
    current = seen.observation
    if (
        item.operation is not None
        and not isinstance(item.operation, payload.SetFileMode)
        and not current.parent_writable
    ):
        raise errors.fresh_plan(
            f"cannot change {destination.value!r}. Check parent permissions"
        )
    if current.content != expected.content or current.mode != expected.mode:
        raise errors.fresh_plan(f"precondition changed at {destination.value!r}")
    parent = (location.home / destination.value).parent
    if seen.parent is not None and parent not in guard.directories:
        # A sibling write can create this parent through another lexical path.
        # Walk it too, still refusing any new links on the route.
        observe.Layout(guard).physical_path(location.home, destination.path)
    if seen.parent != guard.directories.get(parent):
        raise errors.fresh_plan(f"parent directory changed at {destination.value!r}")


def _verify_membership(
    location: accounts.AccountLocation, plan: payload.ApplyPayload
) -> None:
    root = location.state_root
    record = account.read_enrollment(root)
    if plan.membership is contract.SourceMembership.NEW_ACCOUNT:
        if record is not None:
            raise errors.fresh_plan("target account became enrolled before apply")
        return
    if record is None:
        raise errors.TargetNotEnrolledError("target environment is not enrolled")
    account.verify_account(record, plan.enrollment.target_identity)
    if account.source_membership(root, plan.enrollment) is not plan.membership:
        raise errors.fresh_plan("target source membership changed before apply")


def _verify_state_writes(
    root: pathlib.Path, plan: payload.ApplyPayload, prior: claims.Ledger | None
) -> None:
    """Check only the directories needed to publish and sync changed records."""

    def require_access(directory: pathlib.Path) -> None:
        try:
            files.require_state_dir(root, directory)
        except FileNotFoundError:
            directory = root
        if not os.access(directory, os.R_OK | os.W_OK | os.X_OK):
            raise errors.ApplyRejectedError(
                f"Cannot save account state in {directory}. Check read, write "
                "and search permissions and whether the filesystem is read-only"
            )

    source_id = plan.enrollment.source_id
    if plan.membership is contract.SourceMembership.NEW_ACCOUNT:
        require_access(root)
    if plan.next_ledger != prior or plan.kept_ledger not in (None, prior):
        require_access(account.ledger_path(root, source_id).parent)
    if plan.membership is not contract.SourceMembership.ENROLLED:
        require_access(account.receipt_path(root, source_id).parent)


def prepare(
    location: accounts.AccountLocation,
    plan: payload.ApplyPayload,
    guard: observe.LayoutGuard,
) -> Prepared:
    root = location.state_root
    _verify_membership(location, plan)
    if observe.operating_system() is not plan.expected_operating_system:
        raise errors.fresh_plan("operating system changed since inspection")
    prior = account.read_ledger(root, plan.enrollment, plan.membership)
    current = prior or claims.Ledger.empty(plan.enrollment)
    if current.digest != plan.expected_ledger_digest:
        raise errors.fresh_plan("ownership ledger changed since inspection")

    destinations = set(plan.destinations)
    claimed = set(current.destinations).union(plan.next_ledger.destinations)
    if destinations != claimed or (
        plan.kept_ledger is not None
        and not claimed.issuperset(plan.kept_ledger.destinations)
    ):
        raise errors.ProtocolError(
            "observations and claims must cover the same destinations"
        )
    observe.check_layout(location, sorted(destinations), guard=guard)
    if plan.membership is not contract.SourceMembership.NEW_ACCOUNT:
        guard.verify(plan.expected_layout_digest)

    prepared = Prepared(location, plan, prior, guard)
    prepared.recheck(before_writes=True)
    _verify_state_writes(root, plan, prior)
    return prepared
