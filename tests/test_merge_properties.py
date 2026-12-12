import json
import tomllib
import typing
import unittest

import hypothesis
import hypothesis.strategies
import tomlkit

from dotfleet import contract
from dotfleet.domain import policy, structured
from dotfleet.domain.key_path import KeyPath
from tests.reconciliation_fixture import merge_documents

PROPERTY_SETTINGS = hypothesis.settings(max_examples=100, deadline=None)
KEYS = hypothesis.strategies.text(
    alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=5
)
SCALARS = hypothesis.strategies.one_of(
    hypothesis.strategies.booleans(),
    hypothesis.strategies.integers(min_value=-100, max_value=100),
    hypothesis.strategies.text(
        alphabet=' abcdefghijklmnopqrstuvwxyz0123456789\n\r\t\\"', max_size=12
    ),
)
COMMON_VALUES = hypothesis.strategies.recursive(
    hypothesis.strategies.one_of(
        SCALARS, hypothesis.strategies.lists(SCALARS, max_size=4)
    ),
    lambda values: hypothesis.strategies.dictionaries(KEYS, values, max_size=4),
    max_leaves=10,
)
COMMON_MAPPINGS = hypothesis.strategies.dictionaries(KEYS, COMMON_VALUES, max_size=4)
LEXICAL_MAPPINGS = hypothesis.strategies.dictionaries(
    hypothesis.strategies.sampled_from(
        ("a", "b", "section", "", "a.b", "sp ace", "ü"),
    ),
    COMMON_VALUES,
    max_size=4,
)
NEWLINES = hypothesis.strategies.sampled_from(("\n", "\r\n"))
RECONCILIATIONS = (
    contract.ResourceKind.JSON,
    contract.ResourceKind.TOML,
)


def _encode(
    resource_kind: contract.ResourceKind, value: dict[str, typing.Any]
) -> bytes:
    if resource_kind is contract.ResourceKind.JSON:
        return (json.dumps(value, ensure_ascii=False) + "\n").encode()
    return tomlkit.dumps(value).encode()


def _decode(
    resource_kind: contract.ResourceKind, content: bytes
) -> dict[str, typing.Any]:
    value = (
        json.loads(content)
        if resource_kind is contract.ResourceKind.JSON
        else tomllib.loads(content.decode())
    )
    assert isinstance(value, dict)
    return value


def _updated_keys(
    previous: dict[str, typing.Any], desired: dict[str, typing.Any]
) -> dict[str, typing.Any]:
    """A declaration owns its leaves. Their former parents can remain empty."""
    expected = desired.copy()
    for key, old in previous.items():
        current = desired.get(key, {})
        if isinstance(old, dict) and old and isinstance(current, dict):
            expected[key] = _updated_keys(old, current)
    return expected


def _toml_literal(value: object, *, multiline: bool = False) -> str:
    if isinstance(value, dict):
        return (
            "{"
            + ", ".join(
                f"{json.dumps(key)} = {_toml_literal(child, multiline=multiline)}"
                for key, child in value.items()
            )
            + "}"
        )
    if isinstance(value, list):
        return (
            "["
            + ", ".join(_toml_literal(child, multiline=multiline) for child in value)
            + "]"
        )
    if multiline and isinstance(value, str) and "\n" in value:
        body = "\n".join(
            json.dumps(part, ensure_ascii=False)[1:-1] for part in value.split("\n")
        )
        # TOML trims a document newline immediately after the opening delimiter.
        # Escape that first value newline so respelling retains its meaning.
        if body.startswith("\n"):
            body = r"\n" + body[1:]
        return '"""' + body + '"""'
    return json.dumps(value, ensure_ascii=False)


def _toml_spelling(
    value: dict[str, typing.Any],
    style: int,
    *,
    newline: str = "\n",
    multiline: bool = False,
) -> bytes:
    if style == 0:
        return tomlkit.dumps(value).replace("\n", newline).encode()
    if style == 1:
        return (
            (
                "\n".join(
                    f"{json.dumps(key)} = {_toml_literal(child, multiline=multiline)}"
                    for key, child in value.items()
                )
                + "\n"
            )
            .replace("\n", newline)
            .encode()
        )
    lines: list[str] = []

    def dotted(mapping: dict[str, typing.Any], path: tuple[str, ...]) -> None:
        for key, child in mapping.items():
            child_path = (*path, key)
            if isinstance(child, dict) and child:
                dotted(child, child_path)
            else:
                name = ".".join(json.dumps(part) for part in child_path)
                lines.append(f"{name} = {_toml_literal(child, multiline=multiline)}")

    def tables(mapping: dict[str, typing.Any], path: tuple[str, ...]) -> None:
        # Child sections before their explicit parent exercise out-of-order
        # tables without relying on the production parser's own serializer.
        for key, child in mapping.items():
            if isinstance(child, dict):
                tables(child, (*path, key))
        if path:
            name = ".".join(json.dumps(part) for part in path)
            lines.append(f"[{name}]")
        for key, child in mapping.items():
            if not isinstance(child, dict):
                lines.append(
                    f"{json.dumps(key)} = {_toml_literal(child, multiline=multiline)}"
                )

    if style == 2:
        dotted(value, ())
    else:
        # Root scalars must precede all table headers.
        for key, child in value.items():
            if not isinstance(child, dict):
                lines.append(
                    f"{json.dumps(key)} = {_toml_literal(child, multiline=multiline)}"
                )
        for key, child in value.items():
            if isinstance(child, dict):
                tables(child, (key,))
    return ("\n".join(lines) + "\n").replace("\n", newline).encode()


class StructuredMergeProperties(unittest.TestCase):
    @PROPERTY_SETTINGS
    @hypothesis.given(
        previous_source=LEXICAL_MAPPINGS,
        accepted=LEXICAL_MAPPINGS,
        desired=LEXICAL_MAPPINGS,
        observed=LEXICAL_MAPPINGS,
        styles=hypothesis.strategies.lists(
            hypothesis.strategies.integers(min_value=0, max_value=3),
            min_size=4,
            max_size=4,
        ),
        newlines=hypothesis.strategies.lists(NEWLINES, min_size=4, max_size=4),
        multiline=hypothesis.strategies.lists(
            hypothesis.strategies.booleans(), min_size=4, max_size=4
        ),
    )
    def test_toml_spellings_do_not_change_merge_values_or_decisions(
        self,
        previous_source: dict[str, typing.Any],
        accepted: dict[str, typing.Any],
        desired: dict[str, typing.Any],
        observed: dict[str, typing.Any],
        styles: list[int],
        newlines: list[str],
        multiline: list[bool],
    ) -> None:
        values = (previous_source, accepted, desired, observed)
        contents = tuple(
            _toml_spelling(value, style, newline=newline, multiline=multiple_lines)
            for value, style, newline, multiple_lines in zip(
                values, styles, newlines, multiline, strict=True
            )
        )
        for value, content in zip(values, contents, strict=True):
            self.assertEqual(tomllib.loads(content.decode()), value)
        try:
            toml_result = merge_documents(
                contract.ResourceKind.TOML,
                contents[0],
                contents[1],
                contents[2],
                contents[3],
            )
        except structured.StructuredContentError:
            with self.assertRaises(structured.StructuredContentError):
                merge_documents(
                    contract.ResourceKind.JSON,
                    json.dumps(previous_source).encode(),
                    json.dumps(accepted).encode(),
                    json.dumps(desired).encode(),
                    json.dumps(observed).encode(),
                )
            return
        json_result = merge_documents(
            contract.ResourceKind.JSON,
            json.dumps(previous_source).encode(),
            json.dumps(accepted).encode(),
            json.dumps(desired).encode(),
            json.dumps(observed).encode(),
        )
        actual = tomllib.loads(toml_result.content.decode())
        self.assertEqual(
            json.dumps(actual, sort_keys=True),
            json.dumps(json.loads(json_result.content), sort_keys=True),
        )
        self.assertEqual(toml_result.conflicts, json_result.conflicts)
        self.assertEqual(toml_result.resolutions, json_result.resolutions)
        self.assertEqual(toml_result.scope_changes, json_result.scope_changes)
        if json.dumps(actual, sort_keys=True) == json.dumps(observed, sort_keys=True):
            self.assertEqual(toml_result.content, contents[3])

    @PROPERTY_SETTINGS
    @hypothesis.given(base=COMMON_MAPPINGS, desired=COMMON_MAPPINGS)
    def test_source_updates_converge_on_owned_keys(
        self,
        base: dict[str, typing.Any],
        desired: dict[str, typing.Any],
    ) -> None:
        for kind in RECONCILIATIONS:
            old = _encode(kind, base)
            new = _encode(kind, desired)
            applied = merge_documents(kind, old, old, new, old)
            self.assertFalse(applied.conflicts or applied.resolutions)
            self.assertEqual(
                json.dumps(_decode(kind, applied.content), sort_keys=True),
                json.dumps(_updated_keys(base, desired), sort_keys=True),
            )
            converged = merge_documents(
                kind, new, applied.content, new, applied.content
            )
            self.assertEqual(converged.content, applied.content)
            self.assertFalse(converged.conflicts or converged.resolutions)

    @PROPERTY_SETTINGS
    @hypothesis.given(unmanaged=COMMON_VALUES)
    def test_keeping_one_key_preserves_its_siblings_and_settles_the_next_plan(
        self, unmanaged: object
    ) -> None:
        before = {"editor": {"theme": "light"}}
        desired = {"editor": {"theme": "dark", "wrap": True}}
        installed = {"editor": {"theme": "custom", "plugin": unmanaged}}
        expected = {"editor": {**installed["editor"], "wrap": True}}
        for kind in RECONCILIATIONS:
            old, new, current = (
                _encode(kind, value) for value in (before, desired, installed)
            )
            kept = merge_documents(
                kind,
                old,
                old,
                new,
                current,
                key_choices={
                    KeyPath(("editor", "theme")): policy.ContentChoice.INSTALLED
                },
            )
            self.assertFalse(kept.conflicts)
            self.assertEqual(
                json.dumps(_decode(kind, kept.content), sort_keys=True),
                json.dumps(expected, sort_keys=True),
            )
            again = merge_documents(kind, new, kept.content, new, kept.content)
            self.assertFalse(again.conflicts)
            self.assertEqual(again.content, kept.content)

    @PROPERTY_SETTINGS
    @hypothesis.given(
        document=hypothesis.strategies.dictionaries(
            hypothesis.strategies.text(max_size=8).filter(
                lambda key: "\x00" not in key
            ),
            hypothesis.strategies.text(max_size=12),
            max_size=4,
        )
    )
    def test_unicode_json_values_and_resolution_paths_roundtrip(
        self, document: dict[str, str]
    ) -> None:
        desired = json.dumps(document, ensure_ascii=True).encode()
        structured.Document(contract.ResourceKind.JSON, desired)
        result = merge_documents(
            contract.ResourceKind.JSON,
            b"{}",
            b"{}",
            desired,
            b"{}",
        )
        self.assertEqual(json.loads(result.content), document)
        observed = {key: "observed:" + value for key, value in document.items()}
        resolved = merge_documents(
            contract.ResourceKind.JSON,
            b"{}",
            b"{}",
            desired,
            json.dumps(observed, ensure_ascii=True).encode(),
            key_choices={
                KeyPath((key,)): policy.ContentChoice.INSTALLED
                for key in sorted(document)
            },
        )
        self.assertEqual(json.loads(resolved.content), observed)
        self.assertEqual(
            resolved.resolved_paths, tuple(KeyPath((key,)) for key in sorted(document))
        )


if __name__ == "__main__":
    unittest.main()
