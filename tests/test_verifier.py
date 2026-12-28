"""Offline verifier contracts; only API transport and official fetching are faked."""

import asyncio
import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from openai import APIStatusError, OpenAIError

from agents.sucher.tools import ToolRuntime
from agents.verifier.inventory import VerificationTarget
from agents.verifier.sources import SourceDocument
from agents.verifier.verifier import Verifier, claims_for, validate_checks
from config import OpenCodeConfig


def answer(accession, claims=(), *, quote=None):
    quote = quote or f"Official record {accession}: human brain; adult; treated cohort."
    return {
        "accession": accession,
        "checks": [
            {"claim_id": claim_id, "status": "supported", "evidence_quote": quote}
            for claim_id in ["identity", *(claim["claim_id"] for claim in claims)]
        ],
        "corrections": [],
        "limitations": [],
    }


def response(value, *, refusal=None, tool_calls=None, finish_reason="stop"):
    return SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(
            content=json.dumps(value) if isinstance(value, dict) else value,
            refusal=refusal, tool_calls=tool_calls,
        ), finish_reason=finish_reason,
    )])


class FakeSources:
    """Fresh documents have real proof files in the verifier's evidence workspace."""

    def __init__(self):
        self.workspace = None
        self.calls = []
        self.outcomes = {}

    @property
    def lookups(self):
        return len(self.calls)

    async def fetch(self, accession):
        self.calls.append(accession)
        outcome = self.outcomes.get(accession)
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, SourceDocument):
            return outcome
        text = f"Official record {accession}: human brain; adult; treated cohort."
        self.workspace.mkdir(parents=True, exist_ok=True)
        evidence_file = f"{accession}.json"
        (self.workspace / evidence_file).write_text(json.dumps({
            "accession": accession, "content": text,
        }), encoding="utf-8")
        return SourceDocument(
            accession, f"https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc={accession}",
            evidence_file, text, True,
        )


class ValidateChecksTests(unittest.TestCase):
    def setUp(self):
        self.target = VerificationTarget("GSE1", report_claims=[{
            "Tissue": "brain", "Development stage": "adult",
        }])
        self.source = SourceDocument(
            "GSE1", "https://example.invalid/GSE1", "proof.json",
            "Official record GSE1: human brain; adult; treated cohort.", True,
        )

    def payload(self):
        return answer("GSE1", claims_for(self.target), quote=self.source.text)

    def validate(self, value, *, source=None):
        return validate_checks(self.target, source or self.source, json.dumps(value))

    def test_exact_quotes_verify_and_host_derives_status(self):
        payload = self.payload()
        payload["status"] = "failed"
        result = self.validate(payload)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["checks"], payload["checks"])

    def test_rejects_invented_or_inexact_quotes_for_supported_and_contradicted(self):
        for status in ("supported", "contradicted"):
            for quote in ("invented evidence", "human  brain", "", "   "):
                with self.subTest(status=status, quote=quote):
                    payload = self.payload()
                    payload["checks"][1].update(status=status, evidence_quote=quote)
                    with self.assertRaisesRegex(RuntimeError, "quote"):
                        self.validate(payload)

    def test_rejects_missing_duplicate_extra_and_non_string_claim_ids(self):
        for kind in ("missing", "duplicate", "extra", "non_string"):
            with self.subTest(kind=kind):
                payload = self.payload()
                if kind == "missing":
                    payload["checks"].pop()
                elif kind == "duplicate":
                    payload["checks"].append(dict(payload["checks"][0]))
                elif kind == "extra":
                    payload["checks"].append({
                        "claim_id": "row_99/Tissue", "status": "not_reported", "evidence_quote": "",
                    })
                else:
                    payload["checks"][1]["claim_id"] = None
                with self.assertRaisesRegex(RuntimeError, "claim IDs"):
                    self.validate(payload)

    def test_rejects_wrong_accession_and_identity_quote_without_accession(self):
        payload = self.payload()
        payload["accession"] = "GSE2"
        with self.assertRaisesRegex(RuntimeError, "accession"):
            self.validate(payload)
        payload = self.payload()
        payload["checks"][0]["evidence_quote"] = "human brain"
        with self.assertRaisesRegex(RuntimeError, "identity quote"):
            self.validate(payload)

    def test_rejects_invalid_json_checks_status_and_limitations(self):
        for raw in ("not JSON", "[]", "null"):
            with self.subTest(raw=raw), self.assertRaises(RuntimeError):
                validate_checks(self.target, self.source, raw)
        for changes in ({"checks": None}, {"checks": ["identity"]},
                        {"limitations": [None]}, {"corrections": {}},
                        {"checks": [{"claim_id": "identity", "status": "verified", "evidence_quote": ""},
                                    *self.payload()["checks"][1:]]}):
            with self.subTest(changes=changes), self.assertRaises(RuntimeError):
                self.validate({**self.payload(), **changes})

    def test_cohort_rows_have_independent_claim_ids_even_for_duplicate_values(self):
        self.target.report_claims = [
            {"Tissue": "brain", "Sample condition": "control"},
            {"Tissue": "brain", "Sample condition": "treated"},
            {"Tissue": "brain", "Sample condition": "treated"},
        ]
        self.assertEqual([claim["claim_id"] for claim in claims_for(self.target)], [
            "row_1/Tissue", "row_1/Sample condition", "row_2/Tissue",
            "row_2/Sample condition", "row_3/Tissue", "row_3/Sample condition",
        ])
        self.assertEqual(self.validate(self.payload())["status"], "verified")
        payload = self.payload()
        payload["checks"] = payload["checks"][:3]
        with self.assertRaisesRegex(RuntimeError, "claim IDs"):
            self.validate(payload)

    def test_partial_or_unconfirmed_source_cannot_be_verified(self):
        for flags in ({"partial": True}, {"identity_confirmed": False},
                      {"partial": True, "identity_confirmed": False}):
            with self.subTest(flags=flags):
                result = self.validate(self.payload(), source=replace(self.source, **flags))
                self.assertEqual(result["status"], "unverified")

    def test_optional_claim_without_evidence_is_partial_not_verified(self):
        payload = self.payload()
        payload["checks"][-1].update(status="not_reported", evidence_quote="")
        self.assertEqual(self.validate(payload)["status"], "partial")
        payload["checks"][0].update(status="not_reported", evidence_quote="")
        self.assertEqual(self.validate(payload)["status"], "unverified")

    def test_unparsed_report_claims_cannot_produce_a_full_pass(self):
        self.target.report_parse_issues = ['unstructured report not fully parsed']
        result = self.validate(self.payload())
        self.assertEqual(result['status'], 'partial')
        self.assertIn('unstructured report not fully parsed', result['limitations'])

    def test_not_applicable_is_a_material_claim(self):
        target = VerificationTarget('GSE1', report_claims=[{'Cell line': 'Not applicable'}])
        self.assertEqual([claim['claim_id'] for claim in claims_for(target)], ['row_1/Cell line'])
        payload = {'accession': 'GSE1', 'checks': [
            {'claim_id': 'identity', 'status': 'supported', 'evidence_quote': 'GSE1'},
        ]}
        with self.assertRaisesRegex(RuntimeError, 'assigned claim IDs'):
            validate_checks(target, self.source, json.dumps(payload))

    def test_contradiction_is_mismatch(self):
        payload = self.payload()
        payload["checks"][1]["status"] = "contradicted"
        self.assertEqual(self.validate(payload)["status"], "mismatch")

    def test_corrections_require_assigned_claim_nonempty_value_and_exact_quote(self):
        correction = {"claim_id": "row_1/Tissue", "suggested_value": "brain",
                      "evidence_quote": "human brain"}
        payload = self.payload()
        payload["corrections"] = [correction]
        result = self.validate(payload)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["corrections"], [correction])
        for change in ({"claim_id": "unassigned"}, {"suggested_value": " "},
                       {"suggested_value": None}, {"evidence_quote": "invented"},
                       {"evidence_quote": ""}, {"evidence_quote": None}):
            with self.subTest(change=change), self.assertRaisesRegex(RuntimeError, "correction"):
                self.validate({**payload, "corrections": [{**correction, **change}]})


class VerifierTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = OpenCodeConfig(
            api_key="test-key", model="test-verifier-model",
            base_url="https://example.invalid/v1", plan="console", session_id="test-session",
        )
        self.client = AsyncMock()
        self.client.__aenter__.return_value = self.client
        self.client.__aexit__.return_value = False
        self.create = self.client.chat.completions.create
        self.create.side_effect = self.supported_response
        self.client_factory = self.enterContext(patch.object(
            OpenCodeConfig, "async_client", return_value=self.client,
        ))
        # Fail closed if a verifier accidentally invokes a live runtime tool.
        self.execute = self.enterContext(patch.object(
            ToolRuntime, "execute", new_callable=AsyncMock,
            side_effect=AssertionError("Offline verifier must not execute runtime tools"),
        ))
        self.new_verifier()

    def new_verifier(self, name="run"):
        self.runtime = ToolRuntime(workspace=self.root / name)
        self.sources = FakeSources()
        self.updates = []
        self.verifier = Verifier(
            self.config, self.runtime, sources=self.sources, on_update=self.updates.append,
        )
        self.sources.workspace = self.verifier.source_runtime.workspace
        self.runtime.workspace.mkdir(parents=True, exist_ok=True)
        return self.verifier

    @staticmethod
    def supported_response(**request):
        context = json.loads(request["messages"][-1]["content"])
        return response(answer(
            context["accession"], context["claims"], quote=context["official_source"]["text"],
        ))

    def seed(self, *accessions):
        path = self.runtime.workspace / "coverage.json"
        path.write_text(json.dumps({"version": 1, "calls": [{
            "requested": list(accessions),
        }]}), encoding="utf-8")

    def artifact(self, name):
        return self.runtime.workspace / "verification" / name

    def results(self):
        return [json.loads(line) for line in self.artifact("results.jsonl").read_text().splitlines()]

    def assert_counts(self, summary, *, total, checked, failed=0, pending=0, status):
        self.assertEqual(summary["status"], status)
        self.assertEqual(summary["total"], total)
        self.assertEqual(summary["checked"], checked)
        self.assertEqual(summary["failed"], failed)
        self.assertEqual(summary["pending"], pending)
        self.assertEqual(summary["unchecked"], total - checked)
        self.assertEqual(summary["attempted"], total - pending)
        self.assertEqual(summary["all_processed"], pending == 0)
        self.assertEqual(sum(summary[key] for key in (
            "verified", "partial", "mismatched", "unverified",
        )), checked)
        self.assertEqual(json.loads(self.artifact("summary.json").read_text()), summary)
        self.assertEqual(self.updates[-1], summary)

    async def test_every_recorded_and_reported_id_sorted_without_spot_check_cap(self):
        discovered = [f"GSE{number}" for number in range(40, 0, -1)]
        original = json.dumps({"version": 1, "calls": [
            {"discovered": discovered, "linked_accessions": ["SRP8"], "requested": ["PRJNA7"]},
        ]})
        ledger = self.runtime.workspace / "coverage.json"
        ledger.write_text(original, encoding="utf-8")
        draft = "| Dataset ID | Tissue |\n| --- | --- |\n| GSE99 | brain |\n| GSE1 | brain |"
        extracted = self.runtime.workspace / "response.md"
        extracted.write_text(draft, encoding="utf-8")
        summary = await self.verifier.run("Find brain datasets", draft)
        inventory = sorted({*discovered, "SRP8", "PRJNA7", "GSE99"})
        expected = ["GSE1", "GSE99", *[accession for accession in inventory if accession not in {"GSE1", "GSE99"}]]
        self.assertEqual(self.sources.calls, expected)
        self.assertEqual([row["accession"] for row in self.results()], expected)
        self.assert_counts(summary, total=len(expected), checked=len(expected), status="passed")
        self.assertTrue(summary["all_verified"])
        self.assertEqual(summary["verification_level"], "source")
        self.assertEqual(summary["source_lookups"], len(expected))
        self.assertEqual(summary["model_calls"], len(expected))
        manifest = json.loads(self.artifact("targets.json").read_text())
        self.assertEqual(manifest["task"], "Find brain datasets")
        self.assertEqual([target["accession"] for target in manifest["targets"]], inventory)
        for row in self.results():
            evidence = self.runtime.workspace / row["source_evidence_file"]
            self.assertTrue(evidence.is_file())
            self.assertTrue(evidence.resolve().is_relative_to(self.sources.workspace.resolve()))
        report = self.artifact("report.md").read_text()
        self.assertIn(f"Source lookups: {len(expected)}; model calls: {len(expected)}", report)
        self.assertIn(f"checked: {len(expected)}; unchecked: 0", report)
        self.assertIn("results.jsonl", report)
        self.assertEqual(ledger.read_text(), original)
        self.assertEqual(extracted.read_text(), draft)
        self.assertEqual(len(self.updates), len(expected) + 2)
        self.assertEqual(self.updates[0]["pending"], len(expected))
        self.execute.assert_not_awaited()

    async def test_fresh_source_only_messages_for_each_target_with_configured_model_no_tools(self):
        self.seed("GSE2", "GSE1")
        draft = "| Dataset ID | Tissue |\n| --- | --- |\n| GSE1 | brain |\n| GSE2 | adult |"
        (self.runtime.workspace / "response.md").write_text(
            "SUCHER_HISTORY_SENTINEL: extraction assistant/tool conversation", encoding="utf-8",
        )
        await self.verifier.run("Verify the supplied brain dataset claims", draft)
        self.client_factory.assert_called_once_with()
        requests = [call.kwargs for call in self.create.await_args_list]
        self.assertEqual(len(requests), 2)
        self.assertIsNot(requests[0]["messages"], requests[1]["messages"])
        for request, accession, other in zip(requests, ("GSE1", "GSE2"), ("GSE2", "GSE1")):
            self.assertEqual(set(request), {"model", "messages"})
            self.assertEqual(request["model"], self.config.model)
            messages = request["messages"]
            self.assertEqual([message["role"] for message in messages], ["system", "user"])
            self.assertIn("independent source-verification", messages[0]["content"])
            self.assertNotIn("SUCHER_HISTORY_SENTINEL", json.dumps(messages))
            self.assertNotIn(other, json.dumps(messages))
            context = json.loads(messages[1]["content"])
            self.assertEqual(context["accession"], accession)
            self.assertIn(accession, context["official_source"]["text"])
            self.assertEqual([claim["claim_id"] for claim in context["claims"]], ["row_1/Tissue"])
        self.client.__aexit__.assert_awaited_once()

    async def test_report_cohorts_and_corrections_persist_without_rewriting_draft(self):
        draft = "| Dataset ID | Tissue |\n| --- | --- |\n| GSE1 | brain |\n| GSE1 | liver |"

        def corrected(**request):
            context = json.loads(request["messages"][-1]["content"])
            self.assertEqual([claim["claim_id"] for claim in context["claims"]],
                             ["row_1/Tissue", "row_2/Tissue"])
            value = answer("GSE1", context["claims"])
            value["checks"][-1]["status"] = "contradicted"
            value["corrections"] = [{"claim_id": "row_2/Tissue", "suggested_value": "brain",
                                     "evidence_quote": "human brain"}]
            return response(value)

        self.create.side_effect = corrected
        original = self.runtime.workspace / "response.md"
        original.write_text(draft, encoding="utf-8")
        summary = await self.verifier.run("review", draft)
        self.assert_counts(summary, total=1, checked=1, status="partial")
        self.assertEqual(summary["mismatched"], 1)
        self.assertEqual(self.results()[0]["corrections"][0]["evidence_quote"], "human brain")
        self.assertEqual(original.read_text(), draft)

    async def test_unconfirmed_or_partial_source_skips_model_and_remains_unverified(self):
        self.seed("GSE1", "GSE2")
        for accession, flags in (("GSE1", {"identity_confirmed": False}), ("GSE2", {"partial": True})):
            document = await self.sources.fetch(accession)
            self.sources.outcomes[accession] = replace(document, **flags)
        self.sources.calls.clear()
        summary = await self.verifier.run("review", "")
        self.assert_counts(summary, total=2, checked=2, status="partial")
        self.assertEqual(summary["unverified"], 2)
        self.assertFalse(summary["all_verified"])
        self.assertEqual(summary["source_lookups"], 2)
        self.assertEqual(summary["model_calls"], 0)
        self.create.assert_not_awaited()

    async def test_optional_missing_claim_yields_partial_summary_not_passed(self):
        draft = "| Dataset ID | Publication DOI |\n| --- | --- |\n| GSE1 | 10.1234/claimed |"

        def missing(**request):
            context = json.loads(request["messages"][-1]["content"])
            value = answer("GSE1", context["claims"])
            value["checks"][-1].update(status="not_reported", evidence_quote="")
            return response(value)

        self.create.side_effect = missing
        summary = await self.verifier.run("review", draft)
        self.assert_counts(summary, total=1, checked=1, status="partial")
        self.assertEqual(summary["partial"], 1)
        self.assertFalse(summary["all_verified"])

    async def test_source_and_model_failures_are_persisted_and_next_target_runs(self):
        self.seed("GSE1", "GSE2", "GSE3")
        self.sources.outcomes["GSE1"] = RuntimeError("source unavailable")
        self.create.side_effect = [OpenAIError("model unavailable"), response(answer("GSE3"))]
        summary = await self.verifier.run("review", "")
        self.assert_counts(summary, total=3, checked=1, failed=2, status="partial")
        self.assertEqual([row["status"] for row in self.results()], ["failed", "failed", "verified"])
        self.assertIn("source unavailable", self.results()[0]["error"])
        self.assertIn("model unavailable", self.results()[1]["error"])
        self.assertEqual(self.sources.calls, ["GSE1", "GSE2", "GSE3"])
        self.assertEqual(summary["source_lookups"], 3)
        self.assertEqual(summary["model_calls"], 2)

    async def test_all_failed_is_failed_not_checked_or_passed(self):
        self.seed("GSE1")
        self.sources.outcomes["GSE1"] = OSError("missing source")
        summary = await self.verifier.run("review", "")
        self.assert_counts(summary, total=1, checked=0, failed=1, status="failed")
        self.assertFalse(summary["all_verified"])

    async def test_invalid_model_output_fails_one_target_and_continues(self):
        cases = {
            "invented quote": response({**answer("GSE1"), "checks": [
                {"claim_id": "identity", "status": "supported", "evidence_quote": "invented GSE1"},
            ]}),
            "wrong accession": response(answer("GSE999")),
            "missing identity": response({**answer("GSE1"), "checks": []}),
            "refusal": response(None, refusal="declined"),
            "tools": response(None, tool_calls=[{"id": "unavailable"}]),
            "truncated": response(answer("GSE1"), finish_reason="length"),
            "empty choices": SimpleNamespace(choices=[]),
            "invalid JSON": response("not JSON"),
        }
        for number, (name, invalid) in enumerate(cases.items()):
            with self.subTest(name=name):
                self.new_verifier(f"invalid-{number}")
                self.seed("GSE1", "GSE2")
                self.create.side_effect = [invalid, response(answer("GSE2"))]
                summary = await self.verifier.run("review", "")
                self.assert_counts(summary, total=2, checked=1, failed=1, status="partial")
                self.assertEqual([row["status"] for row in self.results()], ["failed", "verified"])

    async def test_fatal_401_and_403_stop_leave_pending_and_write_report(self):
        for status in (401, 403):
            with self.subTest(status=status):
                self.new_verifier(f"fatal-{status}")
                self.seed("GSE1", "GSE2", "GSE3")
                error = APIStatusError("credential rejected", response=httpx.Response(
                    status, request=httpx.Request("POST", "https://example.invalid/v1"),
                ), body=None)
                self.create.side_effect = [response(answer("GSE1")), error]
                with self.assertRaises(APIStatusError):
                    await self.verifier.run("review", "")
                summary = json.loads(self.artifact("summary.json").read_text())
                self.assert_counts(summary, total=3, checked=1, failed=1, pending=1, status="failed")
                self.assertEqual(self.sources.calls, ["GSE1", "GSE2"])
                self.assertEqual([row["status"] for row in self.results()], ["verified", "failed"])
                self.assertIn("credential rejected", summary["reason"])
                self.assertIn("unchecked: 2", self.artifact("report.md").read_text())

    async def test_cancellation_during_source_or_model_checkpoints_unchecked_and_report(self):
        for stage in ("source", "model"):
            with self.subTest(stage=stage):
                self.new_verifier(f"cancel-{stage}")
                self.seed("GSE1", "GSE2", "GSE3")
                if stage == "source":
                    self.sources.outcomes["GSE2"] = asyncio.CancelledError()
                    self.create.side_effect = self.supported_response
                else:
                    self.create.side_effect = [response(answer("GSE1")), asyncio.CancelledError()]
                with self.assertRaises(asyncio.CancelledError):
                    await self.verifier.run("review", "")
                summary = json.loads(self.artifact("summary.json").read_text())
                self.assert_counts(summary, total=3, checked=1, pending=2, status="interrupted")
                self.assertEqual([row["accession"] for row in self.results()], ["GSE1"])
                self.assertEqual(self.sources.calls, ["GSE1", "GSE2"])
                self.assertIn("cancelled", summary["reason"])
                self.assertIn("unchecked: 2", self.artifact("report.md").read_text())
                self.assertEqual(summary["source_lookups"], 2)
                self.assertEqual(summary["model_calls"], 1 if stage == "source" else 2)

    async def test_no_targets_not_applicable_with_zero_model_requests(self):
        summary = await self.verifier.run("GSE123 only in task, not inventory", "No datasets found.")
        self.assert_counts(summary, total=0, checked=0, status="not_applicable")
        self.assertFalse(summary["all_verified"])
        self.assertEqual(summary["source_lookups"], 0)
        self.assertEqual(summary["model_calls"], 0)
        self.assertEqual(self.results(), [])
        self.assertEqual(self.sources.calls, [])
        self.client_factory.assert_not_called()
        self.create.assert_not_awaited()
        self.assertIn("not_applicable", self.artifact("report.md").read_text())

    async def test_existing_results_refused_and_all_old_artifacts_preserved(self):
        self.seed("GSE1")
        self.artifact("results.jsonl").parent.mkdir(parents=True, exist_ok=True)
        old = {name: f"old {name}\n" for name in (
            "results.jsonl", "targets.json", "summary.json", "report.md",
        )}
        for name, text in old.items():
            self.artifact(name).write_text(text, encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "refusing to overwrite"):
            await self.verifier.run("review", "")
        for name, text in old.items():
            self.assertEqual(self.artifact(name).read_text(), text)
        self.client_factory.assert_not_called()
        self.assertEqual(self.sources.calls, [])

    async def test_orphaned_manifest_summary_or_report_is_not_overwritten(self):
        for number, name in enumerate(("targets.json", "summary.json", "report.md")):
            with self.subTest(name=name):
                self.new_verifier(f"orphan-{number}")
                self.seed("GSE1")
                self.artifact(name).parent.mkdir(parents=True, exist_ok=True)
                self.artifact(name).write_text("old proof", encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "refusing to overwrite"):
                    await self.verifier.run("review", "")
                self.assertEqual(self.artifact(name).read_text(), "old proof")
                self.assertEqual(self.sources.calls, [])

    async def test_source_evidence_must_exist_and_remain_inside_source_workspace(self):
        for kind in ("missing", "traversal", "absolute", "symlink", "wrong_accession"):
            with self.subTest(kind=kind):
                self.new_verifier(f"path-{kind}")
                self.seed("GSE1", "GSE2")
                outside = self.runtime.workspace / "outside.json"
                outside.write_text("old external proof", encoding="utf-8")
                evidence = "missing.json"
                if kind == "traversal":
                    evidence = "../../outside.json"
                elif kind == "absolute":
                    evidence = str(outside)
                elif kind == "symlink":
                    self.sources.workspace.mkdir(parents=True, exist_ok=True)
                    (self.sources.workspace / "link.json").symlink_to(outside)
                    evidence = "link.json"
                elif kind == "wrong_accession":
                    document = await self.sources.fetch("GSE1")
                    evidence = document.evidence_file
                    self.sources.calls.clear()
                self.sources.outcomes["GSE1"] = SourceDocument(
                    "GSE999" if kind == "wrong_accession" else "GSE1",
                    "https://example.invalid/GSE1", evidence, "Official GSE1", True,
                )
                self.create.side_effect = self.supported_response
                calls_before = self.create.await_count
                summary = await self.verifier.run("review", "")
                self.assert_counts(summary, total=2, checked=1, failed=1, status="partial")
                self.assertEqual(self.create.await_count - calls_before, 1)
                self.assertEqual(self.results()[0]["status"], "failed")
                self.assertEqual(self.results()[1]["status"], "verified")
                self.assertEqual(outside.read_text(), "old external proof")

    def test_default_fresh_sources_expose_zero_lookups(self):
        verifier = Verifier(self.config, self.runtime)
        self.assertIs(verifier.sources.runtime, verifier.source_runtime)
        self.assertEqual(verifier.sources.lookups, 0)


if __name__ == "__main__":
    unittest.main()
