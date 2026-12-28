"""Offline coverage tests using the bundled SeqOut export schema."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agents.sucher.coverage import CoverageLedger


def page(*accessions):
    return {"type": "search_page", "page": 1,
            "data": {"results": [{"accession": acc} for acc in accessions], "next_cursor": None}}


def project(accession, **sections):
    return {"type": "project", "accession": accession,
            "sections": {"project": {"status": "ok", "pages": [{"data": {}}]}, **sections}}


def summary(query=None, **changes):
    return {"type": "summary", "status": "complete", "query": query,
            "archive": None, "filters": [], "search_only": query is not None,
            "search_limited": False, "interrupted": False, "errors": [], **changes}


class CoverageLedgerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.workspace = Path(self.temporary.name)
        self.ledger = CoverageLedger(self.workspace)
        self.counter = 0

    def observe(self, records, args=None, return_code: int | None = 0, timed_out=False, trailing=b""):
        self.counter += 1
        path = self.workspace / f"export-{self.counter}.jsonl"
        raw = b"".join((json.dumps(record) + "\n").encode() for record in records) + trailing
        path.write_bytes(raw)
        self.ledger.observe_seqout(path, args or [], return_code, timed_out)
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(CoverageLedger(self.workspace).snapshot(), self.ledger.snapshot())
        return self.ledger.snapshot()

    def discover(self, *accessions, query="yeast"):
        return self.observe([page(*accessions), summary(query)], ["--query", query, "--search-only"])

    def enrich(self, *accessions, sections=None):
        args = [value for acc in accessions for value in ("--accession", acc)]
        return self.observe([*(project(acc, **(sections or {})) for acc in accessions), summary()], args)

    def test_untracked_does_not_claim_exhaustive_search(self):
        state = self.ledger.snapshot()
        self.assertEqual(state["status"], "untracked")
        self.assertEqual(state["discovery"]["status"], "untracked")
        self.assertEqual(state["enrichment"]["status"], "untracked")
        self.assertEqual(state["coverage_scope"], "observed_seqout_queries")
        self.assertEqual(state["biological_verification"], "not_assessed")
        self.assertEqual(self.ledger.pending_accessions(), [])

    def test_multiple_pages_preserve_all_unique_hits_and_100_have_no_cap(self):
        ids = [f"GSE{number}" for number in range(1, 101)]
        state = self.observe([page(*ids[:50]), page(*ids[49:]), summary("yeast")],
                             ["--query", "yeast", "--search-only"])
        self.assertEqual(state["discovery"]["hits"], 100)
        self.assertEqual(state["discovery"]["status"], "complete")
        self.assertEqual(state["discovery"]["queries"][0]["search_pages"], 2)
        self.assertEqual(state["enrichment"]["pending"], 100)
        self.assertEqual(state["enrichment"]["failed"], 0)
        self.assertEqual(self.ledger.pending_accessions(), sorted(ids))
        self.assertEqual(state["status"], "partial")
        self.enrich(*ids[:99])
        self.assertEqual(self.ledger.snapshot()["status"], "partial")
        self.assertEqual(self.enrich(ids[99])["status"], "complete")

    def test_missing_requested_project_is_failed_and_retries_individually(self):
        self.discover("GSE1", "GSE2")
        state = self.observe([project("GSE1"), summary()],
                             ["--accession", "GSE1", "--accession=GSE2"])
        self.assertEqual(state["enrichment"]["requested"], 2)
        self.assertEqual(state["enrichment"]["completed"], 1)
        self.assertEqual(state["enrichment"]["missing_accessions"], ["GSE2"])
        self.assertEqual(state["enrichment"]["failed_accessions"], ["GSE2"])
        self.assertEqual(self.enrich("GSE2")["status"], "complete")

    def test_ten_accession_partial_export_without_summary_retains_all_requests(self):
        ids = [f"GSE{number}" for number in range(10)]
        args = [item for acc in ids for item in ("--accession", acc)]
        state = self.observe([project(ids[0]), project(ids[1])], args, return_code=None, timed_out=True)
        self.assertEqual(state["enrichment"]["requested"], 10)
        self.assertEqual(state["enrichment"]["pending"], 10)
        self.assertEqual(state["enrichment"]["failed"], 10)
        self.assertEqual(len(state["enrichment"]["missing_accessions"]), 8)
        self.assertEqual(self.ledger.pending_accessions(), sorted(ids))
        self.assertTrue(any("summary" in issue["message"] for issue in state["issues"]))
        self.assertEqual(self.enrich(ids[0])["enrichment"]["pending"], 9)

    def test_failed_section_and_core_failure_cannot_complete(self):
        self.discover("GSE1", "GSE2")
        failed = {"status": "failed", "pages": [{"data": {"rows": []}}], "error": "page two failed"}
        state = self.enrich("GSE1", sections={"metadata_rows": failed})
        self.assertEqual(state["enrichment"]["failed_accessions"], ["GSE1"])
        state = self.enrich("GSE2", sections={"project": {"status": "unavailable", "pages": []}})
        self.assertEqual(state["enrichment"]["completed"], 0)
        self.assertEqual(self.enrich("GSE1")["enrichment"]["pending_accessions"], ["GSE2"])
        self.assertEqual(self.enrich("GSE2")["status"], "complete")

    def test_optional_unavailable_is_a_gap_not_full_verification(self):
        self.discover("GSE1")
        state = self.enrich("GSE1", sections={"enriched_samples": {
            "status": "unavailable", "pages": [], "reason": "has_enriched=false"}})
        self.assertEqual(state["enrichment"]["completed"], 1)
        self.assertEqual(state["enrichment"]["pending"], 0)
        self.assertEqual(state["enrichment"]["status"], "limited")
        self.assertEqual(state["enrichment"]["unavailable_sections"], {"GSE1": ["enriched_samples"]})
        self.assertEqual(state["status"], "limited")
        self.assertEqual(state["biological_verification"], "not_assessed")
        self.assertEqual(self.enrich("GSE1")["status"], "complete")

    def test_allowed_limited_search_is_not_exhausted(self):
        state = self.observe([page("GSE1"), summary("yeast", status="limited", search_limited=True)],
                             ["--query", "yeast", "--search-only", "--max-pages", "1"])
        self.assertEqual(state["discovery"]["status"], "limited")
        self.assertEqual(state["enrichment"]["pending_accessions"], ["GSE1"])
        state = self.enrich("GSE1")
        self.assertEqual(state["status"], "limited")
        self.assertNotEqual(state["discovery"]["status"], "complete")
        self.assertEqual(state["enrichment"]["status"], "limited")

    def test_identical_query_retry_supersedes_failure_and_retains_checkpoints(self):
        self.observe([page("GSE1"), summary("yeast", status="partial", errors=["cursor failed"])],
                     ["--query", "yeast", "--search-only"], return_code=1)
        state = self.discover("GSE2")
        self.assertEqual(len(state["discovery"]["queries"]), 1)
        self.assertEqual(state["discovery"]["status"], "complete")
        self.assertEqual(state["discovery"]["hits"], 2)
        self.assertEqual(state["discovery"]["queries"][0]["accessions"], ["GSE1", "GSE2"])
        self.assertEqual(self.enrich("GSE1", "GSE2")["status"], "complete")
        errors = [issue for issue in self.ledger.snapshot()["issues"] if "cursor failed" in issue["message"]]
        self.assertTrue(errors)
        self.assertTrue(all(not issue["active"] for issue in errors))

    def test_query_keys_normalize_filter_order_not_case_sensitive_values(self):
        filters = [["organism", "Homo sapiens"], ["library_strategy", "RNA-Seq"]]
        self.observe([page("GSE1"), summary(" yeast ", archive="geo", filters=filters)],
                     ["--query", " yeast ", "--db=geo", "--filter=organism=Homo sapiens",
                      "--filter", "library_strategy=RNA-Seq", "--search-only"])
        state = self.observe([page("GSE2"), summary("yeast", archive="geo", filters=filters[::-1])],
                             ["--query=yeast", "--db", "geo", "--search-only",
                              "--filter=library_strategy=RNA-Seq", "--filter", "organism=Homo sapiens"])
        self.assertEqual(len(state["discovery"]["queries"]), 1)
        self.discover("GSE3", query="Yeast")
        self.assertEqual(len(self.ledger.snapshot()["discovery"]["queries"]), 2)
        self.discover("GSE4")  # No archive/filter is a distinct source search.
        self.assertEqual(len(self.ledger.snapshot()["discovery"]["queries"]), 3)

    def test_linked_ids_are_pending_even_when_no_linked_project_was_exported(self):
        self.discover("GSE1")
        record = project("GSE1", project={"status": "ok", "pages": [
            {"data": {"linked_accessions": ["SRP2", "PRJNA3"]}}]},
            cross_references={"status": "ok", "pages": [{"data": {"xref": [
                {"link_type": "ENA", "accession": "ERP4"},
                {"link_type": "SRA", "accession": "SRP999", "source": "geo_2hop"}]}}]})
        state = self.observe([record, summary()], ["--accession", "GSE1"])
        self.assertEqual(state["discovery"]["hits"], 1)
        self.assertEqual(state["enrichment"]["discovered"], 4)
        self.assertEqual(state["enrichment"]["pending_accessions"], ["ERP4", "PRJNA3", "SRP2"])
        self.assertEqual(self.enrich("ERP4", "PRJNA3", "SRP2")["status"], "complete")

    def test_linked_from_parent_is_tracked(self):
        record = {**project("SRP2"), "linked_from": ["GSE1"]}
        state = self.observe([record, summary()], ["--accession", "SRP2"])
        self.assertEqual(state["enrichment"]["pending_accessions"], ["GSE1"])

    def test_malformed_final_line_and_utf8_retain_prior_records(self):
        for suffix in (b'{"type": "summary",', b'\xff\n'):
            with self.subTest(suffix=suffix):
                state = self.observe([page("GSE1"), project("GSE1")],
                                     ["--query", "yeast"], trailing=suffix)
                self.assertEqual(state["discovery"]["hits"], 1)
                self.assertEqual(state["status"], "partial")
                self.assertEqual(state["enrichment"]["completed"], 0)
                self.assertTrue(any("Line 3" in issue["message"] for issue in state["issues"]))

    def test_bad_summary_errors_are_retained_and_retry_can_recover(self):
        state = self.observe([page("GSE1"), {"type": "summary", "status": "partial",
                                           "errors": ["important source error"]}],
                             ["--query", "yeast", "--search-only"])
        self.assertEqual(state["discovery"]["status"], "partial")
        self.assertTrue(any("important source error" in issue["message"] for issue in state["issues"]))
        self.discover("GSE1")
        self.assertEqual(self.enrich("GSE1")["status"], "complete")

    def test_process_failures_timeouts_interruption_and_errors_block_completion(self):
        self.discover("GSE1")
        for code, timed_out, changes in ((1, False, {}), (None, False, {}),
                                         (0, True, {}), (0, False, {"interrupted": True}),
                                         (0, False, {"errors": ["fetch failed"]}),
                                         (0, False, {"status": "partial"}),
                                         (0, False, {"search_limited": True})):
            with self.subTest(code=code, timed_out=timed_out, changes=changes):
                state = self.observe([project("GSE1"), summary(**changes)], ["--accession", "GSE1"],
                                     code, timed_out)
                self.assertEqual(state["enrichment"]["completed"], 0)
                self.assertEqual(state["status"], "partial")
        self.assertEqual(self.enrich("GSE1")["status"], "complete")

    def test_enrichment_without_search_never_claims_exhaustiveness(self):
        state = self.enrich("GSE1")
        self.assertEqual(state["enrichment"]["status"], "complete")
        self.assertEqual(state["discovery"]["status"], "untracked")
        self.assertEqual(state["discovery"]["hits"], 0)
        self.assertEqual(state["status"], "partial")

    def test_empty_successful_search_can_be_complete(self):
        state = self.discover()
        self.assertEqual(state["discovery"]["hits"], 0)
        self.assertEqual(state["status"], "complete")

    def test_missing_export_records_failed_requests_and_workspace_relative_path(self):
        self.ledger.observe_seqout(Path("absent.jsonl"), ["--accession=GSE1"], 1)
        self.assertEqual(self.ledger.snapshot()["enrichment"]["missing_accessions"], ["GSE1"])
        path = self.workspace / "relative.jsonl"
        path.write_text(json.dumps(project("GSE1")) + "\n" + json.dumps(summary()) + "\n")
        self.ledger.observe_seqout(Path("relative.jsonl"), ["--accession", "GSE1"], 0)
        self.assertEqual(self.ledger.pending_accessions(), [])

    def test_malformed_shapes_do_not_drop_prior_records(self):
        malformed = [[], {"type": "search_page", "data": []},
                     {"type": "project", "accession": "GSE1", "linked_from": None, "sections": []},
                     project("GSE2", citations={"status": [], "pages": []}),
                     {**summary("yeast"), "status": []}]
        state = self.observe([page("GSE3"), *malformed], ["--query", "yeast"])
        self.assertEqual(state["discovery"]["hits"], 1)
        self.assertEqual(state["enrichment"]["discovered"], 3)
        self.assertEqual(state["status"], "partial")

    def test_duplicate_summary_or_records_after_summary_are_not_complete(self):
        for records in ([page("GSE1"), summary("yeast"), summary("yeast")],
                        [page("GSE1"), summary("yeast"), page("GSE2")]):
            state = self.observe(records, ["--query", "yeast", "--search-only"])
            self.assertEqual(state["discovery"]["status"], "partial")

    def test_mismatched_summary_cannot_complete_invoked_query(self):
        state = self.observe([page("GSE1"), summary("other")],
                             ["--query", "yeast", "--search-only"])
        self.assertEqual(state["discovery"]["queries"][0]["query"], "yeast")
        self.assertEqual(state["status"], "partial")
        self.assertEqual(self.discover("GSE1")["discovery"]["status"], "complete")

    def test_failed_empty_search_does_not_claim_enrichment_complete(self):
        state = self.observe([], ["--query", "yeast", "--search-only"], return_code=1)
        self.assertEqual(state["discovery"]["status"], "partial")
        self.assertEqual(state["enrichment"]["status"], "partial")
        self.assertEqual(state["enrichment"]["pending"], 0)
        self.assertEqual(self.discover()["status"], "complete")

    def test_observing_a_link_does_not_invalidate_prior_success(self):
        self.discover("GSE1")
        self.enrich("GSE1")
        record = {**project("SRP2"), "linked_from": ["GSE1"]}
        state = self.observe([record, summary()], ["--accession", "SRP2"])
        self.assertEqual(state["enrichment"]["completed"], 2)
        self.assertEqual(state["status"], "complete")

    def test_later_failed_attempt_reopens_only_that_accession(self):
        self.discover("GSE1", "GSE2")
        self.enrich("GSE1", "GSE2")
        state = self.observe([project("GSE1"), summary(status="partial", errors=["failed"])],
                             ["--accession", "GSE1"], return_code=1)
        self.assertEqual(state["enrichment"]["completed"], 1)
        self.assertEqual(state["enrichment"]["pending_accessions"], ["GSE1"])
        self.assertEqual(self.enrich("GSE1")["status"], "complete")

    def test_persistence_compact_detached_and_atomic_failure_preserves_ledger(self):
        self.discover("GSE1")
        old = (self.workspace / "coverage.json").read_bytes()
        state = self.ledger.snapshot()
        state["enrichment"]["pending_accessions"].clear()
        self.assertEqual(self.ledger.pending_accessions(), ["GSE1"])
        with (
            patch("agents.sucher.coverage.os.replace", side_effect=OSError("disk error")),
            self.assertRaisesRegex(OSError, "disk error"),
        ):
            self.enrich("GSE1")
        self.assertEqual((self.workspace / "coverage.json").read_bytes(), old)
        self.assertEqual(self.ledger.pending_accessions(), ["GSE1"])
        self.assertEqual(list(self.workspace.glob(".coverage-*.tmp")), [])
        large = project("GSE1", project={"status": "ok", "pages": [
            {"data": {"huge_metadata": "secret metadata " * 10000}}]})
        self.observe([large, summary()], ["--accession", "GSE1"])
        persisted = (self.workspace / "coverage.json").read_text()
        self.assertNotIn("huge_metadata", persisted)
        self.assertNotIn("secret metadata", persisted)
        self.assertEqual(json.loads(persisted)["calls"][-1]["projects"]["GSE1"]["sections"]["project"]["pages"], 1)

    def test_corrupt_ledger_is_not_silently_overwritten_and_cannot_be_evidence(self):
        self.discover("GSE1")
        with self.assertRaisesRegex(ValueError, "not raw SeqOut evidence"):
            self.ledger.observe_seqout(Path("coverage.json"), [], 0)
        path = self.workspace / "coverage.json"
        path.write_text("{broken")
        with self.assertRaisesRegex(ValueError, "Cannot load coverage ledger"):
            CoverageLedger(self.workspace)
        self.assertEqual(path.read_text(), "{broken")


if __name__ == "__main__":
    unittest.main()
