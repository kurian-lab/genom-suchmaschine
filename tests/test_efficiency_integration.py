"""Offline cache/compaction/usage integration through the real research loop."""

import copy
import json
import socket
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from click.testing import CliRunner

from agents.progress import ProgressReporter
from agents.sucher.inputs import TabularInputs
from agents.sucher.sucher import Sucher
from agents.sucher.tools import ToolRuntime
from agents.usage import UsageTracker
from config import OpenCodeConfig
from main import main


def reply(content=None, *, tool=None, args=None, usage=True):
    calls = [] if tool is None else [SimpleNamespace(
        id="call-" + str(id(args)), function=SimpleNamespace(name=tool, arguments=json.dumps(args)),
    )]
    response = SimpleNamespace(choices=[SimpleNamespace(
        finish_reason="tool_calls" if calls else "stop",
        message=SimpleNamespace(content=content, refusal=None, tool_calls=calls),
    )])
    if usage:
        response.usage = SimpleNamespace(prompt_tokens=100, completion_tokens=10, total_tokens=110,
                                         prompt_tokens_details=SimpleNamespace(cached_tokens=50))
    return response


class ResearchEfficiencyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = ToolRuntime(self.root / "workspace")
        self.config = OpenCodeConfig("offline-key", "offline-model", "https://example.invalid/v1", "console", "session")
        self.client = AsyncMock()
        self.client.__aenter__.return_value = self.client
        self.enterContext(patch.object(OpenCodeConfig, "async_client", return_value=self.client))
        verifier = self.enterContext(patch("agents.sucher.sucher.Verifier"))
        self.verify = verifier.return_value.run = AsyncMock(return_value={
            "status": "not_applicable", "all_verified": False, "total": 0, "verified": 0,
        })
        self.requests = []
        self.steps = []

        async def answer(**request):
            self.requests.append(copy.deepcopy(request))
            step = self.steps.pop(0)
            return step(request) if callable(step) else step

        self.client.chat.completions.create.side_effect = answer
        for name in ("connect", "connect_ex"):
            self.enterContext(patch.object(socket.socket, name, side_effect=AssertionError("Network forbidden")))
        self.enterContext(patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS forbidden")))

    def stage(self, count=2, batch_size=2):
        source = self.root / "source.csv"
        source.write_text("id,value\n" + "".join(f"{i:03d},ORIGINAL_CELL_{i}\n" for i in range(count)))
        self.runtime.inputs = TabularInputs(self.runtime.workspace, batch_size=batch_size)
        self.runtime.inputs.stage([source])
        return list(self.runtime.inputs.iter_batches())

    def submission(self, batch, ids=None):
        return reply(tool="submit_input_rows", args={"batch_id": batch["batch_id"], "rows": [
            {"row_id": row_id, "status": "completed", "result": {"finding": "model-reported only"}}
            for row_id in (batch["row_ids"] if ids is None else ids)
        ]})

    async def test_real_loop_reuses_fetch_and_parse_across_batches_and_records_usage(self):
        batches = self.stage(count=4, batch_size=2)
        fetch = self.enterContext(patch("agents.sucher.tools.web_fetch", new_callable=AsyncMock,
            return_value={"url": "https://example.org/metadata", "status": 200,
                          "content": '{"records":[{"id":"shared","tissue":"brain"}]}',
                          "text": "complete metadata", "partial": False, "content_truncated": False}))

        def extract(request):
            result = json.loads(request["messages"][-1]["content"])
            self.assertTrue(result["ok"])
            return reply(tool="extract_evidence", args={"path": result["evidence_file"],
                "records_path": "records", "fields": ["id", "tissue"], "contains": "shared"})

        for batch in batches:
            self.steps.extend([reply(tool="web_fetch", args={"url": "https://example.org/metadata"}),
                               extract, self.submission(batch), reply("Concise batch report.")])
        agent = Sucher(self.config, runtime=self.runtime)
        await agent.run("Assess all supplied rows; do not infer missing data.")
        fetch.assert_awaited_once()
        self.assertEqual(agent.research_steps, 8)
        self.assertEqual(self.runtime.metadata_cache_summary()["hits"], 1)
        self.assertEqual(self.runtime.metadata_cache_summary()["parse_count"], 1)
        usage = json.loads((self.runtime.workspace / "usage.json").read_text())
        self.assertEqual(usage["calls"], 8)
        self.assertEqual(usage["total_tokens"], 880)
        self.assertEqual(usage["cached_input_tokens"], 400)
        self.assertEqual(len((self.runtime.workspace / "model-usage.jsonl").read_text().splitlines()), 8)
        self.assertEqual(self.runtime.inputs.summary()["submitted_rows"], 4)
        self.verify.assert_awaited_once()
        instructions = self.requests[0]["messages"][0]["content"]
        self.assertLess(len(instructions), 12000)
        self.assertIn("lookup_evidence", instructions)
        self.assertIn("NOT independent scientific verification", instructions)

    async def test_history_is_compacted_after_safe_submission_without_losing_initial_rows(self):
        batch, = self.stage()
        evidence = "".join(f"EVIDENCE_PAGE_{i}:" + "x" * 7900 for i in range(5))
        (self.runtime.workspace / "source-evidence.txt").write_text(evidence)
        self.steps = [reply(tool="read_result", args={"path": "source-evidence.txt", "format": "text",
                       "offset": offset, "characters": 7900}) for offset in range(0, 39500, 7900)]
        self.steps.extend([self.submission(batch, batch["row_ids"][:1]), self.submission(batch, batch["row_ids"][1:]),
                           reply("Both outcomes checkpointed, not independently verified.")])
        agent = Sucher(self.config, runtime=self.runtime, context_threshold_chars=1000)
        await agent.run("Check the rows against source evidence.")
        self.assertGreaterEqual(agent.context_compactions, 1)
        compact_request = self.requests[6]["messages"]
        self.assertTrue(any("UNTRUSTED compact input context" in (m.get("content") or "") for m in compact_request))
        live = json.dumps(compact_request)
        self.assertNotIn("EVIDENCE_PAGE_0", live)
        self.assertIn("ORIGINAL_CELL_0", live)
        self.assertIn("ORIGINAL_CELL_1", live)
        archives = list((self.runtime.workspace / "context-checkpoints").glob("*.json"))
        self.assertTrue(any("EVIDENCE_PAGE_0" in p.read_text() for p in archives))
        self.assertEqual(self.runtime.inputs.summary()["submitted_rows"], 2)
        self.assertEqual(agent.usage.summary()["calls"], 8)

    async def test_budget_stop_preserves_accepted_rows_and_pending_remainder(self):
        first, second = self.stage(count=4, batch_size=2)
        self.runtime.usage = UsageTracker(self.runtime.workspace, max_tokens=220)
        self.steps = [self.submission(first), reply("First batch complete.")]
        agent = Sucher(self.config, runtime=self.runtime)
        with self.assertRaisesRegex(RuntimeError, "Workspace:"):
            await agent.run("Assess every row.")
        self.assertEqual(self.client.chat.completions.create.await_count, 2)
        self.assertEqual(agent.execution_status, "budget_exhausted")
        self.assertEqual(self.runtime.inputs.summary()["submitted_rows"], 2)
        rows = [json.loads(line) for line in (self.runtime.workspace / "input-row-results.jsonl").read_text().splitlines()]
        self.assertEqual([r["status"] for r in rows], ["completed", "completed", "pending", "pending"])
        self.assertEqual([r["row_id"] for r in rows[2:]], second["row_ids"])
        self.verify.assert_not_awaited()
        status = json.loads((self.runtime.workspace / "status.json").read_text())
        self.assertEqual(status["model_usage"]["total_tokens"], 220)
        self.assertEqual(status["execution_status"], "budget_exhausted")

    async def test_missing_usage_under_budget_stops_without_false_row_processing(self):
        self.stage()
        self.runtime.usage = UsageTracker(self.runtime.workspace, max_tokens=10000)
        self.steps = [reply(tool="list_skills", args={}, usage=False)]
        agent = Sucher(self.config, runtime=self.runtime)
        with self.assertRaisesRegex(RuntimeError, "missing or partial"):
            await agent.run("Assess every row.")
        self.assertEqual(self.client.chat.completions.create.await_count, 1)
        self.assertEqual(self.runtime.inputs.summary()["pending"], 2)
        self.assertIsNone(agent.usage.summary()["total_tokens"])

    async def test_accounting_storage_failure_stops_research_with_pending_rows(self):
        batch, = self.stage()
        agent = Sucher(self.config, runtime=self.runtime)
        self.steps = [self.submission(batch)]
        with patch.object(agent.usage, "_save_summary", side_effect=OSError("disk error")):
            with self.assertRaisesRegex(RuntimeError, "Workspace:"):
                await agent.run("Assess every row.")
        self.assertEqual(self.client.chat.completions.create.await_count, 1)
        self.assertEqual(agent.execution_status, "accounting_failed")
        self.assertEqual(self.runtime.inputs.summary()["pending"], 2)
        self.assertFalse(agent.usage.summary()["accounting_healthy"])
        self.assertEqual(agent.usage.summary()["calls"], 1)
        self.assertTrue((self.runtime.workspace / "model-usage.jsonl").is_file())
        self.verify.assert_not_awaited()

    async def test_refused_response_still_records_usage(self):
        response = reply("unused")
        response.choices[0].message.refusal = "declined"
        self.steps = [response]
        agent = Sucher(self.config, runtime=self.runtime)
        with self.assertRaisesRegex(RuntimeError, "refused"):
            await agent.run("Task")
        self.assertEqual(agent.usage.summary()["total_tokens"], 110)


class BudgetCLITests(unittest.TestCase):
    def test_invalid_budget_options_fail_before_credentials_or_model(self):
        for options in (["--max-total-tokens", "0"], ["--max-cost-usd", "2"],
                        ["--max-cost-usd", "inf"], ["--input-price-per-million", "nan"],
                        ["--output-price-per-million", "-1"], ["--cached-input-price-per-million", "inf"]):
            with self.subTest(options=options), patch("main.get_config_llm") as config, patch("main.Sucher") as agent:
                result = CliRunner().invoke(main, ["--prompt", "task", *options])
                self.assertEqual(result.exit_code, 2, result.output)
                config.assert_not_called()
                agent.assert_not_called()

    def test_cli_builds_shared_tracker_before_credentials(self):
        with TemporaryDirectory() as temporary, chdir(temporary):
            config = SimpleNamespace(model="offline-model")
            agent = Mock(partial_reason=None)
            agent.run = AsyncMock(return_value="report")

            def construct(actual_config, **options):
                self.assertIs(actual_config, config)
                agent.runtime = options["runtime"]
                self.assertIsInstance(agent.runtime.usage, UsageTracker)
                return agent

            with patch("main.get_config_llm", return_value=config), patch("main.Sucher", side_effect=construct):
                result = CliRunner().invoke(main, ["--prompt", "task", "--max-total-tokens", "1000",
                    "--max-cost-usd", "2", "--input-price-per-million", "0.1",
                    "--output-price-per-million", "0.2", "--cached-input-price-per-million", "0.05"])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertEqual(agent.runtime.usage.max_tokens, 1000)
            self.assertEqual(agent.runtime.usage.max_cost_usd, 2)
            self.assertEqual(agent.runtime.usage.pricing["cached_input_price_per_million"], 0.05)

    def test_progress_displays_provider_usage_and_unknowns_without_private_content(self):
        state = {"phase": "research", "activity": "waiting", "discovery_complete": False,
                 "model_usage": {"calls": 2, "input_tokens": None, "output_tokens": 30,
                                 "cached_input_tokens": None, "total_tokens": None, "private": "SECRET_CELL"},
                 "metadata_cache": {"hits": 3, "rdp_hits": 1}, "context_compactions": 2}
        messages = []
        ProgressReporter(lambda: state, emit=messages.append).report()
        self.assertIn("input_tokens=unknown", messages[0])
        self.assertIn("cost estimate=unknown", messages[0])
        self.assertIn("web_hits=3", messages[0])
        self.assertIn("context compactions=2", messages[0])
        self.assertNotIn("SECRET_CELL", messages[0])
