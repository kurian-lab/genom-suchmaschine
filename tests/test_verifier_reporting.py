"""Deterministic final-report warnings; no model or source calls."""

import unittest

from agents.verifier.reporting import reviewed_report


class ReviewedReportTests(unittest.TestCase):
    def test_partial_review_overrides_false_extraction_assertion_without_editing_it(self):
        content = "All candidates are verified.\n\n| Dataset |\n| --- |\n| GSE1 |"
        summary = {
            "status": "interrupted", "total": 20, "checked": 3, "pending": 16,
            "identity_only_verified": 2, "report_claims_verified": 0,
            "reason": "Provider HTTP 429; retry explicitly",
            "report_file": "verification_retries/attempt/report.md",
        }
        result = reviewed_report(content, {"status": "complete"}, summary)
        self.assertTrue(result.startswith("# Workflow review"))
        self.assertIn("not a fully verified", result)
        self.assertIn("assertions of verification or completeness are not authoritative", result)
        self.assertIn("Identity-only verified outcomes: 2", result)
        self.assertIn("report-claim verified accession outcomes: 0", result)
        self.assertIn("verification_retries/attempt/report.md", result)
        self.assertTrue(result.endswith(content))

    def test_identity_only_pass_keeps_scope_warning_for_blanket_biological_claims(self):
        content = "All listed studies have matched Ribo-seq/RNA-seq samples.\nReport shortlist: GSE1"
        result = reviewed_report(content, {"status": "untracked"}, {
            "status": "passed", "total": 1, "checked": 1,
            "identity_only_verified": 1, "report_claims_verified": 0,
        })
        self.assertIn("Identity checks only", result)
        self.assertIn("biological eligibility and sample matching were not verified", result)
        self.assertTrue(result.endswith(content))

    def test_partial_collection_warns_even_when_source_checks_passed(self):
        result = reviewed_report("Report", {
            "status": "partial", "enrichment": {"completed": 7, "pending": 2},
        }, {"status": "passed", "total": 9, "checked": 9, "pending": 0})
        self.assertIn("Collection: **partial**; 7 accessions collected, 2 incomplete", result)
        self.assertIn("verification: **passed**", result)
        self.assertTrue(result.endswith("Report"))

    def test_unexecuted_pubmed_warns_even_when_collection_and_verification_complete(self):
        content = "All sources searched.\n\nRaw extraction stays unchanged."
        issue = {
            "id": "pubmed-1", "skill": "pubmed_database", "script": "scripts/pubmed_api.py",
            "original_args": ["search_pubmed", "heart"], "status": "not_executed",
            "error_code": "skill_not_loaded", "error": "Read SKILL.md", "retry_attempts": 0,
        }
        ledger = {"status": "partial", "issues": [issue], "unresolved": [issue],
                  "recovered": 0, "file": "skill-execution.json"}
        for status in ("passed", "not_applicable"):
            with self.subTest(status=status):
                result = reviewed_report(content, {"status": "complete"}, {"status": status}, ledger)
                self.assertIn("Provisional report", result)
                self.assertIn("**1 not executed**", result)
                self.assertIn("**0 failed**", result)
                self.assertIn("pubmed_database", result)
                self.assertIn("scripts/pubmed_api.py", result)
                self.assertIn("skill-execution.json", result)
                self.assertIn("not evidence that an entire database was unsearched", result)
                self.assertIn("Repository coverage cannot be inferred", result)
                self.assertIn("not_executed", result)
                self.assertNotIn("Collection: **partial**", result)
                self.assertTrue(result.endswith(content))

    def test_failed_retry_lists_each_affected_invocation_and_counts_by_status(self):
        issues = [{
            "id": f"issue-{number}", "skill": skill, "script": "scripts/query.py",
            "original_args": ["heart"], "status": status, "error_code": "skill_execution_failed",
            "error": "offline failure", "retry_attempts": retries,
        } for number, (skill, status, retries) in enumerate([
            ("pubmed_database", "failed", 1), ("geo-database", "not_executed", 0),
            ("recovered-source", "recovered", 1),
        ])]
        result = reviewed_report("Report", {"status": "complete"}, {"status": "passed"}, {
            "status": "partial", "issues": issues, "unresolved": issues[:2],
            "recovered": 1, "file": "skill-execution.json",
        })
        self.assertIn("Provisional report", result)
        self.assertIn("**1 not executed**", result)
        self.assertIn("**1 failed**", result)
        self.assertIn("pubmed_database", result)
        self.assertIn("geo-database", result)
        self.assertIn("**failed**; retry attempts: 1", result)
        self.assertIn("skill_execution_failed", result)
        self.assertNotIn("recovered-source", result)
        self.assertTrue(result.endswith("Report"))

    def test_historical_recovery_alone_adds_no_provisional_warning(self):
        issue = {
            "id": "pubmed-1", "skill": "pubmed_database", "script": "scripts/pubmed_api.py",
            "original_args": ["search_pubmed", "heart"], "status": "recovered",
            "error_code": None, "error": None, "retry_attempts": 1,
        }
        for status in ("passed", "not_applicable"):
            with self.subTest(status=status):
                result = reviewed_report("Raw report", {"status": "complete"}, {"status": status}, {
                    "status": "complete", "issues": [issue], "unresolved": [],
                    "recovered": 1, "file": "skill-execution.json",
                })
                self.assertEqual(result, "Raw report")
        result = reviewed_report("Raw report", {"status": "complete"}, {
            "status": "passed", "identity_only_verified": 1,
        }, {"status": "complete", "issues": [issue], "unresolved": [], "recovered": 1,
            "file": "skill-execution.json"})
        self.assertIn("Identity checks only", result)
        self.assertNotIn("Provisional", result)

    def test_successful_or_not_applicable_review_preserves_requested_format(self):
        for status in ("passed", "not_applicable"):
            with self.subTest(status=status):
                self.assertEqual(reviewed_report("CSV or Markdown", {"status": "untracked"}, {
                    "status": status,
                }), "CSV or Markdown")
