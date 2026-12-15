"""Verified directory descriptors, atomic installs and durable state."""

from __future__ import annotations

import collections.abc
import contextlib
import ctypes
import errno
import json
import os
import pathlib
import platform
import re
import secrets
import shlex
import stat

from dotfleet import contract
from dotfleet.contract import filesystem

from . import errors, identity

NO_FOLLOW: int = getattr(os, "O_NOFOLLOW", 0)
CLOEXEC: int = getattr(os, "O_CLOEXEC", 0)
DIRECTORY: int = getattr(os, "O_DIRECTORY", 0)
NONBLOCK: int = getattr(os, "O_NONBLOCK", 0)
_TRAVERSE_ONLY: int | None = getattr(os, "O_SEARCH", getattr(os, "O_PATH", None))
_UNSUPPORTED_SYNC_ERRNOS = frozenset(
    {errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EROFS}
)
_UNSUPPORTED_RENAME_ERRNOS = frozenset(
    {errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP}
)
_UNAVAILABLE_DIR_ERRNOS = frozenset(
    {errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EACCES, errno.EPERM, errno.EROFS}
)
_RENAME_EXCLUSIVE_FLAG = {"darwin": 0x4, "linux": 0x1}  # RENAME_EXCL / NOREPLACE
_READ_FLAGS = os.O_RDONLY | NO_FOLLOW | NONBLOCK | CLOEXEC

# --- Durability ---------------------------------------------------------------


def sync_fd(fd: int, *, is_dir: bool = False) -> None:
    """Flush a file or directory descriptor, propagating real I/O errors."""
    try:
        os.fsync(fd)
    except OSError as error:
        if is_dir and error.errno in _UNSUPPORTED_SYNC_ERRNOS:
            return
        raise


def sync_directory(path: pathlib.Path) -> None:
    fd = os.open(path, os.O_RDONLY | CLOEXEC)
    try:
        sync_fd(fd, is_dir=True)
    finally:
        os.close(fd)


# --- Atomic renames -----------------------------------------------------------


def rename_exclusive(src_fd: int, src_name: str, dst_fd: int, dst_name: str) -> bool:
    """Create exclusively with renameatx_np or renameat2 if available."""
    system = platform.system().lower()
    if system not in _RENAME_EXCLUSIVE_FLAG:
        return False
    library = ctypes.CDLL(None, use_errno=True)
    try:
        rename = library.renameatx_np if system == "darwin" else library.renameat2
    except AttributeError:
        return False
    rename.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    )
    rename.restype = ctypes.c_int
    if rename(
        src_fd,
        os.fsencode(src_name),
        dst_fd,
        os.fsencode(dst_name),
        _RENAME_EXCLUSIVE_FLAG[system],
    ):
        err = ctypes.get_errno()
        if err == errno.EEXIST:
            raise FileExistsError(err, os.strerror(err), dst_name)
        if err == errno.ENOENT:
            raise FileNotFoundError(err, os.strerror(err), dst_name)
        if err in _UNSUPPORTED_RENAME_ERRNOS:
            return False
        raise OSError(err, os.strerror(err), dst_name)
    return True


def stat_signature(st: os.stat_result) -> tuple[int, int, int, int, int, int, int]:
    return (
        st.st_dev,
        st.st_ino,
        st.st_nlink,
        st.st_mode,
        st.st_size,
        st.st_mtime_ns,
        st.st_ctime_ns,
    )


# --- Verified directory descriptors -------------------------------------------


def directory_identity(path: pathlib.Path) -> identity.FileIdentity:
    fd, _ = open_dir(path, traverse_only=True)
    try:
        return identity.of_fd(fd)
    finally:
        os.close(fd)


def open_dir(
    path: str | pathlib.Path,
    *,
    dir_fd: int | None = None,
    no_follow: bool = False,
    traverse_only: bool = False,
) -> tuple[int, bool]:
    """Open a directory. Traverse-only access permits O_SEARCH/O_PATH on EACCES.

    Return `(fd, can_sync)` with False for traverse-only descriptors.
    """
    flags = DIRECTORY | CLOEXEC | (NO_FOLLOW if no_follow else 0)
    try:
        return os.open(path, os.O_RDONLY | flags, dir_fd=dir_fd), True
    except PermissionError:
        if not traverse_only or _TRAVERSE_ONLY is None:
            raise
        return os.open(path, _TRAVERSE_ONLY | flags, dir_fd=dir_fd), False


def _parent_changed(
    destination: filesystem.DestinationPath,
) -> errors.ApplyRejectedError:
    return errors.ApplyRejectedError(
        f"parent directory changed at {destination.value!r}. Preview a fresh plan"
    )


def discard_empty_child(dir_fd: int, name: str, created: os.stat_result) -> None:
    """Remove the original reservation only if still empty."""
    with contextlib.suppress(FileNotFoundError):
        if os.path.samestat(created, os.lstat(name, dir_fd=dir_fd)):
            os.rmdir(name, dir_fd=dir_fd)


def create_child_dir(dir_fd: int, name: str) -> int:
    """Clear group and other access bits while preserving group inheritance."""
    os.mkdir(name, 0o700, dir_fd=dir_fd)
    created = os.lstat(name, dir_fd=dir_fd)
    if not stat.S_ISDIR(created.st_mode) or created.st_uid != os.geteuid():
        raise FileExistsError(errno.EEXIST, "directory changed during creation", name)
    # Clearing inherited setgid would create files in the caller's group.
    # Reapplying it can also clear it when the caller is outside that group.
    mode = 0o700 | (created.st_mode & stat.S_ISGID)
    try:
        if not created.st_mode & stat.S_IRUSR:
            # A traverse-only descriptor cannot be synced or portably chmodded.
            try:
                os.chmod(name, mode, dir_fd=dir_fd, follow_symlinks=False)
            except (NotImplementedError, ValueError) as error:
                raise PermissionError(
                    errno.EACCES,
                    f"umask removed owner read permission on {name!r}. Retry "
                    "with umask 077",
                ) from error
        fd = open_child_dir(dir_fd, name)
        try:
            opened = os.fstat(fd)
            if not os.path.samestat(created, opened):
                raise FileExistsError(
                    errno.EEXIST, "directory changed during creation", name
                )
            if stat.S_IMODE(opened.st_mode) != mode:
                os.fchmod(fd, mode)
                if stat.S_IMODE(os.fstat(fd).st_mode) != mode:
                    raise PermissionError(
                        errno.EPERM,
                        "cannot preserve directory mode. Retry with umask 077",
                        name,
                    )
        except BaseException:
            os.close(fd)
            raise
        return fd
    except BaseException:
        # No caller has received the descriptor to record this directory yet.
        with contextlib.suppress(OSError):
            discard_empty_child(dir_fd, name, created)
        raise


@contextlib.contextmanager
def open_parent(
    home: pathlib.Path,
    destination: filesystem.DestinationPath,
    directories: dict[pathlib.Path, identity.FileIdentity],
    links: collections.abc.Set[pathlib.Path],
    *,
    create_missing: bool,
) -> collections.abc.Generator[int]:
    """Use only inspected parents or directories created through their descriptors.

    The final parent stays open until the mutation is complete. Remember new
    parents so the next sibling operation verifies them too.
    """
    parts = destination.path.parts[:-1]
    current = home
    fd, can_sync = open_dir(current, no_follow=True, traverse_only=bool(parts))
    try:
        if not directories[home].matches(identity.of_fd(fd)):
            raise _parent_changed(destination)
        for index, part in enumerate(parts):
            current = current / part
            expected = directories.get(current)
            intermediate = index < len(parts) - 1
            try:
                next_fd, readable = open_dir(
                    part,
                    dir_fd=fd,
                    no_follow=current not in links,
                    traverse_only=intermediate,
                )
            except FileNotFoundError as error:
                if expected is not None or not create_missing:
                    raise _parent_changed(destination) from error
                if not can_sync:
                    raise errors.ApplyRejectedError(
                        f"cannot create parent directory for {destination.value!r}. "
                        "Its parent is not readable for sync"
                    ) from error
                next_fd = create_child_dir(fd, part)
                try:
                    sync_fd(fd, is_dir=True)
                except BaseException:
                    os.close(next_fd)
                    raise
                readable = True
            except OSError as error:
                if error.errno in _UNAVAILABLE_DIR_ERRNOS:
                    raise _parent_changed(destination) from error
                raise
            os.close(fd)
            fd, can_sync = next_fd, readable
            actual = identity.of_fd(fd)
            if expected is None:
                directories[current] = actual
            elif not expected.matches(actual):
                raise _parent_changed(destination)
        yield fd
    finally:
        os.close(fd)


def read_fd(fd: int) -> bytes:
    chunks: list[bytes] = []
    while chunk := os.read(fd, 1024 * 1024):
        chunks.append(chunk)
    return b"".join(chunks)


def write_fd(fd: int, content: bytes) -> None:
    view = memoryview(content)
    while view:
        view = view[os.write(fd, view) :]


def open_leaf(dir_fd: int, leaf: str) -> int:
    return os.open(leaf, _READ_FLAGS, dir_fd=dir_fd)


def open_child_dir(dir_fd: int, name: str) -> int:
    return os.open(name, os.O_RDONLY | DIRECTORY | NO_FOLLOW | CLOEXEC, dir_fd=dir_fd)


# --- Private state files ------------------------------------------------------


def is_temp_name(name: str) -> bool:
    return re.fullmatch(r"\.dotfleet-tmp-[0-9a-f]{16}", name) is not None


def new_temp_name() -> str:
    return f".dotfleet-tmp-{secrets.token_hex(8)}"


def _unsafe_mode(path: pathlib.Path, mode: int, wanted: int) -> errors.ProtocolError:
    return errors.ProtocolError(
        f"{path} has unsafe permissions ({mode:04o}). Review ownership and run "
        f"chmod {wanted:04o} {shlex.quote(str(path))}"
    )


def require_private_dir(path: pathlib.Path, *, fd: int | None = None) -> os.stat_result:
    """Check the state directory's type, owner and Unix permission bits."""
    st = path.lstat() if fd is None else os.fstat(fd)
    if stat.S_ISLNK(st.st_mode):
        raise errors.ProtocolError(
            f"state directory {path} is a symbolic link. Restore it in place."
        )
    if not stat.S_ISDIR(st.st_mode):
        raise errors.ProtocolError(f"state directory path is not a directory: {path}")
    if st.st_uid != os.geteuid():
        raise errors.ProtocolError(
            f"state directory is not owned by this account: {path}"
        )
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o077:
        raise _unsafe_mode(path, mode, 0o700)
    return st


def _create_private_dir(directory: pathlib.Path) -> None:
    parent, _ = open_dir(directory.parent)
    try:
        child = create_child_dir(parent, directory.name)
        try:
            require_private_dir(directory, fd=child)
        finally:
            os.close(child)
        sync_fd(parent, is_dir=True)
    finally:
        os.close(parent)


def ensure_private_dir(path: pathlib.Path) -> None:
    """Create a private state root if absent and keep it even after failure.

    Another writer can already be waiting to lock the directory inode.
    Removing it could let two writers lock different directories.
    Existing ancestors above the root belong to the user and may be links.
    Newly created ones can also be managed destination parents.
    """
    try:
        require_private_dir(path)
        return
    except FileNotFoundError:
        pass
    missing: list[pathlib.Path] = []
    for ancestor in path.parents:
        try:
            ancestor.lstat()
        except FileNotFoundError:
            missing.append(ancestor)
        else:
            break
    for directory in reversed(missing):
        try:
            _create_private_dir(directory)
        except FileExistsError:
            if not directory.is_dir():
                raise
    try:
        _create_private_dir(path)
    except FileExistsError:
        require_private_dir(path)


def require_state_dir(
    root: pathlib.Path, directory: pathlib.Path, *, create: bool = False
) -> None:
    """Verify the private path. Only writes may create missing children."""
    require_private_dir(root)
    current = root
    for part in directory.relative_to(root).parts:
        current = current / part
        try:
            require_private_dir(current)
        except FileNotFoundError:
            if not create:
                raise
            _create_private_dir(current)


def atomic_write_bytes(
    directory: pathlib.Path,
    name: str,
    content: bytes,
) -> None:
    """Replace a private state file through a sibling in the same directory."""
    temp = directory / new_temp_name()
    fd = os.open(
        temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NO_FOLLOW | CLOEXEC, 0o600
    )
    try:
        try:
            os.fchmod(fd, 0o600)
            write_fd(fd, content)
            sync_fd(fd)
        finally:
            os.close(fd)
        temp.replace(directory / name)
    except BaseException:
        with contextlib.suppress(OSError):
            temp.unlink()
        raise
    sync_directory(directory)


def atomic_write_json(
    directory: pathlib.Path,
    name: str,
    value: object,
) -> None:
    """Durably replace `directory/name` with canonical JSON (0600)."""
    encoded = (contract.canonical_json(value) + "\n").encode("utf-8")
    atomic_write_bytes(directory, name, encoded)


def read_private_bytes(path: pathlib.Path) -> bytes:
    """Read an owned private regular state file without following symlinks.

    Raises FileNotFoundError when absent and ProtocolError when unsafe.
    """
    try:
        fd = os.open(path, _READ_FLAGS)
    except FileNotFoundError:
        raise
    except OSError as error:
        raise errors.ProtocolError(
            f"cannot read state file {path}: {error.strerror}"
        ) from error
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise errors.ProtocolError(f"state file must be a regular file: {path}")
        if st.st_uid != os.geteuid():
            raise errors.ProtocolError(f"state file has unsafe ownership: {path}")
        mode = stat.S_IMODE(st.st_mode)
        if mode & 0o077:
            raise _unsafe_mode(path, mode, 0o600)
        return read_fd(fd)
    finally:
        os.close(fd)


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate field in stored record")
    return obj


def read_json(path: pathlib.Path) -> object:
    """Read private JSON or raise FileNotFoundError when absent."""
    raw = read_private_bytes(path)
    try:
        return json.loads(raw, object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError) as error:
        raise errors.ProtocolError(f"{path} contains invalid JSON: {error}") from error
