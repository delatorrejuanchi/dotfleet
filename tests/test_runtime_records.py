"""Target runtime records parse strictly, round-trip and enforce their invariants."""

import unittest

from dotfleet import contract
from dotfleet.contract import accounts, claims, filesystem
from dotfleet.target_runtime import (
    account,
    errors,
    identity,
    payload,
)
from tests.runtime_fixture import (
    File,
    JsonObject,
    WireTestCase,
    encode,
    enrollment_json,
    ledger_entry,
    ledger_json,
)


class RecordTests(unittest.TestCase):
    def test_enrollment_requires_only_a_canonical_uuid_and_schema_version(
        self,
    ) -> None:
        target_uuid = "abcdef01-1111-4111-8111-111111111111"
        raw = {
            "schema_version": 1,
            "target_identity": target_uuid,
        }
        record = account.parse_enrollment(raw)
        self.assertEqual(record, contract.TargetIdentity.parse(target_uuid, "test"))
        for broken in (
            {**raw, "unexpected_field": []},
            {**raw, "schema_version": 2},
            {**raw, "target_id": "alias"},
            {**raw, "source_ids": ["a/one", "a/one"]},
            {**raw, "schema_version": True},
            {**raw, "target_identity": target_uuid.upper()},
            {**raw, "target_identity": "{" + target_uuid + "}"},
            {**raw, "target_identity": target_uuid[:-1]},
        ):
            with self.subTest(broken=broken), self.assertRaises(errors.ProtocolError):
                account.parse_enrollment(broken)

    def test_ledger_rejects_invalid_identity_fields_and_entry_order(self) -> None:
        enrollment = accounts.TargetEnrollment.parse(enrollment_json(), "enrollment")
        raw = ledger_json([ledger_entry("Dir/a", File(b"x"))])
        for broken in (
            {**raw, "target_id": "alias"},
            {**raw, "schema_version": True},
            {**raw, "target_identity": str(contract.TargetIdentity.generate())},
            {**raw, "source_id": "other/source"},
            {**raw, "entries": [ledger_entry("z", File(b"z")), *raw["entries"]]},
            {
                **raw,
                "entries": [
                    ledger_entry("Dir/a", File(b"x")),
                    ledger_entry("dir/a", File(b"y")),
                ],
            },
            {**raw, "entries": [{**raw["entries"][0], "resource_kind": "copy"}]},
            {**raw, "entries": [{**raw["entries"][0], "accepted_mode": None}]},
        ):
            with self.subTest(broken=broken), self.assertRaises(errors.ProtocolError):
                claims.Ledger.parse(broken, "ledger", enrollment=enrollment)

    def test_observations_keep_special_mode_bits_and_reject_invalid_modes(
        self,
    ) -> None:
        for raw in (
            {"destination": "d", "content": {"kind": "directory"}, "mode": 0o2755},
            {
                "destination": "f",
                "content": {"kind": "file", "content_base64": encode(b"x")},
                "mode": 0o4755,
            },
            {"destination": "m", "content": {"kind": "missing"}, "mode": None},
            {
                "destination": "dir/l",
                "content": {"kind": "symbolic-link", "target": "../t"},
                "mode": None,
            },
            {
                "destination": "u",
                "content": {"kind": "unsupported", "path_kind": "fifo"},
                "mode": None,
            },
        ):
            raw = {**raw, "parent_writable": False}
            with self.subTest(raw=raw):
                observation = filesystem.ObservedResource.parse(raw, "resource")
                self.assertEqual(observation.to_json(), raw)
        for broken in (
            {"destination": "d", "content": {"kind": "directory"}, "mode": 0o10000},
            {"destination": "d", "content": {"kind": "directory"}, "mode": True},
            {"destination": "d", "content": {"kind": "directory"}, "mode": 0.5},
            {"destination": "d", "content": {"kind": "directory"}, "mode": None},
            {"destination": "m", "content": {"kind": "missing"}, "mode": 0o644},
            {
                "destination": "l",
                "content": {"kind": "symbolic-link", "target": "../t"},
                "mode": None,
            },
            {
                "destination": "l",
                "content": {"kind": "symbolic-link", "target": "/abs"},
                "mode": None,
            },
            {"destination": "../x", "content": {"kind": "missing"}, "mode": None},
            {
                "destination": "m",
                "content": {"kind": "missing"},
                "mode": None,
                "parent_writable": 1,
            },
        ):
            with self.subTest(broken=broken), self.assertRaises(errors.ProtocolError):
                filesystem.ObservedResource.parse(
                    {"parent_writable": True, **broken}, "resource"
                )

    def test_reused_inode_and_missing_handle_are_different_evidence(self) -> None:
        inode = identity.Inode(1, 9)
        first = identity.FileIdentity(inode, contract.Digest.of_bytes(b"first"))
        reused = identity.FileIdentity(inode, contract.Digest.of_bytes(b"second"))
        unavailable = identity.FileIdentity(inode, None)

        self.assertFalse(first.matches(reused))
        self.assertTrue(unavailable.matches(first))
        with self.assertRaisesRegex(OSError, "recorded file identity"):
            first.matches(unavailable)

    def test_file_content_requires_canonical_base64(self) -> None:
        def observation(encoded: object) -> JsonObject:
            return {
                "destination": "f",
                "content": {"kind": "file", "content_base64": encoded},
                "mode": 0o644,
                "parent_writable": True,
            }

        parsed = filesystem.ObservedResource.parse(observation("QQ=="), "resource")
        self.assertEqual(parsed.content, filesystem.FileContent(b"A"))
        self.assertEqual(parsed.mode, filesystem.ObservedMode(0o644))
        for broken in ("QR==", "QQ", "QQ==\n", " QQ==", "Q Q==", "@@", 1):
            with self.subTest(broken=broken), self.assertRaises(errors.ProtocolError):
                filesystem.ObservedResource.parse(observation(broken), "resource")


class DeploymentRecordTests(WireTestCase):
    def test_apply_rejects_inconsistent_operations_and_claims(self) -> None:
        raw = self.account.payload({"a": File(b"x", 0o600)})
        payload.ApplyPayload.parse(raw)
        [resource] = raw["resources"]
        operation = resource["operation"]

        def with_operation(fields: JsonObject) -> JsonObject:
            return {**raw, "resources": [{**resource, "operation": fields}]}

        incomplete = ledger_entry("a", File(b"x"))
        del incomplete["accepted"]
        for broken in (
            {**raw, "kept_ledger": ledger_json([incomplete], self.account.identity)},
            {
                **raw,
                "next_ownership_ledger": ledger_json(
                    [incomplete], self.account.identity
                ),
            },
            *(
                with_operation({**operation, "mode": mode})
                for mode in (0o2755, 0o200, True, 0.5)
            ),
            with_operation({**operation, "extra": 1}),
            with_operation({"kind": "set-file-mode", "mode": 0o600}),
            with_operation({"kind": "remove-resource"}),
            with_operation({"kind": "write-symbolic-link", "target": "../t"}),
            {**raw, "resources": [{"operation": operation}]},
            {**raw, "resources": [resource, resource]},
            {**raw, "membership": "unknown-membership"},
            {
                **raw,
                "next_ownership_ledger": {
                    **raw["next_ownership_ledger"],
                    "target_identity": str(contract.TargetIdentity.generate()),
                },
            },
            {**raw, "extra": 1},
        ):
            with self.subTest(broken=broken), self.assertRaises(errors.ProtocolError):
                payload.ApplyPayload.parse(broken)


if __name__ == "__main__":
    unittest.main()
