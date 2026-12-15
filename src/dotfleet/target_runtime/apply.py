"""Apply one account plan, saving deliberate keeps before the first write.

No batch rollback. An interruption leaves ordinary files and the last saved
decisions for the next inspection to compare.
"""

from __future__ import annotations

import collections.abc
import contextlib
import os
import signal
import threading
import typing

from dotfleet import contract
from dotfleet.contract import accounts, filesystem

from . import account, errors, files, observe, payload, preflight

_SIGNALS = tuple(
    getattr(signal, name)
    for name in ("SIGINT", "SIGTERM", "SIGHUP")
    if hasattr(signal, name)
)


@contextlib.contextmanager
def _defer_signals() -> collections.abc.Generator[list[int]]:
    """Defer SIGINT, SIGTERM and SIGHUP. Deliver the first again on failure.

    On success the caller reports the first caught signal after committing.
    """
    caught: list[int] = []
    if threading.current_thread() is not threading.main_thread():
        yield caught
        return

    def handler(signum: int, _frame: object) -> None:
        caught.append(signum)

    previous = {number: signal.getsignal(number) for number in _SIGNALS}
    try:
        try:
            for number in _SIGNALS:
                signal.signal(number, handler)
            yield caught
        finally:
            for number, prior in previous.items():
                signal.signal(number, prior)
    except BaseException as error:
        if caught:
            if caught[0] == signal.SIGINT:
                raise KeyboardInterrupt from error
            os.kill(os.getpid(), caught[0])
        raise


def _interruption(caught: list[int]) -> contract.Interruption | None:
    if not caught:
        return None
    return contract.Interruption(signal.Signals(caught[0]).name)


@contextlib.contextmanager
def _private_directory(parent: int) -> collections.abc.Generator[int]:
    """Restrict access via the directory mode until the replacement is installed."""
    name = files.new_temp_name()
    fd = files.create_child_dir(parent, name)
    try:
        created = os.fstat(fd)
        try:
            yield fd
        finally:
            files.discard_empty_child(parent, name, created)
    finally:
        os.close(fd)


@contextlib.contextmanager
def _temporary(
    parent: int, op: payload.WriteFile | payload.WriteSymbolicLink
) -> collections.abc.Generator[str]:
    """Prepare one entry for an atomic rename. Clean only what we created."""
    name = "new"
    if isinstance(op, payload.WriteSymbolicLink):
        os.symlink(op.target.value, name, dir_fd=parent)
        created = os.lstat(name, dir_fd=parent)
        fd = None
    else:
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        created = os.fstat(fd)
    try:
        if isinstance(op, payload.WriteFile):
            assert fd is not None
            files.write_fd(fd, op.data)
            os.fchmod(fd, op.mode.value)
            files.sync_fd(fd)
        ready = os.lstat(name, dir_fd=parent)
        if not os.path.samestat(created, ready) or ready.st_nlink != 1:
            raise errors.fresh_plan(f"temporary file {name} changed")
        yield name
    finally:
        if fd is not None:
            os.close(fd)
        with contextlib.suppress(FileNotFoundError):
            if os.path.samestat(created, os.lstat(name, dir_fd=parent)):
                os.unlink(name, dir_fd=parent)


def _write(
    parent: int,
    expected: filesystem.ObservedResource,
    op: payload.FilesystemOperation,
) -> None:
    destination = expected.destination
    leaf = destination.leaf
    match op:
        case payload.RemoveResource():
            observe.verify_leaf(parent, expected)
            os.unlink(leaf, dir_fd=parent)
        case payload.SetFileMode(mode=mode):
            fd = files.open_leaf(parent, leaf)
            try:
                observe.verify_leaf(parent, expected, fd=fd)
                os.fchmod(fd, mode.value)
                files.sync_fd(fd)
            finally:
                os.close(fd)
            return
        case payload.WriteFile() | payload.WriteSymbolicLink():
            with _private_directory(parent) as private, _temporary(private, op) as temp:
                if isinstance(expected.content, filesystem.MissingContent):
                    try:
                        installed = files.rename_exclusive(private, temp, parent, leaf)
                    except FileExistsError as error:
                        raise errors.fresh_plan(
                            f"destination appeared at {destination.value!r}"
                        ) from error
                    if not installed:
                        raise errors.ApplyRejectedError(
                            f"Cannot create {destination.value!r}. Dotfleet requires "
                            "exclusive rename support on this filesystem"
                        )
                else:
                    observe.verify_leaf(parent, expected)
                    os.replace(temp, leaf, src_dir_fd=private, dst_dir_fd=parent)
        case _:
            typing.assert_never(op)
    files.sync_fd(parent, is_dir=True)


def _deploy(deployment: preflight.Prepared) -> None:
    plan, location = deployment.plan, deployment.location
    root, home = location.state_root, location.home
    guard = deployment.guard
    saved = deployment.prior
    completed = 0
    attempted: filesystem.DestinationPath | None = None
    if plan.membership is contract.SourceMembership.NEW_ACCOUNT:
        account.write_enrollment(root, plan.enrollment.target_identity)
    try:
        if plan.kept_ledger is not None and plan.kept_ledger != saved:
            # Keeps do not depend on a later file write succeeding.
            deployment.recheck(before_writes=True)
            account.write_ledger(root, plan.kept_ledger)
            saved = plan.kept_ledger
            account.accept_source(root, plan.enrollment)

        for item in plan.resources:
            if item.operation is None:
                continue
            # Opening each parent checks its inspected directory identities.
            # Also guard indirect link dependencies across destinations.
            attempted = item.expected.destination
            with guard.open_parent(home, item.expected) as parent:
                if not guard.links_intact():
                    raise errors.fresh_plan("parent link changed before write")
                _write(parent, item.expected, item.operation)
            completed += 1
            attempted = None

        deployment.recheck(before_writes=False)
        if saved != plan.next_ledger:
            account.write_ledger(root, plan.next_ledger)
        account.accept_source(root, plan.enrollment)
    except errors.ApplyRejectedError as error:
        if completed == 0 and saved == deployment.prior:
            if plan.membership is contract.SourceMembership.NEW_ACCOUNT:
                raise errors.ApplyRejectedError(
                    f"This account now has identity {plan.enrollment.target_identity}. "
                    f"{error}"
                ) from error
            raise
        raise errors.ApplyUncertainError(
            f"Some changes took effect. {error}"
        ) from error
    except (
        OSError,
        errors.TargetObservationUnsupportedError,
        errors.ProtocolError,
    ) as error:
        detail = (
            error.strerror
            if isinstance(error, OSError) and error.strerror
            else str(error)
        )
        if attempted is not None:
            detail = f"Could not finish {attempted.value!r} ({detail})"
        progress = ""
        if completed:
            noun = "file change" if completed == 1 else "file changes"
            progress = f"Completed {completed} {noun}. "
        raise errors.ApplyUncertainError(
            f"Deployment may be incomplete. {progress}"
            f"{detail}. Check for .dotfleet-tmp-* leftovers."
        ) from error


def apply(
    location: accounts.AccountLocation,
    plan: payload.ApplyPayload,
) -> contract.JsonObject:
    """Check all preconditions under the account lock, then apply in order."""
    root = location.state_root
    guard = observe.LayoutGuard()
    if plan.membership is contract.SourceMembership.NEW_ACCOUNT:
        # Creating the lock directory must not overlap a managed destination.
        # It may also add a shared parent such as ~/.local.
        observe.check_layout(location, plan.destinations, guard=guard)
        guard.verify(plan.expected_layout_digest)
        files.ensure_private_dir(root)
    with account.account_lock(root):
        deployment = preflight.prepare(location, plan, guard)
        with _defer_signals() as caught:
            _deploy(deployment)
        interrupted = _interruption(caught)
        return {
            "applied": True,
            "interrupted": None if interrupted is None else interrupted.value,
        }
