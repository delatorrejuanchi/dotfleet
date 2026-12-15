"""Distinguish path aliases and recognize recorded objects across invocations."""

from __future__ import annotations

import ctypes
import dataclasses
import errno
import os
import pathlib
import struct
import sys
import typing

from dotfleet import contract


@dataclasses.dataclass(frozen=True, slots=True)
class Inode:
    """Two names for the same object on the live filesystem share this pair."""

    dev: int
    ino: int

    @classmethod
    def of(cls, st: os.stat_result) -> typing.Self:
        return cls(st.st_dev, st.st_ino)


@dataclasses.dataclass(frozen=True, slots=True)
class FileIdentity:
    """Evidence for recognizing an object again after closing its descriptor."""

    inode: Inode
    handle_digest: contract.Digest | None

    def matches(
        self, current: FileIdentity, *, path: pathlib.Path | None = None
    ) -> bool:
        """Verify at least the evidence recorded for this object."""
        if self.inode != current.inode:
            return False
        if self.handle_digest is None:
            return True
        if current.handle_digest is None:
            where = "" if path is None else f" at {str(path)!r}"
            raise OSError(
                errno.ESTALE,
                f"cannot verify a recorded file identity{where}. Retry with the "
                "original filesystem and permissions",
            )
        return self.handle_digest == current.handle_digest

    def to_json(self) -> list[int | str | None]:
        return [
            self.inode.dev,
            self.inode.ino,
            self.handle_digest.value if self.handle_digest else None,
        ]


# Linux name_to_handle_at returns an opaque filesystem ID including the
# allocation generation on ext4. A freed inode number can be reused at once.
# Ask for identity only, including on OverlayFS. Never reopen by handle.
_PATH_ONLY: int | None = getattr(os, "O_PATH", None)
_AT_EMPTY_PATH = 0x1000
_AT_HANDLE_FID = 0x200
_MAX_HANDLE_SZ = 128
_name_to_handle_at = (
    getattr(ctypes.CDLL(None, use_errno=True), "name_to_handle_at", None)
    if sys.platform == "linux" and _PATH_ONLY is not None
    else None
)
if _name_to_handle_at is not None:
    _name_to_handle_at.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_int,
    )
    _name_to_handle_at.restype = ctypes.c_int


def _handle_digest(fd: int) -> contract.Digest | None:
    if _name_to_handle_at is None:
        return None
    # Linux struct file_handle is a byte count, a type and opaque bytes.
    # Include the type in the digest. The mount ID can change across remounts.
    payload = ctypes.create_string_buffer(8 + _MAX_HANDLE_SZ)
    mount = ctypes.c_int()
    for flags in (_AT_EMPTY_PATH | _AT_HANDLE_FID, _AT_EMPTY_PATH):
        struct.pack_into("=I", payload, 0, _MAX_HANDLE_SZ)
        if _name_to_handle_at(fd, b"", payload, ctypes.byref(mount), flags) == 0:
            (size,) = struct.unpack_from("=I", payload)
            return contract.Digest.of_bytes(payload.raw[4 : 8 + size])
        err = ctypes.get_errno()
        if err == errno.EINVAL and flags & _AT_HANDLE_FID:
            # Before Linux 6.5 only exportable file handles are available.
            continue
        if err in {
            errno.ENOSYS,
            errno.EOPNOTSUPP,
            errno.EPERM,
            errno.EACCES,
            errno.EOVERFLOW,
            errno.EINVAL,
        }:
            return None
        raise OSError(err, os.strerror(err))
    return None


def of_fd(fd: int, st: os.stat_result | None = None) -> FileIdentity:
    return FileIdentity(
        Inode.of(st if st is not None else os.fstat(fd)), _handle_digest(fd)
    )


def of_entry(
    st: os.stat_result, name: str | pathlib.Path, *, dir_fd: int | None = None
) -> FileIdentity:
    """Identify the directory entry itself, including links and unreadable files."""
    key = Inode.of(st)
    if _name_to_handle_at is None or _PATH_ONLY is None:
        return FileIdentity(key, None)
    fd = os.open(name, _PATH_ONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
    try:
        current = of_fd(fd)
        if current.inode != key:
            raise OSError(errno.ESTALE, "entry changed during inspection", name)
        return current
    finally:
        os.close(fd)
