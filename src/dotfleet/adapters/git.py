"""Inspect Git checkouts and read selected files from commits or the worktree."""

import collections.abc
import dataclasses
import enum
import io
import itertools
import os
import pathlib
import stat
import subprocess
import types

from dotfleet.domain import base


class GitBlobMode(enum.StrEnum):
    REGULAR = "100644"
    EXECUTABLE = "100755"
    SYMBOLIC_LINK = "120000"


@dataclasses.dataclass(frozen=True, slots=True)
class GitBlob:
    path: str
    mode: GitBlobMode
    content: bytes


@dataclasses.dataclass(frozen=True, slots=True)
class BlobReference:
    mode: GitBlobMode
    oid: base.GitObjectOid


@dataclasses.dataclass(frozen=True, slots=True)
class CommittedGitTree:
    repository: GitRepository
    commit_oid: base.CommitOid
    files: collections.abc.Mapping[str, BlobReference]
    submodules: tuple[str, ...]

    def read_blobs(self, paths: tuple[str, ...]) -> tuple[GitBlob, ...]:
        return self.repository.read_blobs(
            tuple((path, self.files[path]) for path in paths)
        )


@dataclasses.dataclass(frozen=True, slots=True)
class WorktreeStatus:
    """HEAD and the changes Git reported against it in one status call."""

    head: base.CommitOid | None
    tracked_edits: tuple[str, ...]
    untracked: tuple[str, ...]


@dataclasses.dataclass(frozen=True, slots=True)
class Worktree:
    root: pathlib.Path
    files: tuple[str, ...]
    submodules: tuple[str, ...]

    def read_blobs(self, paths: tuple[str, ...]) -> tuple[GitBlob, ...]:
        return tuple(
            blob for path in paths if (blob := self._read_blob(path)) is not None
        )

    def _read_blob(self, relative: str) -> GitBlob | None:
        path = self.root / relative
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            return None
        if stat.S_ISREG(metadata.st_mode):
            content = path.read_bytes()
            mode = (
                GitBlobMode.EXECUTABLE
                if metadata.st_mode & stat.S_IXUSR
                else GitBlobMode.REGULAR
            )
        elif stat.S_ISLNK(metadata.st_mode):
            # Path.readlink() normalizes the text Git records verbatim.
            content = os.readlink(os.fsencode(path))  # noqa: PTH115
            mode = GitBlobMode.SYMBOLIC_LINK
        else:
            raise ValueError(f"unsupported worktree path kind: {relative}")
        return GitBlob(relative, mode, content)


def _git_path(raw: bytes) -> str:
    try:
        return raw.decode()
    except UnicodeDecodeError as error:
        raise ValueError(f"source paths must be UTF-8: {raw!r}") from error


def _untracked_path(raw: bytes) -> str:
    # Git marks untracked nested repositories with a trailing slash.
    return _git_path(raw).removesuffix("/")


class GitRepository:
    def __init__(self, path: pathlib.Path) -> None:
        self._path = path.expanduser().resolve()
        try:
            root_content = self._run_bytes("rev-parse", "--show-toplevel")
        except subprocess.CalledProcessError as error:
            detail = error.stderr.decode(errors="replace").strip()
            raise ValueError(
                f"cannot open Git repository at {self._path}: {detail}"
            ) from error
        reported_root = pathlib.Path(
            os.fsdecode(root_content.removesuffix(b"\n"))
        ).resolve()
        if not reported_root.samefile(self._path):
            raise ValueError("source path must be the Git repository root")
        self._path = reported_root

    @classmethod
    def enclosing_source(cls, directory: pathlib.Path) -> GitRepository:
        """Select the nearest checkout and leave manifest validation to the compiler."""
        directory = directory.resolve()
        for root in (directory, *directory.parents):
            if (root / ".git").exists():
                return cls(root)
        raise ValueError(
            f"not a Git repository: {directory}; specify a source checkout inside a "
            "Git worktree"
        )

    @property
    def path(self) -> pathlib.Path:
        return self._path

    def worktree_status(self, *, include_untracked: bool = False) -> WorktreeStatus:
        listing = self._run_bytes(
            "--no-optional-locks",
            "status",
            "--porcelain=v2",
            "-z",
            "--branch",
            "--no-ahead-behind",
            "--no-renames",
            # Submodules must be excluded. Check the commit the parent
            # tracks, leaving edits inside each submodule to that repository.
            "--ignore-submodules=dirty",
            "--untracked-files=all" if include_untracked else "--untracked-files=no",
        )
        head: base.CommitOid | None = None
        tracked: list[str] = []
        untracked: list[str] = []
        for record in listing.split(b"\0"):
            if record.startswith(b"# branch.oid "):
                oid = record.removeprefix(b"# branch.oid ")
                if oid != b"(initial)":
                    head = base.CommitOid(oid.decode())
            elif record.startswith(b"? "):
                untracked.append(_untracked_path(record[2:]))
            elif record.startswith((b"1 ", b"u ")):
                # Porcelain v2 has eight fields before a changed path or ten
                # before an unmerged one. Paths can themselves contain spaces.
                fields = 10 if record.startswith(b"u ") else 8
                *header, raw = record.split(b" ", fields)
                if len(header) != fields:
                    raise ValueError("incomplete Git status record")
                tracked.append(_git_path(raw))
            elif record and not record.startswith(b"# "):
                raise ValueError("unexpected Git status record")
        return WorktreeStatus(head, tuple(sorted(tracked)), tuple(sorted(untracked)))

    def _resolve_commit(self, commit_selector: base.CommitSelector) -> base.CommitOid:
        def resolve(expression: str) -> str:
            oid = self._run_bytes(
                "rev-parse", "--verify", "--quiet", "--end-of-options", expression
            )
            return oid.decode().strip()

        try:
            expression = str(commit_selector)
            # In rev:path Git treats an appended ^{commit} as literal path
            # text. Resolve the complete expression before peeling the object.
            if ":" in expression:
                expression = resolve(expression)
            return base.CommitOid(resolve(f"{expression}^{{commit}}"))
        except subprocess.CalledProcessError as error:
            if error.returncode != 1:
                raise
            raise ValueError(
                f"cannot resolve {str(commit_selector)!r} to a commit in this checkout"
            ) from error

    def read_tree(
        self, revision: base.CommitSelector | base.CommitOid
    ) -> CommittedGitTree:
        commit_oid = (
            self._resolve_commit(revision)
            if isinstance(revision, base.CommitSelector)
            else revision
        )
        listing = self._read_objects(
            "ls-tree", "-rz", "--full-tree", "--no-abbrev", str(commit_oid)
        )
        files: dict[str, BlobReference] = {}
        submodules: list[str] = []
        for record in listing.split(b"\0"):
            if not record:
                continue
            header, path_bytes = record.split(b"\t", 1)
            mode_bytes, object_type, oid_bytes = header.split(b" ", 2)
            path = _git_path(path_bytes)
            if mode_bytes == b"160000" and object_type == b"commit":
                submodules.append(path)
                continue
            if object_type != b"blob":
                raise ValueError(
                    f"unsupported Git entry at {path}: {object_type.decode()}"
                )
            try:
                mode = GitBlobMode(mode_bytes.decode())
            except ValueError as error:
                raise ValueError(
                    f"unsupported Git mode at {path}: {mode_bytes.decode()}"
                ) from error
            files[path] = BlobReference(mode, base.GitObjectOid(oid_bytes.decode()))
        return CommittedGitTree(
            self, commit_oid, types.MappingProxyType(files), tuple(submodules)
        )

    def read_worktree(self) -> Worktree:
        listing = self._run_bytes(
            "ls-files", "-zt", "--stage", "--cached", "--others", "--exclude-standard"
        )
        paths: set[str] = set()
        submodules: set[str] = set()
        for record in listing.split(b"\0"):
            if not record:
                continue
            if record.startswith(b"? "):
                paths.add(_untracked_path(record[2:]))
                continue
            header, raw_path = record.split(b"\t", 1)
            path = _git_path(raw_path)
            paths.add(path)
            if header[2:].startswith(b"160000 "):
                submodules.add(path)

        # ls-files --deleted misses paths hidden by a new symlink or directory.
        # A gitlink replaced by a file also loses its indexed type.
        changes = self._run_bytes(
            "diff-files", "--no-renames", "--name-status", "-z", "--diff-filter=DT"
        )
        for status, raw_path in itertools.batched(
            changes.split(b"\0")[:-1], 2, strict=True
        ):
            path = _git_path(raw_path)
            submodules.discard(path)
            if status == b"D":
                paths.discard(path)
        return Worktree(
            self._path, tuple(sorted(paths - submodules)), tuple(sorted(submodules))
        )

    def read_blobs(
        self, references: tuple[tuple[str, BlobReference], ...]
    ) -> tuple[GitBlob, ...]:
        if not references:
            return ()
        query = b"".join(f"{reference.oid}\n".encode() for _, reference in references)
        output = self._read_objects("cat-file", "--batch", input_content=query)
        stream = io.BytesIO(output)
        blobs: list[GitBlob] = []
        for path, reference in references:
            header = stream.readline().decode().rstrip("\n").split()
            if header == [str(reference.oid), "missing"]:
                raise ValueError(
                    f"the selected version of {path!r} is missing locally. "
                    "Fetch its contents with Git or use a full clone."
                )
            if len(header) != 3:
                raise ValueError("Git returned an invalid batch header")
            returned_oid, object_type, size_text = header
            if returned_oid != str(reference.oid) or object_type != "blob":
                raise ValueError("Git returned an unexpected object")
            size = int(size_text)
            content = stream.read(size)
            if len(content) != size or stream.read(1) != b"\n":
                raise ValueError("Git returned a truncated object")
            blobs.append(GitBlob(path, reference.mode, content))
        if stream.read():
            raise ValueError("Git returned trailing batch content")
        return tuple(blobs)

    def _read_objects(
        self, *arguments: str, input_content: bytes | None = None
    ) -> bytes:
        try:
            return self._run_bytes(*arguments, input_content=input_content)
        except subprocess.CalledProcessError as error:
            detail = error.stderr.decode(errors="replace").strip()
            raise ValueError(
                "Git cannot read the selected revision locally. "
                f"Fetch any missing objects or use a full clone. {detail}"
            ) from error

    def _run_bytes(self, *arguments: str, input_content: bytes | None = None) -> bytes:
        return subprocess.run(
            ["git", "-C", str(self._path), *arguments],
            input=input_content,
            check=True,
            capture_output=True,
            env=self._environment(),
        ).stdout

    @staticmethod
    def _environment() -> dict[str, str]:
        # An ambient Git context must not select a different source repository,
        # index, object database, or injected configuration.
        environment = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith("GIT_")
        }
        environment["GIT_NO_REPLACE_OBJECTS"] = "1"
        # Reading a partial clone must not start a fetch or prompt for access.
        # Git before 2.45 ignores GIT_NO_LAZY_FETCH, so deny transports too.
        environment["GIT_NO_LAZY_FETCH"] = "1"
        environment["GIT_ALLOW_PROTOCOL"] = ""
        return environment
