"""One account lock, an enrollment and two independent records per source.

The enrollment identifies this account. A ledger keeps this source's decisions.
Its separate receipt detects a missing ledger after first use. Only account
administration inventories other sources.
"""

from __future__ import annotations

import collections.abc
import contextlib
import errno
import fcntl
import os
import pathlib
import time

from dotfleet import contract
from dotfleet.contract import accounts, claims

from . import errors, files

type JsonObject = dict[str, object]

_LOCK_WAIT_SECONDS = 5.0
_LOCK_RETRY_SECONDS = 0.05
ENROLLMENT_FILE = "target-enrollment.json"


@contextlib.contextmanager
def state_root_lock(root: pathlib.Path) -> collections.abc.Generator[None]:
    """Hold the exclusive flock that serializes every writer of the state root.

    The root must be an existing private directory owned by this account.
    Raises FileNotFoundError when it is absent, ProtocolError when it is unsafe
    and TargetBusyError when another operation holds it for longer than 5s.
    """
    try:
        fd, _ = files.open_dir(root, no_follow=True)
    except OSError as error:
        if error.errno in {errno.ENOTDIR, errno.ELOOP}:
            raise errors.ProtocolError(
                f"state root is not a directory: {root}"
            ) from error
        raise
    try:
        files.require_private_dir(root, fd=fd)
        deadline = time.monotonic() + _LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as error:
                if error.errno not in {errno.EAGAIN, errno.EWOULDBLOCK}:
                    raise
                if time.monotonic() >= deadline:
                    raise errors.TargetBusyError(
                        "another dotfleet operation holds the account lock"
                    ) from error
                time.sleep(_LOCK_RETRY_SECONDS)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextlib.contextmanager
def lock_if_present(root: pathlib.Path) -> collections.abc.Generator[bool]:
    """Lock existing state. After an absent result, read no state without a lock."""
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(state_root_lock(root))
        except FileNotFoundError:
            yield False
        else:
            yield True


@contextlib.contextmanager
def account_lock(root: pathlib.Path) -> collections.abc.Generator[None]:
    """Require the account's existing state root and hold its lock."""
    with lock_if_present(root) as present:
        if not present:
            raise errors.TargetNotEnrolledError("target environment is not enrolled")
        yield


def verify_account(
    identity: contract.TargetIdentity, expected: contract.TargetIdentity
) -> None:
    if identity != expected:
        raise errors.TargetIdentityMismatchError(
            f"account identity {identity} does not match expected {expected}"
        )


def _source_file(source_id: contract.SourceId) -> str:
    return f"{contract.Digest.of_bytes(source_id.value.encode('utf-8'))}.json"


def ledger_path(root: pathlib.Path, source_id: contract.SourceId) -> pathlib.Path:
    return root / "sources" / _source_file(source_id)


def _records(root: pathlib.Path, directory: str, message: str) -> list[pathlib.Path]:
    """List the permanent records for account administration.

    atomic_write_json may also leave private temporary files. They never became
    records and this reader must neither parse nor clean them up.
    """
    sources = root / directory
    try:
        files.require_state_dir(root, sources)
    except FileNotFoundError:
        return []
    except (errors.ProtocolError, OSError) as error:
        raise errors.ProtocolError(f"{message} ({sources}): {error}") from error
    try:
        return sorted(
            entry
            for entry in sources.iterdir()
            if entry.name != ".DS_Store" and not files.is_temp_name(entry.name)
        )
    except OSError as error:
        raise errors.ProtocolError(f"{message} ({sources}): {error}") from error


# --- Enrollment ---------------------------------------------------------------


def read_enrollment(root: pathlib.Path) -> contract.TargetIdentity | None:
    """Only an account without source state can start a new enrollment."""
    try:
        files.require_private_dir(root)
        raw = files.read_json(root / ENROLLMENT_FILE)
    except FileNotFoundError:
        if any(
            _records(root, name, f"cannot inspect source state in {root}")
            for name in ("sources", "receipts")
        ):
            raise errors.ProtocolError(
                f"{ENROLLMENT_FILE} is missing in {root} while source history "
                "still exists. Restore the matching enrollment before proceeding."
            ) from None
        return None
    return parse_enrollment(raw)


def parse_enrollment(raw: object) -> contract.TargetIdentity:
    record = contract.require_object(
        raw, ENROLLMENT_FILE, required={"schema_version", "target_identity"}
    )
    contract.require_schema_version_1(record, ENROLLMENT_FILE)
    return contract.TargetIdentity.parse(
        record["target_identity"], f"{ENROLLMENT_FILE}.target_identity"
    )


def write_enrollment(root: pathlib.Path, identity: contract.TargetIdentity) -> None:
    files.require_private_dir(root)
    files.atomic_write_json(
        root,
        ENROLLMENT_FILE,
        {"schema_version": contract.SCHEMA_VERSION, "target_identity": str(identity)},
    )


def receipt_path(root: pathlib.Path, source_id: contract.SourceId) -> pathlib.Path:
    return root / "receipts" / _source_file(source_id)


def source_membership(
    root: pathlib.Path, enrollment: accounts.TargetEnrollment
) -> contract.SourceMembership:
    """A separate receipt distinguishes a missing ledger from first use."""
    path = receipt_path(root, enrollment.source_id)
    try:
        files.require_state_dir(root, path.parent)
        raw = files.read_json(path)
    except FileNotFoundError:
        return contract.SourceMembership.NEW_SOURCE
    enrollment.require_registration(raw, str(path))
    return contract.SourceMembership.ENROLLED


def accept_source(root: pathlib.Path, enrollment: accounts.TargetEnrollment) -> None:
    """Register after the first ledger commit."""
    if source_membership(root, enrollment) is contract.SourceMembership.ENROLLED:
        return
    path = receipt_path(root, enrollment.source_id)
    files.require_state_dir(root, path.parent, create=True)
    files.atomic_write_json(
        path.parent,
        path.name,
        enrollment.to_json(),
    )


def attach(location: accounts.AccountLocation) -> contract.TargetIdentity:
    """Concurrent controllers must learn the same identity on first contact."""
    root = location.state_root
    files.ensure_private_dir(root)
    with account_lock(root):
        identity = read_enrollment(root)
        if identity is None:
            identity = contract.TargetIdentity.generate()
            write_enrollment(root, identity)
        return identity


# --- Ledgers ------------------------------------------------------------------


def read_ledger(
    root: pathlib.Path,
    enrollment: accounts.TargetEnrollment,
    membership: contract.SourceMembership,
) -> claims.Ledger | None:
    """A first ledger write can survive an interruption before registration."""
    path = ledger_path(root, enrollment.source_id)
    try:
        files.require_state_dir(root, path.parent)
        raw = files.read_json(path)
    except FileNotFoundError:
        if membership is contract.SourceMembership.ENROLLED:
            raise errors.ProtocolError(
                f"ownership ledger is missing for accepted source "
                f"{enrollment.source_id.value!r} ({path}). Restore it before deploying."
            ) from None
        return None
    return claims.Ledger.parse(raw, str(path), enrollment=enrollment)


def write_ledger(root: pathlib.Path, ledger: claims.Ledger) -> None:
    path = ledger_path(root, ledger.enrollment.source_id)
    files.require_state_dir(root, path.parent, create=True)
    files.atomic_write_json(path.parent, path.name, ledger.to_json())


def source_inventory(
    root: pathlib.Path, identity: contract.TargetIdentity
) -> tuple[list[str], str | None]:
    """Report intact registrations even if another source's records are damaged."""
    problem = "cannot list source records"
    try:
        receipts = {path.name for path in _records(root, "receipts", problem)}
        ledgers = {path.name for path in _records(root, "sources", problem)}
    except errors.ProtocolError as error:
        return [], str(error)
    accepted: list[str] = []
    problems: list[str] = []
    for name in sorted(receipts | ledgers):
        path = root / ("receipts" if name in receipts else "sources") / name
        try:
            obj = contract.require_object(files.read_json(path), str(path))
            source = contract.SourceId.parse(obj.get("source_id"), f"{path}.source_id")
            if _source_file(source) != name:
                raise errors.ProtocolError(
                    f"source {source} has the wrong filename at {path}"
                )
            enrollment = accounts.TargetEnrollment(source, identity)
            if name not in receipts:
                raise errors.ProtocolError(
                    f"source {source} has a ledger but no receipt. Review its plan "
                    "before deploying to finish registration."
                )
            enrollment.require_registration(obj, str(path))
            read_ledger(root, enrollment, contract.SourceMembership.ENROLLED)
            accepted.append(str(source))
        except (errors.ProtocolError, OSError) as error:
            problems.append(str(error))
    return sorted(accepted), " ".join(problems) or None
