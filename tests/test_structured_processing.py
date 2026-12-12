"""Document admission proves the same grammar and limits needed by merging."""

import json
import math
import sys
import tomllib
import unittest

from dotfleet import contract
from dotfleet.domain import structured
from dotfleet.domain.key_path import KeyPath
from tests.reconciliation_fixture import merge_documents


class StructuredProcessingTests(unittest.TestCase):
    def test_excess_depth_is_rejected_at_each_document_boundary(self) -> None:
        depth = structured.MAX_NESTING_DEPTH + 1
        cases = (
            (
                "parser recursion",
                contract.ResourceKind.JSON,
                b'{"owned":' * 1200 + b"0" + b"}" * 1200,
                "^source JSON nesting is too deep",
            ),
            (
                "JSON mapping limit",
                contract.ResourceKind.JSON,
                b'{"x":' * depth + b"1" + b"}" * depth,
                "nesting is too deep",
            ),
            (
                "JSON array limit",
                contract.ResourceKind.JSON,
                b'{"x":' + b"[" * (depth - 1) + b"1" + b"]" * (depth - 1) + b"}",
                "nesting is too deep",
            ),
            (
                "TOML mapping limit",
                contract.ResourceKind.TOML,
                (".".join(["x"] * depth) + " = 1\n").encode(),
                "nesting is too deep",
            ),
        )
        for label, kind, content, detail in cases:
            with self.subTest(case=label), self.assertRaisesRegex(ValueError, detail):
                structured.Document(kind, content)
        with (
            self.subTest(case="observed parser recursion"),
            self.assertRaises(structured.StructuredContentError),
        ):
            merge_documents(
                contract.ResourceKind.JSON,
                b"{}",
                b"{}",
                b"{}",
                b'{"owned":' * 1200 + b"0" + b"}" * 1200,
            )

    def test_document_admission_rejects_invalid_literals(self) -> None:
        cases = (
            (contract.ResourceKind.JSON, b'{"a": 1, "a": 2}', ""),
            (contract.ResourceKind.JSON, b'{"a": NaN}', ""),
            (
                contract.ResourceKind.JSON,
                b'{"a": [1' + b"0" * structured.MAX_INTEGER_DIGITS + b"]}",
                "decimal digits",
            ),
            (
                contract.ResourceKind.JSON,
                b'{"a": -1' + b"0" * sys.int_info.default_max_str_digits + b"}",
                "^source JSON integer exceeds",
            ),
            (
                contract.ResourceKind.TOML,
                b"a = 0x" + b"f" * structured.MAX_INTEGER_DIGITS,
                "decimal digits",
            ),
            (contract.ResourceKind.JSON, b'{"a": 1e400}', ""),
            (
                contract.ResourceKind.JSON,
                b'{"value": "\\ud800"}',
                "unpaired surrogate",
            ),
            (
                contract.ResourceKind.JSON,
                b'{"value": "\\udfff"}',
                "unpaired surrogate",
            ),
            (
                contract.ResourceKind.JSON,
                b'{"\\ud800": 1}',
                "unpaired surrogate",
            ),
            (
                contract.ResourceKind.JSON,
                b'{"outer": {"\\udfff": 1}}',
                "unpaired surrogate",
            ),
            (
                contract.ResourceKind.JSON,
                b'{"array": ["ok", {"nested": ["\\ud800"]}]}',
                "unpaired surrogate",
            ),
            (contract.ResourceKind.TOML, b"invalid = [", "^source TOML"),
        )
        for kind, content, detail in cases:
            with (
                self.subTest(kind=kind, content=content),
                self.assertRaisesRegex(ValueError, detail),
            ):
                structured.Document(kind, content)

    def test_unrepresentable_json_exponent_is_an_actionable_document_error(
        self,
    ) -> None:
        with self.assertRaisesRegex(
            structured.StructuredContentError, "decimal limits"
        ):
            merge_documents(
                contract.ResourceKind.JSON,
                b'{"theme": 1}',
                b'{"theme": 1}',
                b'{"theme": 2}',
                b'{"application": 1e-99999999999999999999}',
            )

    def test_lossless_toml_integers_are_not_capped_at_int64(self) -> None:
        wide = 2**100
        content = f"owned = {wide}\n".encode()
        structured.Document(contract.ResourceKind.TOML, content)
        result = merge_documents(
            contract.ResourceKind.TOML,
            b"owned = 1\n",
            b"owned = 1\n",
            content,
            b"owned = 1\n",
        )
        self.assertEqual(tomllib.loads(result.content.decode()), {"owned": wide})

    def test_multiline_line_ending_respelling_preserves_accepted_state_and_bytes(
        self,
    ) -> None:
        previous = b'motd = """Welcome\nback"""\n'
        observed = previous.replace(b"\n", b"\r\n")
        self.assertEqual(
            tomllib.loads(previous.decode()), tomllib.loads(observed.decode())
        )
        result = merge_documents(
            contract.ResourceKind.TOML,
            previous,
            previous,
            previous,
            observed,
        )
        self.assertEqual(result.conflicts, ())
        self.assertEqual(result.content, observed)

    def test_admitted_depth_can_be_compared_merged_and_rendered(self) -> None:
        limit = structured.MAX_NESTING_DEPTH
        for kind, content, changed in (
            (
                contract.ResourceKind.JSON,
                b'{"x":' * limit + b"1" + b"}" * limit,
                b'{"x":' * limit + b"2" + b"}" * limit,
            ),
            (
                contract.ResourceKind.TOML,
                (".".join(["x"] * limit) + " = 1\n").encode(),
                (".".join(["x"] * limit) + " = 2\n").encode(),
            ),
            (
                contract.ResourceKind.JSON,
                b'{"x":' + b"[" * (limit - 1) + b"1" + b"]" * (limit - 1) + b"}",
                b'{"x":' + b"[" * (limit - 1) + b"2" + b"]" * (limit - 1) + b"}",
            ),
        ):
            with self.subTest(kind=kind, spelling=content[:20]):
                structured.Document(kind, content)
                structured.Document(kind, changed)
                result = merge_documents(kind, content, content, changed, content)
                self.assertEqual(result.conflicts, ())
                parse = (
                    json.loads if kind is contract.ResourceKind.JSON else tomllib.loads
                )
                self.assertEqual(
                    parse(result.content.decode()), parse(changed.decode())
                )
                structured.Document(kind, result.content)

    def test_signed_zero_is_owned_value_change_in_both_formats(self) -> None:
        for kind, positive, negative in (
            (
                contract.ResourceKind.JSON,
                b'{"owned": 0.0}',
                b'{"owned": -0.0}',
            ),
            (
                contract.ResourceKind.TOML,
                b"owned = 0.0\n",
                b"owned = -0.0\n",
            ),
        ):
            with self.subTest(kind=kind):
                result = merge_documents(kind, positive, positive, negative, positive)
                value = (
                    json.loads(result.content)
                    if kind is contract.ResourceKind.JSON
                    else tomllib.loads(result.content.decode())
                )
                owned = value["owned"]
                assert isinstance(owned, float)
                self.assertEqual(math.copysign(1, owned), -1)
                conflict = merge_documents(kind, positive, positive, positive, negative)
                self.assertEqual(conflict.conflicts, (KeyPath(("owned",)),))

    def test_json_number_respellings_preserve_installed_bytes(self) -> None:
        prior = b'{"fontSize":14.0,"values":[1e2,{"nested":2.0}]}\n'
        observed = b'{"fontSize":14,"values":[100,{"nested":2}]}\n'
        result = merge_documents(
            contract.ResourceKind.JSON, prior, prior, prior, observed
        )
        self.assertEqual(result.content, observed)
        self.assertEqual(result.conflicts, ())

    def test_changes_in_numeric_precision_or_type_require_a_choice(self) -> None:
        for kind, previous, observed in (
            (
                contract.ResourceKind.JSON,
                b'{"n":9007199254740993}',
                b'{"n":9007199254740992.0}',
            ),
            (contract.ResourceKind.JSON, b'{"n":1}', b'{"n":true}'),
            (contract.ResourceKind.JSON, b'{"n":0}', b'{"n":-0.0}'),
            (contract.ResourceKind.TOML, b"n = 14.0\n", b"n = 14\n"),
        ):
            with self.subTest(kind=kind, observed=observed):
                result = merge_documents(kind, previous, previous, previous, observed)
                self.assertEqual(result.conflicts, (KeyPath(("n",)),))
