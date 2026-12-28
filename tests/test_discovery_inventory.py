"""Offline discovery-manifest recording and runtime-to-inventory regressions."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from agents.sucher.discovery import record_skill_discoveries, record_web_discoveries
from agents.sucher.tools import ToolRuntime
from agents.verifier.inventory import collect_targets


class DiscoveryInventoryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.workspace = Path(self.temporary.name) / "workspace"
        self.workspace.mkdir()
        self.manifest = self.workspace / "discovered-datasets.jsonl"

    def cache(self, name, content):
        path = self.workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def records(self):
        if not self.manifest.exists():
            return []
        return [json.loads(line) for line in self.manifest.read_text().splitlines()]

    def ids(self):
        return {row["accession"] for row in self.records()}

    def web(self, result, kind="web_fetch"):
        evidence = self.cache("web/evidence.json", json.dumps(result))
        record_web_discoveries(self.workspace, result, str(evidence), kind)

    def skill(self, files, args=None, skill="seqout-database"):
        record_skill_discoveries(self.workspace, skill, "scripts/client.py", args or [], files)

    def test_search_records_dataset_omitted_from_report(self):
        # A later report may select GSE1 only. Recording does not use that report.
        self.cache("extraction-report.md", "| Dataset |\n| GSE1 |")
        self.web({"results": [
            {"url": "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE1"},
            {"url": "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE2"},
        ]}, "web_search")
        self.assertEqual(self.ids(), {"GSE1", "GSE2"})
        self.assertTrue(all(row["origin"] == "web_search" for row in self.records()))
        self.assertTrue(all(row["evidence_file"] == "web/evidence.json" for row in self.records()))

    def test_search_ignores_titles_snippets_and_nested_urls(self):
        self.web({"results": [{
            "url": "https://example.org/article/GSE3", "title": "GSE4 dataset",
            "snippet": "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE5",
            "links": [{"url": "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE6"}],
        }], "title": "GSE7"}, "web_search")
        self.assertEqual(self.records(), [])

    def test_ena_api_root_rows_and_explicit_alias_fields(self):
        self.web({"url": "https://www.ebi.ac.uk/ena/portal/api/search?result=study&format=json",
                  "content": json.dumps([
                      {"study_accession": "ERP12", "secondary_study_accession": "SRP13",
                       "project_accession": "PRJEB14", "title": "GSE99"},
                      {"accession": "DRP15", "acc": "prjna16"},
                  ])})
        self.assertEqual(self.ids(), {"ERP12", "SRP13", "PRJEB14", "DRP15", "PRJNA16"})

    def test_esummary_numeric_result_keys(self):
        self.web({"url": "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?db=gds",
                  "content": json.dumps({"result": {"uids": ["1", "2"],
                      "1": {"accession": "GSE21", "title": "GSE999"},
                      "2": {"accession": "GDS22"}}})})
        self.assertEqual(self.ids(), {"GSE21", "GDS22"})

    def test_biostudies_root_acc_and_seqout_results(self):
        self.web({"url": "https://www.ebi.ac.uk/biostudies/api/v1/studies/E-MTAB-12",
                  "content": '{"acc":"E-MTAB-12","section":{"acc":"GSE999"}}'})
        self.web({"url": "https://seqout.org/api/search", "content": json.dumps({
            "results": [{"accession": "CRA123"}, {"accession": "HRA456"}],
            "description": {"accession": "GSE999"},
        })})
        self.assertEqual(self.ids(), {"E-MTAB-12", "CRA123", "HRA456"})

    def test_canonical_fetch_url_without_scanning_html_or_preview(self):
        self.web({"url": "https://ngdc.cncb.ac.cn/omix/release/OMIX123",
                  "content": "<p>GSE9 and ERP7</p>", "text": '{"accession":"GSE8"}'})
        self.assertEqual(self.ids(), {"OMIX123"})
        self.web({"url": "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC123/",
                  "content": "<p>Data are deposited under GSE99</p>", "title": "GSE98"})
        self.assertEqual(self.ids(), {"OMIX123"})

    def test_final_url_not_requested_url_or_redirect_history(self):
        self.web({"url": "https://example.org/article", "requested_url":
                  "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE123",
                  "content": '{"accession":"GSE124"}'})
        self.assertEqual(self.records(), [])

    def test_canonical_url_families(self):
        urls = [
            "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GDS2",
            "https://www.ncbi.nlm.nih.gov/bioproject/PRJNA3",
            "https://www.ebi.ac.uk/ena/browser/view/ERP4",
            "https://www.ebi.ac.uk/biostudies/arrayexpress/studies/E-MTAB-5",
            "https://www.ebi.ac.uk/arrayexpress/experiments/E-GEOD-6/",
            "https://ngdc.cncb.ac.cn/gsa/browse/CRA7",
            "https://ngdc.cncb.ac.cn/gsa-human/browse/HRA8",
            "https://www.ebi.ac.uk/biostudies/studies/S-BSST9",
        ]
        self.web({"results": [{"url": url} for url in urls]}, "search")
        self.assertEqual(self.ids(), {"GDS2", "PRJNA3", "ERP4", "E-MTAB-5", "E-GEOD-6", "CRA7", "HRA8", "S-BSST9"})

    def test_unofficial_hosts_schemes_userinfo_ports_and_paths_rejected(self):
        urls = [
            "https://evil.example/ena/browser/view/ERP1",
            "https://www.ebi.ac.uk.evil.example/ena/browser/view/ERP1",
            "https://evil@www.ebi.ac.uk/ena/browser/view/ERP1",
            "https://www.ebi.ac.uk:444/ena/browser/view/ERP1",
            "ftp://www.ebi.ac.uk/ena/browser/view/ERP1",
            "https://www.ebi.ac.uk/article/ERP1",
            "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE1extra",
        ]
        self.web({"results": [{"url": url} for url in urls]}, "web_search")
        self.assertEqual(self.records(), [])
        for url in urls[:5]:
            self.web({"url": url, "content": '{"accession":"GSE12"}'})
        self.assertEqual(self.records(), [])

    def test_samples_runs_experiments_publications_and_unknown_ids_excluded(self):
        values = ["GSM1", "SAMN2", "SAMEA3", "SRR4", "ERR5", "DRR6", "SRX7",
                  "PMID8", "PMC9", "12345", "random-metadata", "GSE1-extra"]
        path = self.cache("results/rows.json", json.dumps([{"accession": value} for value in values]))
        self.skill([path])
        self.web({"url": "https://www.ebi.ac.uk/ena/portal/api/search", "content": path.read_text()})
        self.assertEqual(self.records(), [])

    def test_skill_output_formats_and_source_file_provenance(self):
        artifacts = [
            self.cache("runs/a/stdout.txt", '{\n "accession": "GSE1"\n}\n'),
            self.cache("runs/a/results/data.json", '{"data":{"results":[{"accession":"ERP2"}]}}'),
            self.cache("runs/a/results/data.jsonl", '{"accession":"CRA3"}\n{"acc":"HRA4"}\n'),
            self.cache("runs/a/results/data.csv", 'Accession,title\nGDS5,GSE99\n'),
            self.cache("runs/a/results/data.tsv", 'study_accession\tproject_accession\nDRP6\tPRJDB7\n'),
        ]
        original = {path: path.read_bytes() for path in artifacts}
        # Parsing must not load a whole export with Path.read_text/read_bytes.
        with patch.object(Path, "read_text", side_effect=AssertionError("not streamed")), patch.object(
            Path, "read_bytes", side_effect=AssertionError("not streamed")
        ):
            self.skill(artifacts)
        self.assertEqual(self.ids(), {"GSE1", "ERP2", "CRA3", "HRA4", "GDS5", "DRP6", "PRJDB7"})
        for record in self.records():
            self.assertIn(self.workspace / record["evidence_file"], artifacts)
            self.assertEqual(record["origin"], "skill:seqout-database:scripts/client.py")
        for path, before in original.items():
            self.assertEqual(path.read_bytes(), before)

    def test_help_stderr_code_and_unpassed_files_are_not_discoveries(self):
        output = self.cache("runs/a/stdout.txt", '{"accession":"GSE1"}')
        for args in (["--help"], ["-h"], ["search", "--help"], ["help"]):
            self.skill([output], args)
        stderr = self.cache("runs/a/stderr.txt", '{"accession":"GSE2"}')
        code = self.cache("runs/a/example.py", '{"accession":"GSE3"}')
        self.cache("runs/a/results/not-passed.json", '{"accession":"GSE4"}')
        self.skill([stderr, code])
        self.assertEqual(self.records(), [])

    def test_geo_text_accepts_only_labeled_accessions_and_whole_line_urls(self):
        output = self.cache("runs/a/stdout.txt", "\n".join([
            "Searching GEO for GSE99", "Title: GSE98 and GSE97", "1. GSE96",
            "Accession: GSE1", "Series accession: GSE2", "Dataset accession = GDS3",
            "URL: https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE4",
            "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE5",
            "Example URL: https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE95",
            "Accession: GSM123", "A paragraph mentions GSE94",
        ]))
        self.skill([output], skill="geo_database")
        self.assertEqual(self.ids(), {"GSE1", "GSE2", "GDS3", "GSE4", "GSE5"})
        self.manifest.unlink()
        self.skill([output], skill="literature_search_europepmc")
        self.assertEqual(self.records()
, [])

    def test_delimited_stdout_is_structured_evidence(self):
        csv_stdout = self.cache("runs/csv/stdout.txt", "accession,title\nGSE1,GSE99\n")
        tsv_stdout = self.cache("runs/tsv/stdout.txt", "study_accession\ttitle\nERP2\tGSE98\n")
        self.skill([csv_stdout, tsv_stdout])
        self.assertEqual(self.ids(), {"GSE1", "ERP2"})

    def test_partial_json_and_bad_jsonl_lines_preserve_valid_rows(self):
        broken_json = self.cache("data.json", '[{"accession":"GSE1"},{"accession":')
        broken_jsonl = self.cache("data.jsonl", '{"accession":"ERP2"}\n{broken\n{"accession":"DRP3"}\n')
        stdout = self.cache("stdout.txt", '{"accession":"CRA4"}\n{"accession":"HRA5"}\n')
        self.skill([broken_json, broken_jsonl, stdout])
        self.assertEqual(self.ids(), {"GSE1", "ERP2", "DRP3", "CRA4", "HRA5"})

    def test_large_json_array_and_jsonl_have_no_record_cap(self):
        array = self.cache("large.json", json.dumps([
            {"accession": f"GSE{index}", "title": "x" * 100} for index in range(1500)
        ]))
        lines = self.cache("large.jsonl", "".join(
            json.dumps({"accession": f"ERP{index}"}) + "\n" for index in range(1500)
        ))
        self.skill([array, lines])
        self.assertEqual(len(self.records()), 3000)

    def test_append_across_calls_and_dedup_only_within_call(self):
        artifact = self.cache("data.jsonl", '{"accession":"GSE1"}\n{"accession":"GSE1"}\n')
        self.skill([artifact, artifact])
        before = self.manifest.read_bytes()
        self.skill([artifact])
        self.assertTrue(self.manifest.read_bytes().startswith(before))
        self.assertEqual(len(self.records()), 2)

    def test_missing_outside_directory_and_symlink_escape_provenance(self):
        outside = Path(self.temporary.name) / "outside.json"
        outside.write_text('{"accession":"GSE1"}')
        link = self.workspace / "escape.json"
        link.symlink_to(outside)
        invalid = [outside, link, self.workspace, self.workspace / "missing.json",
                   Path("../outside.json")]
        for path in invalid:
            record_web_discoveries(self.workspace, {"results": [{
                "url": "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE1"
            }]}, str(path), "web_search")
        self.skill(invalid)
        self.assertFalse(self.manifest.exists())

    def test_relative_provenance_and_internal_symlink_resolve_to_source(self):
        source = self.cache("results/data.json", '{"accession":"GSE1"}')
        (self.workspace / "alias.json").symlink_to(source)
        self.skill([Path("alias.json")])
        self.assertEqual(self.records()[0]["evidence_file"], "results/data.json")

    def test_manifest_symlink_never_overwrites_or_appends_to_source(self):
        source = self.cache("data.json", '{"accession":"GSE1"}')
        self.manifest.symlink_to(source)
        self.skill([source])
        self.assertEqual(source.read_text(), '{"accession":"GSE1"}')


class DiscoveryRuntimeInventoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.manifest = self.workspace / "discovered-datasets.jsonl"
        self.draft = "| Dataset ID | Tissue |\n| --- | --- |\n| GSE1 | brain |"

    async def test_runtime_search_manifest_keeps_dataset_omitted_from_draft(self):
        runtime = ToolRuntime(workspace=self.workspace)
        source = {"results": [
            {"url": f"https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc={accession}"}
            for accession in ("GSE1", "GSE2")
        ]}
        with patch("agents.sucher.tools.web_search", new_callable=AsyncMock,
                   return_value=source) as search:
            response = json.loads(await runtime.execute(
                "web_search", json.dumps({"query": "brain datasets", "max_results": 2})
            ))
        search.assert_awaited_once_with(query="brain datasets", max_results=2)
        self.assertTrue(response["ok"], response)
        evidence = response["evidence_file"]
        cached = self.workspace / evidence
        self.assertEqual(json.loads(cached.read_text(encoding="utf-8")), source)
        records = [json.loads(line) for line in self.manifest.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(records, [
            {"accession": accession, "evidence_file": evidence,
             "source_url": result["url"], "origin": "web_search"}
            for accession, result in zip(("GSE1", "GSE2"), source["results"])
        ])
        # Neither the draft nor the coverage ledger can supply GSE2 here.
        self.assertNotIn("GSE2", self.draft)
        self.assertFalse((self.workspace / "coverage.json").exists())
        before = {path: path.read_bytes() for path in (cached, self.manifest)}
        targets = collect_targets(self.workspace, self.draft)
        self.assertEqual([target.accession for target in targets], ["GSE1", "GSE2"])
        self.assertEqual([target.evidence_files for target in targets], [[evidence], [evidence]])
        self.assertEqual(targets[0].report_claims, [{"Tissue": "brain"}])
        self.assertEqual(targets[1].report_claims, [])
        for path, content in before.items():
            self.assertEqual(path.read_bytes(), content)

    def test_malformed_manifest_raises_instead_of_returning_partial_inventory(self):
        valid = json.dumps({"accession": "GSE2"}) + "\n"
        malformed = [
            "{broken", "[]", "null", "{}",
            json.dumps({"accession": 2}),
            json.dumps({"accession": ""}),
            json.dumps({"accession": "GSE2 GSE3"}),
            json.dumps({"accession": "GSE3", "evidence_file": []}),
        ]
        for line in malformed:
            with self.subTest(line=line):
                content = valid + line + "\n"
                self.manifest.write_text(content, encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "discovered-datasets[.]jsonl"):
                    collect_targets(self.workspace, self.draft)
                self.assertEqual(self.manifest.read_text(encoding="utf-8"), content)

    def test_escaping_manifest_symlink_raises_even_when_dangling(self):
        outside = self.root / "outside.jsonl"
        content = json.dumps({"accession": "GSE2"}) + "\n"
        outside.write_text(content, encoding="utf-8")
        for destination in (outside, self.root / "missing.jsonl"):
            with self.subTest(destination=destination):
                self.manifest.symlink_to(destination)
                try:
                    with self.assertRaisesRegex(RuntimeError, "discovered-datasets[.]jsonl"):
                        collect_targets(self.workspace, self.draft)
                    self.assertTrue(self.manifest.is_symlink())
                    self.assertEqual(outside.read_text(encoding="utf-8"), content)
                finally:
                    self.manifest.unlink()


if __name__ == "__main__":
    unittest.main()
