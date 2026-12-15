"""How the account looks: platform, ancestor walks, observations and layout."""

from __future__ import annotations

import collections.abc
import contextlib
import dataclasses
import errno
import os
import pathlib
import platform
import stat

from dotfleet import contract
from dotfleet.contract import accounts, filesystem

from . import errors, files, identity

_ANCESTOR_ERRORS = {
    errno.ENOENT: "broken symbolic link",
    errno.ELOOP: "symbolic-link loop",
    errno.EACCES: "permission denied",
    errno.ENAMETOOLONG: "name too long",
    errno.ENOTDIR: "not a directory",
}

type PhysicalKey = tuple[identity.Inode, str]
"""Identity of the deepest existing directory and the path below it."""


def operating_system() -> accounts.OperatingSystem:
    """Report the operating system only on supported platforms."""
    system = platform.system().lower()
    try:
        operating_system = accounts.OperatingSystem(system)
    except ValueError as error:
        raise errors.TargetObservationUnsupportedError(
            f"unsupported operating system: {system}"
        ) from error
    machine = platform.machine().lower()
    if machine not in {"arm64", "aarch64", "x86_64", "amd64"}:
        raise errors.TargetObservationUnsupportedError(
            f"unsupported architecture: {machine}"
        )
    return operating_system


# --- Ancestor walk ------------------------------------------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class PhysicalPath:
    """An entry and every entry whose replacement could redirect it."""

    entry: PhysicalKey
    ancestors: tuple[PhysicalKey, ...]
    missing_parents: tuple[str, ...] = ()
    """Lexical parent names to create, relative to the start of the walk."""

    def overlaps(self, other: PhysicalPath) -> bool:
        return (
            self.entry == other.entry
            or self.entry in other.ancestors
            or other.entry in self.ancestors
        )

    def traverses(self, directory: identity.Inode) -> bool:
        return self.entry[0] == directory or any(
            parent == directory for parent, _ in self.ancestors
        )


def _entry(parent: os.stat_result, name: str) -> PhysicalKey:
    # Name equivalence depends on the volume, even within one account.
    return identity.Inode.of(parent), filesystem.path_collision_key(name)


@dataclasses.dataclass(slots=True)
class LayoutGuard:
    """Remember directories and traversed links for one inspection and apply."""

    directories: dict[pathlib.Path, identity.FileIdentity] = dataclasses.field(
        default_factory=dict
    )
    _links: dict[pathlib.Path, pathlib.Path] = dataclasses.field(default_factory=dict)
    _links_fixed: bool = dataclasses.field(default=False, init=False)

    def directory(self, path: pathlib.Path, st: os.stat_result) -> None:
        if path not in self.directories:
            self.directories[path] = identity.of_entry(st, path)

    def link(self, path: pathlib.Path, target: pathlib.Path) -> None:
        # First use can create state parents between walks, never links.
        if self._links_fixed and path not in self._links:
            raise errors.fresh_plan(
                "new parent directory link appeared after inspection"
            )
        if path not in self._links:
            self._links[path] = target
            self.directories[path] = files.directory_identity(path)

    @property
    def digest(self) -> contract.Digest:
        """Bind this plan to its route through the filesystem, including links."""
        return contract.Digest.of_json(
            {
                "directories": {
                    os.fsencode(path).hex(): value.to_json()
                    for path, value in self.directories.items()
                },
                "links": {
                    os.fsencode(path).hex(): os.fsencode(target).hex()
                    for path, target in self._links.items()
                },
            }
        )

    def verify(self, expected: contract.Digest) -> None:
        if self.digest != expected:
            raise errors.fresh_plan("parent directory or link changed since inspection")
        self._links_fixed = True

    def open_parent(
        self, home: pathlib.Path, expected: filesystem.ObservedResource
    ) -> contextlib.AbstractContextManager[int]:
        return files.open_parent(
            home,
            expected.destination,
            self.directories,
            self._links.keys(),
            create_missing=isinstance(expected.content, filesystem.MissingContent),
        )

    def links_intact(self) -> bool:
        """A link can gain a new dependency without changing its resolved inode."""
        try:
            return all(
                path.readlink() == expected for path, expected in self._links.items()
            )
        except OSError as error:
            if error.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EINVAL}:
                return False
            raise

    def intact(self) -> bool:
        if not self.links_intact():
            return False
        try:
            for path, expected in self.directories.items():
                if path in self._links:
                    actual = files.directory_identity(path)
                else:
                    st = path.lstat()
                    if not stat.S_ISDIR(st.st_mode):
                        return False
                    actual = identity.of_entry(st, path)
                if not expected.matches(actual, path=path):
                    return False
        except OSError as error:
            if error.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EINVAL}:
                return False
            raise
        return True


@dataclasses.dataclass(slots=True)
class Layout:
    """Directory entries and aliases inspected together on one account."""

    guard: LayoutGuard | None = None
    paths: dict[filesystem.DestinationPath, PhysicalPath] = dataclasses.field(
        default_factory=dict
    )

    def _directory(
        self, path: pathlib.Path, st: os.stat_result, steps: list[PhysicalKey]
    ) -> os.stat_result:
        if stat.S_ISDIR(st.st_mode):
            if self.guard is not None:
                self.guard.directory(path, st)
            return st
        if not stat.S_ISLNK(st.st_mode):
            raise NotADirectoryError(errno.ENOTDIR, "not a directory")

        # Stat first so the kernel rejects loops and excessive link depth.
        reached = path.stat()
        if not stat.S_ISDIR(reached.st_mode):
            raise NotADirectoryError(errno.ENOTDIR, "not a directory")
        target = path.readlink()
        if self.guard is not None:
            self.guard.link(path, target)
        current = path.parent
        for part in target.parts:
            if part in (target.anchor, ".."):
                current /= part
                continue
            steps.append(_entry(current.stat(), part))
            current /= part
            self._directory(current, current.lstat(), steps)
        return reached

    def _walk(
        self, base: pathlib.Path, path: pathlib.PurePath, parts: tuple[str, ...]
    ) -> tuple[os.stat_result, list[PhysicalKey], int]:
        """Walk directory entries until the first missing component."""
        current, current_stat = base, base.stat()
        steps: list[PhysicalKey] = []
        for index, part in enumerate(parts):
            current /= part
            try:
                try:
                    step_stat = current.lstat()
                except FileNotFoundError:
                    return current_stat, steps, index
                steps.append(_entry(current_stat, part))
                current_stat = self._directory(current, step_stat, steps)
            except OSError as error:
                reason = _ANCESTOR_ERRORS.get(error.errno or 0)
                if reason is None:
                    raise
                prefix = "/".join(parts[: index + 1])
                raise errors.TargetObservationUnsupportedError(
                    f"{reason} at ancestor {prefix!r} of {path.as_posix()!r}"
                ) from error
        return current_stat, steps, len(parts)

    def home_entries(self, location: accounts.AccountLocation) -> list[PhysicalKey]:
        access = location.home_access
        path = access.relative_to(access.anchor)
        st, steps, count = self._walk(pathlib.Path(access.anchor), path, path.parts)
        if count != len(path.parts) or not os.path.samestat(st, location.home.stat()):
            raise errors.TargetObservationUnsupportedError(
                "the path to the account home changed. Verify it and retry"
            )
        return steps

    def physical_path(self, base: pathlib.Path, path: pathlib.PurePath) -> PhysicalPath:
        """Walk directories only. The final entry is never dereferenced."""
        parts = path.parts
        parent, steps, found = self._walk(base, path, parts[:-1])
        missing = range(found + 1, len(parts))
        steps.extend(_entry(parent, "/".join(parts[found:depth])) for depth in missing)
        return PhysicalPath(
            _entry(parent, "/".join(parts[found:])),
            tuple(steps),
            tuple("/".join(parts[:depth]) for depth in missing),
        )


# --- Observation --------------------------------------------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class Observed:
    observation: filesystem.ObservedResource
    parent: identity.FileIdentity | None
    """Present for a stable observation through an existing directory."""


def _changed_while_reading(
    destination: filesystem.DestinationPath,
) -> errors.ApplyRejectedError:
    return errors.ApplyRejectedError(
        f"precondition changed while reading {destination.value!r}. "
        "Preview a fresh plan"
    )


def _unsupported_leaf(st: os.stat_result) -> filesystem.UnsupportedContent:
    mode = st.st_mode
    if stat.S_ISFIFO(mode):
        kind = filesystem.UnsupportedPathKind.FIFO
    elif stat.S_ISSOCK(mode):
        kind = filesystem.UnsupportedPathKind.SOCKET
    elif stat.S_ISCHR(mode):
        kind = filesystem.UnsupportedPathKind.CHARACTER_DEVICE
    elif stat.S_ISBLK(mode):
        kind = filesystem.UnsupportedPathKind.BLOCK_DEVICE
    else:
        kind = filesystem.UnsupportedPathKind.SPECIAL
    return filesystem.UnsupportedContent(kind)


def observe(
    home: pathlib.Path, destination: filesystem.DestinationPath, *, stable: bool = False
) -> Observed:
    """Observe one destination through its verified parent without following it.

    With `stable`, the leaf must not change while it is read (ApplyRejectedError),
    so preconditions and their stats describe one object.
    """
    missing_parents = Layout().physical_path(home, destination.path).missing_parents
    parent_path = (home / destination.value).parent
    closest = (home / missing_parents[0]).parent if missing_parents else parent_path
    # New directories require a readable parent descriptor for sync too.
    access = os.W_OK | os.X_OK | (os.R_OK if missing_parents else 0)
    writable = os.access(closest, access)
    missing = filesystem.ObservedResource(
        destination, filesystem.MissingContent(), parent_writable=writable
    )
    # Check the full parent path even when a directory is missing.
    # The writer can create it one component at a time, but the guard
    # must still be able to recheck the entire path after the write.
    try:
        parent_fd, _ = files.open_dir(parent_path)
    except FileNotFoundError:
        return Observed(missing, None)
    except OSError as error:
        raise errors.TargetObservationUnsupportedError(
            f"cannot inspect the parent of {destination.value!r}: {error.strerror}"
        ) from error
    try:
        parent = identity.of_fd(parent_fd) if stable else None
        try:
            st = os.lstat(destination.leaf, dir_fd=parent_fd)
        except FileNotFoundError:
            return Observed(missing, parent)
        except OSError as error:
            raise errors.TargetObservationUnsupportedError(
                f"cannot inspect {destination.value!r}: {error.strerror}"
            ) from error
        content, leaf_stat = _read_leaf(parent_fd, destination, st, stable=stable)
        mode = (
            filesystem.ObservedMode.of(leaf_stat)
            if isinstance(content, filesystem.DirectoryContent | filesystem.FileContent)
            else None
        )
        return Observed(
            filesystem.ObservedResource(destination, content, mode, writable), parent
        )
    finally:
        os.close(parent_fd)


def _read_leaf(
    parent_fd: int,
    destination: filesystem.DestinationPath,
    st: os.stat_result,
    *,
    stable: bool,
) -> tuple[filesystem.ContentSnapshot, os.stat_result]:
    leaf = destination.leaf
    if st.st_nlink > 1 and (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)):
        return filesystem.UnsupportedContent(
            filesystem.UnsupportedPathKind.MULTIPLE_LINKS
        ), st
    if stat.S_ISLNK(st.st_mode):
        try:
            raw_target = os.readlink(os.fsencode(leaf), dir_fd=parent_fd)
        except OSError as error:
            if stable and error.errno in {errno.ENOENT, errno.EINVAL}:
                raise _changed_while_reading(destination) from error
            raise errors.TargetObservationUnsupportedError(
                f"cannot read symbolic link {destination.value!r}: {error.strerror}"
            ) from error
        if stable:
            try:
                after = os.lstat(leaf, dir_fd=parent_fd)
            except FileNotFoundError as error:
                raise _changed_while_reading(destination) from error
            if files.stat_signature(after) != files.stat_signature(st):
                raise _changed_while_reading(destination)
        try:
            target = filesystem.RelativeLinkTarget(raw_target.decode("utf-8"))
            target.require_within_home(destination)
        except UnicodeDecodeError:
            return (
                filesystem.UnsupportedContent(
                    filesystem.UnsupportedPathKind.NON_UTF8_SYMBOLIC_LINK
                ),
                st,
            )
        except ValueError:
            return (
                filesystem.UnsupportedContent(
                    filesystem.UnsupportedPathKind.EXTERNAL_SYMBOLIC_LINK
                ),
                st,
            )
        return filesystem.SymbolicLinkContent(target), st
    if stat.S_ISDIR(st.st_mode):
        return filesystem.DirectoryContent(), st
    if not stat.S_ISREG(st.st_mode):
        return _unsupported_leaf(st), st
    try:
        fd = files.open_leaf(parent_fd, leaf)
    except PermissionError as error:
        mode = stat.S_IMODE(st.st_mode)
        raise errors.TargetObservationUnsupportedError(
            f"cannot read {destination.value!r} (mode {mode:04o}): permission denied"
        ) from error
    except OSError as error:
        if stable and error.errno in {errno.ENOENT, errno.ELOOP, errno.EISDIR}:
            raise _changed_while_reading(destination) from error
        raise errors.TargetObservationUnsupportedError(
            f"cannot open {destination.value!r}: {error.strerror}"
        ) from error
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            if stable:
                raise _changed_while_reading(destination)
            raise errors.TargetObservationUnsupportedError(
                f"destination changed during inspection: {destination.value!r}"
            )
        if before.st_nlink > 1:
            return filesystem.UnsupportedContent(
                filesystem.UnsupportedPathKind.MULTIPLE_LINKS
            ), before
        data = files.read_fd(fd)
        if stable:
            after = os.fstat(fd)
            try:
                linked = os.lstat(leaf, dir_fd=parent_fd)
            except FileNotFoundError as error:
                raise _changed_while_reading(destination) from error
            if files.stat_signature(after) != files.stat_signature(
                before
            ) or files.stat_signature(linked) != files.stat_signature(before):
                raise _changed_while_reading(destination)
    finally:
        os.close(fd)
    return filesystem.FileContent(data), before


def verify_leaf(
    parent: int,
    expected: filesystem.ObservedResource,
    *,
    fd: int | None = None,
) -> None:
    """Check the actual content again immediately before changing a leaf.

    A same-size edit may leave timestamps unchanged. For permission changes
    also check that the open descriptor still refers to this single name.
    """
    destination = expected.destination
    try:
        before = os.lstat(destination.leaf, dir_fd=parent)
    except FileNotFoundError as error:
        raise errors.fresh_plan(
            f"destination disappeared at {destination.value!r}"
        ) from error
    current, linked = _read_leaf(parent, destination, before, stable=True)
    if (
        current != expected.content
        or (
            expected.mode is not None
            and filesystem.ObservedMode.of(linked) != expected.mode
        )
        or (
            fd is not None
            and files.stat_signature(os.fstat(fd)) != files.stat_signature(linked)
        )
    ):
        raise errors.fresh_plan(f"precondition changed at {destination.value!r}")


# --- Layout: state-root overlap and physical aliasing --------------------------


def _portable_overlap(first: pathlib.Path, second: pathlib.Path) -> bool:
    """Compare lexical or parent-resolved entries under portable name folding."""
    return all(
        filesystem.path_collision_key(left) == filesystem.path_collision_key(right)
        for left, right in zip(first.parts, second.parts, strict=False)
    )


def check_layout(
    account: accounts.AccountLocation,
    destinations: collections.abc.Iterable[filesystem.DestinationPath],
    *,
    guard: LayoutGuard | None = None,
) -> Layout:
    """Require independent destination entries outside private state.

    Callers pass every desired and owned destination. A link is managed as a
    directory entry. Its target only matters if a path traverses the link.
    """
    requested = list(destinations)
    try:
        filesystem.require_distinct_destinations(requested)
    except ValueError as error:
        raise errors.TargetObservationUnsupportedError(str(error)) from error

    root, home = account.state_root, account.home
    layout = Layout(guard)
    access = layout.home_entries(account)
    if guard is not None:
        guard.directory(home, home.stat())
    state_path = layout.physical_path(
        pathlib.Path(root.anchor), root.relative_to(root.anchor)
    )
    resolved_root = root.parent.resolve() / root.name
    try:
        state = root.lstat()
        root_inode = identity.Inode.of(state)
        if guard is not None:
            guard.directory(root, state)
    except FileNotFoundError:
        root_inode = None

    owners: dict[PhysicalKey, filesystem.DestinationPath] = {}
    for destination in requested:
        location = home / destination.value
        path = layout.physical_path(home, destination.path)
        if path.entry in access:
            raise errors.TargetObservationUnsupportedError(
                f"destination {destination.value!r} is used to reach the account home"
            )
        if (
            path.overlaps(state_path)
            or (root_inode is not None and path.traverses(root_inode))
            or _portable_overlap(location, root)
            or _portable_overlap(
                location.parent.resolve() / location.name, resolved_root
            )
        ):
            raise errors.TargetObservationUnsupportedError(
                f"destination {destination.value!r} overlaps the target state directory"
            )
        if previous := owners.get(path.entry):
            raise errors.TargetObservationUnsupportedError(
                f"managed destinations resolve to the same path: "
                f"{previous.value!r} and {destination.value!r}"
            )
        layout.paths[destination] = path
        owners[path.entry] = destination

    for destination, path in layout.paths.items():
        for key in path.ancestors:
            if owner := owners.get(key):
                raise errors.TargetObservationUnsupportedError(
                    f"destination {destination.value!r} traverses managed "
                    f"destination {owner.value!r}"
                )
    return layout
