"""Offline inventory tests: no archive requests, models, or raw export reads."""

import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from agents.sucher.coverage import CoverageLedger
from agents.verifier.inventory import VerificationTarget, collect_targets

HEADERS = (
    "Data quality rank", "Database ID (URL)", "Publication DOI",
    "Publication description (one sentence)", "Organism", "Dataset description",
    "Tissue", "Cell line", "Sample condition", "Condition category", "Development stage",
)


def table(*rows):
    return "\n".join([
        "| " + " | ".join(HEADERS) + " |",
        "|" + "|".join("---" for _ in HEADERS) + "|",
        *("| " + " | ".join(row) + " |" for row in rows),
    ])


def row(accession: str, **changes: str) -> list[str]:
    values: dict[str, str] = dict(zip(HEADERS, (
        "1", accession, "10.1234/example", "A study", "Human", "RNA-seq",
        "Brain", "N/A", "Control", "control", "adult",
    )))
    values.update(changes)
    return [values[key] for key in HEADERS]


class VerifierInventoryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.workspace = Path(self.temporary.name) / "workspace"
        self.workspace.mkdir()

    def ledger(self, state):
        (self.workspace / "coverage.json").write_text(json.dumps(state), encoding="utf-8")

    def collect(self, draft=""):
        return {target.accession: target for target in collect_targets(self.workspace, draft)}

    def test_api_defaults_and_normalization_without_ledger(self):
        target = VerificationTarget("GSE1")
        self.assertEqual(target.evidence_files, [])
        self.assertEqual(target.report_claims, [])
        self.assertEqual(target.report_parse_issues, [])
        self.assertEqual(target.report_accessions, [])
        self.assertEqual(self.collect("Nothing found."), {})
        ids = (
            "gse1 srp2 erp3 drp4 prjna5 prjeb6 prjdb7 cra8 hra9 "
            "e-mtab-10 e-geod-11 E-MEXP-12 gds13 omix14"
        )
        targets = collect_targets(self.workspace, ids)
        self.assertEqual([t.accession for t in targets], sorted(ids.upper().split()))
        self.assertTrue(all(not t.report_claims and not t.evidence_files for t in targets))

    def test_biostudies_report_ids_reach_verification_inventory(self):
        targets = self.collect("| Dataset ID | Tissue |\n| --- | --- |\n| S-BSST4 | heart |")
        self.assertEqual(set(targets), {"S-BSST4"})
        self.assertEqual(targets["S-BSST4"].report_accessions, ["S-BSST4"])
        self.assertEqual(targets["S-BSST4"].report_claims, [{"Tissue": "heart"}])

    def test_plaintext_boundaries_exclude_samples_runs_and_partial_ids(self):
        draft = "GSM123 SRR123 ERR123 DRR123 SAMN123 XGSE12 GSE12suffix GSE123_4"
        self.assertEqual(self.collect(draft), {})
        self.assertEqual(set(self.collect("(gse12), https://example/GSE13?x=1")), {"GSE12", "GSE13"})

    def test_all_call_ids_snapshot_fallbacks_and_evidence_are_merged(self):
        evidence = self.workspace / "export.jsonl"
        evidence.write_text("Not parsed: GSE999", encoding="utf-8")
        self.ledger({
            "version": 1,
            "calls": [
                {"source": str(evidence), "discovered": ["gse1", "SRP2"],
                 "requested": ["GSE3"], "search_hits": ["ERP4"],
                 "projects": {"DRP5": {"status": "failed"}, "PRJNA6": {}}},
                {"source": "missing.jsonl", "requested": ["HRA7"], "projects": {}},
                {"source": "export.jsonl", "discovered": ["GSE1"], "projects": {}},
            ],
            "discovery": {"queries": [{"accessions": ["CRA8", "E-MTAB-9"]}]},
            "enrichment": {"pending": 2, "failed": 1, "discovered": 9,
                           "pending_accessions": ["GSE10"], "failed_accessions": ["GSE11"],
                           "missing_accessions": ["GSE12"]},
        })
        before = {path.name: path.read_bytes() for path in self.workspace.iterdir()}
        original_read = Path.read_text

        def read_only_ledger(path, *args, **kwargs):
            self.assertEqual(path, self.workspace / "coverage.json")
            return original_read(path, *args, **kwargs)

        with patch.object(Path, "read_text", read_only_ledger):
            targets = self.collect("Report shortlist: GSE1")
        self.assertEqual(set(targets), {
            "GSE1", "SRP2", "GSE3", "ERP4", "DRP5", "PRJNA6", "HRA7",
            "CRA8", "E-MTAB-9", "GSE10", "GSE11", "GSE12",
        })
        for accession in ("GSE1", "SRP2", "GSE3", "ERP4", "DRP5", "PRJNA6"):
            self.assertEqual(targets[accession].evidence_files, ["export.jsonl"])
        self.assertEqual(targets["HRA7"].evidence_files, [])
        self.assertEqual(before, {path.name: path.read_bytes() for path in self.workspace.iterdir()})

    def test_current_runtime_ledger_and_snapshot_only(self):
        export = self.workspace / "source.jsonl"
        export.write_text("\n".join(json.dumps(record) for record in [
            {"type": "search_page", "page": 1,
             "data": {"results": [{"accession": "GSE1"}, {"accession": "SRP2"}],
                      "next_cursor": None}},
            {"type": "summary", "status": "complete", "query": "brain",
             "archive": None, "filters": [], "search_only": True,
             "search_limited": False, "interrupted": False, "errors": []},
        ]) + "\n", encoding="utf-8")
        ledger = CoverageLedger(self.workspace)
        ledger.observe_seqout(export, ["--query", "brain", "--search-only"], 0, False)
        targets = self.collect()
        self.assertEqual(set(targets), {"GSE1", "SRP2"})
        self.assertEqual(targets["GSE1"].evidence_files, ["source.jsonl"])
        self.ledger(ledger.snapshot())
        self.assertEqual(set(self.collect()), {"GSE1", "SRP2"})

    def test_legacy_snapshot_lists_and_linked_ids(self):
        self.ledger({"calls": [{"requested": ["GSE1"], "linked_accessions": ["SRP2"]}],
                     "enrichment": {"pending": ["ERP3"], "failed": ["DRP4"],
                                    "missing": ["CRA5"]}})
        self.assertEqual(set(self.collect()), {"GSE1", "SRP2", "ERP3", "DRP4", "CRA5"})

    def test_default_report_claims_multiple_ids_and_repeated_cohorts(self):
        first = row("[gse1](https://example/GSE1); SRP2", **{
            "Organism": "Human", "Dataset description": r"Brain \| RNA (not GSE999)",
            "Sample condition": "cohort A", "Publication description (one sentence)": "See GSE888",
        })
        second = row("GSE1", **{"Sample condition": "cohort B", "Publication DOI": "10.4567/other"})
        targets = self.collect(table(first, second, second) + "\nIncidental GSE777")
        self.assertEqual(set(targets), {"GSE1", "SRP2"})
        claims = targets["GSE1"].report_claims
        self.assertEqual(len(claims), 3)
        self.assertEqual(claims[0]["Dataset description"], "Brain | RNA (not GSE999)")
        self.assertEqual(claims[0]["Sample condition"], "cohort A")
        self.assertEqual(claims[1]["Sample condition"], "cohort B")
        self.assertEqual(claims[1], claims[2])
        self.assertNotIn("Data quality rank", claims[0])
        self.assertNotIn("Database ID (URL)", claims[0])
        self.assertEqual(claims[0]["Publication DOI"], "10.1234/example")
        self.assertEqual(set(claims[0]), set(HEADERS) - {HEADERS[0], HEADERS[1]})
        self.assertEqual(targets["SRP2"].report_claims, [claims[0]])
        self.assertIsNot(targets["SRP2"].report_claims[0], claims[0])
        self.assertEqual(targets["GSE1"].report_accessions, ["GSE1", "SRP2"])
        self.assertEqual(targets["SRP2"].report_accessions, ["GSE1", "SRP2"])
        self.assertNotIn("GSE999", targets["GSE1"].report_accessions)

    def test_markdown_without_outer_pipes_and_multiple_tables(self):
        draft = (
            "Rank | Database ID(URL) | Organism\n"
            ":--- | :---: | ---:\n"
            "1 | [link](https://example/PRJEB123) | mouse\n\n"
            "| Dataset ID | Tissue |\n| --- | --- |\n| E-GEOD-123 | liver |"
        )
        targets = self.collect(draft)
        self.assertEqual(set(targets), {"PRJEB123", "E-GEOD-123"})
        self.assertEqual(targets["PRJEB123"].report_claims, [{"Organism": "mouse"}])

    def test_no_ids_in_dataset_column_does_not_promote_incidental_claim_ids(self):
        self.assertEqual(self.collect(table(row("N/A", Organism="GSE999"))), {})
        malformed = table(row("GSE1")) + "\n| 2 | GSE2 | incomplete |"
        targets = self.collect(malformed)
        self.assertEqual(set(targets), {"GSE1", "GSE2"})
        self.assertEqual(targets["GSE1"].report_parse_issues, [])
        self.assertTrue(targets["GSE2"].report_parse_issues)
        self.assertEqual(targets["GSE2"].report_claims, [
            {"Unparsed report row": "| 2 | GSE2 | incomplete |"},
        ])

    def test_unrelated_markdown_table_is_not_plaintext_id_fallback(self):
        draft = "| Organism | Notes |\n| --- | --- |\n| Human | See GSE999 |"
        self.assertEqual(self.collect(draft), {})
        targets = self.collect(draft + "\n\nDataset:GSE2")
        self.assertEqual(set(targets), {"GSE2"})
        self.assertEqual(targets["GSE2"].report_claims, [])
        self.assertEqual(targets["GSE2"].report_parse_issues, [])

    def test_trailing_pipe_escape_and_even_backslash_delimiter(self):
        header = "Database ID | Tissue\n--- | ---\n"
        escaped = header + r"GSE1 | liver\|"
        self.assertEqual(self.collect(escaped)["GSE1"].report_claims, [{"Tissue": "liver|"}])
        delimiter = header + r"GSE1 | liver\\|"
        self.assertEqual(self.collect(delimiter)["GSE1"].report_claims, [{"Tissue": "liver\\\\"}])

    def test_structured_unknown_ids_are_preserved_whole_in_all_inventory_fields(self):
        evidence = self.workspace / "source.jsonl"
        evidence.touch()
        self.ledger({
            "calls": [{"source": "source.jsonl", "discovered": ["unknown-1", "gse2-suffix"],
                       "requested": ["custom:3"], "search_hits": ["opaque_4"],
                       "linked_accessions": ["future5"],
                       "projects": {"other.6": {"status": "failed"}}}],
            "discovery": {"queries": [{"accessions": ["unsupported7"]}]},
            "enrichment": {"pending_accessions": ["pending8"],
                           "failed_accessions": ["failed9"], "missing_accessions": ["missing10"]},
        })
        targets = self.collect()
        call_ids = {"UNKNOWN-1", "GSE2-SUFFIX", "CUSTOM:3", "OPAQUE_4", "FUTURE5", "OTHER.6"}
        self.assertEqual(set(targets), call_ids | {"UNSUPPORTED7", "PENDING8", "FAILED9", "MISSING10"})
        self.assertNotIn("GSE2", targets)
        for accession in call_ids:
            self.assertEqual(targets[accession].evidence_files, ["source.jsonl"])
            self.assertEqual(targets[accession].report_parse_issues, [])

    def test_gds_and_omix_textual_report_ids_and_claims(self):
        targets = self.collect(table(row("gds123; [omix456](https://example/OMIX456)")))
        self.assertEqual(set(targets), {"GDS123", "OMIX456"})
        self.assertEqual(targets["GDS123"].report_claims[0]["Organism"], "Human")
        self.assertEqual(targets["OMIX456"].report_parse_issues, [])

    def test_malformed_row_does_not_hide_later_valid_rows_or_misalign_claims(self):
        broken = "| 2 | GSE2; SRP3 | Organism = mouse; see GSE999 |"
        valid = "| " + " | ".join(row("GSE4", Organism="mouse")) + " |"
        targets = self.collect(table(row("GSE1")) + "\n" + broken + "\n" + valid)
        self.assertEqual(set(targets), {"GSE1", "GSE2", "SRP3", "GSE4"})
        for accession in ("GSE2", "SRP3"):
            self.assertEqual(targets[accession].report_claims, [{"Unparsed report row": broken}])
            self.assertIn("expected 11 cells, found 3", targets[accession].report_parse_issues[0])
        self.assertEqual(targets["GSE4"].report_claims[0]["Organism"], "mouse")
        self.assertEqual(targets["GSE4"].report_parse_issues, [])

    def test_extra_cells_are_flagged_and_later_claims_for_same_id_are_retained(self):
        broken = "| " + " | ".join(row("GSE1", Organism="mouse")) + " | extra |"
        valid = "| " + " | ".join(row("GSE1", Organism="human")) + " |"
        header = "\n".join(table().splitlines())
        target = self.collect(header + "\n" + broken + "\n" + valid)["GSE1"]
        self.assertEqual(len(target.report_claims), 2)
        self.assertEqual(target.report_claims[0], {"Unparsed report row": broken})
        self.assertEqual(target.report_claims[1]["Organism"], "human")
        self.assertEqual(len(target.report_parse_issues), 1)

    def test_plaintext_assertions_keep_full_statement_and_serializable_issue(self):
        statement = "GSE1: Organism = mouse; Tissue = liver."
        target = self.collect(statement)["GSE1"]
        self.assertEqual(target.report_claims, [{"Unstructured report statement": statement}])
        self.assertEqual(target.report_parse_issues, ["unstructured report not fully parsed"])
        self.assertEqual(asdict(target)["report_parse_issues"], target.report_parse_issues)
        self.assertEqual(VerificationTarget("GSE2").report_parse_issues, [])

    def test_plaintext_identity_lists_and_shortlist_have_no_unparsed_claims(self):
        for statement in (
            "GSE1 SRP2", "[GSE1](https://example/GSE1), https://example/SRP2",
            "Report shortlist: GSE1", "Dataset:GSE1", "GSE1 and SRP2",
        ):
            with self.subTest(statement=statement):
                targets = self.collect(statement)
                self.assertIn("GSE1", targets)
                self.assertTrue(all(not t.report_claims and not t.report_parse_issues for t in targets.values()))

    def test_explicit_plaintext_outside_tables_but_not_incidental_table_ids(self):
        unrelated = "| Metric | Value |\n| --- | --- |\n| Dataset:GSE888 | Organism = GSE999 |"
        structured = table(row("GSE1", **{"Dataset description": "See GSE555"}))
        draft = (unrelated + "\n\n" + structured
                 + "\n\nIncidental GSE777\nDataset:GSE2\n"
                 + "GSE3: Organism = mouse; Tissue = liver.")
        targets = self.collect(draft)
        self.assertEqual(set(targets), {"GSE1", "GSE2", "GSE3"})
        self.assertEqual(targets["GSE1"].report_parse_issues, [])
        self.assertEqual(targets["GSE2"].report_parse_issues, [])
        self.assertEqual(targets["GSE3"].report_parse_issues, ["unstructured report not fully parsed"])
        target = self.collect(unrelated + "\n\nDataset:GSE2; Organism = mouse")["GSE2"]
        self.assertEqual(target.report_claims, [
            {"Unstructured report statement": "Dataset:GSE2; Organism = mouse"},
        ])
        self.assertTrue(target.report_parse_issues)

    def test_no_cap_and_sorted_evidence_files(self):
        ids = [f"GSE{i}" for i in range(1500)]
        for name in ("z.jsonl", "a.jsonl"):
            (self.workspace / name).touch()
        self.ledger({"calls": [{"discovered": ids, "source": name}
                                for name in ("z.jsonl", "a.jsonl")]})
        targets = collect_targets(self.workspace, table(row("HRA2000")))
        self.assertEqual([target.accession for target in targets], sorted([*ids, "HRA2000"]))
        self.assertEqual(targets[0].evidence_files, ["a.jsonl", "z.jsonl"])

    def test_outside_missing_directory_and_symlink_evidence_never_drop_targets(self):
        outside = self.workspace.parent / "secret.jsonl"
        outside.write_text("GSE999", encoding="utf-8")
        (self.workspace / "escape").symlink_to(self.workspace.parent, target_is_directory=True)
        (self.workspace / "inside.jsonl").touch()
        (self.workspace / "alias.jsonl").symlink_to("inside.jsonl")
        sources = [str(outside), "../secret.jsonl", "escape/secret.jsonl", "missing.jsonl", "."]
        self.ledger({"calls": [
            *({"requested": [f"GSE{i}"], "source": source} for i, source in enumerate(sources)),
            {"requested": ["GSE10"], "source": "alias.jsonl"},
        ]})
        targets = self.collect()
        self.assertEqual(len(targets), 6)
        self.assertTrue(all(not targets[f"GSE{i}"].evidence_files for i in range(5)))
        self.assertEqual(targets["GSE10"].evidence_files, ["inside.jsonl"])

    def test_outside_ledger_is_rejected_before_read(self):
        outside = self.workspace.parent / "coverage.json"
        outside.write_text('{"calls": []}', encoding="utf-8")
        (self.workspace / "coverage.json").symlink_to(outside)
        with (
            patch.object(Path, "read_text", side_effect=AssertionError("outside read")),
            self.assertRaises(RuntimeError),
        ):
            self.collect("GSE1")

    def test_malformed_ledgers_raise_instead_of_returning_report_subset(self):
        states = [
            [], {}, {"version": 2, "calls": []}, {"calls": None}, {"calls": [None]},
            {"calls": [{}]}, {"calls": [{"discovered": "GSE1"}]},
            {"calls": [{"requested": [None]}]}, {"calls": [{"projects": []}]},
            {"calls": [{"projects": {"GSE1": None}}]},
            {"calls": [{"requested": ["GSE1"], "source": 42}]},
            {"discovery": {"queries": {}}}, {"discovery": {"queries": [None]}},
            {"discovery": {"queries": [{"accessions": "GSE1"}]}},
            {"enrichment": {"pending_accessions": "GSE1"}},
        ]
        for state in states:
            with self.subTest(state=state):
                self.ledger(state)
                with self.assertRaises(RuntimeError):
                    self.collect("GSE999")
        (self.workspace / "coverage.json").write_text("{broken", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            self.collect("GSE999")


if __name__ == "__main__":
    unittest.main()
