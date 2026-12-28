"""Offline parent/subagent integration; no real models or archive requests."""

import asyncio
import copy
import json
import os
import socket
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from openai import APIStatusError

from click.testing import CliRunner

from agents.sucher.coverage import CoverageLedger
from agents.sucher.sucher import Sucher
from agents.sucher.tools import ToolRuntime
from agents.verifier.sources import SourceDocument, VerificationSources
from config import OpenCodeConfig
from main import main


REPORT = "| Database ID | Tissue |\n| --- | --- |\n| GSE1 | brain |\n"
PROMPT = "Find brain datasets; extraction-only conversation marker."


def response(content, *, complete_collection=False):
    calls = [SimpleNamespace(
        id="explicit_collection", function=SimpleNamespace(
            name="complete_collection", arguments="{}",
        ),
    )] if complete_collection else []
    return SimpleNamespace(choices=[SimpleNamespace(
        finish_reason="tool_calls" if calls else "stop",
        message=SimpleNamespace(content=content, refusal=None, tool_calls=calls),
    )])


def source_text(accession):
    return f"Official record {accession}: human brain; adult cohort."


def checked_answer(context):
    """All assigned checks have typed fields and exact official-source quotes."""
    return {
        "accession": context["accession"],
        "checks": [{
            "claim_id": claim_id, "status": "supported",
            "evidence_quote": context["official_source"]["text"],
        } for claim_id in ["identity", *(c["claim_id"] for c in context["claims"])]],
        "corrections": [], "limitations": [],
    }


class VerifierHandoffTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.runtime = ToolRuntime(workspace=Path(temporary.name) / "results")
        self.config = OpenCodeConfig(
            api_key="offline-key", model="extraction-model",
            base_url="https://opencode.invalid/v1", plan="console",
            session_id="extraction-session",
        )
        self.agent = Sucher(self.config, runtime=self.runtime)
        self.clients = [AsyncMock(name=name) for name in ("sucher", "verifier")]
        for client in self.clients:
            client.__aenter__.return_value = client
        self.extraction_create = self.clients[0].chat.completions.create
        self.verifier_create = self.clients[1].chat.completions.create
        self.extraction_create.return_value = response(REPORT)
        self.verifier_create.side_effect = self.model_answer
        self.configs = []
        self.requests = []
        self.fetches = []
        self.fetch_hook = None
        self.answer_hook = checked_answer
        self.expected_report = REPORT
        self.events = []

        def client_factory(config):
            self.configs.append(config)
            if len(self.configs) > 2:
                raise AssertionError("Unexpected extra model client")
            return self.clients[len(self.configs) - 1]

        async def fetch(sources, accession):
            self.fetches.append(accession)
            self.events.append(f"source:{accession}")
            # Assert the real parent's handoff state, not just its final output.
            self.assertEqual(self.read("extraction-report.md"), self.expected_report)
            self.assertFalse((self.runtime.workspace / "response.md").exists())
            self.assertEqual(self.status()["execution_status"], "verifying")
            self.assertEqual(self.status()["source_verification"]["status"], "running")
            self.assertIsNot(sources.runtime, self.runtime)
            self.assertEqual(sources.runtime.workspace,
                             self.runtime.workspace / "verification" / "evidence")
            if self.fetch_hook:
                await self.fetch_hook(accession)
            sources.lookups += 1
            name = sources.runtime._save(
                f"{accession}.json", json.dumps({"content": source_text(accession)}),
            )
            return SourceDocument(
                accession, f"https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc={accession}",
                name, source_text(accession), True,
            )

        self.start_patch(patch.dict(os.environ, {"VERIFIER_MODEL": "opencode/source-model"}))
        self.start_patch(patch.object(OpenCodeConfig, "async_client", new=client_factory))
        self.start_patch(patch.object(VerificationSources, "fetch", new=fetch))
        # Fail closed if a future regression accidentally bypasses our adapters.
        self.start_patch(patch.object(socket.socket, "connect", side_effect=AssertionError("Network forbidden")))
        self.start_patch(patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS forbidden")))

    def start_patch(self, patcher):
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def read(self, name):
        return (self.runtime.workspace / name).read_text(encoding="utf-8")

    def status(self):
        return json.loads(self.read("status.json"))

    def results(self):
        return [json.loads(line) for line in self.read("verification/results.jsonl").splitlines()]

    async def model_answer(self, **request):
        self.requests.append(copy.deepcopy(request))
        context = json.loads(request["messages"][1]["content"])
        return response(json.dumps(self.answer_hook(context)))

    def export(self, name, records, *, query=None, accession=None, failed=False):
        summary = {
            "type": "summary", "status": "partial" if failed else "complete",
            "query": query, "archive": None, "filters": [],
            "search_only": query is not None, "search_limited": False,
            "interrupted": False, "errors": ["fixture failure"] if failed else [],
        }
        self.runtime._save(name, "".join(json.dumps(r) + "\n" for r in [*records, summary]))
        args = (["--query", query, "--search-only"] if query is not None
                else ["--accession", accession])
        self.runtime.coverage.observe_seqout(
            self.runtime.workspace / name, args, return_code=1 if failed else 0,
        )

    def seed(self, accessions=("GSE1",), *, complete=("GSE1",), failed=()):
        self.assertIsInstance(self.runtime.coverage, CoverageLedger)
        self.export("search.jsonl", [{
            "type": "search_page", "data": {"results": [
                {"accession": accession} for accession in accessions
            ]},
        }], query="brain")
        for accession in complete:
            self.project(accession)
        for accession in failed:
            self.project(accession, failed=True)

    def project(self, accession, *, failed=False):
        self.export(f"project_{accession}.jsonl", [{
            "type": "project", "accession": accession,
            "sections": {"project": {
                "status": "failed" if failed else "ok",
                "pages": [] if failed else [{"data": {"accession": accession}}],
            }},
        }], accession=accession, failed=failed)

    async def test_explicit_completion_then_real_verifier_with_fresh_config_and_context(self):
        self.seed()
        self.assertEqual(self.runtime.coverage.snapshot()["status"], "complete")
        evidence = {name: self.read(name) for name in ("search.jsonl", "project_GSE1.jsonl", "coverage.json")}
        self.extraction_create.side_effect = [response(None, complete_collection=True), response(REPORT)]

        async def after_completion(accession):
            self.assertTrue(self.runtime.collection_pass_finished)
            self.assertIn("complete_collection", self.read("tools.jsonl"))
            self.assertEqual(self.extraction_create.await_count, 2)

        self.fetch_hook = after_completion
        result = await self.agent.run(PROMPT)
        self.assertEqual(result, REPORT)
        self.assertTrue(self.runtime.collection_pass_finished)
        tools = [json.loads(line) for line in self.read("tools.jsonl").splitlines()]
        self.assertEqual([tool["tool"] for tool in tools], ["complete_collection"])
        self.assertTrue(json.loads(tools[0]["result"])["ok"])
        self.assertEqual(self.fetches, ["GSE1"])
        self.assertEqual(len(self.configs), 2)
        extraction, verifier = self.configs
        self.assertIs(extraction, self.config)
        self.assertIsNot(verifier, extraction)
        self.assertEqual(extraction.model, "extraction-model")
        self.assertEqual(verifier.model, "source-model")
        self.assertNotEqual(verifier.session_id, extraction.session_id)
        for field in ("api_key", "base_url", "plan"):
            self.assertEqual(getattr(verifier, field), getattr(extraction, field))
        self.assertIsNot(self.clients[0], self.clients[1])
        for client in self.clients:
            client.__aenter__.assert_awaited_once()
            client.__aexit__.assert_awaited_once()
        self.assertTrue(all(call.kwargs["model"] == "extraction-model"
                            for call in self.extraction_create.await_args_list))
        request = self.requests[0]
        self.assertEqual(set(request), {"model", "messages"})
        self.assertEqual(request["model"], "source-model")
        self.assertEqual([m["role"] for m in request["messages"]], ["system", "user"])
        self.assertIn("# Verifier-source subagent", request["messages"][0]["content"])
        self.assertNotEqual(request["messages"][0],
                            self.extraction_create.await_args.kwargs["messages"][0])
        self.assertNotIn("Default biological dataset discovery report", request["messages"][0]["content"])
        self.assertNotIn("explicit_collection", json.dumps(request))
        self.assertNotIn(REPORT, request["messages"][1]["content"])
        context = json.loads(request["messages"][1]["content"])
        self.assertEqual(context["task_criteria"], PROMPT)
        self.assertEqual(context["claims"], [{"claim_id": "row_1/Tissue", "field": "Tissue", "value": "brain"}])
        checked = self.results()[0]
        self.assertEqual(checked["status"], "verified")
        self.assertEqual({c["claim_id"] for c in checked["checks"]}, {"identity", "row_1/Tissue"})
        self.assertTrue((self.runtime.workspace / checked["source_evidence_file"]).is_file())
        self.assertEqual(set(checked["extraction_evidence_files"]), {"search.jsonl", "project_GSE1.jsonl"})
        for name, original in evidence.items():
            self.assertEqual(self.read(name), original)
        self.assertEqual(self.read("extraction-report.md"), REPORT)
        self.assertEqual(self.read("response.md"), REPORT)
        status = self.status()
        self.assertEqual(status["status"], "report_returned")
        self.assertEqual(status["source_verification"]["status"], "passed")
        self.assertTrue(status["collection_complete"])
        self.assertTrue(status["source_verification_complete"])

    async def test_automatic_pending_completion_precedes_final_extraction_and_source_phase(self):
        self.seed(complete=())
        draft = "Early draft, not the final extraction"
        self.extraction_create.side_effect = [response(draft), response(REPORT)]

        async def run_skill(skill, script, args):
            self.assertEqual(skill, "seqout-database")
            self.assertEqual(script, "scripts/seqout.py")
            self.assertEqual(args[args.index("--accession") + 1], "GSE1")
            self.assertEqual(self.fetches, [])
            self.assertFalse((self.runtime.workspace / "extraction-report.md").exists())
            self.events.append("enrich:GSE1")
            self.project("GSE1")
            return {"fixture": True}

        with patch.object(self.runtime, "run_skill", new=AsyncMock(side_effect=run_skill)) as worker:
            self.assertEqual(await self.agent.run(PROMPT), REPORT)
        worker.assert_awaited_once()
        self.assertEqual(self.events, ["enrich:GSE1", "source:GSE1"])
        self.assertEqual(self.read("draft.md"), draft)
        self.assertEqual(self.extraction_create.await_count, 2)
        self.assertEqual(self.verifier_create.await_count, 1)
        self.assertTrue(self.status()["collection_complete"])
        messages = self.extraction_create.await_args.kwargs["messages"]
        self.assertTrue(any(m.get("tool_calls", [{}])[0].get("function", {}).get("name") == "complete_collection"
                            for m in messages if m.get("tool_calls")))

    async def test_all_ledger_records_including_failed_and_pending_are_verified_without_report_rows(self):
        self.seed(("GSE1", "GSE2", "GSE3"), failed=("GSE2",))
        self.runtime.allow_partial_search = True
        before = self.runtime.coverage.snapshot()
        self.assertEqual(set(before["enrichment"]["pending_accessions"]), {"GSE2", "GSE3"})
        await self.agent.run(PROMPT)
        self.assertEqual(self.fetches, ["GSE1", "GSE2", "GSE3"])
        self.assertEqual([r["accession"] for r in self.results()], self.fetches)
        self.assertTrue(all(r["status"] == "verified" for r in self.results()))
        self.assertEqual([json.loads(r["messages"][1]["content"])["claims"] for r in self.requests[1:]], [[], []])
        self.assertTrue(all(len(r["messages"]) == 2 for r in self.requests))
        manifest = json.loads(self.read("verification/targets.json"))
        self.assertEqual([t["accession"] for t in manifest["targets"]], self.fetches)
        status = self.status()
        self.assertFalse(status["collection_complete"])
        self.assertTrue(status["source_verification_complete"])
        self.assertEqual(status["source_verification"]["status"], "passed")
        self.assertEqual(status["status"], "partial")
        self.assertIn("Collection coverage is partial", self.agent.partial_reason)

    async def test_provider_429_returns_warning_report_without_mass_failing_inventory(self):
        ids = ("GSE1", "GSE2", "GSE3")
        self.seed(ids, complete=ids)
        self.verifier_create.side_effect = APIStatusError(
            "OpenCode usage limit reached", response=httpx.Response(
                429, request=httpx.Request("POST", "https://opencode.invalid/v1")), body=None,
        )
        result = await self.agent.run(PROMPT)
        self.assertTrue(result.startswith("# Workflow review"))
        self.assertIn("verification: **interrupted**", result)
        self.assertIn("429", result)
        self.assertTrue(result.endswith(REPORT))
        self.assertEqual(self.read("extraction-report.md"), REPORT)
        self.assertEqual(self.fetches, ["GSE1"])
        summary = self.status()["source_verification"]
        self.assertEqual((summary["failed"], summary["pending"]), (1, 2))
        self.assertFalse(self.status()["source_verification_complete"])
        self.assertEqual(self.status()["execution_status"], "report_returned")
        self.assertEqual(self.status()["status"], "partial")

    async def test_complete_collection_can_have_failed_source_verification(self):
        self.seed()

        async def unavailable(accession):
            raise RuntimeError("Official source unavailable offline")

        self.fetch_hook = unavailable
        result = await self.agent.run(PROMPT)
        self.assertTrue(result.startswith("# Workflow review"))
        self.assertTrue(result.endswith(REPORT))
        self.assertIn("not a fully verified", result)
        status = self.status()
        self.assertTrue(status["collection_complete"])
        self.assertFalse(status["source_verification_complete"])
        self.assertEqual(status["source_verification"]["status"], "failed")
        self.assertEqual(status["source_verification"]["unchecked"], 1)
        self.assertEqual(status["status"], "partial")
        self.verifier_create.assert_not_awaited()
        self.assertEqual(self.results()[0]["status"], "failed")
        self.assertIn("Independent source verification is failed", self.agent.partial_reason)
        self.assertEqual(self.read("response.md"), result)
        self.assertEqual(self.read("extraction-report.md"), REPORT)

    async def assert_invalid_answer_fails_handoff(self, mutate, error):
        self.seed()

        def invalid(context):
            answer = checked_answer(context)
            mutate(answer)
            return answer

        self.answer_hook = invalid
        result = await self.agent.run(PROMPT)
        self.assertTrue(result.startswith("# Workflow review"))
        self.assertTrue(result.endswith(REPORT))
        self.assertEqual(self.results()[0]["status"], "failed")
        self.assertIn(error, self.results()[0]["error"])
        self.assertTrue(self.status()["collection_complete"])
        self.assertFalse(self.status()["source_verification_complete"])
        self.assertEqual(self.status()["source_verification"]["status"], "failed")
        self.assertIn("Independent source verification is failed", self.agent.partial_reason)
        self.assertEqual(self.read("extraction-report.md"), REPORT)

    async def test_invented_quote_cannot_certify_parent_report(self):
        def mutate(answer):
            answer["checks"][1]["evidence_quote"] = "A fabricated source passage"

        await self.assert_invalid_answer_fails_handoff(mutate, "quote absent")

    async def test_untyped_check_cannot_certify_parent_report(self):
        def mutate(answer):
            answer["checks"][1]["status"] = True

        await self.assert_invalid_answer_fails_handoff(mutate, "Invalid verifier claim status")

    async def test_missing_claim_check_cannot_certify_parent_report(self):
        def mutate(answer):
            answer["checks"].pop()

        await self.assert_invalid_answer_fails_handoff(mutate, "exactly the assigned claim IDs")

    def mismatch(self, context):
        answer = checked_answer(context)
        answer["checks"][1]["status"] = "contradicted"
        answer["corrections"] = [{
            "claim_id": "row_1/Tissue", "suggested_value": "brain (review cohort)",
            "evidence_quote": source_text("GSE1"),
        }]
        return answer

    def test_cli_warns_with_real_verifier_findings_without_silently_correcting_report(self):
        self.seed()
        original = self.read("project_GSE1.jsonl")
        self.answer_hook = self.mismatch
        with patch("main.get_config_llm", return_value=self.config), patch("main.Sucher", return_value=self.agent):
            result = CliRunner().invoke(main, ["--prompt", PROMPT])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertTrue(result.stdout.startswith("# Workflow review"))
        self.assertTrue(result.stdout.endswith(REPORT + "\n"))
        self.assertIn("report-claim verified accession outcomes: 0", result.stdout)
        self.assertIn("Warning: Partial report", result.stderr)
        self.assertIn("Independent source verification is partial", result.stderr)
        self.assertIn("verification/report.md", result.stderr)
        self.assertEqual(self.status()["source_verification"]["status"], "partial")
        self.assertTrue(self.status()["collection_complete"])
        self.assertEqual(self.results()[0]["status"], "mismatch")
        self.assertEqual(self.results()[0]["corrections"][0]["suggested_value"], "brain (review cohort)")
        self.assertIn("not been edited", self.read("verification/report.md"))
        self.assertEqual(self.read("project_GSE1.jsonl"), original)
        self.assertEqual(self.read("extraction-report.md"), REPORT)
        self.assertEqual(self.read("response.md") + "\n", result.stdout)

    async def test_timeout_during_source_fetch_checkpoints_unchecked_without_final_response(self):
        self.seed()
        entered = asyncio.Event()

        async def blocked(accession):
            entered.set()
            # Expire only once source fetch is reached, avoiding timing races in setup.
            asyncio.get_running_loop().call_soon(deadline.reschedule, asyncio.get_running_loop().time())
            await asyncio.Event().wait()

        self.fetch_hook = blocked
        # Observe the actual timeout context constructed by Sucher, retaining its behavior.
        original_timeout = asyncio.timeout
        deadline = original_timeout(None)
        self.agent.timeout = 60
        with patch("agents.sucher.sucher.asyncio.timeout", return_value=deadline):
            with self.assertRaisesRegex(RuntimeError, "Agent time limit reached"):
                await self.agent.run(PROMPT)
        self.assertTrue(entered.is_set())
        self.assert_interrupted("timed_out")

    async def test_cancel_during_source_fetch_checkpoints_unchecked_without_final_response(self):
        self.seed()
        entered = asyncio.Event()

        async def blocked(accession):
            entered.set()
            await asyncio.Event().wait()

        self.fetch_hook = blocked
        task = asyncio.create_task(self.agent.run(PROMPT))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assert_interrupted("cancelled")

    def assert_interrupted(self, execution_status):
        status = self.status()
        self.assertEqual(status["execution_status"], execution_status)
        self.assertEqual(status["status"], "partial")
        self.assertIsNone(status["response_file"])
        self.assertTrue(status["collection_complete"])
        self.assertFalse(status["source_verification_complete"])
        summary = json.loads(self.read("verification/summary.json"))
        self.assertEqual(status["source_verification"], summary)
        self.assertEqual(summary["status"], "interrupted")
        self.assertEqual(summary["total"], 1)
        self.assertEqual(summary["unchecked"], 1)
        self.assertEqual(summary["pending"], 1)
        self.assertEqual(summary["checked"], 0)
        self.assertEqual(self.results(), [])
        self.assertIn("unchecked", self.read("verification/report.md"))
        self.assertEqual(self.read("extraction-report.md"), REPORT)
        self.assertFalse((self.runtime.workspace / "response.md").exists())
        self.verifier_create.assert_not_awaited()
        for client in self.clients:
            client.__aexit__.assert_awaited_once()

    async def test_no_targets_requires_no_second_client_or_model_requests(self):
        self.expected_report = "No datasets found."
        self.extraction_create.return_value = response(self.expected_report)
        self.assertEqual(await self.agent.run(PROMPT), self.expected_report)
        self.assertEqual(self.configs, [self.config])
        self.assertEqual(self.fetches, [])
        self.verifier_create.assert_not_awaited()
        self.clients[1].__aenter__.assert_not_awaited()
        self.assertEqual(self.status()["source_verification"]["status"], "not_applicable")
        self.assertFalse(self.status()["source_verification_complete"])
        self.assertEqual(self.results(), [])
        self.assertEqual(json.loads(self.read("verification/targets.json"))["targets"], [])


if __name__ == "__main__":
    unittest.main()
