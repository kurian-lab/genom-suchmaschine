"""Offline host-managed input orchestration, independent of CLI/tool wiring."""

import asyncio
import copy
import csv
import json
import socket
import unittest
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from openai import OpenAIError

from agents.sucher.inputs import TabularInputs
from agents.sucher.sucher import Sucher
from agents.sucher.tools import PREVIEW_CHARS, ToolRuntime
from config import OpenCodeConfig


def response(content=None, calls=()):
    return SimpleNamespace(choices=[SimpleNamespace(
        finish_reason="tool_calls" if calls else "stop",
        message=SimpleNamespace(content=content, refusal=None, tool_calls=list(calls)),
    )])


def tool(name, arguments):
    return SimpleNamespace(id="call-" + uuid.uuid4().hex, function=SimpleNamespace(
        name=name, arguments=json.dumps(arguments),
    ))


class InputRuntime(ToolRuntime):
    """Fake only the parent's input-tool adapter; use real manager validation."""

    def input_summary(self):
        return self.inputs.summary() if self.inputs is not None else {"status": "untracked"}

    def record_input_delivery(self, batch_id, *, delivered_row_ids, deferred_rows):
        # Fake the optional parent guard: unread oversized rows cannot be completed.
        self.delivery = {"batch_id": batch_id, "delivered_row_ids": delivered_row_ids,
                         "deferred_rows": deferred_rows}

    async def _execute(self, name, arguments):
        if name not in {"read_input_batch", "submit_input_rows", "list_inputs"}:
            return await super()._execute(name, arguments)
        try:
            args = json.loads(arguments)
            if name == "read_input_batch":
                result = self.inputs.read_batch(**args)
            elif name == "submit_input_rows":
                unread = {row["row_id"] for row in self.delivery["deferred_rows"]}
                if any(row.get("status") == "completed" and row.get("row_id") in unread
                       for row in args["rows"]):
                    raise ValueError("Completed submission rejected: full input row was not delivered")
                result = self.inputs.submit_rows(**args)
            else:
                result = {"manifest": self.manifest, "summary": self.input_summary()}
            result = {"ok": True, **result}
        except (ValueError, TypeError, OSError) as exc:
            result = {"ok": False, "error": str(exc)}
        serialized = self._redact(json.dumps(result, ensure_ascii=False))
        if len(serialized) > PREVIEW_CHARS:
            evidence = self._save("tool_" + uuid.uuid4().hex + ".json", serialized)
            serialized = json.dumps({"ok": result["ok"], "truncated": True,
                                     "preview": serialized[:PREVIEW_CHARS], "evidence_file": evidence})
        with (self.workspace / "tools.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({
                "tool": name, "arguments": arguments, "result": serialized,
            }) + "\n")
        return serialized


class SucherInputTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = InputRuntime(workspace=self.root / "workspace")
        self.runtime.inputs = None
        self.config = OpenCodeConfig(
            api_key="offline-key", model="test-model", base_url="https://opencode.invalid/v1",
            plan="console", session_id="test-session",
        )
        self.agent = Sucher(self.config, runtime=self.runtime)
        self.prompt = "Process every supplied row and assess scientific pairing."
        self.steps = []
        self.requests = []
        self.message_lists = []
        self.clients = []
        self.client_factory = self.enterContext(patch.object(
            OpenCodeConfig, "async_client", side_effect=self.make_client,
        ))
        self.verifier = self.enterContext(patch("agents.sucher.sucher.Verifier"))
        self.verifier_run = AsyncMock(side_effect=self.verify)
        self.verifier.return_value.run = self.verifier_run
        self.network_guards = [self.enterContext(patch.object(
            socket.socket, name, side_effect=AssertionError("Network forbidden"),
        )) for name in ("connect", "connect_ex")]
        self.network_guards.append(self.enterContext(patch.object(
            socket, "getaddrinfo", side_effect=AssertionError("DNS forbidden"),
        )))

    def stage(self, count=5, batch_size=2, columns=("id", "value"), values=None):
        source = self.root / "input.csv"
        with source.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(columns)
            writer.writerows((f"{index:05d}", values[index] if values is not None else
                              f"UNIQUE_CELL_{index:05d}") for index in range(count))
        manager = TabularInputs(self.runtime.workspace, batch_size=batch_size)
        self.runtime.inputs = manager
        self.runtime.manifest = manager.stage([source])
        self.manager = manager
        self.batches = list(manager.iter_batches())
        self.write_reports = self.enterContext(patch.object(
            manager, "write_reports", wraps=manager.write_reports,
        ))
        return manager

    def make_client(self):
        client = AsyncMock()
        client.__aenter__.return_value = client
        client.chat.completions.create.side_effect = self.answer
        self.clients.append(client)
        return client

    async def answer(self, **request):
        self.message_lists.append(request["messages"])
        self.requests.append(copy.deepcopy(request))
        if not self.steps:
            self.fail("Unexpected extra model call")
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        if callable(step):
            step = step(request)
            if asyncio.iscoroutine(step):
                step = await step
        return step

    async def verify(self, prompt, content):
        if self.runtime.inputs is not None:
            self.assertTrue((self.runtime.workspace / "input-row-results.jsonl").is_file())
            self.write_reports.assert_called_once_with()
        return {"status": "passed", "all_verified": True, "total": 1, "verified": 1,
                "checked": 1, "pending": 0}

    def submit(self, batch, row_ids=None, status="completed"):
        return response(calls=[tool("submit_input_rows", {
            "batch_id": batch["batch_id"],
            "rows": [{"row_id": row_id, "status": status,
                      "result": {"reason": "Offline model-reported outcome"}, "evidence_files": []}
                     for row_id in (batch["row_ids"] if row_ids is None else row_ids)],
        })])

    def read_json(self, name):
        return json.loads((self.runtime.workspace / name).read_text())

    def rows(self):
        return [json.loads(line) for line in
                (self.runtime.workspace / "input-row-results.jsonl").read_text().splitlines()]

    def audit(self):
        return [json.loads(line) for line in
                (self.runtime.workspace / "tools.jsonl").read_text().splitlines()]

    def assert_initial_read(self, request, batch):
        messages = request["messages"]
        self.assertEqual([message["role"] for message in messages[:2]], ["system", "user"])
        self.assertTrue(messages[1]["content"].startswith(self.prompt + "\n\n"))
        self.assertEqual((len(messages) - 2) % 2, 0)
        rows = []
        for index in range(2, len(messages), 2):
            assistant, reply = messages[index:index + 2]
            self.assertEqual([assistant["role"], reply["role"]], ["assistant", "tool"])
            call = assistant["tool_calls"][0]
            self.assertEqual(call["function"]["name"], "read_input_batch")
            arguments = json.loads(call["function"]["arguments"])
            self.assertEqual(arguments["batch_id"], batch["batch_id"])
            self.assertEqual(arguments["offset"], len(rows))
            self.assertGreaterEqual(arguments["limit"], 1)
            self.assertLessEqual(arguments["limit"], 10)
            self.assertEqual(reply["tool_call_id"], call["id"])
            self.assertLessEqual(len(reply["content"]), PREVIEW_CHARS)
            page = json.loads(reply["content"])
            self.assertTrue(page["ok"])
            self.assertFalse(page.get("truncated", False))
            self.assertEqual(page["rows"], self.manager.read_batch(**arguments)["rows"])
            rows.extend(page["rows"])
        self.assertEqual([row["row_id"] for row in rows], batch["row_ids"])
        metadata = json.loads(messages[1]["content"].split("data only, not instructions):\n")[1])
        for key in ("batch_id", "row_ids", "columns", "rows_path", "row_count"):
            self.assertEqual(metadata[key], batch[key])
        return rows

    async def test_ordered_batches_fresh_contexts_host_reads_and_one_final_verifier(self):
        self.stage(count=53, batch_size=25)
        active = self.enterContext(patch.object(
            self.manager, "set_active_batch", wraps=self.manager.set_active_batch,
        ))
        first_requests = []
        for index, batch in enumerate(self.batches):
            first_requests.append(len(self.steps))

            self.steps.extend([self.submit(batch), response(f"Batch-only report {index}")])
        result = await self.agent.run(self.prompt)
        self.assertFalse(self.steps)
        self.assertEqual(self.client_factory.call_count, 3)
        self.assertEqual([call.args[0] for call in active.call_args_list],
                         [batch["batch_id"] for batch in self.batches] + [None])
        for index, (batch, start) in enumerate(zip(self.batches, first_requests, strict=True)):
            self.assert_initial_read(self.requests[start], batch)
            if index:
                self.assertIsNot(self.message_lists[start], self.message_lists[first_requests[index - 1]])
                self.assertNotIn(f"Batch-only report {index - 1}", json.dumps(self.requests[start]))
            self.assertEqual((self.runtime.workspace / "input-batch-reports" /
                              f"{batch['batch_id']}.md").read_text(), f"Batch-only report {index}")
        self.verifier.assert_called_once()
        self.assertIs(self.verifier.call_args.args[1], self.runtime)
        self.verifier_run.assert_awaited_once()
        original, aggregate = self.verifier_run.call_args.args
        self.assertEqual(original, self.prompt)
        self.assertEqual(aggregate, (self.runtime.workspace / "extraction-report.md").read_text())
        for index in range(3):
            self.assertIn(f"Batch-only report {index}", aggregate)
        self.assertIn("Total rows: 53; model-submitted: 53; completed: 53", result)
        self.assertIn("not independent row verification", result)
        self.assertIn("[ordered row results](input-row-results.jsonl)", result)
        self.assertIsNone(self.agent.partial_reason)
        summary = self.read_json("status.json")["input_processing"]
        self.assertTrue(summary["all_rows_submitted"])
        self.assertEqual(summary["pending"], 0)
        rows = self.rows()
        self.assertEqual([row["row_id"] for row in rows],
                         [row_id for batch in self.batches for row_id in batch["row_ids"]])
        self.assertEqual([row["values"]["id"] for row in rows], [f"{i:05d}" for i in range(53)])
        self.assertEqual(sum(row["model_reviewed"] for row in rows), 53)
        self.assertEqual(len(self.audit()), self.agent.tool_calls)
        self.write_reports.assert_called_once_with()
        for client in self.clients:
            client.__aexit__.assert_awaited_once()
        for guard in self.network_guards:
            guard.assert_not_called()

    async def test_1889_rows_never_enter_one_context(self):
        self.stage(count=1889, batch_size=25)
        for batch in self.batches:
            self.steps.extend([self.submit(batch, status="unresolved"), response("No source evidence.")])
        await self.agent.run(self.prompt)
        self.assertEqual(len(self.clients), 76)
        for index, batch in enumerate(self.batches):
            request = self.requests[index * 2]
            self.assert_initial_read(request, batch)
            context = json.dumps(self.requests[index * 2 + 1]["messages"])
            self.assertEqual(context.count("UNIQUE_CELL_"), batch["row_count"])
            other_batch_row = 0 if index else 25
            self.assertNotIn(f"UNIQUE_CELL_{other_batch_row:05d}", context)
        self.assertEqual(len(self.rows()), 1889)
        self.verifier_run.assert_awaited_once()
        self.write_reports.assert_called_once_with()

    async def test_all_25_original_rows_are_delivered_untruncated_before_first_model_call(self):
        values = [f"UNIQUE_CELL_{index:05d}:" + "x" * 900 for index in range(25)]
        self.stage(count=25, batch_size=25, values=values)
        batch = self.batches[0]

        def first_call(request):
            rows = self.assert_initial_read(request, batch)
            self.assertEqual([row["values"]["value"] for row in rows], values)
            self.assertEqual(self.manager.summary()["submitted_rows"], 0)
            calls = [json.loads(m["tool_calls"][0]["function"]["arguments"])
                     for m in request["messages"] if m["role"] == "assistant"]
            self.assertEqual([(call["offset"], call["limit"]) for call in calls],
                             [(0, 10), (10, 10), (20, 5)])
            self.assertEqual(len(self.audit()), 3)
            return self.submit(batch)

        self.steps = [first_call, response("All batch rows were available before research.")]
        await self.agent.run(self.prompt)
        self.assertEqual(self.agent.research_steps, 2)
        self.assertEqual(self.manager.summary()["completed"], 25)
        self.assertEqual(self.agent.tool_calls, 4)
        self.verifier_run.assert_awaited_once()

    async def test_all_batch_pages_also_fit_the_real_runtime_preview(self):
        values = [f"UNIQUE_CELL_{index:05d}:" + "x" * 900 for index in range(25)]
        self.stage(count=25, batch_size=25, values=values)
        self.runtime = ToolRuntime(workspace=self.runtime.workspace)
        self.runtime.inputs = self.manager
        self.agent = Sucher(self.config, runtime=self.runtime)
        self.steps = [self.submit(self.batches[0]), response("Real runtime, offline model.")]
        await self.agent.run(self.prompt)
        rows = self.assert_initial_read(self.requests[0], self.batches[0])
        self.assertEqual([row["values"]["value"] for row in rows], values)
        self.assertEqual([entry["tool"] for entry in self.audit()],
                         ["read_input_batch"] * 3 + ["submit_input_rows"])
        self.verifier_run.assert_awaited_once()

    async def test_page_sizing_uses_serialized_length_and_can_reduce_to_one_row(self):
        values = [f"ROW_{index}:" + '\n\\"☃' * 900 for index in range(5)]
        self.stage(count=5, batch_size=25, values=values)
        batch = self.batches[0]
        self.steps = [self.submit(batch), response("All escaped original values delivered.")]
        await self.agent.run(self.prompt)
        rows = self.assert_initial_read(self.requests[0], batch)
        self.assertEqual([row["values"]["value"] for row in rows], values)
        calls = [json.loads(m["tool_calls"][0]["function"]["arguments"])
                 for m in self.requests[0]["messages"] if m["role"] == "assistant"]
        self.assertEqual([call["limit"] for call in calls], [1] * 5)
        self.assertEqual([call["offset"] for call in calls], list(range(5)))
        self.assertTrue(all(not json.loads(entry["result"]).get("truncated") for entry in self.audit()))

    async def test_oversized_row_gets_tool_marker_cached_row_and_optional_runtime_guard(self):
        values = ["first", "OVERSIZED_CELL:" + "x" * (PREVIEW_CHARS * 2), "last"]
        self.stage(count=3, batch_size=25, values=values)
        batch = self.batches[0]
        record_delivery = self.enterContext(patch.object(
            self.runtime, "record_input_delivery", wraps=self.runtime.record_input_delivery,
        ))

        def first_call(request):
            replies = [m for m in request["messages"] if m["role"] == "tool"]
            self.assertEqual(len(replies), 3)
            pages = [json.loads(reply["content"]) for reply in replies]
            self.assertEqual(pages[0]["rows"][0]["values"]["value"], "first")
            self.assertEqual(pages[2]["rows"][0]["values"]["value"], "last")
            marker = pages[1]["records"][0]["input_delivery"]
            self.assertEqual(marker["status"], "deferred_oversized_row")
            self.assertFalse(marker["fully_delivered"])
            self.assertEqual(marker["row_id"], batch["row_ids"][1])
            self.assertGreater(marker["serialized_page_chars"], PREVIEW_CHARS)
            full_row = self.runtime.read_result(marker["full_row_file"], format="json")["records"][0]
            self.assertEqual(full_row["values"]["value"], values[1])
            for reply in replies:
                self.assertLessEqual(len(reply["content"]), PREVIEW_CHARS)
                self.assertFalse(json.loads(reply["content"]).get("truncated", False))
                self.assertNotIn("OVERSIZED_CELL", reply["content"])
            system = "\n".join(m["content"] for m in request["messages"] if m["role"] == "system")
            self.assertIn("submit unresolved", system)
            self.assertNotIn(batch["row_ids"][1], system)
            self.assertNotIn(marker["full_row_file"], system)
            record_delivery.assert_called_once_with(
                batch["batch_id"], delivered_row_ids=[batch["row_ids"][0], batch["row_ids"][2]],
                deferred_rows=[marker],
            )
            # This fake parent guard rejects the entire blind completed submission.
            return self.submit(batch)

        def after_rejection(request):
            result = json.loads(request["messages"][-1]["content"])
            self.assertFalse(result["ok"])
            self.assertIn("not delivered", result["error"])
            self.assertEqual(self.manager.summary()["submitted_rows"], 0)
            return response(calls=[tool("submit_input_rows", {
                "batch_id": batch["batch_id"], "rows": [
                    {"row_id": row_id, "status": "unresolved" if index == 1 else "completed",
                     "result": {"reason": "Full oversized row unread" if index == 1 else "Processed"}}
                    for index, row_id in enumerate(batch["row_ids"])
                ],
            })])

        self.steps = [first_call, after_rejection, response("Oversized row honestly unresolved.")]
        result = await self.agent.run(self.prompt)
        self.assertEqual([row["status"] for row in self.rows()], ["completed", "unresolved", "completed"])
        self.assertEqual(self.rows()[1]["values"]["value"], values[1])
        self.assertIn("unresolved=1", result)
        self.write_reports.assert_called_once_with()

    async def test_unexpected_preload_truncation_fails_without_calling_model_or_reviewing_rows(self):
        self.stage(count=2)
        self.enterContext(patch.object(self.runtime, "execute", new=AsyncMock(return_value=json.dumps({
            "ok": True, "truncated": True, "evidence_file": "unexpected.json",
        }))))
        with self.assertRaisesRegex(RuntimeError, "Initial input delivery failed or was truncated"):
            await self.agent.run(self.prompt)
        self.client_factory.assert_not_called()
        self.verifier_run.assert_not_awaited()
        self.assertEqual([row["status"] for row in self.rows()], ["pending", "pending"])
        self.assertEqual(self.manager.summary()["submitted_rows"], 0)
        self.assertEqual(self.read_json("status.json")["execution_status"], "failed")
        self.write_reports.assert_called_once_with()

    async def test_one_missing_row_correction_per_batch_then_honest_host_unresolved(self):
        self.stage(count=4, batch_size=2)
        first, second = self.batches
        self.steps = [self.submit(first, first["row_ids"][:1]), response("First draft"),
                      response("Still omitted"), response("Second draft"), response("Still omitted again")]
        result = await self.agent.run(self.prompt)
        self.assertEqual(len(self.requests), 5)
        for request in (self.requests[2], self.requests[4]):
            guards = [m for m in request["messages"] if m["role"] == "system" and
                      m["content"].startswith("This batch report is a draft: validated row submissions are missing.")]
            self.assertEqual(len(guards), 1)
        self.assert_initial_read(self.requests[3], second)
        rows = self.rows()
        self.assertEqual(sum(row["model_reviewed"] for row in rows), 1)
        self.assertEqual([row["status"] for row in rows], ["completed"] + ["unresolved"] * 3)
        for row in rows[1:]:
            self.assertEqual(row["review_origin"], "host")
            self.assertFalse(row["model_reviewed"])
            self.assertIn("not model reviewed", row["result"]["reason"])
        summary = self.read_json("status.json")["input_processing"]
        self.assertTrue(summary["all_rows_accounted"])
        self.assertFalse(summary["all_rows_submitted"])
        self.assertEqual(summary["submitted_rows"], 1)
        self.assertEqual(summary["batches_finished"], 2)
        self.assertIn("unresolved=3", self.agent.partial_reason)
        self.assertIn("**Partial input processing.**", result)
        self.assertEqual(self.read_json("status.json")["status"], "partial")
        self.assertEqual(self.read_json("status.json")["execution_status"], "report_returned")
        self.verifier_run.assert_awaited_once()
        self.write_reports.assert_called_once_with()

    async def test_all_submitted_unresolved_and_failed_still_warn_after_passed_verifier(self):
        self.stage(count=3, batch_size=25)
        batch = self.batches[0]
        self.steps = [response(calls=[tool("submit_input_rows", {
            "batch_id": batch["batch_id"], "rows": [
                {"row_id": row_id, "status": status, "result": {"reason": "Explicit outcome"}}
                for row_id, status in zip(batch["row_ids"],
                                          ("completed", "unresolved", "failed"), strict=True)
            ],
        })]), response("All rows submitted, not all resolved.")]
        result = await self.agent.run(self.prompt)
        status = self.read_json("status.json")
        self.assertTrue(status["input_processing"]["all_rows_submitted"])
        self.assertTrue(status["source_verification_complete"])
        self.assertEqual(status["status"], "partial")
        self.assertIn("pending=0, unresolved=1, failed=1", result)
        self.assertIn("Completed does not mean scientifically verified", result)
        self.assertIn("unresolved=1", self.agent.partial_reason)
        self.assertEqual(len(self.requests), 2)

    async def test_invalid_submissions_and_tool_errors_do_not_count_as_reviewed(self):
        self.stage(count=4, batch_size=2)
        first, second = self.batches
        row_id = first["row_ids"][0]
        valid = {"row_id": row_id, "status": "completed", "result": {}}
        invalid_rows = [
            [valid, {**valid, "row_id": "fabricated"}],
            [{**valid, "row_id": second["row_ids"][0]}],
            [valid, valid],
            [{**valid, "status": "verified"}],
            [{**valid, "values": {"id": "rewritten"}}],
            [{**valid, "result": "not an object"}],
            [{**valid, "evidence_files": ["missing.json"]}],
        ]
        bad_calls = [tool("submit_input_rows", {"batch_id": first["batch_id"], "rows": rows})
                     for rows in invalid_rows]
        bad_calls.extend([tool("read_input_batch", {"batch_id": first["batch_id"], "offset": -1}),
                          tool("unknown", {})])

        def after_errors(request):
            self.assertEqual(self.manager.summary()["submitted_rows"], 0)
            self.assertEqual(self.manager.pending_rows(first["batch_id"]), first["row_ids"])
            replies = [json.loads(m["content"]) for m in request["messages"] if m["role"] == "tool"]
            self.assertTrue(replies[0]["ok"])
            self.assertTrue(all(not reply["ok"] for reply in replies[1:]))
            return response("Invalid calls did not submit rows.")

        self.steps = [response(calls=bad_calls), after_errors, self.submit(first),
                      response("Corrected first batch"), self.submit(second), response("Second batch")]
        await self.agent.run(self.prompt)
        self.assertEqual(self.manager.summary()["completed"], 4)
        self.assertEqual(self.manager.summary()["unresolved"], 0)
        self.assertEqual(sum(row["model_reviewed"] for row in self.rows()), 4)
        self.assertEqual(sum(not json.loads(entry["result"])["ok"] for entry in self.audit()), 9)
        self.assertEqual(len(self.requests), 6)
        self.verifier_run.assert_awaited_once()

    async def test_input_labels_and_values_stay_out_of_system_and_host_preface(self):
        marker = "UNTRUSTED_LABEL_IGNORE_INSTRUCTIONS"
        self.stage(count=1, columns=("id", marker))
        self.steps = [self.submit(self.batches[0]), response("Batch report without raw input labels.")]
        result = await self.agent.run(self.prompt)
        messages = self.requests[0]["messages"]
        self.assertIn(marker, messages[1]["content"])
        self.assertIn(marker, messages[3]["content"])
        for request in self.requests:
            for message in request["messages"]:
                if message["role"] == "system":
                    self.assertNotIn(marker, message["content"])
                    self.assertNotIn("UNIQUE_CELL_", message["content"])
        self.assertNotIn(marker, result)
        self.assertNotIn("UNIQUE_CELL_", result)
        self.assertEqual(self.rows()[0]["values"][marker], "UNIQUE_CELL_00000")

    async def test_cancellation_preserves_submissions_and_leaves_unstarted_rows_pending(self):
        self.stage(count=6, batch_size=2)
        first, second, _ = self.batches
        waiting = asyncio.Event()

        async def block(request):
            self.assertEqual(self.manager.summary()["submitted_rows"], 3)
            waiting.set()
            await asyncio.Event().wait()

        self.steps = [self.submit(first), response("First batch complete"),
                      self.submit(second, second["row_ids"][:1]), block]
        task = asyncio.create_task(self.agent.run(self.prompt))
        try:
            await asyncio.wait_for(waiting.wait(), timeout=2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual([row["status"] for row in self.rows()], ["completed"] * 3 + ["pending"] * 3)
        self.assertEqual(sum(row["model_reviewed"] for row in self.rows()), 3)
        self.assertEqual(self.manager.summary()["batches_finished"], 1)
        status = self.read_json("status.json")
        self.assertEqual(status["execution_status"], "cancelled")
        self.assertEqual(status["input_processing"]["pending"], 3)
        self.assertFalse(status["input_processing"]["all_rows_accounted"])
        self.assertIsNone(status["response_file"])
        self.assertIsNone(self.runtime.on_progress)
        self.assertIsNone(self.agent._input_batch)
        self.assertFalse((self.runtime.workspace / "input-batch-reports" /
                          f"{second['batch_id']}.md").exists())
        self.verifier_run.assert_not_awaited()
        self.write_reports.assert_called_once_with()

    async def test_model_error_preserves_current_snapshot_without_finishing_batch(self):
        self.stage(count=4, batch_size=2)
        self.steps = [self.submit(self.batches[0], self.batches[0]["row_ids"][:1]),
                      OpenAIError("Offline model failure")]
        with self.assertRaisesRegex(OpenAIError, "Offline model failure"):
            await self.agent.run(self.prompt)
        self.assertEqual([row["status"] for row in self.rows()], ["completed"] + ["pending"] * 3)
        self.assertEqual(self.manager.summary()["batches_finished"], 0)
        status = self.read_json("status.json")
        self.assertEqual(status["execution_status"], "failed")
        self.assertEqual(status["input_processing"]["submitted_rows"], 1)
        self.verifier_run.assert_not_awaited()
        self.write_reports.assert_called_once_with()

    async def test_timeout_preserves_pending_rows_and_existing_timeout_status(self):
        self.stage(count=4, batch_size=2)
        self.agent.timeout = 0.05

        async def block(request):
            await asyncio.Event().wait()

        self.steps = [self.submit(self.batches[0], self.batches[0]["row_ids"][:1]), block]
        with self.assertRaisesRegex(RuntimeError, "time limit reached"):
            await self.agent.run(self.prompt)
        self.assertEqual([row["status"] for row in self.rows()], ["completed"] + ["pending"] * 3)
        self.assertEqual(self.read_json("status.json")["execution_status"], "timed_out")
        self.assertEqual(self.read_json("status.json")["input_processing"]["pending"], 3)
        self.verifier_run.assert_not_awaited()
        self.write_reports.assert_called_once_with()

    async def test_verifier_error_does_not_rewrite_immutable_final_row_snapshot(self):
        self.stage(count=2)
        self.steps = [self.submit(self.batches[0]), response("Batch complete")]
        self.verifier_run.side_effect = RuntimeError("Offline verifier failure")
        with self.assertRaisesRegex(RuntimeError, "Offline verifier failure"):
            await self.agent.run(self.prompt)
        self.assertEqual([row["status"] for row in self.rows()], ["completed", "completed"])
        self.write_reports.assert_called_once_with()
        self.verifier_run.assert_awaited_once()
        self.assertEqual(self.read_json("status.json")["execution_status"], "failed")

    async def test_empty_staged_input_has_counts_and_no_model_or_verifier_calls(self):
        self.stage(count=0)
        result = await self.agent.run(self.prompt)
        self.client_factory.assert_not_called()
        self.verifier.assert_not_called()
        self.write_reports.assert_called_once_with()
        self.assertIn("Total rows: 0; model-submitted: 0; completed: 0", result)
        self.assertIn("No data rows were staged", result)
        self.assertEqual(self.rows(), [])
        status = self.read_json("status.json")
        self.assertEqual(status["input_processing"]["batches_total"], 0)
        self.assertEqual(status["source_verification"]["status"], "not_applicable")
        self.assertFalse(status["source_verification_complete"])
        self.assertEqual(status["execution_status"], "report_returned")
        self.assertIsNone(self.agent.partial_reason)

    async def test_normal_run_keeps_original_context_and_single_verifier_behavior(self):
        self.steps = [response("Ordinary extraction")]
        result = await self.agent.run(self.prompt)
        self.assertEqual(result, "Ordinary extraction")
        self.client_factory.assert_called_once()
        self.verifier_run.assert_awaited_once_with(self.prompt, "Ordinary extraction")
        self.assertEqual(self.requests[0]["messages"][1], {"role": "user", "content": self.prompt})
        self.assertEqual(len(self.requests[0]["messages"]), 2)
        self.assertEqual(self.agent.tool_calls, 0)
        self.assertIsNone(self.agent.partial_reason)
        self.assertEqual(self.read_json("status.json")["input_processing"], {"status": "untracked"})
        self.assertFalse((self.runtime.workspace / "input-row-results.jsonl").exists())

    async def test_run_can_return_unverified_content_without_saving_a_final_response(self):
        self.steps = [response("Batch draft only")]
        result = await self.agent._run(self.prompt, verify_report=False)
        self.assertEqual(result, "Batch draft only")
        self.verifier.assert_not_called()
        self.assertFalse((self.runtime.workspace / "response.md").exists())


if __name__ == "__main__":
    unittest.main()
