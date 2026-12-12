"""Destination paths, permissions and observations shared by inspection and apply."""

from __future__ import annotations

import base64
import collections.abc
import dataclasses
import os
import pathlib
import stat
import typing
import unicodedata

from dotfleet import contract


class UnsupportedPathKind(contract.RecordEnum):
    MULTIPLE_LINKS = "multiple-hard-links"
    FIFO = "fifo"
    SOCKET = "socket"
    CHARACTER_DEVICE = "character-device"
    BLOCK_DEVICE = "block-device"
    SPECIAL = "special"
    EXTERNAL_SYMBOLIC_LINK = "external-symbolic-link"
    NON_UTF8_SYMBOLIC_LINK = "non-utf8-symbolic-link"


@dataclasses.dataclass(frozen=True, slots=True)
class FileMode:
    """Owner-readable permission bits Dotfleet publishes on a regular file."""

    value: int

    def __post_init__(self) -> None:
        if (
            type(self.value) is not int
            or not 0 <= self.value <= 0o777
            or not self.value & 0o400
        ):
            raise ValueError(
                "file mode must be an owner-readable integer between 0400 and 0777"
            )

    @classmethod
    def parse(cls, raw: object, where: str = "") -> typing.Self:
        value = contract.require_int(raw, where)
        try:
            return cls(value)
        except ValueError as error:
            raise contract.record_error(where, str(error)) from error

    def __str__(self) -> str:
        return f"{self.value:04o}"


@dataclasses.dataclass(frozen=True, slots=True)
class ObservedMode:
    """Mode bits seen on an existing file or directory (including special bits)."""

    value: int

    def __post_init__(self) -> None:
        if type(self.value) is not int or not 0 <= self.value <= 0o7777:
            raise ValueError("observed mode must be an integer within 0000..7777")

    @classmethod
    def of(cls, st: os.stat_result) -> typing.Self:
        return cls(stat.S_IMODE(st.st_mode))

    @classmethod
    def parse(cls, raw: object, where: str = "") -> typing.Self:
        value = contract.require_int(raw, where)
        try:
            return cls(value)
        except ValueError as error:
            raise contract.record_error(where, str(error)) from error

    def within_document_bound(self, bound: FileMode) -> bool:
        return bool(self.value & 0o400) and self.value & ~bound.value == 0

    def __str__(self) -> str:
        return f"{self.value:04o}"


def destination_path(value: str) -> pathlib.PurePosixPath:
    if not isinstance(value, str):
        raise ValueError("destination path must be a string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ValueError("destination path must be valid UTF-8") from error
    path = pathlib.PurePosixPath(value)
    if (
        not value
        or not path.parts
        or path.is_absolute()
        or value != path.as_posix()
        or "." in path.parts
        or ".." in path.parts
        or "\x00" in value
    ):
        raise ValueError("destination path must be normalized and relative")
    return path


@dataclasses.dataclass(frozen=True, slots=True, order=True)
class DestinationPath:
    """A normalized home-relative managed path."""

    value: str

    def __post_init__(self) -> None:
        destination_path(self.value)

    @property
    def path(self) -> pathlib.PurePosixPath:
        return pathlib.PurePosixPath(self.value)

    @property
    def leaf(self) -> str:
        return self.path.name

    @property
    def parents(self) -> tuple[DestinationPath, ...]:
        return tuple(
            type(self)(parent.as_posix())
            for parent in reversed(self.path.parents)
            if parent.as_posix() != "."
        )

    @classmethod
    def parse(cls, raw: object, where: str = "") -> typing.Self:
        return contract.parse_text(cls, raw, where)

    def __str__(self) -> str:
        return self.value


def path_collision_key(value: str | DestinationPath) -> str:
    """Uniform NFC+casefold key so destinations stay distinct across filesystems."""
    text = value.value if isinstance(value, DestinationPath) else value
    return unicodedata.normalize("NFC", unicodedata.normalize("NFD", text).casefold())


def require_distinct_destinations(
    destinations: collections.abc.Iterable[str | DestinationPath],
) -> None:
    """Reject paths that collide under uniform NFC+casefold comparison."""
    seen: dict[str, str] = {}
    leaves: set[str] = set()
    for item in destinations:
        destination = item.value if isinstance(item, DestinationPath) else item
        if destination in leaves:
            raise ValueError("managed destinations must be unique: " + destination)
        leaves.add(destination)
        path = destination_path(destination)
        prefixes = (*reversed(path.parents), path)
        for prefix in prefixes:
            text = prefix.as_posix()
            if text == ".":
                continue
            key = path_collision_key(text)
            previous = seen.get(key)
            if previous is not None and previous != text:
                raise ValueError(
                    "managed destinations collide under case-insensitive or "
                    f"Unicode-normalized comparison: {previous!r} and {text!r}"
                )
            seen[key] = text


@dataclasses.dataclass(frozen=True, slots=True, order=True)
class RelativeLinkTarget:
    """A non-empty, relative, valid UTF-8 symbolic-link target."""

    value: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.value, str)
            or not self.value
            or pathlib.PurePosixPath(self.value).is_absolute()
            or "\x00" in self.value
        ):
            raise ValueError("symbolic-link target must be relative")
        try:
            self.value.encode("utf-8")
        except UnicodeEncodeError as error:
            raise ValueError("symbolic-link target must be valid UTF-8") from error

    def require_within_home(self, destination: DestinationPath) -> None:
        resolved = destination.path.parent.joinpath(self.value)
        depth = 0
        for part in resolved.parts:
            if part == "..":
                depth -= 1
            elif part != ".":
                depth += 1
            if depth < 0:
                raise ValueError("symbolic-link target resolves outside target home")

    @classmethod
    def parse(cls, raw: object, where: str = "") -> typing.Self:
        return contract.parse_text(cls, raw, where)

    def __str__(self) -> str:
        return self.value


@dataclasses.dataclass(frozen=True, slots=True)
class MissingContent:
    kind: typing.Literal["missing"] = dataclasses.field(default="missing", init=False)


@dataclasses.dataclass(frozen=True, slots=True)
class FileContent:
    content: bytes
    kind: typing.Literal["file"] = dataclasses.field(default="file", init=False)


@dataclasses.dataclass(frozen=True, slots=True)
class SymbolicLinkContent:
    target: RelativeLinkTarget
    kind: typing.Literal["symbolic-link"] = dataclasses.field(
        default="symbolic-link", init=False
    )


@dataclasses.dataclass(frozen=True, slots=True)
class DirectoryContent:
    kind: typing.Literal["directory"] = dataclasses.field(
        default="directory", init=False
    )


@dataclasses.dataclass(frozen=True, slots=True)
class UnsupportedContent:
    path_kind: UnsupportedPathKind
    kind: typing.Literal["unsupported"] = dataclasses.field(
        default="unsupported", init=False
    )

    def __post_init__(self) -> None:
        if not isinstance(self.path_kind, UnsupportedPathKind):
            raise ValueError("unsupported path kind must be nonempty")


type DesiredContent = FileContent | SymbolicLinkContent
type AcceptedContent = MissingContent | FileContent | SymbolicLinkContent
type ContentSnapshot = (
    MissingContent
    | FileContent
    | SymbolicLinkContent
    | DirectoryContent
    | UnsupportedContent
)


def content_record(content: ContentSnapshot) -> dict[str, str]:
    match content:
        case FileContent(data):
            return {
                "kind": "file",
                "content_base64": base64.b64encode(data).decode("ascii"),
            }
        case SymbolicLinkContent(target):
            return {"kind": "symbolic-link", "target": str(target)}
        case UnsupportedContent(path_kind):
            return {"kind": "unsupported", "path_kind": path_kind}
        case MissingContent() | DirectoryContent():
            return {"kind": content.kind}


def parse_accepted_content(value: object, path: str = "content") -> AcceptedContent:
    obj = contract.require_object(value, path)
    kind = contract.require_str(obj.get("kind"), f"{path}.kind")
    match kind:
        case "missing":
            contract.require_keys(obj, {"kind"}, where=path)
            return MissingContent()
        case "file":
            contract.require_keys(obj, {"kind", "content_base64"}, where=path)
            return FileContent(
                contract.decode_canonical_base64(
                    obj["content_base64"], f"{path}.content_base64"
                )
            )
        case "symbolic-link":
            contract.require_keys(obj, {"kind", "target"}, where=path)
            return SymbolicLinkContent(
                RelativeLinkTarget.parse(obj["target"], f"{path}.target")
            )
        case _:
            raise contract.record_error(path, f"unsupported content kind {kind!r}")


def _observed_content(raw: object, where: str) -> ContentSnapshot:
    obj = contract.require_object(raw, where)
    match obj.get("kind"):
        case "directory":
            contract.require_keys(obj, {"kind"}, where=where)
            return DirectoryContent()
        case "unsupported":
            contract.require_keys(obj, {"kind", "path_kind"}, where=where)
            return UnsupportedContent(
                UnsupportedPathKind.parse(obj["path_kind"], f"{where}.path_kind")
            )
        case _:
            return parse_accepted_content(obj, where)


@dataclasses.dataclass(frozen=True, slots=True)
class ObservedResource:
    destination: DestinationPath
    content: ContentSnapshot
    mode: ObservedMode | None = None
    parent_writable: bool = True
    """Can this account change entries in the closest existing parent?"""

    @classmethod
    def parse(cls, raw: object, where: str) -> typing.Self:
        obj = contract.require_object(
            raw, where, required={"destination", "content", "mode", "parent_writable"}
        )
        destination = DestinationPath.parse(obj["destination"], f"{where}.destination")
        content = _observed_content(obj["content"], f"{where}.content")
        raw_mode = obj["mode"]
        mode = (
            None if raw_mode is None else ObservedMode.parse(raw_mode, f"{where}.mode")
        )
        try:
            return cls(
                destination,
                content,
                mode,
                contract.require_bool(
                    obj["parent_writable"], f"{where}.parent_writable"
                ),
            )
        except ValueError as error:
            raise contract.record_error(where, str(error)) from error

    def to_json(self) -> dict[str, object]:
        return {
            "destination": str(self.destination),
            "content": content_record(self.content),
            "mode": None if self.mode is None else self.mode.value,
            "parent_writable": self.parent_writable,
        }

    def __post_init__(self) -> None:
        if type(self.parent_writable) is not bool:
            raise ValueError("parent_writable must be a boolean")
        if self.mode is not None and not isinstance(self.mode, ObservedMode):
            raise ValueError("observed mode must describe target mode bits")
        if isinstance(self.content, SymbolicLinkContent):
            self.content.target.require_within_home(self.destination)
        if isinstance(self.content, FileContent | DirectoryContent):
            if self.mode is None:
                raise ValueError("observed files and directories require a mode")
        elif self.mode is not None:
            raise ValueError("only observed files and directories have a mode")
