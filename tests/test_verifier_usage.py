"""Offline shared-budget verifier integration; no live tools or API transport."""

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from agents.sucher.tools import ToolRuntime
from agents.usage import UsageAccountingError, UsageTracker
from agents.verifier.verifier import Verifier, validate_checks
from config import OpenCodeConfig
from test_usage import reported
from test_verifier import FakeSources, answer, response


class VerifierUsageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = ToolRuntime(workspace=self.root)
        self.config = OpenCodeConfig(api_key="offline-key", model="verifier-model",
                                     base_url="https://example.invalid/v1", plan="console", session_id="offline-session")
        self.client = AsyncMock()
        self.client.__aenter__.return_value = self.client
        self.client.__aexit__.return_value = False
        self.create = self.client.chat.completions.create
        self.create.side_effect = self.supported
        self.enterContext(patch.object(OpenCodeConfig, "async_client", return_value=self.client))
        self.enterContext(patch.object(ToolRuntime, "execute", new_callable=AsyncMock,
                                      side_effect=AssertionError("No live runtime tools")))

    @staticmethod
    def supported(**request):
        context = json.loads(request["messages"][-1]["content"])
        result = response(answer(context["accession"], context["claims"], quote=context["official_source"]["text"]))
        result.usage = reported()
        result.id = "chatcmpl-verifier"
        result.model = "actual-verifier-model"
        return result

    def seed(self, *accessions):
        (self.root / "coverage.json").write_text(json.dumps({"version": 1, "calls": [{"requested": list(accessions)}]}))

    def verifier(self, **kwargs):
        sources = FakeSources()
        verifier = Verifier(self.config, self.runtime, sources=sources, **kwargs)
        sources.workspace = verifier.source_runtime.workspace
        return verifier

    @staticmethod
    def rows(verifier):
        return [json.loads(line) for line in (verifier.directory / "results.jsonl").read_text().splitlines()]

    def events(self):
        return [json.loads(line) for line in (self.root / "model-usage.jsonl").read_text().splitlines()]

    async def test_real_attached_tracker_shares_research_and_verification_threshold(self):
        self.seed("GSE1", "GSE2", "GSE3")
        original = self.root / "response.md"
        original.write_text("Keep the extraction report unchanged")
        self.runtime.usage = UsageTracker(self.root, max_tokens=200,
                                          input_price_per_million=2, output_price_per_million=4)
        self.runtime.usage.record({"model": "research-model", "usage": reported()}, model="research-model", phase="research")
        verifier = self.verifier()
        self.assertIs(verifier.usage, self.runtime.usage)
        summary = await verifier.run("review", "")
        self.assertEqual(summary["status"], "interrupted")
        self.assertEqual((summary["verified"], summary["failed"], summary["pending"], summary["model_calls"]), (1, 0, 2, 1))
        self.assertEqual(self.create.await_count, 1)
        self.assertEqual([row["accession"] for row in self.rows(verifier)], ["GSE1"])
        self.assertIn("pending, not negative", summary["reason"])
        self.assertIn("token stop threshold", summary["reason"])
        self.assertIn("GSE2, GSE3", (verifier.directory / "report.md").read_text())
        self.assertEqual(original.read_text(), "Keep the extraction report unchanged")
        usage = self.runtime.usage.summary()
        self.assertEqual((usage["calls"], usage["total_tokens"]), (2, 240))
        self.assertEqual(usage["per_phase"]["verification"]["calls"], 1)
        self.assertIn("actual-verifier-model", usage["per_model"])
        self.assertEqual(self.events()[-1]["requested_model"], "verifier-model")
        self.assertEqual(self.events()[-1]["response_id"], "chatcmpl-verifier")

    async def test_exhausted_research_budget_stops_without_a_failed_target_or_api_request(self):
        self.seed("GSE1", "GSE2")
        self.runtime.usage = UsageTracker(self.root, max_tokens=120)
        self.runtime.usage.record({"usage": reported()}, model="research-model", phase="research")
        verifier = self.verifier()
        summary = await verifier.run("review", "")
        self.assertEqual((summary["status"], summary["checked"], summary["failed"], summary["pending"]),
                         ("interrupted", 0, 0, 2))
        self.assertEqual(summary["model_calls"], 0)
        self.create.assert_not_awaited()
        self.assertEqual(self.rows(verifier), [])
        self.assertEqual(self.runtime.usage.summary()["calls"], 1)

    async def test_record_is_durable_before_validation(self):
        self.seed("GSE1")
        verifier = self.verifier()

        def validate(*args):
            self.assertEqual(self.events()[0]["phase"], "verification")
            self.assertEqual(json.loads((self.root / "usage.json").read_text())["total_tokens"], 120)
            return validate_checks(*args)

        with patch("agents.verifier.verifier.validate_checks", side_effect=validate) as checks:
            summary = await verifier.run("review", "")
        checks.assert_called_once()
        self.assertEqual(summary["status"], "passed")
        self.assertEqual(verifier.usage.summary()["calls"], 1)

    async def test_refusal_truncation_empty_and_invalid_json_still_record_returned_usage(self):
        outcomes = [response(None, refusal="no"), response(None, finish_reason="length"),
                    response("not JSON"), type("Empty", (), {"choices": []})()]
        for index, result in enumerate(outcomes):
            with self.subTest(index=index):
                self.root = self.root / f"case-{index}"
                self.root.mkdir()
                self.runtime = ToolRuntime(workspace=self.root)
                self.seed("GSE1", "GSE2")
                result.usage = reported()
                self.create.side_effect = None
                self.create.return_value = result
                self.runtime.usage = UsageTracker(self.root, max_tokens=100)
                verifier = self.verifier()
                summary = await verifier.run("review", "")
                self.assertEqual((summary["status"], summary["failed"], summary["pending"]), ("interrupted", 1, 1))
                self.assertEqual(verifier.usage.summary()["calls"], 1)
                self.assertEqual(len(self.events()), 1)

    async def test_missing_usage_is_recorded_and_blocks_next_budgeted_verification(self):
        self.seed("GSE1", "GSE2")
        self.runtime.usage = UsageTracker(self.root, max_tokens=1000)

        def no_usage(**request):
            result = self.supported(**request)
            del result.usage
            return result

        self.create.side_effect = no_usage
        verifier = self.verifier()
        summary = await verifier.run("review", "")
        self.assertEqual((summary["status"], summary["verified"], summary["failed"], summary["pending"]), ("interrupted", 1, 0, 1))
        self.assertEqual(self.create.await_count, 1)
        self.assertIsNone(self.events()[0]["total_tokens"])
        self.assertEqual(verifier.usage.summary()["missing_usage_calls"], 1)
        self.assertIn("missing or partial", summary["reason"])

    async def test_standalone_verifier_with_missing_runtime_usage_creates_tracker(self):
        self.seed("GSE1", "GSE2")
        self.assertNotIn("usage", vars(self.runtime))
        verifier = self.verifier()
        summary = await verifier.run("review", "")
        self.assertEqual(summary["status"], "passed")
        self.assertIs(self.runtime.usage, verifier.usage)
        self.assertIs(type(verifier.usage), UsageTracker)
        self.assertEqual(verifier.usage.summary()["calls"], 2)
        self.assertIsNone(verifier.usage.summary()["cost_usd"])

    async def test_mock_generated_tracker_is_never_used(self):
        self.seed("GSE1")
        fake = Mock(spec=UsageTracker)
        self.runtime.usage = fake
        verifier = self.verifier()
        self.assertIs(type(verifier.usage), UsageTracker)
        await verifier.run("review", "")
        fake.before_request.assert_not_called()
        fake.record.assert_not_called()
        fake.summary.assert_not_called()

    async def test_explicit_standalone_tracker_and_attached_tracker_precedence(self):
        self.seed("GSE1")
        explicit = UsageTracker(self.root, max_tokens=1000)
        verifier = self.verifier(usage=explicit)
        self.assertIs(verifier.usage, explicit)
        other = UsageTracker(self.root / "other")
        second = self.verifier(usage=other)
        self.assertIs(second.usage, explicit)
        await verifier.run("review", "")
        self.assertEqual(explicit.summary()["calls"], 1)
        self.assertEqual(other.summary()["calls"], 0)

    async def test_budget_interrupted_retry_preserves_original_results_and_reuses_checks(self):
        self.seed("GSE1", "GSE2", "GSE3")
        self.runtime.usage = UsageTracker(self.root, max_tokens=120)
        first = self.verifier()
        summary = await first.run("review", "")
        self.assertEqual((summary["verified"], summary["pending"]), (1, 2))
        original = {path.relative_to(first.directory): path.read_bytes()
                    for path in first.directory.rglob("*") if path.is_file()}
        retry = self.verifier(retry_from="verification")
        summary = await retry.run("review", "")
        self.assertEqual((summary["status"], summary["verified"], summary["reused"], summary["failed"], summary["pending"]),
                         ("interrupted", 1, 1, 0, 2))
        self.assertEqual(self.create.await_count, 1)
        self.assertEqual(original, {path.relative_to(first.directory): path.read_bytes()
                                    for path in first.directory.rglob("*") if path.is_file()})

    async def test_journal_append_failure_interrupts_after_exactly_one_request_with_all_checks_pending(self):
        self.seed("GSE1", "GSE2", "GSE3")
        original_report = self.root / "response.md"
        original_report.write_text("Preserve the extraction report")
        verifier = self.verifier()
        original_open = os.open

        def fail_append(path, flags, *args, **kwargs):
            if path == "model-usage.jsonl" and flags & os.O_APPEND:
                raise OSError("injected append failure")
            return original_open(path, flags, *args, **kwargs)

        with (patch("agents.usage.os.open", side_effect=fail_append),
              patch("agents.verifier.verifier.validate_checks", wraps=validate_checks) as checks):
            summary = await verifier.run("review", "")
        checks.assert_not_called()
        self.assertEqual(self.create.await_count, 1)
        self.assertEqual(verifier.sources.calls, ["GSE1"])
        self.assertEqual((summary["status"], summary["checked"], summary["failed"], summary["pending"], summary["model_calls"]),
                         ("interrupted", 0, 0, 3, 1))
        self.assertIn("accounting infrastructure failure", summary["reason"])
        self.assertIn("pending, not negative", summary["reason"])
        self.assertEqual(self.rows(verifier), [])
        self.assertEqual(original_report.read_text(), "Preserve the extraction report")
        self.assertFalse(verifier.usage.summary()["accounting_healthy"])
        self.assertFalse((self.root / "model-usage.jsonl").exists())
        with self.assertRaises(UsageAccountingError):
            verifier.usage.before_request("any", "research")
        with self.assertRaises(UsageAccountingError):
            verifier.usage.before_request("any", "verification")
        # A fresh verifier must not silently replace the poisoned shared tracker.
        retry = self.verifier(retry_from="verification")
        retry_summary = await retry.run("review", "")
        self.assertEqual((retry_summary["status"], retry_summary["failed"], retry_summary["pending"]),
                         ("interrupted", 0, 3))
        self.assertEqual(self.create.await_count, 1)

    async def test_summary_failure_interrupts_after_one_request_and_restores_published_usage_once(self):
        self.seed("GSE1", "GSE2", "GSE3")
        verifier = self.verifier()
        with (patch.object(verifier.usage, "_save_summary", side_effect=OSError("injected summary failure")),
              patch("agents.verifier.verifier.validate_checks", wraps=validate_checks) as checks):
            summary = await verifier.run("review", "")
        checks.assert_not_called()
        self.assertEqual(self.create.await_count, 1)
        self.assertEqual(verifier.sources.calls, ["GSE1"])
        self.assertEqual((summary["status"], summary["checked"], summary["failed"], summary["pending"]),
                         ("interrupted", 0, 0, 3))
        self.assertEqual(self.rows(verifier), [])
        self.assertIn("accounting infrastructure failure", summary["reason"])
        self.assertIn("do not retry recording", summary["reason"])
        self.assertEqual(verifier.usage.summary()["calls"], 1)
        self.assertFalse(verifier.usage.summary()["accounting_healthy"])
        journal = (self.root / "model-usage.jsonl").read_bytes()
        with self.assertRaises(UsageAccountingError):
            verifier.usage.before_request("any", "research")
        with self.assertRaises(UsageAccountingError):
            verifier.usage.record(self.supported(**self.create.call_args.kwargs),
                                  model=self.config.model, phase="verification")
        restored = UsageTracker(self.root)
        self.assertTrue(restored.summary()["accounting_healthy"])
        self.assertEqual(restored.summary()["calls"], 1)
        self.assertEqual(restored.summary()["total_tokens"], 120)
        self.assertEqual(len(self.events()), 1)
        self.assertEqual((self.root / "model-usage.jsonl").read_bytes(), journal)

    async def test_accounting_failure_preserves_previous_checks_and_leaves_current_target_pending(self):
        self.seed("GSE1", "GSE2", "GSE3")
        verifier = self.verifier()
        append = verifier.usage._append_event
        calls = 0

        def fail_second(event):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("injected second append failure")
            append(event)

        with patch.object(verifier.usage, "_append_event", side_effect=fail_second):
            summary = await verifier.run("review", "")
        self.assertEqual((summary["status"], summary["verified"], summary["failed"], summary["pending"]),
                         ("interrupted", 1, 0, 2))
        self.assertEqual(self.create.await_count, 2)
        self.assertEqual(verifier.sources.calls, ["GSE1", "GSE2"])
        self.assertEqual([row["accession"] for row in self.rows(verifier)], ["GSE1"])
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(verifier.usage.summary()["calls"], 1)
        self.assertFalse(verifier.usage.summary()["accounting_healthy"])

    async def test_standalone_verifier_does_not_hide_symlinked_workspace_from_tracker(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "sentinel").write_text("untouched")
        link = self.root / "linked-workspace"
        link.symlink_to(outside, target_is_directory=True)
        self.runtime = ToolRuntime(workspace=link)
        with self.assertRaisesRegex(UsageAccountingError, "symlinks"):
            self.verifier()
        self.create.assert_not_awaited()
        self.assertEqual([path.name for path in outside.iterdir()], ["sentinel"])
        self.assertEqual((outside / "sentinel").read_text(), "untouched")

    async def test_no_targets_creates_no_usage_events_or_api_calls(self):
        verifier = self.verifier()
        summary = await verifier.run("review", "")
        self.assertEqual(summary["status"], "not_applicable")
        self.create.assert_not_awaited()
        self.assertEqual(verifier.usage.summary()["calls"], 0)
        self.assertFalse((self.root / "model-usage.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
