"""Recursive tool schema checks and atomic row submission, entirely offline."""

import copy
import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from agents.sucher.inputs import TabularInputs
from agents.sucher.tools import PREVIEW_CHARS, ToolRuntime, _validate_value


class ToolValidationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = ToolRuntime(self.root / "workspace")
        for name in ("connect", "connect_ex"):
            self.enterContext(patch.object(socket.socket, name, side_effect=AssertionError("Network forbidden")))
        self.enterContext(patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS forbidden")))
        self.enterContext(patch("agents.sucher.tools.asyncio.create_subprocess_exec", new_callable=AsyncMock,
                                side_effect=AssertionError("Child process forbidden")))
        source = self.root / "input.csv"
        source.write_text("study,original\nSRP100,KEEP_ORIGINAL_001\nSRP101,KEEP_ORIGINAL_002\n")
        self.inputs = self.runtime.inputs = TabularInputs(self.runtime.workspace, batch_size=2)
        self.inputs.stage([source])
        self.batch = next(self.inputs.iter_batches())
        self.batch_id = self.batch["batch_id"]
        self.row_ids = self.batch["row_ids"]
        self.inputs.set_active_batch(self.batch_id)
        full = self.runtime.workspace / "full_row.txt"
        full.write_text("full input contents " * 1000)
        self.runtime.record_input_delivery(self.batch_id, delivered_row_ids=[self.row_ids[1]],
                                           deferred_rows=[{"row_id": self.row_ids[0], "full_row_file": "full_row.txt"}])
        self.submit = self.enterContext(patch.object(self.inputs, "submit_rows", wraps=self.inputs.submit_rows))

    def row(self, index=0, **changes):
        return {"row_id": self.row_ids[index], "status": "completed", "result": {"found": True}, **changes}

    async def execute(self, name, **args):
        return json.loads(await self.runtime.execute(name, json.dumps(args)))

    async def submit_rows(self, rows):
        return await self.execute("submit_input_rows", batch_id=self.batch_id, rows=rows)

    async def test_missing_and_malformed_row_id_errors_precede_delivery_guard_for_entire_call(self):
        bad_rows = [
            ({"status": "completed", "result": {}}, "rows[1].row_id is required"),
            (self.row(row_id=None), "rows[1].row_id must be of type string"),
            (self.row(row_id=[]), "rows[1].row_id must be of type string"),
            (self.row(row_id={"nested": "bad"}), "rows[1].row_id must be of type string"),
            (self.row(row_id=12), "rows[1].row_id must be of type string"),
            (self.row(row_id=True), "rows[1].row_id must be of type string"),
        ]
        for malformed, error in bad_rows:
            with self.subTest(row=malformed):
                result = await self.submit_rows([self.row(), malformed])
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"], error)
                self.assertNotIn("full data", result["error"])
        self.submit.assert_not_called()
        self.assertEqual(self.inputs.pending_rows(self.batch_id), self.row_ids)

    async def test_nested_required_additional_properties_enums_and_array_items_are_validated(self):
        cases = [
            ([None], "rows[0] must be of type object"),
            ([[]], "rows[0] must be of type object"),
            (["text"], "rows[0] must be of type object"),
            ([{"row_id": self.row_ids[0], "result": {}}], "rows[0].status is required"),
            ([{"row_id": self.row_ids[0], "status": "completed"}], "rows[0].result is required"),
            ([self.row(result=[])], "rows[0].result must be of type object"),
            ([self.row(status="invented")], "Unsupported rows[0].status"),
            ([self.row(original_values={"original": "tampered"})], "rows[0].original_values is not allowed"),
            ([self.row(evidence_files="file.json")], "rows[0].evidence_files must be of type array"),
            ([self.row(evidence_files=["file.json", None])], "rows[0].evidence_files[1] must be of type string"),
        ]
        for rows, error in cases:
            with self.subTest(rows=rows):
                result = await self.submit_rows(rows)
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"], error)
        self.submit.assert_not_called()

    async def test_unknown_id_is_distinct_from_known_but_not_delivered(self):
        unknown = await self.submit_rows([self.row(row_id="UNKNOWN_ROW")])
        self.assertFalse(unknown["ok"])
        self.assertIn("Unknown or cross-batch row ID at rows[0].row_id", unknown["error"])
        self.assertNotIn("full data", unknown["error"])
        # Unknown IDs anywhere in the call win over a known unread row earlier.
        mixed = await self.submit_rows([self.row(), self.row(row_id="UNKNOWN_ROW")])
        self.assertIn("rows[1].row_id", mixed["error"])
        known = await self.submit_rows([self.row()])
        self.assertFalse(known["ok"])
        self.assertIn("before its full data was delivered", known["error"])
        self.submit.assert_not_called()

    async def test_schema_rejection_and_delivery_rejection_do_not_partially_accept_valid_rows(self):
        for bad in (self.row(row_id=[]), self.row()):
            before = self.inputs.summary()
            result = await self.submit_rows([self.row(1), bad])
            self.assertFalse(result["ok"])
            self.assertEqual(self.inputs.pending_rows(self.batch_id), self.row_ids)
            self.assertEqual(self.inputs.summary(), before)
        self.assertFalse((self.runtime.workspace / "input-row-results.jsonl").exists())
        self.submit.assert_not_called()

    async def test_manager_evidence_validation_remains_atomic(self):
        result = await self.submit_rows([
            self.row(1), self.row(status="unresolved", evidence_files=["missing.json"]),
        ])
        self.assertFalse(result["ok"])
        self.assertEqual(self.inputs.pending_rows(self.batch_id), self.row_ids)
        self.submit.assert_called_once()
        self.assertFalse((self.runtime.workspace / "input-row-results.jsonl").exists())

    async def test_unresolved_unread_row_is_allowed_and_original_values_are_preserved(self):
        before = self.inputs.read_batch(self.batch_id)
        nested_result = {"annotations": [{"value": "answer", "confidence": 0.5}], "arbitrary": {"allowed": True}}
        rows = [self.row(status="unresolved", result=nested_result), self.row(1)]
        original_rows = copy.deepcopy(rows)
        result = await self.submit_rows(rows)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["submitted_rows"], 2)
        self.assertEqual(rows, original_rows)
        self.assertEqual(self.inputs.read_batch(self.batch_id), before)
        self.inputs.write_reports()
        audit = (self.runtime.workspace / "input-row-results.jsonl").read_text()
        self.assertIn("KEEP_ORIGINAL_001", audit)
        self.assertIn("KEEP_ORIGINAL_002", audit)

    async def test_full_read_result_delivery_contract_and_12000_limit_are_unchanged(self):
        offset = 0
        while True:
            result = await self.execute("read_result", path="full_row.txt", format="text", offset=offset)
            self.assertTrue(result["ok"])
            self.assertNotIn("truncated", result)
            self.assertLessEqual(len(json.dumps(result)), PREVIEW_CHARS)
            if result["next_offset"] is None:
                break
            offset = result["next_offset"]
        self.assertTrue((await self.submit_rows([self.row()]))["ok"])
        self.assertEqual(PREVIEW_CHARS, 12000)

    async def test_oversized_submit_arguments_direct_small_split_calls_without_mutation(self):
        result = await self.submit_rows([self.row(1, result={"huge": "x" * 32000})])
        self.assertFalse(result["ok"])
        self.assertIn("split submit_input_rows", result["error"])
        self.assertIn("under 32000 characters", result["error"])
        self.submit.assert_not_called()
        self.assertEqual(self.inputs.pending_rows(self.batch_id), self.row_ids)

    async def test_other_tool_nested_properties_types_and_boolean_integer_are_checked(self):
        self.enterContext(patch("agents.sucher.tools.web_fetch", new_callable=AsyncMock,
                                side_effect=AssertionError("Fetcher must not run")))
        cases = [
            ("web_fetch", {"url": "https://example.org", "params": {"query": {"nested": "bad"}}}, "params.query must be of type string"),
            ("read_result", {"path": "unused", "fields": ["valid", 1]}, "fields[1] must be of type string"),
            ("read_result", {"path": "unused", "offset": True}, "offset must be of type integer"),
            ("extract_evidence", {"path": "unused", "fields": [None]}, "fields[0] must be of type string"),
            ("lookup_evidence", {"contains": "id", "limit": False}, "limit must be of type integer"),
            ("run_skill", {"skill": "riboseq-rdp-database", "script": "scripts/rdp_query.py", "args": ["fields", {}]}, "args[1] must be of type string"),
        ]
        for name, args, error in cases:
            with self.subTest(name=name, args=args):
                result = await self.execute(name, **args)
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"], error)

    def test_recursive_validator_supports_nested_objects_inside_arrays_and_typed_maps(self):
        schema = {"type": "object", "required": ["items"], "additionalProperties": False,
                  "properties": {"items": {"type": "array", "items": {
                      "type": "object", "required": ["details"], "additionalProperties": False,
                      "properties": {"details": {"type": "object", "additionalProperties": {
                          "type": "object", "required": ["count"], "additionalProperties": False,
                          "properties": {"count": {"type": "integer", "minimum": 1}}}}}}}}}
        _validate_value({"items": [{"details": {"one": {"count": 1}}}]}, schema, "")
        invalid = [
            ({"items": [{"details": {"one": {}}}]}, "items[0].details.one.count is required"),
            ({"items": [{"details": {"one": {"count": "1"}}}]}, "items[0].details.one.count must be of type integer"),
            ({"items": [{"details": {"one": {"count": 1, "extra": True}}}]}, "items[0].details.one.extra is not allowed"),
            ({"items": [{"details": {"one": {"count": 0}}}]}, "items[0].details.one.count is outside the allowed range"),
        ]
        for value, error in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError) as raised:
                _validate_value(value, schema, "")
            self.assertEqual(str(raised.exception), error)


if __name__ == "__main__":
    unittest.main()
