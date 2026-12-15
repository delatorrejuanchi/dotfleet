"""Identifiers, record checks and wire vocabulary shared by both sides."""

from __future__ import annotations

import base64
import binascii
import collections.abc
import dataclasses
import enum
import hashlib
import json
import re
import typing
import uuid

SCHEMA_VERSION = 1

NAME_PART = r"[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?"
_SOURCE_ID = re.compile(rf"{NAME_PART}(?:/{NAME_PART})*")
_SHA256 = re.compile(r"[0-9a-f]{64}")
GIT_OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")

SESSION_PREFIX = "dotfleet-session\t1\t"
FRAME_PREFIX = "dotfleet-response\t1\t"
FRAME_SUFFIX = "\n"

type JsonObject = dict[str, typing.Any]


class WireErrorCategory(enum.StrEnum):
    PROTOCOL_ERROR = "ProtocolError"
    TARGET_BUSY = "TargetBusy"
    TARGET_NOT_ENROLLED = "TargetNotEnrolled"
    TARGET_IDENTITY_MISMATCH = "TargetIdentityMismatch"
    TARGET_OBSERVATION_UNSUPPORTED = "TargetObservationUnsupported"
    APPLY_REJECTED = "ApplyRejected"
    APPLY_UNCERTAIN = "ApplyUncertain"
    OS_ERROR = "OSError"
    TARGET_EXECUTION_FAILED = "TargetExecutionFailed"


class RecordError(ValueError):
    """A wire payload, manifest, or persisted state record failed validation."""

    category: typing.ClassVar[WireErrorCategory] = WireErrorCategory.PROTOCOL_ERROR


def record_error(where: str, detail: str) -> RecordError:
    return RecordError(f"{where}: {detail}" if where else detail)


def require_object(
    raw: object,
    where: str = "",
    *,
    required: collections.abc.Set[str] | None = None,
    optional: collections.abc.Set[str] = frozenset(),
) -> JsonObject:
    if not isinstance(raw, dict):
        raise record_error(where, "must be a mapping/object")
    obj = typing.cast(JsonObject, raw)
    if required is not None:
        require_keys(obj, required, optional, where)
    return obj


def require_keys(
    obj: JsonObject,
    required: collections.abc.Set[str],
    optional: collections.abc.Set[str] = frozenset(),
    where: str = "",
) -> None:
    keys = set(obj)
    missing = sorted(required - keys)
    extra = sorted(str(key) for key in keys - (set(required) | set(optional)))
    errors: list[str] = []
    if missing:
        errors.append(f"missing field(s): {', '.join(missing)}")
    if extra:
        errors.append(f"unknown field(s): {', '.join(extra)}")
    if errors:
        raise record_error(where, "; ".join(errors))


def require_str(raw: object, where: str = "") -> str:
    if not isinstance(raw, str):
        raise record_error(where, "must be a string")
    return raw


def parse_text[T](
    kind: collections.abc.Callable[[str], T], raw: object, where: str
) -> T:
    value = require_str(raw, where)
    try:
        return kind(value)
    except ValueError as error:
        raise record_error(where, str(error)) from error


def require_optional_str(raw: object, where: str = "") -> str | None:
    if raw is None:
        return None
    return require_str(raw, where)


def require_int(raw: object, where: str = "", *, minimum: int | None = None) -> int:
    if type(raw) is not int:
        raise record_error(where, "must be an integer")
    if minimum is not None and raw < minimum:
        raise record_error(where, f"must be an integer >= {minimum}")
    return raw


def require_bool(raw: object, where: str = "") -> bool:
    if type(raw) is not bool:
        raise record_error(where, "must be a boolean")
    return raw


def require_list(raw: object, where: str = "") -> list[typing.Any]:
    if not isinstance(raw, list):
        raise record_error(where, "must be a list")
    return typing.cast(list[typing.Any], raw)


def require_str_list(raw: object, where: str = "") -> tuple[str, ...]:
    items = require_list(raw, where)
    return tuple(
        require_str(item, f"{where}[{index}]" if where else f"[{index}]")
        for index, item in enumerate(items)
    )


def require_uuid(raw: object, where: str = "") -> uuid.UUID:
    text = require_str(raw, where)
    try:
        parsed = uuid.UUID(text)
    except ValueError as error:
        raise record_error(where, "must be a canonical UUID") from error
    if str(parsed) != text:
        raise record_error(where, "must be a canonical UUID")
    return parsed


def decode_canonical_base64(raw: object, where: str = "") -> bytes:
    text = require_str(raw, where)
    try:
        decoded = base64.b64decode(text, validate=True)
    except (ValueError, binascii.Error) as error:
        raise record_error(where, "must be valid base64") from error
    if base64.b64encode(decoded).decode("ascii") != text:
        raise record_error(where, "must be canonical base64")
    return decoded


def require_schema_version_1(obj: JsonObject, where: str = "") -> None:
    field_where = f"{where}.schema_version" if where else "schema_version"
    if require_int(obj.get("schema_version"), field_where) != SCHEMA_VERSION:
        raise record_error(where, f"schema_version must be {SCHEMA_VERSION}")


def canonical_json(value: object) -> str:
    return json.dumps(
        value,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def digest(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


class RecordEnum(enum.StrEnum):
    """A closed set of string values with a common record parser."""

    @classmethod
    def parse(cls, raw: object, where: str = "") -> typing.Self:
        text = require_str(raw, where)
        try:
            return cls(text)
        except ValueError as error:
            values = ", ".join(member.value for member in cls)
            raise record_error(where, f"must be one of {values}") from error


class ResourceKind(RecordEnum):
    WHOLE_FILE = "whole-file"
    TOML = "toml"
    JSON = "json"
    SYMBOLIC_LINK = "symbolic-link"

    @property
    def is_document(self) -> bool:
        return self in (ResourceKind.TOML, ResourceKind.JSON)


class Interruption(enum.StrEnum):
    SIGINT = "SIGINT"
    SIGTERM = "SIGTERM"
    SIGHUP = "SIGHUP"

    @property
    def exit_code(self) -> int:
        match self:
            case Interruption.SIGINT:
                return 130
            case Interruption.SIGTERM:
                return 143
            case Interruption.SIGHUP:
                return 129


class SourceMembership(RecordEnum):
    ENROLLED = "enrolled"
    NEW_SOURCE = "new-source"
    NEW_ACCOUNT = "new-account"


@dataclasses.dataclass(frozen=True, slots=True)
class SourceId:
    """Stable source namespace."""

    value: str

    def __post_init__(self) -> None:
        if not isinstance(self.value, str) or not _SOURCE_ID.fullmatch(self.value):
            raise ValueError(
                f"invalid identifier: {self.value!r}; use lowercase ASCII letters "
                "or digits, with '.', '_' or '-' inside a component"
            )

    @classmethod
    def parse(cls, raw: object, where: str = "") -> typing.Self:
        return parse_text(cls, raw, where)

    def __str__(self) -> str:
        return self.value


@dataclasses.dataclass(frozen=True, slots=True, order=True)
class Digest:
    value: str

    def __post_init__(self) -> None:
        if not isinstance(self.value, str) or not _SHA256.fullmatch(self.value):
            raise ValueError("digest must be a lowercase SHA-256 hex value")

    @classmethod
    def of_bytes(cls, content: bytes) -> typing.Self:
        return cls(hashlib.sha256(content).hexdigest())

    @classmethod
    def of_json(cls, value: object) -> typing.Self:
        return cls(digest(value))

    @classmethod
    def parse(cls, raw: object, where: str = "") -> typing.Self:
        return parse_text(cls, raw, where)

    def __str__(self) -> str:
        return self.value


@dataclasses.dataclass(frozen=True, slots=True, order=True)
class TargetIdentity:
    value: uuid.UUID

    def __post_init__(self) -> None:
        if not isinstance(self.value, uuid.UUID):
            raise ValueError("target identity must be a UUID")

    @classmethod
    def generate(cls) -> typing.Self:
        return cls(uuid.uuid4())

    @classmethod
    def parse(cls, raw: object, where: str = "") -> typing.Self:
        return cls(require_uuid(raw, where))

    def __str__(self) -> str:
        return str(self.value)
