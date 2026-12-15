"""Admit a source manifest, reporting independent field errors together."""

import collections.abc
import dataclasses
import re
import tomllib
import types

from dotfleet import contract
from dotfleet.contract import filesystem
from dotfleet.domain import source

_TOP_KEYS = frozenset({"schema_version", "source_id", "exclude", "defaults", "rule"})
_FIELDS = frozenset({"strategy", "mode"})


@dataclasses.dataclass(frozen=True, slots=True)
class SourceConfiguration:
    source_id: contract.SourceId
    exclude: tuple[source.RelativeGlob, ...]
    defaults: source.FileRule | None
    rules: collections.abc.Mapping[str, source.FileRule]


def _mode(raw: object) -> filesystem.FileMode:
    text = contract.require_str(raw)
    if re.fullmatch(r"0[0-7]{3}", text) is None:
        raise ValueError("must be a four-digit octal mode")
    return filesystem.FileMode(int(text, 8))


def _fields(
    item: contract.JsonObject, prefix: str, errors: list[str]
) -> source.FileRule | None:
    for key in sorted(set(item) - _FIELDS):
        errors.append(f"{prefix}.{key}: unexpected field")
    if not item.keys() & _FIELDS:
        errors.append(f"{prefix}: specify strategy or mode")
        return None

    strategy = None
    if "strategy" in item:
        try:
            strategy = source.Strategy(item["strategy"])
        except ValueError:
            errors.append(f"{prefix}.strategy: must be replace or merge")

    mode = None
    if "mode" in item:
        try:
            mode = _mode(item["mode"])
        except ValueError as error:
            errors.append(f"{prefix}.mode: {error}")
    if strategy is None and mode is None:
        return None
    return source.FileRule(strategy, mode)


def _rules(raw: object, errors: list[str]) -> dict[str, source.FileRule]:
    rules: dict[str, source.FileRule] = {}
    if not isinstance(raw, list):
        errors.append("rule: must be a list of tables")
        return rules
    for index, value in enumerate(raw):
        prefix = f"rule.{index}"
        try:
            item = contract.require_object(value)
        except ValueError:
            errors.append(f"{prefix}: must be a table")
            continue
        paths = item.pop("paths", None)
        rule = _fields(item, prefix, errors)
        if not isinstance(paths, list) or not paths:
            errors.append(f"{prefix}.paths: must be a nonempty list of paths")
            continue
        for position, path in enumerate(paths):
            try:
                name = contract.require_str(path)
                filesystem.destination_path(name.removesuffix("/"))
                if name in rules:
                    raise ValueError(f"duplicate rule path {name!r}")
                if rule is not None:
                    rules[name] = rule
            except ValueError as error:
                errors.append(f"{prefix}.paths.{position}: {error}")
    return rules


def parse_source_configuration(content: bytes) -> SourceConfiguration:
    try:
        raw = tomllib.loads(content.decode())
    except RecursionError as error:
        raise ValueError("source manifest nesting is too deep") from error
    errors = [f"{key}: unexpected field" for key in sorted(set(raw) - _TOP_KEYS)]

    if "schema_version" not in raw:
        errors.append("schema_version: field required")
    elif type(raw["schema_version"]) is not int:
        errors.append("schema_version: must be an integer")
    elif raw["schema_version"] != contract.SCHEMA_VERSION:
        errors.append(f"schema_version: must be {contract.SCHEMA_VERSION}")

    source_id = None
    if "source_id" not in raw:
        errors.append("source_id: field required")
    else:
        try:
            source_id = contract.SourceId.parse(raw["source_id"], "source_id")
        except ValueError as error:
            errors.append(str(error))

    defaults = None
    if "defaults" in raw:
        if isinstance(raw["defaults"], dict):
            defaults = _fields(raw["defaults"], "defaults", errors)
        else:
            errors.append("defaults: must be a table")

    exclude: list[source.RelativeGlob] = []
    patterns = raw.get("exclude", [])
    if isinstance(patterns, list):
        for index, item in enumerate(patterns):
            try:
                exclude.append(source.RelativeGlob(contract.require_str(item)))
            except ValueError as error:
                errors.append(f"exclude.{index}: {error}")
    else:
        errors.append("exclude: must be a list of strings")

    rules = _rules(raw.get("rule", []), errors)
    if errors:
        raise ValueError("; ".join(errors))
    assert source_id is not None
    return SourceConfiguration(
        source_id, tuple(exclude), defaults, types.MappingProxyType(rules)
    )
