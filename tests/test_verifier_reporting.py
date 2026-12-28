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

    def test_successful_or_not_applicable_review_preserves_requested_format(self):
        for status in ("passed", "not_applicable"):
            with self.subTest(status=status):
                self.assertEqual(reviewed_report("CSV or Markdown", {"status": "untracked"}, {
                    "status": status,
                }), "CSV or Markdown")
