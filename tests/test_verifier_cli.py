"""Offline standalone verification safety and status contracts."""

import contextlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from agents.verifier.__main__ import main
from agents.verifier.verifier import Verifier
from agents.sucher.tools import ToolRuntime


class VerifierCLITests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = self.root / "run"
        self.workspace.mkdir()
        self.report = self.workspace / "response.md"
        self.report.write_text("GSE1", encoding="utf-8")
        self.status = self.workspace / "status.json"
        self.original = {"status": "finished", "execution_status": "report_returned",
                         "collection_complete": True, "coverage": {"discovered": 1}}
        self.status.write_text(json.dumps(self.original), encoding="utf-8")
        self.config = patch("agents.verifier.__main__.get_config_llm").start()
        self.addCleanup(patch.stopall)

    def invoke(self, *arguments):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            main(["--workspace", str(self.workspace), *arguments])

    def write_skill_ledger(self, issue_status="not_executed"):
        issue = {
            "id": "pubmed-1", "skill": "pubmed_database", "script": "scripts/pubmed_api.py",
            "original_args": ["search_pubmed", "heart"], "status": issue_status,
            "error_code": "skill_not_loaded", "error": "Read SKILL.md", "retry_attempts": 0,
        }
        recovered = issue_status == "recovered"
        ledger = {"status": "complete" if recovered else "partial", "issues": [issue],
                  "unresolved": [] if recovered else [issue], "recovered": int(recovered),
                  "file": "skill-execution.json"}
        (self.workspace / "skill-execution.json").write_text(json.dumps(ledger))
        return ledger

    def test_completed_workspace_preserves_extraction_and_updates_verification(self):
        summary = {"status": "partial", "all_verified": False}
        with patch("agents.verifier.__main__.get_verifier_config"), patch(
            "agents.verifier.__main__.Verifier"
        ) as verifier:
            async def run(task, draft):
                self.assertEqual(draft, "GSE1")
                verifier.call_args.kwargs["on_update"](summary)
                return summary
            verifier.return_value.run = AsyncMock(side_effect=run)
            self.invoke()
        status = json.loads(self.status.read_text())
        self.assertEqual(status["coverage"], self.original["coverage"])
        self.assertTrue(status["collection_complete"])
        self.assertEqual(status["execution_status"], "report_returned")
        self.assertEqual(status["source_verification"], summary)
        self.assertFalse(status["source_verification_complete"])
        self.assertEqual(status["status"], "partial")
        self.assertEqual(self.report.read_text(), "GSE1")

    def test_passed_verification_clears_old_failure_but_retains_collection_warning(self):
        previous = {**self.original, "status": "partial", "collection_complete": False,
                    "reason": "Independent source verification failed due to old quota error"}
        self.status.write_text(json.dumps(previous))
        summary = {"status": "passed", "all_verified": True}
        with patch("agents.verifier.__main__.get_verifier_config"), patch(
            "agents.verifier.__main__.Verifier"
        ) as verifier:
            async def run(task, draft):
                verifier.call_args.kwargs["on_update"](summary)
                return summary
            verifier.return_value.run = AsyncMock(side_effect=run)
            self.invoke()
        status = json.loads(self.status.read_text())
        self.assertTrue(status["source_verification_complete"])
        self.assertFalse(status["collection_complete"])
        self.assertEqual(status["status"], "partial")
        self.assertNotIn("quota", status["reason"])
        self.assertIn("Collection completeness", status["reason"])
        self.assertEqual(status["coverage"], previous["coverage"])

    def test_retry_uses_saved_task_new_directory_and_preserves_old_reports(self):
        previous = self.workspace / "verification"
        previous.mkdir()
        (previous / "targets.json").write_text(json.dumps({"task": "matched heart assays", "targets": []}))
        (previous / "report.md").write_text("Previous verification")
        original = {path.name: path.read_bytes() for path in previous.iterdir()}
        calls = []

        async def run(verifier, task, draft):
            verifier.directory.mkdir(parents=True)
            calls.append((task, draft, verifier.previous))
            summary = {
                "status": "interrupted", "all_verified": False,
                "directory": verifier.relative_directory,
                "report_file": f"{verifier.relative_directory}/report.md",
                "reason": "Provider HTTP 429; remaining targets pending",
                "total": 2, "checked": 0, "pending": 1,
                "identity_only_verified": 0, "report_claims_verified": 0,
            }
            verifier.on_update(summary)
            return summary

        with patch("agents.verifier.__main__.get_verifier_config"), patch.object(Verifier, "run", new=run):
            self.invoke("--retry-from", "verification")
        self.assertEqual(calls, [("matched heart assays", "GSE1", previous)])
        self.assertEqual({path.name: path.read_bytes() for path in previous.iterdir()}, original)
        self.assertEqual(self.report.read_text(), "GSE1")
        status = json.loads(self.status.read_text())
        self.assertIn("verification_retries/", status["reviewed_response_file"])
        reviewed = (self.workspace / status["reviewed_response_file"]).read_text()
        self.assertIn("not a fully verified", reviewed)
        self.assertIn("Provider HTTP 429", reviewed)
        self.assertTrue(reviewed.endswith("GSE1"))
        self.assertIn(status["source_verification"]["report_file"], status["reason"])

    def test_successful_retry_retains_extraction_skill_gaps_and_all_old_artifacts(self):
        previous = self.workspace / "verification"
        previous.mkdir()
        for name, content in {
            "targets.json": json.dumps({"task": "heart assays", "targets": []}),
            "report.md": "Old verification report", "results.jsonl": "Old verification results",
            "reviewed-report.md": "Old reviewed report", "summary.json": "Old summary",
        }.items():
            (previous / name).write_text(content)
        (self.workspace / "extraction-report.md").write_text("Raw extraction: GSE1")
        ledger = self.write_skill_ledger()
        self.status.write_text(json.dumps({**self.original, "status": "partial",
                                           "reason": "Unresolved PubMed invocation; see skill-execution.json"}))
        originals = {path: path.read_bytes() for path in self.workspace.rglob("*")
                     if path.is_file() and path != self.status}

        async def run(verifier, task, draft):
            self.assertEqual(task, "heart assays")
            self.assertEqual(draft, "Raw extraction: GSE1")
            verifier.directory.mkdir(parents=True)
            summary = {"status": "passed", "all_verified": True, "total": 1,
                       "checked": 1, "pending": 0, "directory": verifier.relative_directory}
            verifier.on_update(summary)
            return summary

        coverage = {"status": "complete", "coverage_scope": "recorded accessions",
                    "enrichment": {"discovered": 1, "completed": 1, "pending": 0, "failed": 0},
                    "discovery": {"status": "complete"}}
        with patch("agents.verifier.__main__.get_verifier_config"), patch.object(
            Verifier, "run", new=run
        ), patch.object(ToolRuntime, "coverage_summary", return_value=coverage):
            self.invoke("--retry-from", "verification")
        status = json.loads(self.status.read_text())
        self.assertEqual(status["status"], "partial")
        self.assertIn("skill-execution.json", status["reason"])
        self.assertIn("extraction", status["reason"])
        self.assertTrue(status["collection_complete"])
        self.assertTrue(status["source_verification_complete"])
        self.assertEqual(status["skill_execution"], ledger)
        reviewed = (self.workspace / status["reviewed_response_file"]).read_text()
        self.assertIn("verification_retries/", status["reviewed_response_file"])
        self.assertIn("Provisional report", reviewed)
        self.assertIn("pubmed_database", reviewed)
        self.assertIn("1 not executed", reviewed)
        self.assertIn("verification: **passed**", reviewed)
        self.assertTrue(reviewed.endswith("Raw extraction: GSE1"))
        self.assertEqual({path: path.read_bytes() for path in originals}, originals)

    def test_recovered_ledger_allows_successful_verification_to_clear_old_warning(self):
        ledger = self.write_skill_ledger("recovered")
        self.status.write_text(json.dumps({**self.original, "status": "partial",
                                           "reason": "Old extraction skill failure"}))
        summary = {"status": "passed", "all_verified": True, "directory": "verification"}
        with patch("agents.verifier.__main__.get_verifier_config"), patch(
            "agents.verifier.__main__.Verifier"
        ) as verifier:
            async def run(task, draft):
                (self.workspace / "verification").mkdir()
                verifier.call_args.kwargs["on_update"](summary)
                return summary
            verifier.return_value.run = AsyncMock(side_effect=run)
            self.invoke()
        status = json.loads(self.status.read_text())
        self.assertEqual(status["status"], "report_returned")
        self.assertIsNone(status["reason"])
        self.assertEqual(status["skill_execution"], ledger)
        self.assertEqual((self.workspace / status["reviewed_response_file"]).read_text(), "GSE1")

    def test_invalid_retry_paths_rejected_before_credentials(self):
        for path in ("../outside", "/tmp/outside", "verification/missing"):
            with self.subTest(path=path), self.assertRaises(SystemExit):
                self.invoke("--retry-from", path)
        self.config.assert_not_called()

    def test_running_workspaces_rejected_before_credentials(self):
        for phase in ("running", "verifying"):
            with self.subTest(phase=phase):
                self.status.write_text(json.dumps({"execution_status": phase}))
                with self.assertRaises(SystemExit):
                    self.invoke()
        self.config.assert_not_called()

    def test_missing_report_rejected_before_credentials(self):
        self.report.unlink()
        with self.assertRaises(SystemExit):
            self.invoke()
        self.config.assert_not_called()

    def test_malformed_status_or_ledger_rejected_before_credentials(self):
        for name in ("status.json", "coverage.json", "skill-execution.json"):
            with self.subTest(name=name):
                self.status.write_text(json.dumps(self.original))
                path = self.workspace / name
                path.write_text("{broken")
                with self.assertRaises(SystemExit):
                    self.invoke()
                if name != "status.json":
                    path.unlink()
        self.config.assert_not_called()

    def test_malformed_skill_ledger_shapes_rejected_before_credentials_or_writes(self):
        valid = self.write_skill_ledger()
        malformed = [[], None, {}, {**valid, "status": []}, {**valid, "status": "passed"},
                     {**valid, "issues": {}}, {**valid, "unresolved": {}},
                     {**valid, "recovered": True}, {**valid, "recovered": -1},
                     {**valid, "file": "../skill-execution.json"},
                     {**valid, "unresolved": []}, {**valid, "status": "complete"},
                     {**valid, "recovered": 1}, {**valid, "issues": valid["issues"] * 2}]
        for field, value in [("id", []), ("skill", None), ("script", ""),
                             ("status", "unknown"), ("original_args", "heart"),
                             ("original_args", [{}]), ("retry_attempts", True),
                             ("retry_attempts", -1), ("error_code", {}), ("error", [])]:
            issue = {**valid["issues"][0], field: value}
            malformed.append({**valid, "issues": [issue], "unresolved": [issue]})
        for field in valid["issues"][0]:
            issue = dict(valid["issues"][0])
            del issue[field]
            malformed.append({**valid, "issues": [issue], "unresolved": [issue]})
        for number, ledger in enumerate(malformed):
            with self.subTest(case=number):
                (self.workspace / "skill-execution.json").write_text(json.dumps(ledger))
                originals = {path: path.read_bytes() for path in self.workspace.iterdir()}
                with self.assertRaises(SystemExit):
                    self.invoke()
                self.assertEqual({path: path.read_bytes() for path in self.workspace.iterdir()}, originals)
        self.config.assert_not_called()

    def test_escaped_paths_rejected_before_loading_or_writing(self):
        outside = self.root / "outside"
        outside.mkdir()
        for name in ("coverage.json", "status.json", "response.md", "verification",
                     "discovered-datasets.jsonl", "skill-execution.json"):
            with self.subTest(name=name):
                path = self.workspace / name
                previous = path.read_bytes() if path.is_file() else None
                if path.exists():
                    path.unlink()
                path.symlink_to(outside / name)
                with self.assertRaises(SystemExit):
                    self.invoke()
                path.unlink()
                if previous is not None:
                    path.write_bytes(previous)
        self.config.assert_not_called()
        self.assertEqual(list(outside.iterdir()), [])

    def test_verifier_rejects_escaping_directory_and_existing_artifacts(self):
        directory = self.workspace / "verification"
        outside = self.root / "outside"
        outside.mkdir()
        directory.symlink_to(outside, target_is_directory=True)
        runtime = ToolRuntime(workspace=self.workspace)
        with self.assertRaisesRegex(RuntimeError, "escapes"):
            Verifier(None, runtime)
        directory.unlink()
        directory.mkdir()
        artifact = directory / "summary.json"
        artifact.write_text("previous results")
        with self.assertRaisesRegex(RuntimeError, "already exist"):
            Verifier(None, runtime)
        self.assertEqual(artifact.read_text(), "previous results")
        self.assertEqual(list(outside.iterdir()), [])
