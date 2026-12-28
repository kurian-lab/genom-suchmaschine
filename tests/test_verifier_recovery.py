"""Offline reliability/recovery checks; all artifacts live in temporary workspaces."""

import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from openai import APIStatusError, AsyncOpenAI

from agents.sucher.tools import ToolRuntime
from agents.verifier.inventory import VerificationTarget
from agents.verifier.verifier import Verifier, claims_for, validate_checks
from config import OpenCodeConfig
from test_verifier import FakeSources, answer, response


class VerifierRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = ToolRuntime(workspace=self.root)
        self.config = OpenCodeConfig(
            api_key="test-key", model="test-model", base_url="https://example.invalid/v1",
            plan="console", session_id="test-session",
        )
        self.client = AsyncMock()
        self.client.__aenter__.return_value = self.client
        self.client.__aexit__.return_value = False
        self.create = self.client.chat.completions.create
        self.create.side_effect = self.supported
        self.factory = self.enterContext(patch.object(OpenCodeConfig, "async_client", return_value=self.client))
        self.enterContext(patch.object(ToolRuntime, "execute", new_callable=AsyncMock,
                                      side_effect=AssertionError("No live tools in recovery tests")))

    @staticmethod
    def supported(**request):
        context = json.loads(request["messages"][-1]["content"])
        return response(answer(context["accession"], context["claims"], quote=context["official_source"]["text"]))

    def verifier(self, retry_from=None):
        sources = FakeSources()
        verifier = Verifier(self.config, self.runtime, sources=sources, retry_from=retry_from)
        sources.workspace = verifier.source_runtime.workspace
        return verifier

    def seed(self, *accessions):
        (self.root / "coverage.json").write_text(json.dumps({
            "version": 1, "calls": [{"requested": list(accessions)}],
        }), encoding="utf-8")

    @staticmethod
    def rows(verifier):
        return [json.loads(line) for line in (verifier.directory / "results.jsonl").read_text().splitlines()]

    @staticmethod
    def snapshot(directory):
        return {path.relative_to(directory): path.read_bytes() for path in directory.rglob("*") if path.is_file()}

    @staticmethod
    def status_error(status):
        return APIStatusError("quota exhausted" if status == 429 else "credential rejected", response=httpx.Response(
            status, request=httpx.Request("POST", "https://example.invalid/v1"),
        ), body=None)

    @staticmethod
    def report_target(accession="GSE1", aliases=None):
        target = VerificationTarget(accession, report_claims=[{"Tissue": "brain"}])
        # Also works before the concurrently updated inventory dataclass lands.
        target.report_accessions = aliases if aliases is not None else [accession]
        return target

    async def test_429_records_one_failure_stops_and_returns_actionable_interruption(self):
        self.seed("GSE1", "GSE2", "GSE3", "GSE4")
        original = self.root / "response.md"
        original.write_text("Original extracted report")
        verifier = self.verifier()
        self.create.side_effect = [response(answer("GSE1")), self.status_error(429)]
        summary = await verifier.run("review", "")
        self.assertEqual(summary["status"], "interrupted")
        self.assertEqual((summary["verified"], summary["failed"], summary["pending"]), (1, 1, 2))
        self.assertEqual(verifier.sources.calls, ["GSE1", "GSE2"])
        self.assertEqual(self.create.await_count, 2)
        self.assertEqual([row["status"] for row in self.rows(verifier)], ["verified", "failed"])
        self.assertEqual(self.rows(verifier)[-1]["http_status"], 429)
        for fragment in ("429", "quota", "retry_from='verification'", "pending"):
            self.assertIn(fragment, summary["reason"])
        report = (verifier.directory / "report.md").read_text()
        for fragment in ("interrupted", "GSE2", "quota exhausted", "GSE3, GSE4", "identity-only"):
            self.assertIn(fragment, report)
        self.assertEqual(original.read_text(), "Original extracted report")
        self.assertTrue((verifier.directory / "evidence" / "GSE1.json").is_file())

    async def test_first_target_429_does_not_certify_an_empty_or_partial_pass(self):
        self.seed("GSE1", "GSE2")
        self.create.side_effect = self.status_error(429)
        verifier = self.verifier()
        summary = await verifier.run("review", "")
        self.assertEqual(summary["status"], "interrupted")
        self.assertEqual((summary["checked"], summary["failed"], summary["pending"]), (0, 1, 1))
        self.assertFalse(summary["all_verified"])
        self.assertEqual(len(self.rows(verifier)), 1)

    async def test_real_style_with_options_disables_sdk_retries_but_plain_mocks_work(self):
        self.seed("GSE1", "GSE2")
        options = Mock(return_value=self.client)
        self.client.with_options = options
        self.create.side_effect = self.status_error(429)
        summary = await self.verifier().run("review", "")
        options.assert_called_once_with(max_retries=0)
        self.assertEqual(summary["model_calls"], 1)

    async def test_actual_sdk_429_uses_one_offline_transport_request_without_retries(self):
        self.seed("GSE1", "GSE2")
        requests = []

        def transport(request):
            requests.append(request)
            return httpx.Response(429, json={"error": {"message": "quota exhausted", "type": "insufficient_quota"}})

        client = AsyncOpenAI(api_key="offline-key", base_url="https://example.invalid/v1",
                             http_client=httpx.AsyncClient(transport=httpx.MockTransport(transport)))
        self.factory.return_value = client
        summary = await self.verifier().run("review", "")
        self.assertEqual(len(requests), 1)
        self.assertEqual(summary["status"], "interrupted")
        self.assertEqual(summary["pending"], 1)

    async def test_plain_namespace_client_without_with_options_is_supported(self):
        self.seed("GSE1")
        simple = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=self.create)))
        self.client.__aenter__.return_value = simple
        summary = await self.verifier().run("review", "")
        self.assertEqual(summary["status"], "passed")

    async def test_identity_and_report_claim_counts_are_distinct(self):
        self.seed("GSE1", "GSE2", "GSE3")
        draft = "| Dataset ID | Tissue |\n| --- | --- |\n| GSE2 | brain |\n| GSE3 | brain |"

        def partial(**request):
            context = json.loads(request["messages"][-1]["content"])
            result = answer(context["accession"], context["claims"], quote=context["official_source"]["text"])
            if context["accession"] == "GSE3":
                result["checks"][-1].update(status="not_reported", evidence_quote="")
            return response(result)

        self.create.side_effect = partial
        verifier = self.verifier()
        summary = await verifier.run("review", draft)
        self.assertEqual((summary["verified"], summary["identity_only_verified"], summary["report_claims_verified"]), (2, 1, 1))
        self.assertEqual(summary["identity_verified"], 3)
        self.assertIn("identity-only", summary["verified_definition"])
        rows = self.rows(verifier)
        self.assertEqual([row["accession"] for row in rows], ["GSE2", "GSE3", "GSE1"])
        self.assertEqual([row["verification_scope"] for row in rows], ["report_claims", "report_claims", "identity_only"])
        self.assertFalse(rows[1]["report_claims_verified"])
        audit = [json.loads(line) for line in (verifier.directory / "selection-audit.jsonl").read_text().splitlines()]
        self.assertEqual([item["accession"] for item in audit], ["GSE1", "GSE2", "GSE3"])
        self.assertEqual([item["report_selection"] for item in audit], ["not_reported", "reported", "reported"])
        self.assertTrue(all(item["task_eligibility"] == "not_assessed" for item in audit))
        self.assertIn("not a count of verified biological report rows", (verifier.directory / "report.md").read_text())

    async def test_empty_report_values_and_unchecked_related_ids_are_identity_only(self):
        target = self.report_target(aliases=["GSE1", "SRP999"])
        target.report_claims = [{"Tissue": "Not reported"}]
        verifier = self.verifier()
        with patch("agents.verifier.verifier.collect_targets", return_value=[target]):
            summary = await verifier.run("review", "")
        self.assertEqual((summary["verified"], summary["identity_only_verified"], summary["report_claims_verified"]), (1, 1, 0))
        self.assertEqual(self.rows(verifier)[0]["verification_scope"], "identity_only")

    async def test_bioproject_mismatch_is_deterministic_without_model_or_rewrite(self):
        target = self.report_target(aliases=["GSE1", "PRJNA999"])
        verifier = self.verifier()
        source = await verifier.sources.fetch("GSE1")
        source = replace(source, record_accessions=("GSE1", "SRP8", "PRJNA123"))
        verifier.sources.outcomes["GSE1"] = source
        verifier.sources.calls.clear()
        self.create.side_effect = AssertionError("Mismatch must not depend on the model")
        with patch("agents.verifier.verifier.collect_targets", return_value=[target]):
            summary = await verifier.run("review", "original row GSE1 PRJNA999")
        self.assertEqual(summary["mismatched"], 1)
        self.assertEqual(summary["report_claims_verified"], 0)
        self.assertEqual(summary["identity_verified"], 1)
        self.assertEqual(summary["model_calls"], 0)
        result = self.rows(verifier)[0]
        self.assertEqual(result["corrections"], [])
        self.assertEqual(result["relationship_mismatches"], [{
            "authority": "PRJNA", "reported_accession": "PRJNA999", "source_record_accessions": ["PRJNA123"],
        }])
        report = (verifier.directory / "report.md").read_text()
        for fragment in ("PRJNA999", "PRJNA123", "Other report claims were not checked", "no automatic rewrite"):
            self.assertIn(fragment, report)
        # Even a superficially successful model response cannot override it.
        validated = validate_checks(target, source, json.dumps(answer("GSE1", claims_for(target), quote=source.text)))
        self.assertEqual(validated["status"], "mismatch")

    async def test_only_own_same_authority_bioproject_aliases_are_compared(self):
        target = self.report_target(aliases=["GSE1", "SRP999", "GSE999", "PRJEB999", "PRJNA123"])
        verifier = self.verifier()
        source = await verifier.sources.fetch("GSE1")
        source = replace(source, record_accessions=("GSE1", "SRP8", "PRJNA123"))
        value = answer("GSE1", claims_for(target), quote=source.text)
        self.assertEqual(validate_checks(target, source, json.dumps(value))["status"], "verified")
        target.report_accessions = ["GSE1", "PRJNA999"]
        no_aliases = replace(source, record_accessions=())
        self.assertEqual(validate_checks(target, no_aliases, json.dumps(value))["status"], "verified")

    async def test_partial_sources_never_produce_positive_identity_or_claim_counts(self):
        verifier = self.verifier()
        source = await verifier.sources.fetch("GSE1")
        verifier.sources.outcomes["GSE1"] = replace(source, partial=True, record_accessions=("PRJNA1",))
        target = self.report_target(aliases=["GSE1", "PRJNA2"])
        with patch("agents.verifier.verifier.collect_targets", return_value=[target]):
            summary = await verifier.run("review", "")
        self.assertEqual((summary["verified"], summary["identity_verified"], summary["report_claims_verified"]), (0, 0, 0))
        self.assertEqual(summary["unverified"], 1)
        self.create.assert_not_awaited()

    async def test_retry_preserves_originals_uses_dynamic_paths_and_has_no_duplicate_statuses(self):
        self.seed("GSE1", "GSE2", "GSE3")
        original = self.verifier()
        self.create.side_effect = [response(answer("GSE1")), self.status_error(429)]
        await original.run("review", "")
        before = self.snapshot(original.directory)
        self.create.side_effect = self.supported
        retry = self.verifier("verification")
        summary = await retry.run("review", "")
        self.assertEqual(self.snapshot(original.directory), before)
        self.assertEqual(summary["status"], "passed")
        self.assertEqual((summary["reused"], summary["model_calls"], summary["source_lookups"]), (1, 2, 2))
        self.assertEqual(retry.sources.calls, ["GSE2", "GSE3"])
        self.assertTrue(summary["directory"].startswith("verification_retries/"))
        for key in ("results_file", "manifest_file", "report_file", "summary_file"):
            self.assertTrue(summary[key].startswith(summary["directory"] + "/"))
            self.assertTrue((self.root / summary[key]).is_file())
        rows = self.rows(retry)
        self.assertEqual([row["accession"] for row in rows], ["GSE1", "GSE2", "GSE3"])
        for row in rows:
            self.assertTrue(row["source_evidence_file"].startswith(summary["directory"] + "/evidence/"))
            self.assertTrue((self.root / row["source_evidence_file"]).is_file())
        # A retry of a retry can retain every success without even opening a client.
        calls = self.factory.call_count
        second = self.verifier(summary["directory"])
        second_summary = await second.run("review", "")
        self.assertEqual(second_summary["reused"], 3)
        self.assertEqual(second.sources.calls, [])
        self.assertEqual(self.factory.call_count, calls)
        self.assertNotEqual(second.directory, retry.directory)
        self.assertEqual(self.snapshot(original.directory), before)

    async def test_every_nonverified_outcome_is_retried(self):
        self.seed("GSE1", "GSE2", "GSE3", "GSE4", "GSE5")
        original = self.verifier()
        await original.run("review", "")
        rows = self.rows(original)
        for row, status in zip(rows[1:], ("partial", "mismatch", "unverified", "failed")):
            row["status"] = status
        (original.directory / "results.jsonl").write_text("\n".join(json.dumps(row) for row in rows) + "\n")
        before = self.snapshot(original.directory)
        retry = self.verifier("verification")
        summary = await retry.run("review", "")
        self.assertEqual(retry.sources.calls, ["GSE2", "GSE3", "GSE4", "GSE5"])
        self.assertEqual((summary["reused"], summary["verified"]), (1, 5))
        self.assertEqual(len(self.rows(retry)), 5)
        self.assertEqual(self.snapshot(original.directory), before)

    async def test_retry_rejects_changed_task_report_target_claims_relationships_and_snapshot(self):
        target = self.report_target()
        original = self.verifier()
        with patch("agents.verifier.verifier.collect_targets", return_value=[target]):
            await original.run("review", "draft")
        before = self.snapshot(original.directory)
        changed_claim = self.report_target()
        changed_claim.report_claims = [{"Tissue": "liver"}]
        changed_relationship = self.report_target(aliases=["GSE1", "PRJNA9"])
        changed_issue = self.report_target()
        changed_issue.report_parse_issues = ["unparsed statement"]
        cases = [
            ("other task", "draft", [target]),
            ("review", "draft ", [target]),
            ("review", "draft", [changed_claim]),
            ("review", "draft", [changed_relationship]),
            ("review", "draft", [changed_issue]),
            ("review", "draft", []),
        ]
        for task, draft, targets in cases:
            with self.subTest(task=task, draft=draft, targets=targets):
                retry = self.verifier("verification")
                with patch("agents.verifier.verifier.collect_targets", return_value=targets):
                    with self.assertRaisesRegex(RuntimeError, "Cannot retry"):
                        await retry.run(task, draft)
                self.assertFalse(retry.directory.exists())
                self.assertEqual(self.snapshot(original.directory), before)
        # Snapshot changes are rejected even when they do not alter target IDs.
        self.seed("GSE1")
        retry = self.verifier("verification")
        with patch("agents.verifier.verifier.collect_targets", return_value=[target]):
            with self.assertRaisesRegex(RuntimeError, "input_snapshot"):
                await retry.run("review", "draft")
        self.assertFalse(retry.directory.exists())

    async def test_legacy_manifest_accepts_same_claims_but_does_not_reuse_report_targets(self):
        self.seed("GSE1", "GSE2")
        draft = "| Dataset ID | Tissue |\n| --- | --- |\n| GSE2 | brain |"
        original = self.verifier()
        await original.run("review", draft)
        manifest_path = original.directory / "targets.json"
        manifest = json.loads(manifest_path.read_text())
        for key in ("version", "report_sha256", "input_snapshot"):
            manifest.pop(key, None)
        for target in manifest["targets"]:
            target.pop("report_accessions", None)
        manifest_path.write_text(json.dumps(manifest))
        rows = self.rows(original)
        for row in rows:
            row.pop("source_document", None)
            row.pop("source_evidence_sha256", None)
        (original.directory / "results.jsonl").write_text("\n".join(json.dumps(row) for row in rows))
        before = self.snapshot(original.directory)
        retry = self.verifier("verification")
        summary = await retry.run("review", draft)
        self.assertEqual(summary["reused"], 1)
        self.assertEqual(retry.sources.calls, ["GSE2"])
        self.assertEqual(self.snapshot(original.directory), before)
        changed = self.verifier("verification")
        with self.assertRaisesRegex(RuntimeError, "report_claims"):
            await changed.run("review", draft.replace("brain", "liver"))

    async def test_legacy_proof_with_unknown_clipped_excerpt_is_rechecked(self):
        self.seed("GSE1")
        original = self.verifier()
        await original.run("review", "")
        row = self.rows(original)[0]
        row.pop("source_document")
        row.pop("source_evidence_sha256")
        evidence = self.root / row["source_evidence_file"]
        content = json.loads(evidence.read_text())["content"] + " " * 20_000
        evidence.write_text(json.dumps({"content": content, "partial": False}))
        (original.directory / "results.jsonl").write_text(json.dumps(row) + "\n")
        before = self.snapshot(original.directory)
        retry = self.verifier("verification")
        summary = await retry.run("review", "")
        self.assertEqual(summary["reused"], 0)
        self.assertEqual(retry.sources.calls, ["GSE1"])
        self.assertEqual(self.snapshot(original.directory), before)

    async def test_new_report_results_can_be_reused_with_relationship_metadata(self):
        target = self.report_target()
        original = self.verifier()
        with patch("agents.verifier.verifier.collect_targets", return_value=[target]):
            await original.run("review", "draft")
            # asdict serializes the parent's new field once available.
            manifest_path = original.directory / "targets.json"
            manifest = json.loads(manifest_path.read_text())
            manifest["targets"][0]["report_accessions"] = target.report_accessions
            manifest_path.write_text(json.dumps(manifest))
            retry = self.verifier("verification")
            summary = await retry.run("review", "draft")
        self.assertEqual((summary["reused"], summary["report_claims_verified"]), (1, 1))
        self.assertEqual(retry.sources.calls, [])

    async def test_unsupported_or_changed_evidence_is_not_reused(self):
        cases = ("missing", "changed", "checks", "quote", "correction", "partial", "empty")
        for kind in cases:
            with self.subTest(kind=kind):
                self.runtime = ToolRuntime(workspace=self.root / kind)
                self.runtime.workspace.mkdir()
                verifier = self.verifier()
                # seed() writes to self.root, so explicitly seed this workspace.
                (self.runtime.workspace / "coverage.json").write_text(json.dumps({"calls": [{"requested": ["GSE1"]}]}))
                await verifier.run("review", "")
                rows = self.rows(verifier)
                row = rows[0]
                evidence = self.runtime.workspace / row["source_evidence_file"]
                if kind == "missing":
                    evidence.unlink()
                elif kind == "changed":
                    evidence.write_text("changed proof")
                elif kind == "checks":
                    row["checks"][0].update(status="not_reported", evidence_quote="")
                elif kind == "quote":
                    row["checks"][0]["evidence_quote"] = "invented GSE1"
                elif kind == "correction":
                    row["corrections"] = [{"claim_id": "identity", "suggested_value": "GSE2", "evidence_quote": "GSE1"}]
                elif kind == "partial":
                    row["source_document"]["partial"] = True
                else:
                    row["checks"] = []
                (verifier.directory / "results.jsonl").write_text(json.dumps(row) + "\n")
                retry = self.verifier("verification")
                summary = await retry.run("review", "")
                self.assertEqual(summary["reused"], 0)
                self.assertEqual(retry.sources.calls, ["GSE1"])

    async def test_duplicate_previous_statuses_are_rejected_without_new_artifacts(self):
        self.seed("GSE1")
        original = self.verifier()
        await original.run("review", "")
        path = original.directory / "results.jsonl"
        path.write_text(path.read_text() * 2)
        before = self.snapshot(original.directory)
        retry = self.verifier("verification")
        with self.assertRaisesRegex(RuntimeError, "duplicate"):
            await retry.run("review", "")
        self.assertFalse(retry.directory.exists())
        self.assertEqual(self.snapshot(original.directory), before)

    async def test_retry_paths_reject_absolute_traversal_and_symlinks(self):
        for name in (str(self.root), "../verification", "verification/../verification", ".", "", "verification\\targets"):
            with self.subTest(name=name), self.assertRaises(RuntimeError):
                self.verifier(name)
        (self.root / "old").mkdir()
        (self.root / "link").symlink_to(self.root / "old", target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "symlink"):
            self.verifier("link")
        (self.root / "verification_retries").symlink_to(self.root / "old", target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "symlink"):
            self.verifier("old")
        self.assertEqual(list((self.root / "old").iterdir()), [])

    async def test_evidence_directory_symlink_added_after_construction_cannot_be_fetched(self):
        self.seed("GSE1")
        verifier = self.verifier()
        verifier.directory.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        (verifier.directory / "evidence").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "symlink"):
            await verifier.run("review", "")
        self.assertEqual(verifier.sources.calls, [])
        self.assertEqual(list(outside.iterdir()), [])

    async def test_previous_manifest_symlink_is_rejected_without_reading_or_writing(self):
        old = self.root / "verification"
        old.mkdir()
        external = self.root / "outside.json"
        external.write_text("untouched")
        (old / "targets.json").symlink_to(external)
        retry = self.verifier("verification")
        with self.assertRaisesRegex(RuntimeError, "symlink"):
            await retry.run("review", "")
        self.assertFalse(retry.directory.exists())
        self.assertEqual(external.read_text(), "untouched")


if __name__ == "__main__":
    unittest.main()
