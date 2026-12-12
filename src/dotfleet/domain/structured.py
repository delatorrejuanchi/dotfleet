"""Parsed structured documents accepted by merge resources."""

import dataclasses
import datetime
import decimal
import json
import math
import re
import sys
import tomllib
import types
import typing
from collections.abc import Mapping, MutableMapping

import tomlkit
import tomlkit.exceptions
import tomlkit.items

from dotfleet import contract
from dotfleet.contract.claims import MAX_NESTING_DEPTH

# Even hexadecimal TOML integers may require decimal conversion when editing.
MAX_INTEGER_DIGITS = sys.int_info.str_digits_check_threshold
_INTEGER_BOUND = 10**MAX_INTEGER_DIGITS
_SURROGATE = re.compile(r"[\ud800-\udfff]")


@dataclasses.dataclass(frozen=True, slots=True)
class PreciseTomlTime:
    """A temporal scalar whose significant precision exceeds Python's."""

    value: datetime.datetime | datetime.time
    fraction: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.value, datetime.datetime | datetime.time)
            or len(self.fraction) <= 6
            or not self.fraction.isascii()
            or not self.fraction.isdigit()
            or self.fraction.endswith("0")
            or self.value.microsecond != int(self.fraction[:6])
        ):
            raise ValueError("precise TOML time requires canonical submicrosecond data")

    def __str__(self) -> str:
        return re.sub(
            r"(\d\d:\d\d:\d\d)",
            rf"\g<1>.{self.fraction}",
            self.value.isoformat(timespec="seconds"),
            count=1,
        )


_LONG_CLOCK = r"\d\d:\d\d:\d\d\.(?P<fraction>\d{6}\d*[1-9])0*"
# Only scan validated TOML. A clock written inside a comment, string or quoted
# key is ordinary text. Multiline strings can end in three to five quotes.
_TOML_CLOCKS = re.compile(
    r"#[^\n]*"
    r'|"""(?:[^"\\]++|\\.|"{1,2}(?!"))*+"{3,5}'
    r"|'''(?:[^']++|'{1,2}(?!'))*+'{3,5}"
    r'|"(?:[^"\\]++|\\.)*+"'
    r"|'[^']*'"
    rf"|(?:\d{{4}}-\d\d-\d\d[Tt ])?{_LONG_CLOCK}(?:[Zz]|[-+]\d\d:\d\d)?",
    re.DOTALL,
)


def _restore_time_precision(value: object, annotations: object) -> object:
    if isinstance(value, dict) and isinstance(annotations, dict):
        table = typing.cast(dict[object, object], annotations)
        return {
            key: _restore_time_precision(child, table[key])
            for key, child in value.items()
        }
    if isinstance(value, list) and isinstance(annotations, list):
        return [
            _restore_time_precision(child, marker)
            for child, marker in zip(value, annotations, strict=True)
        ]
    if isinstance(value, datetime.time | datetime.datetime) and isinstance(
        annotations, str
    ):
        return PreciseTomlTime(value, annotations)
    return value


def _clock_fraction(token: re.Match[str]) -> str:
    return f'"{token["fraction"]}"' if token["fraction"] else token[0]


def _integer_limit(description: str, grammar: str) -> ValueError:
    return ValueError(
        f"{description} {grammar} integer exceeds {MAX_INTEGER_DIGITS} decimal digits"
    )


def _require_processable(value: object, description: str, grammar: str) -> None:
    pending = [(value, 0)]
    while pending:
        item, parent_depth = pending.pop()
        if isinstance(item, int) and abs(item) >= _INTEGER_BOUND:
            raise _integer_limit(description, grammar)
        if isinstance(item, str):
            if not item.isascii() and _SURROGATE.search(item):
                raise ValueError(
                    f"{description} {grammar} contains an unpaired surrogate"
                )
        elif isinstance(item, dict | list):
            depth = parent_depth + 1
            if depth > MAX_NESTING_DEPTH:
                raise ValueError(
                    f"{description} {grammar} nesting is too deep "
                    f"(maximum {MAX_NESTING_DEPTH} containers)"
                )
            if isinstance(item, dict):
                pending.extend((key, depth) for key in item)
                pending.extend((child, depth) for child in item.values())
            else:
                pending.extend((child, depth) for child in item)


def parse_toml_object(
    content: bytes, description: str, *, redact_content: bool = False
) -> dict[str, object]:
    try:
        text = content.decode()
        value = tomllib.loads(text)
        if re.search(_LONG_CLOCK, text):
            # tomllib truncates submicrosecond precision. In a second parse
            # use the fraction itself in place of each precise time literal.
            marked = _TOML_CLOCKS.sub(_clock_fraction, text)
            if marked != text:
                value = typing.cast(
                    dict[str, object],
                    _restore_time_precision(value, tomllib.loads(marked)),
                )
    except RecursionError as error:
        raise ValueError(f"{description} TOML nesting is too deep") from error
    except UnicodeDecodeError as error:
        if redact_content:
            raise ValueError(f"{description} TOML is not valid UTF-8") from error
        raise ValueError(f"{description} TOML: {error}") from error
    except tomllib.TOMLDecodeError as error:
        if redact_content:
            raise ValueError(
                f"{description} TOML syntax or duplicate-key error "
                f"(line {error.lineno}, column {error.colno})"
            ) from error
        raise ValueError(f"{description} TOML: {error}") from error
    except ValueError as error:
        # Conversion failures can suggest changing the interpreter's limits.
        raise ValueError(f"{description} TOML could not be parsed") from error
    _require_processable(value, description, "TOML")
    return value


def parse_json_object(
    content: bytes, description: str, *, redact_content: bool = False
) -> dict[str, object]:
    def parse_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                if redact_content:
                    raise ValueError(f"{description} JSON contains a duplicate key")
                raise ValueError(f"{description} JSON contains duplicate key {key!r}")
            result[key] = value
        return result

    def reject_constant(value: str) -> typing.NoReturn:
        raise ValueError(f"{description} JSON contains non-finite number {value}")

    def parse_int(token: str) -> int | decimal.Decimal:
        if len(token.removeprefix("-")) > MAX_INTEGER_DIGITS:
            raise _integer_limit(description, "JSON")
        return decimal.Decimal("-0") if token == "-0" else int(token)

    def parse_float(value: str) -> decimal.Decimal:
        if not math.isfinite(float(value)):
            raise ValueError(f"{description} JSON number is outside finite float range")
        try:
            number = decimal.Decimal(value)
        except decimal.InvalidOperation as error:
            raise ValueError(
                f"{description} JSON number exceeds decimal limits"
            ) from error
        if not number.is_finite():
            raise ValueError(f"{description} JSON number exceeds decimal limits")
        return number

    try:
        value = json.loads(
            content.decode(),
            object_pairs_hook=parse_object,
            parse_constant=reject_constant,
            parse_float=parse_float,
            parse_int=parse_int,
        )
        if not isinstance(value, dict):
            raise ValueError(f"{description} JSON must contain an object")
        _require_processable(value, description, "JSON")
        return value
    except RecursionError as error:
        raise ValueError(f"{description} JSON nesting is too deep") from error
    except UnicodeDecodeError as error:
        if redact_content:
            raise ValueError(f"{description} JSON is not valid UTF-8") from error
        raise ValueError(f"{description} JSON: {error}") from error
    except json.JSONDecodeError as error:
        if redact_content:
            raise ValueError(
                f"{description} JSON syntax error "
                f"(line {error.lineno}, column {error.colno})"
            ) from error
        raise ValueError(f"{description} JSON: {error}") from error


def _parse_mapping(
    resource_kind: contract.ResourceKind,
    content: bytes,
    description: str,
) -> dict[str, object]:
    redact = description != "source"
    try:
        if resource_kind is contract.ResourceKind.TOML:
            return parse_toml_object(content, description, redact_content=redact)
        if resource_kind is contract.ResourceKind.JSON:
            return parse_json_object(content, description, redact_content=redact)
    except ValueError as error:
        raise StructuredContentError(str(error)) from error
    raise ValueError("expected a TOML or JSON document")


def render_json_value(
    value: object, *, indent: int | None = None, ensure_ascii: bool = False
) -> str:
    """Encode parsed JSON numbers as exact decimal literals, including signed zero."""

    def encode(item: object, depth: int) -> str:
        if isinstance(item, decimal.Decimal):
            return str(item)
        if not isinstance(item, Mapping | list | tuple):
            return json.dumps(item, ensure_ascii=ensure_ascii, allow_nan=False)
        if isinstance(item, Mapping):
            start, end = "{", "}"
            children = [
                json.dumps(key, ensure_ascii=ensure_ascii)
                + ": "
                + encode(child, depth + 1)
                for key, child in item.items()
            ]
        else:
            start, end = "[", "]"
            children = [encode(child, depth + 1) for child in item]
        if not children or indent is None:
            return start + ", ".join(children) + end
        line = "\n" + " " * ((depth + 1) * indent)
        return (
            start
            + line
            + ("," + line).join(children)
            + "\n"
            + " " * (depth * indent)
            + end
        )

    return encode(value, 0)


def _freeze(value: object) -> object:
    if isinstance(value, dict):
        return types.MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(map(_freeze, value))
    return value


@dataclasses.dataclass(frozen=True, slots=True)
class Document:
    """A snapshot whose read-only values always describe its original bytes."""

    resource_kind: contract.ResourceKind
    content: bytes
    description: dataclasses.InitVar[
        typing.Literal["source", "installed", "rendered"]
    ] = "source"
    values: Mapping[str, object] = dataclasses.field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self, description: str) -> None:
        scope = _parse_mapping(self.resource_kind, self.content, description)
        object.__setattr__(self, "values", _freeze(scope))

    def require_addressable(self) -> None:
        """Choices are command arguments. Every declared key must be addressable."""
        pending = [self.values]
        while pending:
            for name, child in pending.pop().items():
                if "\x00" in name:
                    raise StructuredContentError(
                        "a declared key name cannot contain NUL"
                    )
                if isinstance(child, Mapping):
                    pending.append(typing.cast(Mapping[str, object], child))

    def literal(self, value: object) -> str:
        if self.resource_kind is contract.ResourceKind.JSON:
            return render_json_value(value)
        return render_toml_value(value)

    def updated(self, intended: Mapping[str, object]) -> Document:
        """Preserve equivalent bytes. Check any rewrite against the entire result."""
        json_numbers = self.resource_kind is contract.ResourceKind.JSON
        if same_structured_value(self.values, intended, json_numbers=json_numbers):
            return self

        def verify(content: bytes) -> Document:
            result = Document(self.resource_kind, content, "rendered")
            if not same_structured_value(
                result.values, intended, json_numbers=json_numbers
            ):
                raise StructuredContentError("cannot preserve all document values")
            return result

        if json_numbers:
            return verify((render_json_value(intended, indent=2) + "\n").encode())

        for prefer_tables in (True, False):
            try:
                return verify(
                    _render_toml_document(self, intended, prefer_tables=prefer_tables)
                )
            except ValueError, TypeError, LookupError, tomlkit.exceptions.TOMLKitError:
                # The editor can name unmanaged keys in its diagnostics.
                continue
        raise StructuredContentError(
            "cannot edit this TOML layout in place. Group related tables together "
            "or apply the key changes manually, then preview again"
        )


class StructuredContentError(ValueError):
    """A named input is not a structured mapping."""


def comparison_value(value: object, *, json_numbers: bool) -> object:
    """A typed JSON representation shared by comparison and fingerprinting."""
    if isinstance(value, Mapping):
        return {
            name: comparison_value(child, json_numbers=json_numbers)
            for name, child in value.items()
        }
    if isinstance(value, list | tuple):
        return (
            "array",
            [comparison_value(child, json_numbers=json_numbers) for child in value],
        )
    if type(value) in (int, decimal.Decimal) and json_numbers:
        # Decimal.normalize() would round using the process's decimal context.
        number = decimal.Decimal(typing.cast(int | decimal.Decimal, value))
        if not number:
            return ("number", number.is_signed(), "0", 0)
        sign, digits, exponent = number.as_tuple()
        assert isinstance(exponent, int)
        coefficient = "".join(map(str, digits)).rstrip("0")
        return (
            "number",
            bool(sign),
            coefficient,
            exponent + len(digits) - len(coefficient),
        )
    if type(value) is int:
        return ("integer", value)
    if isinstance(value, float):
        # hex preserves signed zero and collapses all NaNs, like the TOML editor.
        return ("float", value.hex())
    if isinstance(value, PreciseTomlTime):
        return (
            "precise",
            comparison_value(value.value, json_numbers=False),
            value.fraction,
        )
    if isinstance(value, datetime.datetime) and value.tzinfo is not None:
        # The same instant can have different offsets. Subtracting a reference
        # also works at year boundaries where normalizing to UTC can overflow.
        delta = value - datetime.datetime(1, 1, 1, tzinfo=datetime.UTC)
        return ("instant", delta.days, delta.seconds, delta.microseconds)
    if isinstance(value, datetime.date | datetime.time):
        return (type(value).__name__, value.isoformat())
    return value


def same_structured_value(
    left: object, right: object, *, json_numbers: bool = False
) -> bool:
    return comparison_value(left, json_numbers=json_numbers) == comparison_value(
        right, json_numbers=json_numbers
    )


type _TomlTable = MutableMapping[str | tomlkit.items.Key, object]


def _toml_key(name: str) -> str | tomlkit.items.Key:
    # TOMLKit spells ESC as \e, a TOML 1.1 escape that older readers reject.
    if "\x1b" in name:
        return tomlkit.items.SingleKey(name, original=render_toml_value(name))
    return name


def _edit_toml_mapping(
    document: _TomlTable,
    observed: Mapping[str, object],
    intended: Mapping[str, object],
    path: tuple[str, ...] = (),
    *,
    prefer_tables: bool = True,
) -> dict[tuple[str, ...], object]:
    # A dotted table can span several fragments. Deleting a sibling can
    # invalidate its proxy, so resolve the path again for each mutation.
    def table_at_path() -> _TomlTable:
        table = document
        for name in path:
            table = typing.cast(_TomlTable, table[name])
        return table

    pending: dict[tuple[str, ...], object] = {}
    for key in sorted(set(observed) | set(intended)):
        if key not in intended:
            del table_at_path()[key]
        elif key not in observed:
            value = intended[key]
            parent = table_at_path()
            if (
                prefer_tables
                and isinstance(value, Mapping)
                and not isinstance(parent, tomlkit.items.InlineTable)
            ):
                pending[(*path, key)] = value
            else:
                parent[_toml_key(key)] = _toml_item(value, prefer_tables=prefer_tables)
        elif not same_structured_value(observed[key], intended[key]):
            if isinstance(observed[key], Mapping) and isinstance(
                intended[key], Mapping
            ):
                pending.update(
                    _edit_toml_mapping(
                        document,
                        typing.cast(Mapping[str, object], observed[key]),
                        typing.cast(Mapping[str, object], intended[key]),
                        (*path, key),
                        prefer_tables=prefer_tables,
                    )
                )
                if not intended[key]:
                    pending[(*path, key)] = {}
            elif isinstance(observed[key], Mapping) and not isinstance(
                table_at_path()[key], tomlkit.items.InlineTable
            ):
                # Replacing a dotted table can leave later fragments behind.
                # Remove the complete old table before writing its new value.
                del table_at_path()[key]
                pending[(*path, key)] = intended[key]
            else:
                table_at_path()[_toml_key(key)] = _toml_item(
                    intended[key], prefer_tables=prefer_tables
                )
    return pending


def _toml_table(mapping: Mapping[str, object]) -> tomlkit.items.Table:
    """Build a standard TOML `[table]` with scalars before nested subtables."""
    nested: list[tuple[str, Mapping[str, object]]] = []
    has_scalar = False
    for key, child in mapping.items():
        if isinstance(child, Mapping):
            nested.append((key, typing.cast(Mapping[str, object], child)))
        else:
            has_scalar = True
    table = tomlkit.table(is_super_table=bool(nested) and not has_scalar)
    for key, child in mapping.items():
        if not isinstance(child, Mapping):
            table[_toml_key(key)] = _toml_item(child)
    for key, child in nested:
        table[_toml_key(key)] = _toml_table(child)
    return table


def render_toml_value(value: object) -> str:
    """Render a parsed TOML value as one literal without building a syntax tree."""
    if isinstance(value, list | tuple):
        return "[" + ", ".join(map(render_toml_value, value)) + "]"
    if isinstance(value, Mapping):
        fields = (
            f"{render_toml_value(key)} = {render_toml_value(child)}"
            for key, child in sorted(value.items())
        )
        return "{" + ", ".join(fields) + "}"
    if isinstance(value, datetime.date | datetime.time):
        return value.isoformat()
    if isinstance(value, float | PreciseTomlTime):
        return str(value)
    # JSON strings use the common escape subset. TOML also requires escaped DEL.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")


def _toml_item(value: object, *, prefer_tables: bool = True) -> object:
    if isinstance(value, str | PreciseTomlTime):
        return tomlkit.value(render_toml_value(value))
    if isinstance(value, Mapping):
        # An inline table keeps its children inline, even arrays of tables.
        table = tomlkit.inline_table()
        for key, child in typing.cast(Mapping[str, object], value).items():
            table[_toml_key(key)] = _toml_item(child)
        return table
    if isinstance(value, list | tuple):
        # A section can capture later dotted keys. The inline retry must
        # avoid section headers for arrays of tables as well as ordinary tables.
        if (
            prefer_tables
            and value
            and all(isinstance(child, Mapping) for child in value)
        ):
            return [_toml_item(child) for child in value]
        return tomlkit.value(render_toml_value(value))
    return value


def _render_toml_document(
    observed: Document,
    intended: Mapping[str, object],
    *,
    prefer_tables: bool,
) -> bytes:
    document = tomlkit.parse(observed.content.decode())
    pending = _edit_toml_mapping(
        typing.cast(_TomlTable, document),
        observed.values,
        intended,
        prefer_tables=prefer_tables,
    )
    if pending:
        # Empty implicit tables can remain in TOMLKit's mapping after their
        # last written key disappears. Reopen what a reader sees.
        document = tomlkit.parse(document.as_string())
        for path, value in pending.items():
            table = typing.cast(_TomlTable, document)
            for name in path[:-1]:
                if name not in table:
                    table[_toml_key(name)] = (
                        tomlkit.table(is_super_table=True)
                        if prefer_tables
                        and not isinstance(table, tomlkit.items.InlineTable)
                        else tomlkit.inline_table()
                    )
                table = typing.cast(_TomlTable, table[name])
            if path[-1] not in table:
                if (
                    prefer_tables
                    and isinstance(value, Mapping)
                    and not isinstance(table, tomlkit.items.InlineTable)
                ):
                    table[_toml_key(path[-1])] = _toml_table(
                        typing.cast(Mapping[str, object], value)
                    )
                else:
                    table[_toml_key(path[-1])] = _toml_item(
                        value, prefer_tables=prefer_tables
                    )
    return tomlkit.dumps(document).encode()
