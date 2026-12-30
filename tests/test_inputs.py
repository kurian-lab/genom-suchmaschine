"""Offline tabular staging, confinement, and row-accounting regressions."""

import builtins
import csv
import hashlib
import importlib.util
import io
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

from agents.sucher.inputs import TabularInputs, discover_input_paths


EXCEL_AVAILABLE = all(
    importlib.util.find_spec(name) is not None for name in ("openpyxl", "defusedxml")
)


class InputTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.workspace = self.root / "workspace"

    def source(self, name="table.csv", text="id,value\n001,original\n002,second\n"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        return path

    def staged(self, text="id,value\n001,original\n002,second\n", batch_size=25):
        manager = TabularInputs(self.workspace, batch_size)
        manifest = manager.stage([self.source(text=text)])
        batches = list(manager.iter_batches())
        return manager, manifest, batches

    def submission(self, row_id, status="completed", **extra):
        return {"row_id": row_id, "status": status, "result": {"answer": "model report"}, **extra}

    def report_rows(self, manager):
        summary = manager.write_reports()
        path = manager.workspace / summary["results_file"]
        return [json.loads(line) for line in path.read_text().splitlines()]

    def checkpoints(self, manager):
        directory = manager.workspace / "inputs" / "row-submissions"
        return [json.loads(path.read_text()) for path in sorted(directory.glob("*.jsonl"))]


class InputTests(InputTestCase):
    def test_discovery_quoted_backticked_absolute_relative_and_case(self):
        paths = [
            self.source("two words.csv"), self.source("tab file.TSV"),
            self.source("book.xlsx"), self.source("old.xls"), self.source(".hidden.csv"),
        ]
        prompt = (
            f'Use "two words.csv", `tab file.TSV`; \'{paths[2]}\' '
            "and (./old.xls). Also .hidden.csv and two words.csv."
        )
        self.assertEqual(discover_input_paths(prompt, self.root), paths)
        self.assertEqual(discover_input_paths("../old.xls", self.root / "child"), [paths[3]])

    def test_discovery_no_scanning_urls_globbing_or_missing_files(self):
        self.source("remote.csv")
        self.source("nested/unmentioned.tsv")
        self.source("no.txt")
        prompt = (
            "https://example.test/remote.csv `https://example.test/remote.csv` "
            "file:///remote.csv ftp://example.test/remote.csv //example.test/remote.csv "
            "missing.csv nested *.csv no.txt"
        )
        self.assertEqual(discover_input_paths(prompt, self.root), [])

    def test_discovery_deduplicates_and_supports_markdown_and_adjacent_names(self):
        first = self.source("first.csv")
        second = self.source("second.tsv")
        prompt = "first.csv,second.tsv; [data](first.csv) `./first.csv`"
        self.assertEqual(discover_input_paths(prompt, self.root), [first, second])

    def test_discovery_skips_symlinks(self):
        source = self.source()
        (self.root / "alias.csv").symlink_to(source)
        self.assertEqual(discover_input_paths("alias.csv table.csv", self.root), [source])

    def test_csv_bom_quoted_cells_embedded_newlines_and_logical_rows(self):
        text = '\ufeffid,description\r\n001,"a,b"\r\n002,"two\r\nlines and ""quotes"""\r\n'
        manager, manifest, batches = self.staged(text)
        batch = batches[0]
        rows = manager.read_batch(batch["batch_id"])["rows"]
        self.assertEqual(rows[0]["values"], {"id": "001", "description": "a,b"})
        self.assertEqual(rows[1]["values"]["description"], 'two\r\nlines and "quotes"')
        self.assertEqual([row["source_row"] for row in rows], [2, 3])
        self.assertEqual(manifest["total_rows"], 2)
        self.assertEqual(batch["columns"], ["id", "description"])
        self.assertIsNone(batch["sheet"])

    def test_tsv_bom_quoted_tabs_and_newlines(self):
        source = self.source("table.tsv", '\ufeffid\tnote\n01\t"tab\there"\n02\t"line\nbreak"\n')
        manager = TabularInputs(self.workspace)
        manager.stage([source])
        batch = next(manager.iter_batches())
        values = [row["values"] for row in manager.read_batch(batch["batch_id"])["rows"]]
        self.assertEqual(values, [{"id": "01", "note": "tab\there"}, {"id": "02", "note": "line\nbreak"}])

    def test_utf16_bom_csv_and_tsv_both_endiannesses_preserve_values_and_bytes(self):
        for suffix, delimiter in [("csv", ","), ("tsv", "\t")]:
            for encoding, bom in [("utf-16-le", b"\xff\xfe"), ("utf-16-be", b"\xfe\xff")]:
                with self.subTest(suffix=suffix, encoding=encoding):
                    text = f'id{delimiter}note\r\n001{delimiter}"α{delimiter}β\r\n雪"\r\n002{delimiter}last\r\n'
                    raw = bom + text.encode(encoding)
                    source = self.source(f"{encoding}.{suffix}", "")
                    source.write_bytes(raw)
                    manager = TabularInputs(self.root / f"workspace-{suffix}-{encoding}")
                    manifest = manager.stage([source])
                    batch = next(manager.iter_batches())
                    rows = manager.read_batch(batch["batch_id"])["rows"]
                    self.assertEqual(rows[0]["values"], {"id": "001", "note": f"α{delimiter}β\r\n雪"})
                    self.assertEqual([row["source_row"] for row in rows], [2, 3])
                    self.assertEqual(manifest["total_rows"], 2)
                    entry = manifest["inputs"][0]
                    self.assertEqual((manager.workspace / entry["original_path"]).read_bytes(), raw)
                    self.assertEqual(entry["sha256"], hashlib.sha256(raw).hexdigest())
                    self.assertEqual(source.read_bytes(), raw)

    def test_invalid_text_encoding_and_quoting_errors_are_actionable(self):
        for index, raw in enumerate([b"id\n\xffbad\n", b'id,note\n1,"unterminated', b"\xff\xfei"]):
            with self.subTest(raw=raw):
                source = self.source(f"bad-{index}.csv", "")
                source.write_bytes(raw)
                manager = TabularInputs(self.root / f"bad-encoding-{index}")
                with self.assertRaisesRegex(ValueError, "Cannot decode or parse.*UTF-8.*UTF-16"):
                    manager.stage([source])
                self.assertFalse((manager.workspace / "inputs").exists())
                self.assertEqual(source.read_bytes(), raw)

    def test_large_csv_and_tsv_cells_are_lossless_and_restore_field_limit(self):
        previous = csv.field_size_limit(131072)
        self.addCleanup(csv.field_size_limit, previous)
        for suffix, delimiter in [("csv", ","), ("tsv", "\t")]:
            for encoding in ["utf-8-sig", "utf-16"]:
                with self.subTest(suffix=suffix, encoding=encoding):
                    value = ('雪' + delimiter + '"\n') * 70000
                    self.assertGreater(len(value), 131072)
                    text = io.StringIO(newline="")
                    writer = csv.writer(text, delimiter=delimiter)
                    writer.writerows([["id", "note"], ["0001", value], ["0002", "tail"]])
                    raw = text.getvalue().encode(encoding)
                    source = self.source(f"large-{encoding}.{suffix}", "")
                    source.write_bytes(raw)
                    manager = TabularInputs(self.root / f"large-{suffix}-{encoding}", batch_size=1)
                    manifest = manager.stage([source])
                    self.assertEqual(csv.field_size_limit(), 131072)
                    batches = list(manager.iter_batches())
                    self.assertEqual(len(batches), 2)
                    rows = manager.read_batch(batches[0]["batch_id"])["rows"]
                    self.assertEqual(rows[0]["values"], {"id": "0001", "note": value})
                    self.assertEqual(self.report_rows(manager)[0]["values"]["note"], value)
                    self.assertEqual(manifest["total_rows"], 2)
                    original = manager.workspace / manifest["inputs"][0]["original_path"]
                    self.assertEqual(original.read_bytes(), raw)
                    self.assertEqual(source.read_bytes(), raw)

    def test_csv_limit_is_restored_on_header_row_and_interrupt_failures(self):
        previous = csv.field_size_limit(4096)
        self.addCleanup(csv.field_size_limit, previous)
        for index, text in enumerate([
            "id,id\n1,2\n", 'id,note\n1,"' + "x" * 200000 + '"\n2,too,many\n',
        ]):
            with self.subTest(text_prefix=text[:30]):
                manager = TabularInputs(self.root / f"failed-limit-{index}")
                with self.assertRaises(ValueError):
                    manager.stage([self.source(text=text)])
                self.assertEqual(csv.field_size_limit(), 4096)
                self.assertFalse((manager.workspace / "inputs").exists())
        manager = TabularInputs(self.workspace)
        with (
            patch.object(manager, "_stage_sheet", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            manager.stage([self.source()])
        self.assertEqual(csv.field_size_limit(), 4096)
        self.assertFalse((self.workspace / "inputs").exists())

    def test_public_manifest_remains_available_and_returns_detached_data(self):
        manager = TabularInputs(self.workspace)
        with self.assertRaisesRegex(ValueError, "No inputs have been staged"):
            manager.manifest()
        original = manager.stage([self.source()])
        returned = manager.manifest()
        self.assertEqual(returned, original)
        returned["batches"][0]["row_ids"].clear()
        self.assertEqual(manager.manifest(), original)

    def test_artifact_links_are_workspace_relative_and_resolve_for_tools(self):
        manager, manifest, batches = self.staged()
        entry = manifest["inputs"][0]
        sheet = entry["sheets"][0]
        batch = batches[0]
        page = manager.read_batch(batch["batch_id"])
        state = manager.write_reports()
        links = [
            entry["original_path"], sheet["rows_path"], batch["rows_path"], page["rows_path"],
            state["manifest_file"], state["results_file"], manifest["submissions_dir"],
        ]
        for link in links:
            with self.subTest(link=link):
                self.assertFalse(Path(link).is_absolute())
                self.assertNotIn("..", Path(link).parts)
                self.assertTrue((manager.workspace / link).exists())
                self.assertEqual(manager._confined(manager.workspace / link), manager.workspace / link)
        self.assertEqual(state["manifest_file"], "inputs/manifest.json")
        self.assertEqual(state["results_file"], "input-row-results.jsonl")
        self.assertEqual(page["rows_path"], batch["rows_path"])
        self.assertEqual(json.loads((manager.workspace / state["manifest_file"]).read_text()), manifest)
        self.assertTrue(Path(entry["source_path"]).is_absolute())
        self.assertNotIn(str(manager.workspace), json.dumps(manifest))

    def test_blank_rows_are_counted_and_disclosed_not_dropped(self):
        manager, manifest, batches = self.staged("a,b\nx,y\n\n,\nlast,row\n")
        sheet = manifest["inputs"][0]["sheets"][0]
        self.assertEqual(sheet["blank_rows"], 2)
        self.assertEqual(sheet["row_count"], 4)
        self.assertTrue(any("blank" in warning for warning in sheet["warnings"]))
        rows = manager.read_batch(batches[0]["batch_id"])["rows"]
        self.assertEqual([row["source_row"] for row in rows], [2, 3, 4, 5])
        self.assertEqual(rows[1]["values"], {"a": "", "b": ""})
        self.assertEqual(rows[2]["values"], {"a": "", "b": ""})

    def test_empty_files_and_header_only_files_are_disclosed(self):
        sources = [self.source("empty.csv", ""), self.source("header.tsv", "id\tvalue\n")]
        manager = TabularInputs(self.workspace)
        manifest = manager.stage(sources)
        self.assertEqual(list(manager.iter_batches()), [])
        self.assertEqual(manifest["total_rows"], 0)
        for entry in manifest["inputs"]:
            sheet = entry["sheets"][0]
            self.assertTrue(sheet["empty"])
            self.assertEqual(sheet["row_count"], 0)
            self.assertTrue(sheet["warnings"])
            self.assertEqual((self.workspace / sheet["rows_path"]).read_bytes(), b"")
        self.assertTrue(manager.summary()["all_rows_accounted"])
        self.assertTrue(manager.summary()["all_rows_submitted"])
        self.assertEqual(self.report_rows(manager), [])

    def test_empty_input_list_is_tracked_but_unstaged_is_not(self):
        manager = TabularInputs(self.workspace)
        state = manager.summary()
        self.assertEqual(state["status"], "untracked")
        self.assertIsNone(state["manifest_file"])
        self.assertFalse(state["all_rows_accounted"])
        self.assertFalse(state["all_rows_submitted"])
        self.assertEqual(manager.write_reports(), state)
        self.assertFalse(self.workspace.exists())
        manager.stage([])
        self.assertEqual(manager.summary()["status"], "complete")
        self.assertEqual(self.report_rows(manager), [])

    def test_rejects_duplicate_empty_and_whitespace_headers(self):
        for index, text in enumerate([
            "id,id\n1,2\n", "id, id \n1,2\n", "id,\n1,2\n",
            ",value\n1,2\n", "id, \n1,2\n", "\nvalue\n",
        ]):
            with self.subTest(text=text):
                manager = TabularInputs(self.root / f"workspace-{index}")
                with self.assertRaisesRegex(ValueError, "[Hh]eader"):
                    manager.stage([self.source(text=text)])
                self.assertEqual(manager.summary()["status"], "untracked")
                self.assertFalse((manager.workspace / "inputs").exists())

    def test_rejects_ragged_or_malformed_csv_and_can_retry(self):
        manager = TabularInputs(self.workspace)
        for text in ["a,b\n1\n", "a,b\n1,2,3\n", 'a,b\n1,"unterminated\n']:
            with self.subTest(text=text):
                with self.assertRaises((ValueError, csv.Error)):
                    manager.stage([self.source(text=text)])
                self.assertFalse((self.workspace / "inputs").exists())
        manifest = manager.stage([self.source(text="a,b\n1,2\n")])
        self.assertEqual(manifest["total_rows"], 1)

    def test_copies_sha256_source_identity_and_original_values_survive(self):
        source = self.source(text="id,status,result\n0001,original,unaltered\n")
        raw = source.read_bytes()
        manager = TabularInputs(self.workspace)
        manifest = manager.stage([source])
        saved = json.loads((self.workspace / "inputs" / "manifest.json").read_text())
        self.assertEqual(saved, manifest)
        entry = saved["inputs"][0]
        self.assertEqual(entry["source_path"], str(source))
        self.assertEqual(entry["source_name"], source.name)
        self.assertEqual(entry["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(entry["size_bytes"], len(raw))
        self.assertEqual((self.workspace / entry["original_path"]).read_bytes(), raw)
        batch = next(manager.iter_batches())
        manager.set_active_batch(batch["batch_id"])
        result = {"id": "changed", "status": "changed", "result": "changed"}
        submission = self.submission(batch["row_ids"][0], result=result)
        manager.submit_rows(batch["batch_id"], [submission])
        result["id"] = "mutated after submission"
        source.write_text("source modified after staging", encoding="utf-8")
        report = self.report_rows(manager)[0]
        self.assertEqual(report["values"], {"id": "0001", "status": "original", "result": "unaltered"})
        self.assertEqual(report["result"]["id"], "changed")
        self.assertEqual((self.workspace / entry["original_path"]).read_bytes(), raw)
        self.assertEqual(report["row_id"], batch["row_ids"][0])
        self.assertEqual(report["input_id"], entry["input_id"])
        self.assertEqual(report["source_row"], 2)

    def test_many_rows_files_and_basename_collisions_have_no_truncation(self):
        sources = [
            self.source(f"dir-{index}/same.csv", "id\n" + "".join(f"{row}\n" for row in range(63)))
            for index in range(4)
        ]
        # A repeated source is a separate explicit input, never silently dropped.
        manager = TabularInputs(self.workspace, batch_size=25)
        manifest = manager.stage([*sources, sources[0]])
        batches = list(manager.iter_batches())
        self.assertEqual(manifest["total_rows"], 315)
        self.assertEqual(len(batches), 15)
        self.assertTrue(all(0 < batch["row_count"] <= 25 for batch in batches))
        row_ids = [row_id for batch in batches for row_id in batch["row_ids"]]
        self.assertEqual(len(row_ids), 315)
        self.assertEqual(len(set(row_ids)), 315)
        copies = [entry["original_path"] for entry in manifest["inputs"]]
        self.assertEqual(len(set(copies)), 5)
        rows = self.report_rows(manager)
        self.assertEqual([row["row_id"] for row in rows], row_ids)
        self.assertEqual(len(rows), manager.summary()["pending"])

    def test_no_file_count_cap(self):
        sources = [self.source(f"file-{index}.csv", "id\nrow\n") for index in range(102)]
        manager = TabularInputs(self.workspace)
        manifest = manager.stage(sources)
        self.assertEqual(len(manifest["inputs"]), 102)
        self.assertEqual(manager.summary()["total_rows"], 102)
        self.assertEqual(len(list(manager.iter_batches())), 102)

    def test_pagination_all_metadata_and_caller_mutation_is_detached(self):
        manager, manifest, batches = self.staged("id\n" + "".join(f"{n}\n" for n in range(24)))
        batch = batches[0]
        self.assertEqual(set(batch), {"batch_id", "input_id", "sheet", "row_count", "row_ids", "rows_path", "columns"})
        first = manager.read_batch(batch["batch_id"])
        self.assertEqual(len(first["rows"]), 10)
        self.assertEqual(first["next_offset"], 10)
        second = manager.read_batch(batch["batch_id"], first["next_offset"], 10)
        last = manager.read_batch(batch["batch_id"], second["next_offset"], 10)
        self.assertEqual(len(last["rows"]), 4)
        self.assertIsNone(last["next_offset"])
        self.assertEqual(manager.read_batch(batch["batch_id"], 99)["rows"], [])
        first["rows"][0]["values"]["id"] = "mutated"
        manifest["batches"][0]["row_ids"].clear()
        batch["row_ids"].clear()
        batch["rows_path"] = "/outside"
        again = next(manager.iter_batches())
        self.assertEqual(len(again["row_ids"]), 24)
        self.assertEqual(manager.read_batch(again["batch_id"])["rows"][0]["values"]["id"], "0")

    def test_validates_batch_size_pagination_and_unknown_batches(self):
        for value in [0, -1, True, 2.5, "25"]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                TabularInputs(self.workspace, value)
        manager, _, batches = self.staged()
        batch_id = batches[0]["batch_id"]
        for args in [{"offset": -1}, {"offset": True}, {"offset": 0.1}, {"limit": 0}, {"limit": -1}, {"limit": True}]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                manager.read_batch(batch_id, **args)
        for method in [manager.read_batch, manager.pending_rows, manager.set_active_batch]:
            with self.assertRaises(ValueError):
                method("unknown")
        with self.assertRaises(ValueError):
            manager.finish_batch("unknown", "reason")

    def test_all_rows_counters_across_batches_and_statuses(self):
        manager, _, batches = self.staged("id\n" + "".join(f"{n}\n" for n in range(67)), 9)
        statuses = ["completed", "unresolved", "failed"]
        counter = 0
        for batch in batches:
            manager.set_active_batch(batch["batch_id"])
            rows = []
            for row_id in batch["row_ids"]:
                rows.append(self.submission(row_id, statuses[counter % 3]))
                counter += 1
            manager.submit_rows(batch["batch_id"], rows)
        summary = manager.summary()
        self.assertEqual(summary["status"], "partial")
        self.assertEqual(summary["total_rows"], 67)
        self.assertEqual(summary["submitted_rows"], 67)
        self.assertEqual((summary["completed"], summary["unresolved"], summary["failed"]), (23, 22, 22))
        self.assertEqual(summary["pending"], 0)
        self.assertEqual(summary["batches_total"], 8)
        self.assertEqual(summary["batches_finished"], 8)
        self.assertTrue(summary["all_rows_accounted"])
        self.assertTrue(summary["all_rows_submitted"])
        self.assertIn("not independent verification", summary["note"])
        self.assertIn("not scientifically verified", summary["note"])
        self.assertEqual(len(self.report_rows(manager)), 67)

    def test_only_all_completed_rows_give_complete_status(self):
        for status in ["completed", "unresolved", "failed"]:
            with self.subTest(status=status):
                manager = TabularInputs(self.root / f"status-{status}")
                manager.stage([self.source(text="id\n001\n")])
                batch = next(manager.iter_batches())
                self.assertEqual(manager.summary()["status"], "partial")
                self.assertFalse(manager.summary()["all_rows_accounted"])
                manager.set_active_batch(batch["batch_id"])
                manager.submit_rows(batch["batch_id"], [self.submission(batch["row_ids"][0], status)])
                summary = manager.summary()
                self.assertEqual(summary["status"], "complete" if status == "completed" else "partial")
                self.assertTrue(summary["all_rows_submitted"])
                self.assertTrue(summary["all_rows_accounted"])
                self.assertEqual(summary["pending"], 0)
                self.assertEqual(summary[status], 1)

    def test_submission_requires_active_batch_and_cannot_reopen_finished(self):
        manager, _, batches = self.staged(batch_size=1)
        first, second = batches
        row = self.submission(first["row_ids"][0])
        with self.assertRaises(ValueError):
            manager.submit_rows(first["batch_id"], [row])
        manager.set_active_batch(second["batch_id"])
        with self.assertRaises(ValueError):
            manager.submit_rows(first["batch_id"], [row])
        manager.set_active_batch(None)
        with self.assertRaises(ValueError):
            manager.submit_rows(second["batch_id"], [])
        manager.set_active_batch(first["batch_id"])
        manager.submit_rows(first["batch_id"], [row])
        with self.assertRaises(ValueError):
            manager.set_active_batch(first["batch_id"])
        with self.assertRaises(ValueError):
            manager.submit_rows(first["batch_id"], [row])

    def test_invalid_submissions_are_fully_atomic(self):
        manager, _, batches = self.staged("id\na\nb\nc\nd\n", batch_size=3)
        first, second = batches
        row_a, row_b, _ = first["row_ids"]
        manager.set_active_batch(first["batch_id"])
        invalid = [
            self.submission("unknown"), self.submission(second["row_ids"][0]),
            self.submission(row_a), self.submission(row_b, "verified"),
            {**self.submission(row_b), "status": []}, self.submission(row_b, result=[]),
            self.submission(row_b, result={"nan": float("nan")}),
            self.submission(row_b, result={"set": {1, 2}}),
            self.submission(row_b, evidence_files="file"),
            self.submission(row_b, evidence_files=[1]),
            self.submission(row_b, evidence_files=["missing.json"]),
            self.submission(row_b, values={"id": "overwrite"}),
            self.submission(row_b, review_origin="host"),
            {"row_id": row_b, "status": "completed"},
            {"row_id": [], "status": "completed", "result": {}},
            "not a dict",
        ]
        before = manager.summary()
        for bad in invalid:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    manager.submit_rows(first["batch_id"], [self.submission(row_a), bad])
                self.assertEqual(manager.summary(), before)
                self.assertEqual(self.checkpoints(manager), [])
                self.assertEqual(manager.pending_rows(first["batch_id"]), first["row_ids"])
        with self.assertRaises(ValueError):
            manager.submit_rows(first["batch_id"], {})
        manager.submit_rows(first["batch_id"], [self.submission(row_a)])
        after_one = manager.summary()
        saved_checkpoints = self.checkpoints(manager)
        with self.assertRaises(ValueError):
            manager.submit_rows(first["batch_id"], [self.submission(row_b), self.submission(row_a)])
        self.assertEqual(manager.summary(), after_one)
        self.assertEqual(self.checkpoints(manager), saved_checkpoints)
        self.assertEqual(manager.pending_rows(first["batch_id"]), first["row_ids"][1:])

    def test_finish_only_missing_rows_marks_host_not_model_reviewed(self):
        manager, _, batches = self.staged("id\na\nb\nc\n")
        batch = batches[0]
        manager.set_active_batch(batch["batch_id"])
        manager.submit_rows(batch["batch_id"], [self.submission(batch["row_ids"][0], "failed")])
        manager.finish_batch(batch["batch_id"], "Worker stopped before reviewing the remaining rows")
        self.assertEqual(manager.pending_rows(batch["batch_id"]), [])
        state = manager.summary()
        self.assertEqual(state["status"], "partial")
        self.assertEqual(state["submitted_rows"], 1)
        self.assertEqual(state["failed"], 1)
        self.assertEqual(state["unresolved"], 2)
        self.assertEqual(state["pending"], 0)
        self.assertEqual(state["batches_finished"], 1)
        self.assertTrue(state["all_rows_accounted"])
        self.assertFalse(state["all_rows_submitted"])
        rows = self.report_rows(manager)
        self.assertEqual(rows[0]["status"], "failed")
        self.assertEqual(rows[0]["review_origin"], "model")
        self.assertTrue(rows[0]["model_reviewed"])
        self.assertEqual(rows[0]["result"], {"answer": "model report"})
        for row in rows[1:]:
            self.assertEqual(row["status"], "unresolved")
            self.assertEqual(row["review_origin"], "host")
            self.assertFalse(row["model_reviewed"])
            self.assertIn("Worker stopped", row["result"]["reason"])
        manager.finish_batch(batch["batch_id"], "A different reason must not replace prior results")
        self.assertEqual(self.report_rows(manager), rows)

    def test_finish_validates_reason_without_mutation(self):
        manager, _, batches = self.staged()
        before = manager.summary()
        for reason in [None, "", "  ", 3]:
            with self.subTest(reason=reason), self.assertRaises(ValueError):
                manager.finish_batch(batches[0]["batch_id"], reason)
            self.assertEqual(manager.summary(), before)

    def test_pending_reports_are_explicit_and_snapshot_cannot_be_overwritten(self):
        manager, _, batches = self.staged()
        rows = self.report_rows(manager)
        self.assertTrue(all(row["status"] == "pending" for row in rows))
        self.assertTrue(all(row["review_origin"] is None for row in rows))
        self.assertEqual(manager.summary()["submitted_rows"], 0)
        self.assertEqual(self.report_rows(manager), rows)
        saved = (self.workspace / manager.summary()["results_file"]).read_bytes()
        manager.finish_batch(batches[0]["batch_id"], "Not reviewed")
        with self.assertRaises(FileExistsError):
            manager.write_reports()
        self.assertEqual((self.workspace / manager.summary()["results_file"]).read_bytes(), saved)

    def test_existing_inputs_and_reports_are_never_overwritten(self):
        source = self.source()
        manager = TabularInputs(self.workspace)
        manifest = manager.stage([source])
        manifest_path = self.workspace / "inputs" / "manifest.json"
        raw = manifest_path.read_bytes()
        for contender in [manager, TabularInputs(self.workspace)]:
            with self.assertRaises(FileExistsError):
                contender.stage([source])
        self.assertEqual(manifest_path.read_bytes(), raw)
        self.assertEqual(json.loads(raw), manifest)
        report_path = self.workspace / "input-row-results.jsonl"
        report_path.write_text("keep this artifact", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            manager.write_reports()
        self.assertEqual(report_path.read_text(), "keep this artifact")
        other = self.root / "other-workspace"
        other.mkdir()
        (other / "input-row-results.jsonl").write_text("existing", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            TabularInputs(other).stage([source])
        self.assertFalse((other / "inputs").exists())

    def test_sources_workspace_and_existing_artifacts_reject_symlinks(self):
        source = self.source()
        alias = self.root / "alias.csv"
        alias.symlink_to(source)
        with self.assertRaises(ValueError):
            TabularInputs(self.workspace).stage([alias])
        directory_alias = self.root / "directory-alias"
        directory_alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError):
            TabularInputs(self.workspace).stage([directory_alias / source.name])
        with self.assertRaises(ValueError):
            TabularInputs(directory_alias / "workspace")
        # Even a path whose canonical target is safe may not traverse a symlink.
        with self.assertRaises(ValueError):
            TabularInputs(self.workspace).stage([directory_alias / ".." / self.root.name / source.name])
        self.workspace.mkdir()
        (self.workspace / "inputs").symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError):
            TabularInputs(self.workspace).stage([source])
        (self.workspace / "inputs").unlink()
        (self.workspace / "input-row-results.jsonl").symlink_to(self.root / "missing")
        with self.assertRaises(ValueError):
            TabularInputs(self.workspace).stage([source])

    def test_evidence_requires_confined_existing_regular_nonsymlink_files(self):
        manager, _, batches = self.staged()
        batch = batches[0]
        manager.set_active_batch(batch["batch_id"])
        evidence = self.workspace / "evidence" / "local.json"
        evidence.parent.mkdir()
        evidence.write_text("{}", encoding="utf-8")
        outside = self.source("outside.json", "{}")
        (self.workspace / "link.json").symlink_to(evidence)
        (self.workspace / "linked-dir").symlink_to(evidence.parent, target_is_directory=True)
        (self.workspace / "broken.json").symlink_to(self.root / "missing")
        for path in [
            "../outside.json", str(outside), "evidence", "link.json",
            "linked-dir/local.json", "broken.json", "missing.json", "https://example.test/a.json",
        ]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                manager.submit_rows(batch["batch_id"], [
                    self.submission(batch["row_ids"][0], evidence_files=[str(evidence)]),
                    self.submission(batch["row_ids"][1], evidence_files=[path]),
                ])
            self.assertEqual(manager.summary()["submitted_rows"], 0)
        manager.submit_rows(batch["batch_id"], [
            self.submission(batch["row_ids"][0], evidence_files=[str(evidence)]),
            self.submission(batch["row_ids"][1], evidence_files=["evidence/local.json"]),
        ])
        self.assertTrue(all(row["evidence_files"] == ["evidence/local.json"] for row in self.report_rows(manager)))

    def test_read_and_report_recheck_symlink_confinement(self):
        manager, _, batches = self.staged()
        batch = batches[0]
        path = self.workspace / batch["rows_path"]
        outside = self.root / "outside.jsonl"
        outside.write_bytes(path.read_bytes())
        path.unlink()
        path.symlink_to(outside)
        with self.assertRaises(ValueError):
            manager.read_batch(batch["batch_id"])
        with self.assertRaises(ValueError):
            manager.write_reports()
        self.assertFalse((self.workspace / "input-row-results.jsonl").exists())
        path.unlink()
        path.write_bytes(outside.read_bytes())
        report = self.workspace / "input-row-results.jsonl"
        report.symlink_to(self.root / "do-not-create")
        with self.assertRaises(ValueError):
            manager.write_reports()
        self.assertFalse((self.root / "do-not-create").exists())

    def test_stage_rejects_unsupported_missing_and_nonpath_inputs(self):
        manager = TabularInputs(self.workspace)
        for sources in [[self.root / "missing.csv"], [self.source("note.txt")], ["table.csv"], "table.csv"]:
            with self.subTest(sources=sources), self.assertRaises(ValueError):
                manager.stage(sources)
        self.assertFalse(self.workspace.exists())

    def test_checkpoints_preserve_raw_submissions_and_prior_accepted_work(self):
        manager, manifest, batches = self.staged("id\n001\n002\n003\n")
        batch = batches[0]
        manager.set_active_batch(batch["batch_id"])
        evidence = self.workspace / "evidence.json"
        evidence.write_text("{}", encoding="utf-8")
        raw_rows = [self.submission(
            batch["row_ids"][0], "unresolved", result={"nested": ["雪", {"id": "0001"}]},
            evidence_files=[str(evidence)],
        )]
        original_raw = json.loads(json.dumps(raw_rows))
        receipt = manager.submit_rows(batch["batch_id"], raw_rows)
        checkpoint = self.workspace / receipt["checkpoint_file"]
        self.assertFalse(Path(receipt["checkpoint_file"]).is_absolute())
        saved = checkpoint.read_bytes()
        raw_rows[0]["result"]["nested"].append("mutated after acceptance")
        first = json.loads(saved)
        self.assertEqual(first["batch_id"], batch["batch_id"])
        self.assertEqual(first["raw_rows"], original_raw)
        self.assertEqual(first["rows"][0]["row_id"], batch["row_ids"][0])
        self.assertEqual(first["rows"][0]["evidence_files"], ["evidence.json"])
        self.assertEqual(first["rows"][0]["review_origin"], "model")
        manager.submit_rows(batch["batch_id"], [self.submission(batch["row_ids"][1], "failed")])
        self.assertEqual(checkpoint.read_bytes(), saved)
        self.assertEqual(len(self.checkpoints(manager)), 2)
        self.assertFalse((self.workspace / "input-row-results.jsonl").exists())
        self.assertEqual(list(checkpoint.parent.glob("*.tmp")), [])
        manager.finish_batch(batch["batch_id"], "Stopped before the final row")
        records = self.checkpoints(manager)
        self.assertEqual(len(records), 3)
        host = next(record for record in records if record["raw_rows"] is None)
        self.assertEqual([row["row_id"] for row in host["rows"]], [batch["row_ids"][2]])
        self.assertEqual(host["rows"][0]["review_origin"], "host")
        self.assertFalse(host["rows"][0]["model_reviewed"])
        manager.finish_batch(batch["batch_id"], "Must not replace anything")
        self.assertEqual(self.checkpoints(manager), records)
        self.assertEqual(checkpoint.read_bytes(), saved)
        original = self.workspace / manifest["inputs"][0]["original_path"]
        self.assertEqual(original.read_text(), "id\n001\n002\n003\n")

    def test_checkpoint_write_failure_does_not_accept_or_resolve_rows(self):
        manager, _, batches = self.staged()
        batch = batches[0]
        manager.set_active_batch(batch["batch_id"])
        before = manager.summary()
        with patch("agents.sucher.inputs.os.fsync", side_effect=OSError("disk unavailable")):
            with self.assertRaisesRegex(OSError, "disk unavailable"):
                manager.submit_rows(batch["batch_id"], [self.submission(batch["row_ids"][0])])
            self.assertEqual(manager.summary(), before)
            with self.assertRaisesRegex(OSError, "disk unavailable"):
                manager.finish_batch(batch["batch_id"], "Stopped")
        self.assertEqual(manager.summary(), before)
        self.assertEqual(self.checkpoints(manager), [])
        self.assertEqual(list((self.workspace / "inputs" / "row-submissions").iterdir()), [])
        manager.submit_rows(batch["batch_id"], [self.submission(batch["row_ids"][0])])
        self.assertEqual(manager.summary()["submitted_rows"], 1)

    def test_post_publication_fsync_failure_blocks_conflicting_durable_outcomes(self):
        real_fsync = os.fsync

        def fail_directory_sync(descriptor):
            if stat.S_ISDIR(os.fstat(descriptor).st_mode):
                raise OSError("directory fsync failed after publication")
            return real_fsync(descriptor)

        for operation in ["submit", "finish"]:
            with self.subTest(operation=operation):
                manager = TabularInputs(self.root / f"published-{operation}")
                manifest = manager.stage([self.source(text="id\n001\n002\n003\n")])
                batch = next(manager.iter_batches())
                manager.set_active_batch(batch["batch_id"])
                first = manager.submit_rows(batch["batch_id"], [self.submission(batch["row_ids"][0])])
                first_path = manager.workspace / first["checkpoint_file"]
                first_bytes = first_path.read_bytes()
                before = manager.summary()
                raw_rows = [self.submission(batch["row_ids"][1], result={"answer": "published answer"})]
                with (
                    patch("agents.sucher.inputs.os.fsync", side_effect=fail_directory_sync),
                    self.assertRaisesRegex(OSError, "after publication"),
                ):
                    if operation == "submit":
                        manager.submit_rows(batch["batch_id"], raw_rows)
                    else:
                        manager.finish_batch(batch["batch_id"], "Worker stopped")
                records = self.checkpoints(manager)
                self.assertEqual(len(records), 2)
                state = manager.summary()
                self.assertEqual(state["submitted_rows"], before["submitted_rows"])
                self.assertEqual(state["pending"], before["pending"])
                self.assertEqual(state["status"], "partial")
                self.assertIn("in-memory state", state["note"])
                error = state["checkpoint_error"]
                self.assertIn("published", error["message"])
                self.assertIn("new workspace", error["message"])
                path = manager.workspace / error["checkpoint_file"]
                published = json.loads(path.read_text())
                if operation == "submit":
                    self.assertEqual(published["raw_rows"], raw_rows)
                    self.assertEqual(published["rows"][0]["result"], {"answer": "published answer"})
                else:
                    self.assertEqual([row["row_id"] for row in published["rows"]], batch["row_ids"][1:])
                    self.assertTrue(all(row["review_origin"] == "host" for row in published["rows"]))
                saved = path.read_bytes()
                for attempt in [
                    partial(manager.submit_rows, batch["batch_id"], [self.submission(batch["row_ids"][1], "failed")]),
                    partial(manager.submit_rows, batch["batch_id"], [self.submission(batch["row_ids"][2])]),
                    partial(manager.finish_batch, batch["batch_id"], "A conflicting host reason"),
                    partial(manager.set_active_batch, batch["batch_id"]),
                    manager.write_reports,
                ]:
                    with self.assertRaisesRegex(RuntimeError, "blocked.*new workspace"):
                        attempt()
                self.assertEqual(self.checkpoints(manager), records)
                self.assertEqual(path.read_bytes(), saved)
                self.assertEqual(first_path.read_bytes(), first_bytes)
                self.assertEqual(list(path.parent.glob("*.tmp")), [])
                self.assertFalse((manager.workspace / "input-row-results.jsonl").exists())
                self.assertEqual(manager.manifest(), manifest)
                self.assertEqual(manager.read_batch(batch["batch_id"])["total_rows"], 3)
                # Returned diagnostics must not provide a way to unpoison state.
                state["checkpoint_error"].clear()
                with self.assertRaises(RuntimeError):
                    manager.submit_rows(batch["batch_id"], [])

    def test_link_that_publishes_then_raises_also_blocks_retry(self):
        manager, _, batches = self.staged()
        batch = batches[0]
        manager.set_active_batch(batch["batch_id"])
        real_link = os.link

        def interrupted_link(source, destination):
            real_link(source, destination)
            raise KeyboardInterrupt("interrupted just after link")

        with (
            patch("agents.sucher.inputs.os.link", side_effect=interrupted_link),
            self.assertRaises(KeyboardInterrupt),
        ):
            manager.submit_rows(batch["batch_id"], [self.submission(batch["row_ids"][0])])
        self.assertEqual(len(self.checkpoints(manager)), 1)
        self.assertIn("checkpoint_error", manager.summary())
        with self.assertRaisesRegex(RuntimeError, "blocked"):
            manager.submit_rows(batch["batch_id"], [self.submission(batch["row_ids"][0], "failed")])
        self.assertEqual(len(self.checkpoints(manager)), 1)

    def test_checkpoint_collision_never_overwrites_or_accepts_new_rows(self):
        manager, _, batches = self.staged()
        batch = batches[0]
        manager.set_active_batch(batch["batch_id"])
        with patch("agents.sucher.inputs.uuid4", return_value=SimpleNamespace(hex="fixed")):
            receipt = manager.submit_rows(batch["batch_id"], [self.submission(batch["row_ids"][0])])
            path = self.workspace / receipt["checkpoint_file"]
            saved = path.read_bytes()
            before = manager.summary()
            with self.assertRaises(FileExistsError):
                manager.submit_rows(batch["batch_id"], [self.submission(batch["row_ids"][1])])
            self.assertEqual(manager.summary(), before)
            self.assertEqual(path.read_bytes(), saved)
        self.assertEqual(len(self.checkpoints(manager)), 1)
        self.assertEqual(list(path.parent.glob("*.tmp")), [])
        manager.submit_rows(batch["batch_id"], [self.submission(batch["row_ids"][1])])
        self.assertEqual(manager.summary()["status"], "complete")

    def test_checkpoint_directory_symlink_is_rejected_without_state_change(self):
        manager, _, batches = self.staged()
        batch = batches[0]
        manager.set_active_batch(batch["batch_id"])
        directory = self.workspace / "inputs" / "row-submissions"
        directory.rmdir()
        outside = self.root / "outside-submissions"
        outside.mkdir()
        directory.symlink_to(outside, target_is_directory=True)
        before = manager.summary()
        with self.assertRaises(ValueError):
            manager.submit_rows(batch["batch_id"], [self.submission(batch["row_ids"][0])])
        self.assertEqual(manager.summary(), before)
        self.assertEqual(list(outside.iterdir()), [])

    def test_returned_acceptance_survives_process_kill_without_final_report(self):
        source = self.source()
        raw = source.read_bytes()
        script = """
import os
import signal
import sys
from pathlib import Path
from agents.sucher.inputs import TabularInputs
manager = TabularInputs(Path(sys.argv[1]))
manager.stage([Path(sys.argv[2])])
batch = next(manager.iter_batches())
manager.set_active_batch(batch['batch_id'])
manager.submit_rows(batch['batch_id'], [{
    'row_id': batch['row_ids'][0], 'status': 'completed',
    'result': {'answer': 'survives forced termination', 'original_id': '001'},
}])
os.kill(os.getpid(), signal.SIGKILL)
"""
        process = subprocess.run(
            [sys.executable, "-c", script, str(self.workspace), str(source)],
            capture_output=True, text=True, timeout=15, check=False,
        )
        self.assertEqual(process.returncode, -signal.SIGKILL, process.stderr)
        records = self.checkpoints(TabularInputs(self.workspace))
        self.assertEqual(len(records), 1)
        row = records[0]["rows"][0]
        self.assertEqual(row["result"]["answer"], "survives forced termination")
        self.assertEqual(row["review_origin"], "model")
        self.assertEqual(records[0]["raw_rows"][0]["result"], row["result"])
        manifest = json.loads((self.workspace / "inputs" / "manifest.json").read_text())
        self.assertEqual((self.workspace / manifest["inputs"][0]["original_path"]).read_bytes(), raw)
        self.assertEqual(source.read_bytes(), raw)
        self.assertFalse((self.workspace / "input-row-results.jsonl").exists())

    def test_missing_excel_dependencies_are_actionable_and_leave_no_staging(self):
        original_import = builtins.__import__
        for index, (suffix, blocked, package) in enumerate([
            ("xlsx", "openpyxl", "openpyxl>=3.1.5,<4"),
            ("xlsx", "defusedxml", "defusedxml"),
            ("xls", "xlrd", "xlrd>=2.0.2,<3"),
        ]):
            with self.subTest(blocked=blocked):
                def missing(name, *args, _blocked=blocked, **kwargs):
                    if name.split(".")[0] == _blocked:
                        raise ModuleNotFoundError(f"No module named {_blocked}", name=_blocked)
                    return original_import(name, *args, **kwargs)

                source = self.source(f"missing-{index}.{suffix}", "unchanged source")
                manager = TabularInputs(self.root / f"missing-dependency-{index}")
                with (
                    patch("builtins.__import__", side_effect=missing),
                    self.assertRaises(ValueError) as caught,
                ):
                    manager.stage([source])
                message = str(caught.exception)
                self.assertIn(f".{suffix}", message)
                self.assertIn("Install", message)
                self.assertIn(package, message)
                self.assertIn("active Python environment", message)
                self.assertFalse((manager.workspace / "inputs").exists())
                self.assertEqual(source.read_text(), "unchanged source")

    def test_nonexcel_staging_never_imports_optional_dependencies(self):
        original_import = builtins.__import__

        def without_excel(name, *args, **kwargs):
            if name.split(".")[0] in {"openpyxl", "xlrd", "defusedxml"}:
                raise AssertionError(f"Unexpected optional import: {name}")
            return original_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=without_excel):
            manager, _, _ = self.staged()
            self.assertEqual(len(self.report_rows(manager)), 2)

    def test_legacy_xls_adapter_is_lazy_reads_all_sheets_and_converts_types(self):
        def sheet(name, rows):
            return SimpleNamespace(name=name, nrows=len(rows), row=lambda index: rows[index])

        def cell(value, kind=1):
            return SimpleNamespace(value=value, ctype=kind)

        sheets = [
            sheet("A / unsafe", [
                [cell("id"), cell("date"), cell("flag")],
                [cell("001"), cell(4, 3), cell(1, 4)],
                [cell(""), cell("", 0), cell("", 0)],
            ]),
            sheet("empty", []),
            sheet("errors", [
                [cell("id"), cell("error"), cell("number")],
                [cell("division"), cell(7, 5), cell(7, 2)],
                [cell("null"), cell(0, 5), cell(0, 2)],
                [cell("unknown"), cell(255, 5), cell(255, 2)],
            ]),
        ]
        released = []
        workbook = SimpleNamespace(
            datemode=0, sheets=lambda: sheets, release_resources=lambda: released.append(True)
        )
        fake = SimpleNamespace(
            XL_CELL_DATE=3, XL_CELL_BOOLEAN=4, XL_CELL_EMPTY=0, XL_CELL_BLANK=6, XL_CELL_ERROR=5,
            error_text_from_code={0: "#NULL!", 7: "#DIV/0!"},
            open_workbook=lambda *args, **kwargs: workbook,
            xldate_as_datetime=lambda value, datemode: datetime(2026, 1, 2),
        )
        manager = TabularInputs(self.workspace, batch_size=1)
        with patch.dict("sys.modules", {"xlrd": fake}):
            manifest = manager.stage([self.source("old.xls", "not parsed by the stub")])
        self.assertEqual(released, [True])
        self.assertEqual(len(manifest["inputs"][0]["sheets"]), 3)
        self.assertEqual(manifest["total_rows"], 5)
        rows = self.report_rows(manager)
        self.assertEqual(rows[0]["values"], {"id": "001", "date": "2026-01-02T00:00:00", "flag": True})
        self.assertEqual(rows[1]["values"], {"id": "", "date": None, "flag": None})
        self.assertEqual(rows[0]["sheet"], "A / unsafe")
        self.assertEqual(rows[2]["values"], {
            "id": "division", "error": {"excel_error": "#DIV/0!", "code": 7}, "number": 7,
        })
        self.assertEqual(rows[3]["values"], {
            "id": "null", "error": {"excel_error": "#NULL!", "code": 0}, "number": 0,
        })
        self.assertEqual(rows[4]["values"], {
            "id": "unknown", "error": {"excel_error": "Unknown Excel error code 255", "code": 255}, "number": 255,
        })
        error_batch = list(manager.iter_batches())[2]
        self.assertEqual(manager.read_batch(error_batch["batch_id"])["rows"][0]["values"], rows[2]["values"])
        self.assertTrue(all((self.workspace / batch["rows_path"]).is_relative_to(self.workspace) for batch in manager.iter_batches()))
        self.assertTrue(any("cached" in warning["message"] for warning in manifest["warnings"]))


@unittest.skipUnless(EXCEL_AVAILABLE, "openpyxl and defusedxml are optional until installed")
class ExcelInputTests(InputTestCase):
    def workbook(self, name="book.xlsx"):
        from openpyxl import Workbook

        path = self.root / name
        workbook = Workbook()
        return path, workbook

    def test_xlsx_all_sheets_formulas_dates_booleans_blanks_and_unsafe_names(self):
        path, workbook = self.workbook()
        first = workbook.worksheets[0]
        first.title = "a .. ' space"
        first.append(["id", "date", "flag", "formula"])
        first.append(["001", datetime(2026, 4, 5, 6, 7), True, "=SUM(1,2)"])
        first.append([None, None, None, None])
        first.append(["003", None, False, '=HYPERLINK("https://example.test", "no fetch")'])
        second = workbook.create_sheet("hidden sheet")
        second.sheet_state = "hidden"
        second.append(["id"])
        second.append(["other"])
        workbook.create_sheet("empty")
        workbook.create_sheet("header only").append(["id"])
        workbook.save(path)
        workbook.close()
        manager = TabularInputs(self.workspace, batch_size=2)
        manifest = manager.stage([path])
        sheets = manifest["inputs"][0]["sheets"]
        self.assertEqual(len(sheets), 4)
        self.assertEqual([sheet["row_count"] for sheet in sheets], [3, 1, 0, 0])
        self.assertEqual(sheets[0]["blank_rows"], 1)
        self.assertEqual(len(list(manager.iter_batches())), 3)
        rows = self.report_rows(manager)
        self.assertEqual(rows[0]["values"], {"id": "001", "date": "2026-04-05T06:07:00", "flag": True, "formula": "=SUM(1,2)"})
        self.assertEqual(rows[1]["source_row"], 3)
        self.assertEqual(rows[1]["values"], dict.fromkeys(["id", "date", "flag", "formula"]))
        self.assertFalse(rows[2]["values"]["flag"])
        self.assertTrue(rows[2]["values"]["formula"].startswith("=HYPERLINK"))
        self.assertEqual(rows[3]["sheet"], "hidden sheet")
        self.assertTrue(all((self.workspace / sheet["rows_path"]).is_relative_to(self.workspace) for sheet in sheets))
        self.assertTrue(any("cached formula results" in warning["message"] for warning in manifest["warnings"]))

    def test_real_xlsx_array_formulas_preserve_expression_and_range(self):
        from openpyxl import load_workbook
        from openpyxl.worksheet.formula import ArrayFormula

        path, workbook = self.workbook("array.xlsx")
        sheet = workbook.worksheets[0]
        sheet.append(["id", "formula"])
        sheet.append(["001", ArrayFormula(ref="B2:B3", text="=ROW(A1:A2)")])
        sheet.append(["002", None])
        workbook.save(path)
        workbook.close()
        raw = path.read_bytes()
        loaded = load_workbook(path, read_only=True, data_only=False)
        try:
            self.assertIsInstance(loaded.worksheets[0]["B2"].value, ArrayFormula)
        finally:
            loaded.close()
        manager = TabularInputs(self.workspace)
        manifest = manager.stage([path])
        batch = next(manager.iter_batches())
        expected = {
            "excel_formula_type": "array", "expression": "=ROW(A1:A2)",
            "metadata": {"ref": "B2:B3"},
        }
        rows = manager.read_batch(batch["batch_id"])["rows"]
        self.assertEqual(rows[0]["values"], {"id": "001", "formula": expected})
        self.assertIsNone(rows[1]["values"]["formula"])
        self.assertEqual(self.report_rows(manager)[0]["values"]["formula"], expected)
        self.assertTrue(any("not evaluated" in warning["message"] for warning in manifest["warnings"]))
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual((self.workspace / manifest["inputs"][0]["original_path"]).read_bytes(), raw)

    def test_real_xlsx_data_table_formulas_preserve_all_metadata_without_execution(self):
        from openpyxl import load_workbook
        from openpyxl.worksheet.formula import DataTableFormula

        path, workbook = self.workbook("data-table.xlsx")
        sheet = workbook.worksheets[0]
        sheet.append(["id", "formula", "other"])
        sheet.append(["001", DataTableFormula(
            ref="B2:C3", ca=True, dt2D=True, dtr=True, r1="A1", r2="A2", del1=True, del2=True,
        ), 7])
        sheet.append(["002", None, 0])
        sheet.append(["003", DataTableFormula(ref="B4:C5", r1="A3"), 8])
        sheet.append(["004", None, 0])
        workbook.save(path)
        workbook.close()
        raw = path.read_bytes()
        loaded = load_workbook(path, read_only=True, data_only=False)
        try:
            self.assertIsInstance(loaded.worksheets[0]["B2"].value, DataTableFormula)
        finally:
            loaded.close()
        manager = TabularInputs(self.workspace, batch_size=2)
        manifest = manager.stage([path])
        batches = list(manager.iter_batches())
        expected = {
            "excel_formula_type": "dataTable", "expression": None,
            "metadata": {
                "ref": "B2:C3", "ca": "1", "dt2D": "1", "dtr": "1", "r1": "A1",
                "r2": "A2", "del1": "1", "del2": "1",
            },
        }
        defaults = {
            "excel_formula_type": "dataTable", "expression": None,
            "metadata": {
                "ref": "B4:C5", "ca": False, "dt2D": False, "dtr": False,
                "r1": "A3", "r2": None, "del1": False, "del2": False,
            },
        }
        first = manager.read_batch(batches[0]["batch_id"])["rows"][0]
        self.assertEqual(first["values"], {"id": "001", "formula": expected, "other": 7})
        second = manager.read_batch(batches[1]["batch_id"])["rows"][0]
        self.assertEqual(second["values"]["formula"], defaults)
        report = self.report_rows(manager)
        self.assertEqual(report[0]["values"]["formula"], expected)
        self.assertEqual(report[2]["values"]["formula"], defaults)
        self.assertTrue(all(row["status"] == "pending" for row in report))
        self.assertEqual(manifest["total_rows"], 4)
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual((self.workspace / manifest["inputs"][0]["original_path"]).read_bytes(), raw)

    def test_xlsx_duplicate_empty_headers_and_data_beyond_header_rejected(self):
        for index, (header, row) in enumerate([
            (["id", "id"], [1, 2]), (["id", None, "value"], [1, 2, 3]),
            (["id"], [1, 2]), ([None], [1]), (["id", ""], [1]),
        ]):
            with self.subTest(header=header, row=row):
                path, workbook = self.workbook(f"bad-{index}.xlsx")
                workbook.worksheets[0].append(header)
                workbook.worksheets[0].append(row)
                workbook.save(path)
                workbook.close()
                manager = TabularInputs(self.root / f"bad-workspace-{index}")
                with self.assertRaises(ValueError):
                    manager.stage([path])
                self.assertFalse((manager.workspace / "inputs").exists())

    def test_xlsx_does_not_truncate_rows_from_incorrect_dimensions(self):
        path, workbook = self.workbook()
        workbook.worksheets[0].append(["id"])
        for value in range(37):
            workbook.worksheets[0].append([value])
        workbook.save(path)
        workbook.close()
        modified = self.root / "incorrect.xlsx"
        with ZipFile(path) as reader, ZipFile(modified, "w", ZIP_DEFLATED) as writer:
            for member in reader.infolist():
                content = reader.read(member)
                if member.filename == "xl/worksheets/sheet1.xml":
                    content = content.replace(b'dimension ref="A1:A38"', b'dimension ref="A1:A1"')
                writer.writestr(member, content)
        manager = TabularInputs(self.workspace)
        manager.stage([modified])
        self.assertEqual(manager.summary()["total_rows"], 37)
        self.assertEqual(len(self.report_rows(manager)), 37)

    def test_mislabeled_xlsx_format_error_is_actionable(self):
        source = self.source("text.xlsx", "id,value\n1,not an Excel workbook\n")
        manager = TabularInputs(self.workspace)
        with self.assertRaisesRegex(ValueError, "Cannot read .xlsx.*valid, unencrypted.*Excel .xlsx"):
            manager.stage([source])
        self.assertFalse((manager.workspace / "inputs").exists())
        self.assertEqual(source.read_text(), "id,value\n1,not an Excel workbook\n")

    def test_xlsx_xml_entities_are_rejected_before_staging(self):
        path, workbook = self.workbook()
        workbook.worksheets[0].append(["id"])
        workbook.save(path)
        workbook.close()
        malicious = self.root / "entities.xlsx"
        with ZipFile(path) as reader, ZipFile(malicious, "w", ZIP_DEFLATED) as writer:
            for member in reader.infolist():
                content = reader.read(member)
                if member.filename == "xl/worksheets/sheet1.xml":
                    content = b'<!DOCTYPE worksheet [<!ENTITY x "unsafe">]>' + content
                writer.writestr(member, content)
        from defusedxml.common import DefusedXmlException

        with self.assertRaises(DefusedXmlException):
            TabularInputs(self.workspace).stage([malicious])
        self.assertFalse((self.workspace / "inputs").exists())


if __name__ == "__main__":
    unittest.main()
