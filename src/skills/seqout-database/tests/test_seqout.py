import io
import json
from argparse import Namespace
from pathlib import Path
import sys
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import seqout


class FakeClient:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    def get(self, path, params=None):
        self.calls.append((path, params))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return {"url": seqout.api_url(path, params), "data": response}


def hit(accession, cursor):
    return {"results": [{"accession": accession, "extra_metadata": "retained"}], "next_cursor": cursor}


class SeqOutTests(unittest.TestCase):
    def test_search_reuses_filters_and_server_cursor_even_with_zero_rank(self):
        client = FakeClient(hit("GSE1", {"rank": 0, "accession": "GSE1"}), hit("GSE2", None))
        params = [("fields", "full"), ("q", "yeast & RNA"), ("library_strategy", "RNA-Seq")]
        pages = list(seqout.search_pages(client, params))
        self.assertEqual(len(pages), 2)
        self.assertEqual(client.calls[1][1], params + [("cursor_rank", 0), ("cursor_acc", "GSE1")])
        self.assertIn("yeast%20%26%20RNA", pages[0]["url"])
        self.assertEqual(pages[1]["data"]["results"][0]["extra_metadata"], "retained")

    def test_repeated_search_cursor_is_an_error(self):
        first = hit("GSE1", {"rank": 1, "accession": "GSE1"})
        with self.assertRaisesRegex(seqout.ApiError, "repeated"):
            list(seqout.search_pages(FakeClient(first, first), []))

    def test_missing_continuation_is_an_error(self):
        with self.assertRaisesRegex(seqout.ApiError, "next search cursor"):
            list(seqout.search_pages(FakeClient({"results": [], "has_more": True, "next_cursor": None}), []))

    def test_metadata_cursor_uses_server_continuation(self):
        client = FakeClient({"rows": [{}], "next_cursor": 4}, {"rows": [{}], "next_cursor": None})
        pages = list(seqout.collection_pages(client, "/project/GSE1/metadata/rows", "rows", "cursor", 1))
        self.assertEqual(len(pages), 2)
        self.assertIn(("cursor", 4), client.calls[1][1])

    def test_envelope_uses_reported_offset_and_checks_total(self):
        client = FakeClient(
            {"samples": [{}], "total": 2, "has_more": True, "next_offset": 1},
            {"samples": [], "total": 2, "has_more": False, "next_offset": None},
        )
        result = seqout.section(lambda: seqout.collection_pages(client, "/samples", "samples", "envelope", 1))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(result["pages"]), 2)
        self.assertIn(("offset", 1), client.calls[1][1])
        self.assertIn(("envelope", "true"), client.calls[1][1])

    def test_enriched_uses_total_samples_and_full_runs_rejects_preview(self):
        client = FakeClient({"samples": [{}], "n_samples": 2}, {"samples": [{}], "n_samples": 2})
        self.assertEqual(len(list(seqout.collection_pages(client, "/enriched", "samples", "enriched", 1))), 2)
        runs_client = FakeClient({"runs": [{}], "total_runs": 2})
        result = seqout.section(lambda: seqout.full_runs(runs_client, "/runs"))
        self.assertEqual(result["status"], "failed")
        self.assertIn(("full", "true"), runs_client.calls[0][1])

    def test_search_rejects_continuation_after_known_total(self):
        page = {'results': [], 'total': 0, 'total_is_known': True,
                'has_more': True, 'next_cursor': {'rank': 0, 'accession': 'GSE1'}}
        with self.assertRaisesRegex(seqout.ApiError, 'contradicts'):
            list(seqout.search_pages(FakeClient(page), []))

    def test_metadata_rejects_empty_continuation_after_total(self):
        page = {'rows': [], 'total_rows': 0, 'next_cursor': 10}
        with self.assertRaisesRegex(seqout.ApiError, 'contradicts'):
            list(seqout.collection_pages(FakeClient(page), '/rows', 'rows', 'cursor', 100))

    def test_unknown_search_total_does_not_silently_truncate_empty_page(self):
        empty = {'results': [], 'total': None, 'total_is_known': False,
                 'has_more': True, 'next_cursor': {'rank': 0, 'accession': 'GSE1'}}
        final = hit('GSE2', None)
        self.assertEqual(len(list(seqout.search_pages(FakeClient(empty, final), []))), 2)

    def test_optional_404_is_distinct_from_failed_core_retrieval(self):
        def missing():
            raise seqout.ApiError("Not found", 404)
        self.assertEqual(seqout.section(missing)["status"], "unavailable")
        self.assertEqual(seqout.section(missing, required=True)["status"], "failed")

    def test_default_export_preserves_search_pages_and_fetches_distinct_hits_and_links(self):
        args = Namespace(query="yeast", accession=None, db=None, filter=[], max_pages=None,
                         search_page_size=1, search_only=False, metadata_page_size=1)
        client = FakeClient(hit("GSE1", {"rank": 1, "accession": "GSE1"}), hit("GSE1", None))
        output = io.StringIO()

        def project(_, accession, __):
            links = ["SRP2", "SRP2"] if accession == "GSE1" else []
            cross_refs = [{"accession": "SRP3", "link_type": "SRA", "source": "cross_ref_geo_2hop"}]
            return {"type": "project", "accession": accession, "sections": {
                "project": {"status": "ok", "pages": [{"data": {"linked_accessions": links}}]},
                "cross_references": {"status": "ok", "pages": [{"data": {"xref": cross_refs}}]},
            }}

        with patch.object(seqout, "project_record", side_effect=project) as fetch:
            self.assertEqual(seqout.export(client, args, output), 0)
        self.assertEqual([call.args[1] for call in fetch.call_args_list], ["GSE1", "SRP2"])
        records = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([row["type"] for row in records], ["search_page", "search_page", "project", "project", "summary"])
        self.assertEqual(records[3]["linked_from"], ["GSE1"])
        self.assertEqual(records[-1]["search_rows"], 2)
        self.assertEqual(records[-1]["unique_accessions"], 1)

    def test_limited_search_is_reported_explicitly(self):
        client = FakeClient(hit("GSE1", {"rank": 1, "accession": "GSE1"}))
        args = Namespace(query="yeast", accession=None, db=None, filter=[], max_pages=1,
                         search_page_size=1, search_only=True, metadata_page_size=1)
        output = io.StringIO()
        self.assertEqual(seqout.export(client, args, output), 0)
        summary = json.loads(output.getvalue().splitlines()[-1])
        self.assertEqual(summary["status"], "limited")
        self.assertTrue(summary["search_only"])
        self.assertEqual(len(client.calls), 1)

    def test_live_progress_sidecar_deduplicates_hits_without_changing_export(self):
        args = Namespace(query="yeast", accession=None, db=None, filter=[], max_pages=None,
                         search_page_size=1, search_only=False, metadata_page_size=1)
        project = {"type": "project", "accession": "GSE1", "sections": {
            "project": {"status": "ok", "pages": [{"data": {}}]},
            "cross_references": {"status": "ok", "pages": [{"data": {"xref": []}}]},
        }}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "progress.json"
            client = FakeClient(hit("GSE1", {"rank": 1, "accession": "GSE1"}), hit("GSE1", None))
            output = io.StringIO()
            with patch.dict(seqout.os.environ, {"SUCHER_PROGRESS_FILE": str(path)}), patch.object(
                seqout, "project_record", return_value=project,
            ):
                self.assertEqual(seqout.export(client, args, output), 0)
            self.assertEqual(json.loads(path.read_text()), {
                "search_pages": 2, "search_hits": 1, "projects_written": 1,
            })
            self.assertFalse(path.with_suffix(".tmp").exists())
            rows = [json.loads(line) for line in output.getvalue().splitlines()]
            self.assertEqual([row["type"] for row in rows], ["search_page", "search_page", "project", "summary"])
            self.assertEqual(rows[-1]["status"], "complete")

    def test_progress_write_failure_does_not_interrupt_collection(self):
        args = Namespace(query="yeast", accession=None, db=None, filter=[], max_pages=None,
                         search_page_size=1, search_only=True, metadata_page_size=1)
        with TemporaryDirectory() as directory:
            missing_parent = Path(directory) / "missing" / "progress.json"
            with patch.dict(seqout.os.environ, {"SUCHER_PROGRESS_FILE": str(missing_parent)}):
                output = io.StringIO()
                self.assertEqual(seqout.export(FakeClient(hit("GSE1", None)), args, output), 0)
            self.assertEqual(json.loads(output.getvalue().splitlines()[-1])["status"], "complete")


if __name__ == "__main__":
    unittest.main()
