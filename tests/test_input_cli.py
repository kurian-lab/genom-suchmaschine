"""Offline CLI attachment wiring and real input-tool dispatch contracts."""

import csv
import hashlib
import json
from contextlib import chdir
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from click.testing import CliRunner
from openpyxl import Workbook

from agents.sucher.inputs import TabularInputs
from agents.sucher.tools import TOOLS, ToolRuntime
from main import main


class InputCLITests(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner()
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.enterContext(chdir(temporary.name))
        self.root = Path.cwd()
        self.config = SimpleNamespace(model="offline-input-model")
        self.get_config = self.enterContext(patch("main.get_config_llm", return_value=self.config))
        self.agent = Mock(partial_reason=None)
        self.agent.run = AsyncMock(return_value="Offline input report")
        self.constructor = self.enterContext(patch("main.Sucher", side_effect=self.make_agent))

    def make_agent(self, config, **options):
        self.assertIs(config, self.config)
        self.agent.runtime = options.get("runtime", SimpleNamespace(workspace=self.root / "unused"))
        return self.agent

    def source(self, name="table.csv", text="id,value\n001,first\n002,second\n"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        return path

    def invoke(self, prompt, *options, **kwargs):
        self.get_config.reset_mock()
        self.constructor.reset_mock()
        self.agent.run.reset_mock()
        return self.runner.invoke(main, ["--prompt", prompt, *options], **kwargs)

    def assert_success(self, result, task):
        self.assertEqual(result.exit_code, 0, repr(result.exception) + "\n" + result.output)
        self.get_config.assert_called_once_with()
        self.constructor.assert_called_once()
        self.agent.run.assert_awaited_once_with(task)
        self.assertEqual(result.stdout, "Offline input report\n")

    def staged(self):
        runtime = self.constructor.call_args.kwargs["runtime"]
        self.assertIsInstance(runtime, ToolRuntime)
        self.assertIsInstance(runtime.inputs, TabularInputs)
        self.assertEqual(runtime.inputs.workspace, runtime.workspace)
        self.assertTrue(runtime.workspace.is_relative_to(self.root))
        manifest = runtime.inputs.manifest()
        self.assertEqual(
            json.loads((runtime.workspace / "inputs" / "manifest.json").read_text(encoding="utf-8")),
            manifest,
        )
        return runtime.inputs, manifest

    def all_rows(self, manager):
        return [row for batch in manager.iter_batches()
                for row in manager.read_batch(batch["batch_id"], limit=batch["row_count"])["rows"]]

    def assert_rejected_before_config(self, result, exit_code, message):
        self.assertEqual(result.exit_code, exit_code, result.output)
        self.assertEqual(result.stdout, "")
        self.assertIn(message, result.stderr)
        self.get_config.assert_not_called()
        self.constructor.assert_not_called()
        self.agent.run.assert_not_awaited()

    def test_explicit_csv_preserves_task_sources_and_stages_before_credentials(self):
        source = self.source(text='id,value\r\n001,"first, quoted"\r\n002,second\r\n')
        original = source.read_bytes()
        task = "Check every row for matching assays; do not change the supplied identifiers."
        events = []
        real_stage = TabularInputs.stage

        def stage(manager, paths):
            self.get_config.assert_not_called()
            self.constructor.assert_not_called()
            manifest = real_stage(manager, paths)
            self.assertTrue((manager.workspace / "inputs" / "manifest.json").is_file())
            events.append("staged")
            return manifest

        def configure():
            self.assertEqual(events, ["staged"])
            events.append("credentials")
            return self.config

        self.get_config.side_effect = configure
        with patch.object(TabularInputs, "stage", autospec=True, side_effect=stage) as staging:
            result = self.invoke(task, "--input", str(source))
        self.assert_success(result, task)
        staging.assert_called_once()
        self.assertEqual(events, ["staged", "credentials"])
        manager, manifest = self.staged()
        self.assertEqual(manifest["batch_size"], 25)
        self.assertEqual(manifest["total_rows"], 2)
        entry, = manifest["inputs"]
        self.assertEqual(entry["source_path"], str(source))
        self.assertEqual(entry["sha256"], hashlib.sha256(original).hexdigest())
        self.assertEqual(entry["size_bytes"], len(original))
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual((manager.workspace / entry["original_path"]).read_bytes(), original)
        self.assertEqual(self.all_rows(manager)[0]["values"], {"id": "001", "value": "first, quoted"})
        self.assertNotIn("first, quoted", self.agent.run.call_args.args[0])
        self.assertIn("Staged 2 input rows from 1 file(s) in 1 batch(es)", result.stderr)
        self.assertNotIn("id,value", result.stdout)

    def test_literal_prompt_discovers_only_named_existing_table_and_keeps_task(self):
        source = self.source()
        self.source("unmentioned.csv")
        task = "Inspect table.csv for paired assays; retain all rows."
        result = self.invoke(task)
        self.assert_success(result, task)
        _, manifest = self.staged()
        self.assertEqual([entry["source_path"] for entry in manifest["inputs"]], [str(source)])

    def test_quoted_and_backticked_space_paths_are_discovered(self):
        source = self.source("data tables/matched samples.csv")
        for quote in ('"', "'", "`"):
            with self.subTest(quote=quote):
                task = f"Inspect {quote}data tables/matched samples.csv{quote}; retain every row."
                result = self.invoke(task)
                self.assert_success(result, task)
                _, manifest = self.staged()
                self.assertEqual([entry["source_path"] for entry in manifest["inputs"]], [str(source)])

    def test_prompt_file_discovers_relative_to_its_directory_not_cwd(self):
        source = self.source("requests/data/matched samples.csv", "id,value\n001,correct directory\n")
        self.source("data/matched samples.csv", "id,value\n999,wrong directory\n")
        task = "Prüfe `data/matched samples.csv` für übereinstimmende Gewebe.\nRetain all rows.\n"
        prompt_file = self.source("requests/task.txt", task)
        result = self.invoke(str(prompt_file.relative_to(self.root)))
        self.assert_success(result, task)
        manager, manifest = self.staged()
        self.assertEqual([entry["source_path"] for entry in manifest["inputs"]], [str(source)])
        self.assertEqual(self.all_rows(manager)[0]["values"]["value"], "correct directory")
        self.assertEqual(prompt_file.read_text(encoding="utf-8"), task)

    def test_repeated_mentions_are_deduplicated_in_first_mention_order(self):
        first = self.source("first.csv")
        second = self.source("second.tsv", "id\tvalue\n003\tthird\n")
        task = "Inspect second.tsv, first.csv and `./second.tsv`; compare first.csv."
        result = self.invoke(task)
        self.assert_success(result, task)
        _, manifest = self.staged()
        self.assertEqual([entry["source_path"] for entry in manifest["inputs"]], [str(second), str(first)])
        self.assertEqual(manifest["total_rows"], 3)

    def test_explicit_inputs_do_not_auto_attach_other_prompt_mentions(self):
        selected = self.source("selected.csv")
        self.source("mentioned.csv")
        task = "Compare the attachment with mentioned.csv if appropriate."
        result = self.invoke(task, "--input", str(selected))
        self.assert_success(result, task)
        _, manifest = self.staged()
        self.assertEqual([entry["source_path"] for entry in manifest["inputs"]], [str(selected)])

    def test_plain_text_and_utf8_prompt_file_keep_existing_behavior(self):
        self.source("unmentioned.csv")
        for from_file in (False, True):
            with self.subTest(from_file=from_file):
                task = "Prüfe Herzgewebe 🧬.\nKeep this task exactly as written.\n"
                prompt = str(self.source("task.txt", task)) if from_file else task
                with patch.object(TabularInputs, "stage") as staging:
                    result = self.invoke(prompt)
                self.assert_success(result, task)
                staging.assert_not_called()
                self.assertNotIn("runtime", self.constructor.call_args.kwargs)
                self.assertNotIn("Staged", result.stderr)
                self.assertFalse((self.root / "results").exists())

    def test_nonlocal_missing_or_glob_prompt_mentions_do_not_trigger_staging(self):
        self.source("remote.csv")
        task = "Use https://example.invalid/remote.csv, missing.csv or *.csv as search terms."
        with patch.object(TabularInputs, "stage") as staging:
            result = self.invoke(task)
        self.assert_success(result, task)
        staging.assert_not_called()
        self.assertNotIn("runtime", self.constructor.call_args.kwargs)

    def test_tsv_is_tab_delimited_and_preserves_embedded_tabs(self):
        source = self.source("samples.tsv", '\ufeffid\tnote\n001\t"tab\there, comma"\n002\tplain\n')
        original = source.read_bytes()
        task = "Inspect all tabular input rows."
        result = self.invoke(task, "--input", str(source))
        self.assert_success(result, task)
        manager, manifest = self.staged()
        sheet, = manifest["inputs"][0]["sheets"]
        self.assertEqual(sheet["columns"], ["id", "note"])
        self.assertEqual(sheet["row_count"], 2)
        self.assertIsNone(sheet["sheet"])
        self.assertEqual([row["values"] for row in self.all_rows(manager)], [
            {"id": "001", "note": "tab\there, comma"}, {"id": "002", "note": "plain"},
        ])
        self.assertEqual(source.read_bytes(), original)

    def test_xlsx_stages_all_real_workbook_sheets_and_preserves_types(self):
        source = self.root / "multi sheet.xlsx"
        workbook = Workbook()
        first = workbook.active
        first.title = "samples"
        first.append(["id", "date", "flag", "formula"])
        first.append(["001", datetime(2026, 4, 5, 6, 7), True, "=SUM(1,2)"])
        first.append(["002", None, False, None])
        hidden = workbook.create_sheet("hidden matches")
        hidden.sheet_state = "hidden"
        hidden.append(["id", "score"])
        hidden.append(["003", 7])
        workbook.create_sheet("empty")
        workbook.create_sheet("header only").append(["id"])
        try:
            workbook.save(source)
        finally:
            workbook.close()
        original = source.read_bytes()
        task = "Inspect every sheet, including hidden sheets."
        result = self.invoke(task, "--input", str(source), "--input-batch-size", "1")
        self.assert_success(result, task)
        manager, manifest = self.staged()
        self.assertEqual(manifest["total_rows"], 3)
        self.assertEqual(len(manifest["batches"]), 3)
        self.assertEqual([sheet["sheet"] for sheet in manifest["inputs"][0]["sheets"]],
                         ["samples", "hidden matches", "empty", "header only"])
        self.assertEqual([sheet["row_count"] for sheet in manifest["inputs"][0]["sheets"]], [2, 1, 0, 0])
        rows = self.all_rows(manager)
        self.assertEqual(rows[0]["values"], {
            "id": "001", "date": "2026-04-05T06:07:00", "flag": True, "formula": "=SUM(1,2)",
        })
        self.assertEqual(rows[1]["values"], {"id": "002", "date": None, "flag": False, "formula": None})
        self.assertEqual(rows[2]["sheet"], "hidden matches")
        self.assertEqual(rows[2]["values"], {"id": "003", "score": 7})
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual((manager.workspace / manifest["inputs"][0]["original_path"]).read_bytes(), original)

    def test_xls_cli_routes_through_stubbed_legacy_workbook_reader(self):
        import xlrd

        source = self.source("legacy.xls", "Legacy bytes are decoded by the reader stub.")
        records = [[SimpleNamespace(value=value, ctype=xlrd.XL_CELL_TEXT) for value in row]
                   for row in (("id", "value"), ("001", "legacy sample"))]
        sheet = SimpleNamespace(name="legacy sheet", nrows=2, row=Mock(side_effect=records))
        workbook = Mock(datemode=0)
        workbook.sheets.return_value = [sheet]
        task = "Inspect legacy table rows."
        with patch.object(xlrd, "open_workbook", return_value=workbook) as reader:
            result = self.invoke(task, "--input", str(source))
        self.assert_success(result, task)
        manager, manifest = self.staged()
        entry, = manifest["inputs"]
        reader.assert_called_once_with(str(manager.workspace / entry["original_path"]), on_demand=True)
        workbook.release_resources.assert_called_once_with()
        self.assertEqual(manifest["total_rows"], 1)
        self.assertEqual(self.all_rows(manager)[0]["sheet"], "legacy sheet")
        self.assertEqual(self.all_rows(manager)[0]["values"], {"id": "001", "value": "legacy sample"})

    def test_repeated_input_flags_stage_multiple_files_in_order(self):
        first = self.source("left/samples.csv")
        second = self.source("right/samples.csv", "id,value\n003,third\n")
        third = self.source("other.tsv", "id\tvalue\n004\tfourth\n")
        sources = [first, second, third]
        task = "Compare all attached files without dropping rows."
        result = self.invoke(task, *(argument for source in sources for argument in ("--input", str(source))))
        self.assert_success(result, task)
        manager, manifest = self.staged()
        self.assertEqual([entry["source_path"] for entry in manifest["inputs"]], list(map(str, sources)))
        self.assertEqual(manifest["total_rows"], 4)
        self.assertEqual([row["values"]["id"] for row in self.all_rows(manager)], ["001", "002", "003", "004"])
        self.assertEqual(len({entry["original_path"] for entry in manifest["inputs"]}), 3)
        for entry, source in zip(manifest["inputs"], sources, strict=True):
            self.assertEqual((manager.workspace / entry["original_path"]).read_bytes(), source.read_bytes())

    def test_batch_size_changes_partitions_not_total_rows_or_values(self):
        source = self.source(text="id,value\n" + "".join(f"{index:03d},CELL_{index:03d}\n" for index in range(53)))
        original = source.read_bytes()
        task = "Process the entire attachment."
        for size, counts in ((None, [25, 25, 3]), (7, [7] * 7 + [4]), (100, [53])):
            with self.subTest(batch_size=size):
                options = [] if size is None else ["--input-batch-size", str(size)]
                result = self.invoke(task, "--input", str(source), *options)
                self.assert_success(result, task)
                manager, manifest = self.staged()
                self.assertEqual(manifest["batch_size"], 25 if size is None else size)
                self.assertEqual(manifest["total_rows"], 53)
                self.assertEqual([batch["row_count"] for batch in manifest["batches"]], counts)
                rows = self.all_rows(manager)
                self.assertEqual([row["values"]["id"] for row in rows], [f"{index:03d}" for index in range(53)])
                self.assertEqual(len({row["row_id"] for row in rows}), 53)
                self.assertNotIn("CELL_", self.agent.run.call_args.args[0])
                self.assertEqual(source.read_bytes(), original)

    def test_invalid_batch_sizes_fail_before_staging_or_credentials(self):
        source = self.source()
        for size in ("0", "-1", "1.5", "not-a-number"):
            with self.subTest(size=size), patch.object(TabularInputs, "stage") as staging:
                result = self.invoke("Inspect input", "--input", str(source), "--input-batch-size", size)
                self.assert_rejected_before_config(result, 2, "--input-batch-size")
                staging.assert_not_called()

    def test_malformed_csv_fails_before_credentials_and_cleans_partial_staging(self):
        for text, message in (("id,value\n001\n", "Row width mismatch"),
                              ('id,value\n001,"unterminated\n', "Cannot decode or parse")):
            with self.subTest(text=text):
                source = self.source(text=text)
                original = source.read_bytes()
                result = self.invoke("Inspect input", "--input", str(source))
                self.assert_rejected_before_config(result, 1, "Cannot prepare attached table")
                self.assertIn(message, result.stderr)
                self.assertEqual(source.read_bytes(), original)
                self.assertEqual(list(self.root.rglob("manifest.json")), [])
                self.assertEqual(list((self.root / "results").glob("*/inputs")), [])

    def test_unsupported_format_fails_before_credentials(self):
        source = self.source("unsupported.json", '{"id": "001"}')
        result = self.invoke("Inspect input", "--input", str(source))
        self.assert_rejected_before_config(result, 1, "Not an existing supported local table")
        self.assertEqual(list(self.root.rglob("manifest.json")), [])

    def test_missing_input_or_directory_fails_before_staging_and_credentials(self):
        directory = self.root / "directory.csv"
        directory.mkdir()
        for source in (self.root / "missing.csv", directory):
            with self.subTest(source=source), patch.object(TabularInputs, "stage") as staging:
                result = self.invoke("Inspect input", "--input", str(source))
                self.assert_rejected_before_config(result, 2, "--input")
                staging.assert_not_called()

    def test_progress_conflict_is_rejected_before_staging_even_for_malformed_input(self):
        source = self.source(text='id,value\n001,"unterminated\n')
        for options in (("--quiet-progress", "--progress-interval", "30"),
                        ("--progress-interval", "15", "--quiet-progress")):
            with self.subTest(options=options), patch.object(TabularInputs, "stage") as staging:
                result = self.invoke("Inspect input", "--input", str(source), *options)
                self.assert_rejected_before_config(result, 2, "cannot be combined")
                staging.assert_not_called()
        self.assertFalse((self.root / "results").exists())

    def test_configured_progress_conflict_is_also_rejected_before_staging(self):
        source = self.source()
        with patch.object(TabularInputs, "stage") as staging:
            result = self.invoke("Inspect input", "--input", str(source), "--quiet-progress",
                                 default_map={"progress_interval": 15.0})
        self.assert_rejected_before_config(result, 2, "cannot be combined")
        staging.assert_not_called()

    def test_runtime_keeps_search_and_deadline_options_when_inputs_are_staged(self):
        source = self.source()
        task = "Inspect input"
        result = self.invoke(task, "--input", str(source), "--allow-partial-search",
                             "--skill-timeout", "2.5", "--timeout", "10", "--quiet-progress")
        self.assert_success(result, task)
        manager, _ = self.staged()
        options = self.constructor.call_args.kwargs
        self.assertIs(options["runtime"].inputs, manager)
        self.assertTrue(options["runtime"].allow_partial_search)
        self.assertEqual(options["runtime"].skill_timeout, 2.5)
        self.assertEqual(options["timeout"], 10.0)
        self.assertFalse(options["progress"])

    def test_direct_table_prompt_stages_instead_of_inlining_large_csv(self):
        payload = "UNIQUE_TABLE_CONTENT_" + "x" * 1024
        source = self.source("large table.csv", "id,value\n" + "".join(
            f"{index:04d},{payload}\n" for index in range(1100)
        ))
        original = source.read_bytes()
        self.assertGreater(len(original), 1024 * 1024)
        result = self.invoke(str(source))
        self.assertEqual(result.exit_code, 0, result.output)
        task = self.agent.run.call_args.args[0]
        self.assert_success(result, task)
        self.assertIn("Inspect the attached table", task)
        self.assertIn("no specific transformation was requested", task)
        self.assertLess(len(task), 1000)
        self.assertNotIn("UNIQUE_TABLE_CONTENT_", task)
        self.assertNotIn("id,value", task)
        manager, manifest = self.staged()
        self.assertEqual(manifest["total_rows"], 1100)
        rows = self.all_rows(manager)
        self.assertEqual([row["values"]["id"] for row in rows], [f"{index:04d}" for index in range(1100)])
        self.assertTrue(all(row["values"]["value"] == payload for row in rows))
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual((manager.workspace / manifest["inputs"][0]["original_path"]).read_bytes(), original)

    def test_direct_tsv_prompt_stages_with_generic_inspection_task(self):
        source = self.source("direct.tsv", "id\tvalue\n001\tDO_NOT_INLINE\n")
        result = self.invoke(str(source.relative_to(self.root)))
        self.assertEqual(result.exit_code, 0, result.output)
        task = self.agent.run.call_args.args[0]
        self.assert_success(result, task)
        self.assertIn("Inspect the attached table", task)
        self.assertNotIn("DO_NOT_INLINE", task)
        manager, manifest = self.staged()
        self.assertEqual(manifest["inputs"][0]["source_path"], str(source))
        self.assertEqual(self.all_rows(manager)[0]["values"], {"id": "001", "value": "DO_NOT_INLINE"})


class InputToolDispatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = ToolRuntime(workspace=self.root / "workspace")
        self.source = self.root / "table.csv"
        self.source.write_bytes(b"id,value\n001,first\n002,second\n003,third\n")
        self.original = self.source.read_bytes()
        self.manager = TabularInputs(self.runtime.workspace, batch_size=2)
        self.manifest = self.manager.stage([self.source])
        self.runtime.inputs = self.manager
        self.first, self.second = self.manifest["batches"]

    async def execute(self, name, **arguments):
        return json.loads(await self.runtime.execute(name, json.dumps(arguments)))

    def submission(self, row_id, **changes):
        return {"row_id": row_id, "status": "completed", "result": {"answer": "reviewed"}, **changes}

    def snapshot(self):
        # execute always appends its audit log, even when a submission is rejected.
        return {path.relative_to(self.runtime.workspace).as_posix(): path.read_bytes()
                for path in self.runtime.workspace.rglob("*") if path.is_file() and path.name != "tools.jsonl"}

    async def assert_invalid_submission_is_atomic(self, rows, message):
        before = self.snapshot()
        summary = self.manager.summary()
        pending = self.manager.pending_rows(self.first["batch_id"])
        with patch.object(self.manager, "_checkpoint", wraps=self.manager._checkpoint) as checkpoint:
            result = await self.execute("submit_input_rows", batch_id=self.first["batch_id"], rows=rows)
        self.assertFalse(result["ok"], result)
        self.assertIn(message, result["error"])
        checkpoint.assert_not_called()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.manager.summary(), summary)
        self.assertEqual(self.manager.pending_rows(self.first["batch_id"]), pending)
        self.assertEqual(self.source.read_bytes(), self.original)

    async def test_real_tools_list_paginate_submit_and_checkpoint_without_replacing_inputs(self):
        listing = await self.execute("list_inputs")
        self.assertTrue(listing["ok"], listing)
        self.assertEqual(listing["manifest"]["total_rows"], 3)
        self.assertEqual(listing["summary"]["pending"], 3)
        self.assertNotIn("source_path", listing["manifest"]["inputs"][0])
        self.assertEqual(self.manager.manifest()["inputs"][0]["source_path"], str(self.source))
        first_page = await self.execute("read_input_batch", batch_id=self.first["batch_id"], limit=1)
        self.assertTrue(first_page["ok"], first_page)
        self.assertEqual(first_page["rows"][0]["values"], {"id": "001", "value": "first"})
        self.assertEqual(first_page["total_rows"], 2)
        self.assertEqual(first_page["next_offset"], 1)
        second_page = await self.execute("read_input_batch", batch_id=self.first["batch_id"],
                                         offset=first_page["next_offset"], limit=1)
        self.assertTrue(second_page["ok"], second_page)
        self.assertEqual(second_page["rows"][0]["values"]["id"], "002")
        self.assertIsNone(second_page["next_offset"])
        evidence = self.runtime.workspace / "evidence.txt"
        evidence.write_text("Offline cached evidence", encoding="utf-8")
        self.manager.set_active_batch(self.first["batch_id"])
        rows = [self.submission(first_page["rows"][0]["row_id"], evidence_files=["evidence.txt"]),
                self.submission(second_page["rows"][0]["row_id"], status="unresolved", result={"reason": "unknown"})]
        accepted = await self.execute("submit_input_rows", batch_id=self.first["batch_id"], rows=rows)
        self.assertTrue(accepted["ok"], accepted)
        self.assertEqual(accepted["submitted_rows"], 2)
        self.assertEqual(accepted["pending_rows"], [])
        checkpoint = json.loads((self.runtime.workspace / accepted["checkpoint_file"]).read_text(encoding="utf-8"))
        self.assertEqual(checkpoint["raw_rows"], rows)
        self.assertEqual([row["row_id"] for row in checkpoint["rows"]], self.first["row_ids"])
        listing = await self.execute("list_inputs")
        self.assertEqual(listing["summary"]["submitted_rows"], 2)
        self.assertEqual(listing["summary"]["completed"], 1)
        self.assertEqual(listing["summary"]["unresolved"], 1)
        self.assertEqual(listing["summary"]["pending"], 1)
        self.assertFalse(listing["summary"]["all_rows_accounted"])
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertEqual((self.runtime.workspace / self.manifest["inputs"][0]["original_path"]).read_bytes(), self.original)
        self.assertEqual(self.manager.read_batch(self.first["batch_id"])["rows"],
                         first_page["rows"] + second_page["rows"])

    def defer_large_row(self, value):
        source = self.root / "oversized.csv"
        with source.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["id", "value"])
            writer.writerow(["001", value])
        self.runtime = ToolRuntime(workspace=self.root / "oversized-workspace")
        self.manager = TabularInputs(self.runtime.workspace)
        manifest = self.manager.stage([source])
        self.runtime.inputs = self.manager
        batch = manifest["batches"][0]
        row = self.manager.read_batch(batch["batch_id"])["rows"][0]
        (self.runtime.workspace / "deferred.json").write_text(json.dumps(row), encoding="utf-8")
        self.manager.set_active_batch(batch["batch_id"])
        self.runtime.record_input_delivery(batch["batch_id"], delivered_row_ids=[], deferred_rows=[{
            "row_id": row["row_id"], "full_row_file": "deferred.json",
        }])
        return batch, row

    async def test_oversized_row_cannot_complete_until_all_text_ranges_were_delivered(self):
        batch, row = self.defer_large_row("x" * 25_000)
        async def submit():
            return await self.execute("submit_input_rows", batch_id=batch["batch_id"],
                                      rows=[self.submission(row["row_id"])])
        self.assertFalse((await submit())["ok"])
        for offset in (0, 20_000):
            result = await self.execute("read_result", path="deferred.json", format="text", offset=offset)
            self.assertTrue(result["ok"])
            self.assertFalse(result.get("truncated"))
        self.assertFalse((await submit())["ok"])
        self.assertEqual(self.runtime.input_summary()["deferred_unread_rows"], 1)
        await self.execute("read_result", path="deferred.json", format="text", offset=10_000)
        self.assertEqual(self.runtime.input_summary()["deferred_unread_rows"], 0)
        self.assertTrue((await submit())["ok"])

    async def test_truncated_views_are_not_full_delivery_and_smaller_text_pages_work(self):
        batch, row = self.defer_large_row('"' * 25_000)
        result = await self.execute("read_result", path="deferred.json", format="json", limit=1)
        self.assertTrue(result.get("truncated"))
        self.assertEqual(self.runtime.input_summary()["deferred_unread_rows"], 1)
        offset = 0
        while offset is not None:
            result = await self.execute("read_result", path="deferred.json", format="text",
                                         offset=offset, characters=1000)
            self.assertTrue(result["ok"])
            self.assertFalse(result.get("truncated"))
            offset = result["next_offset"]
        self.assertEqual(self.runtime.input_summary()["deferred_unread_rows"], 0)
        accepted = await self.execute("submit_input_rows", batch_id=batch["batch_id"],
                                     rows=[self.submission(row["row_id"])])
        self.assertTrue(accepted["ok"], accepted)

    async def test_oversized_row_can_be_explicitly_unresolved_without_false_completion(self):
        batch, row = self.defer_large_row("x" * 25_000)
        result = await self.execute("submit_input_rows", batch_id=batch["batch_id"], rows=[
            self.submission(row["row_id"], status="unresolved", result={"reason": "Full input was not read"}),
        ])
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.manager.summary()["completed"], 0)
        self.assertEqual(self.manager.summary()["unresolved"], 1)
        self.assertEqual(self.manager.summary()["status"], "partial")
        self.assertEqual(self.runtime.input_summary()["deferred_unread_rows"], 1)

    async def test_missing_inputs_have_safe_listing_and_actionable_read_submit_errors(self):
        self.runtime.inputs = None
        result = await self.execute("list_inputs")
        self.assertEqual(result, {"ok": True, "inputs": [], "summary": {"status": "untracked"}})
        for name, arguments in (("read_input_batch", {"batch_id": "missing"}),
                                ("submit_input_rows", {"batch_id": "missing", "rows": []})):
            with self.subTest(tool=name):
                result = await self.execute(name, **arguments)
                self.assertFalse(result["ok"], result)
                self.assertIn("No tabular inputs", result["error"])

    def test_input_tools_publish_closed_argument_and_row_schemas(self):
        functions = {tool["function"]["name"]: tool["function"] for tool in TOOLS}
        for name in ("list_inputs", "read_input_batch", "submit_input_rows"):
            self.assertIn(name, functions)
            self.assertFalse(functions[name]["parameters"]["additionalProperties"])
        self.assertEqual(functions["list_inputs"]["parameters"]["properties"], {})
        read = functions["read_input_batch"]["parameters"]
        self.assertEqual(read["required"], ["batch_id"])
        self.assertEqual(read["properties"]["limit"], {"type": "integer", "minimum": 1, "maximum": 20})
        submit = functions["submit_input_rows"]["parameters"]
        self.assertEqual(set(submit["required"]), {"batch_id", "rows"})
        row = submit["properties"]["rows"]["items"]
        self.assertFalse(row["additionalProperties"])
        self.assertEqual(set(row["required"]), {"row_id", "status", "result"})
        self.assertEqual(set(row["properties"]["status"]["enum"]), {"completed", "unresolved", "failed"})
        self.assertTrue(row["properties"]["result"]["additionalProperties"])

    async def test_execute_rejects_missing_extra_and_wrongly_typed_arguments_before_dispatch(self):
        batch_id = self.first["batch_id"]
        cases = [
            ("list_inputs", {"unexpected": True}),
            ("read_input_batch", {}),
            ("read_input_batch", {"batch_id": batch_id, "extra": 1}),
            ("read_input_batch", {"batch_id": 1}),
            ("read_input_batch", {"batch_id": batch_id, "offset": -1}),
            ("read_input_batch", {"batch_id": batch_id, "offset": True}),
            ("read_input_batch", {"batch_id": batch_id, "limit": 0}),
            ("read_input_batch", {"batch_id": batch_id, "limit": 21}),
            ("submit_input_rows", {"batch_id": batch_id}),
            ("submit_input_rows", {"batch_id": batch_id, "rows": {}}),
            ("submit_input_rows", {"batch_id": batch_id, "rows": ["not an object"]}),
        ]
        before = self.snapshot()
        with patch.object(self.manager, "read_batch", wraps=self.manager.read_batch) as read, patch.object(
            self.manager, "submit_rows", wraps=self.manager.submit_rows
        ) as submit, patch.object(self.runtime, "list_inputs", wraps=self.runtime.list_inputs) as listing:
            for name, arguments in cases:
                with self.subTest(tool=name, arguments=arguments):
                    result = await self.execute(name, **arguments)
                    self.assertFalse(result["ok"], result)
                    self.assertTrue(result["error"])
            read.assert_not_called()
            submit.assert_not_called()
            listing.assert_not_called()
        self.assertEqual(self.snapshot(), before)

    async def test_execute_rejects_malformed_json_and_nonobject_arguments(self):
        for arguments in ("{broken", "[]", "null"):
            with self.subTest(arguments=arguments):
                result = json.loads(await self.runtime.execute("read_input_batch", arguments))
                self.assertFalse(result["ok"], result)
                self.assertTrue(result["error"])

    async def test_invalid_later_row_is_fully_validated_before_any_checkpoint_or_state_change(self):
        self.manager.set_active_batch(self.first["batch_id"])
        first, second = self.first["row_ids"]
        invalid_rows = [
            ({"row_id": second, "status": "completed"}, "rows[1].result is required"),
            (self.submission(second, values={"id": "replacement"}), "rows[1].values is not allowed"),
            (self.submission(second, status="verified"), "Unsupported rows[1].status"),
            (self.submission(second, result="not an object"), "rows[1].result must be of type object"),
            (self.submission(second, evidence_files=["missing.txt"]), "existing regular file"),
            (self.submission(second, result={"score": float("nan")}), "finite JSON-serializable"),
            (self.submission(first), "Duplicate row submission"),
        ]
        for invalid, message in invalid_rows:
            with self.subTest(invalid=invalid):
                await self.assert_invalid_submission_is_atomic([self.submission(first), invalid], message)
        valid = await self.execute("submit_input_rows", batch_id=self.first["batch_id"],
                                   rows=[self.submission(first), self.submission(second)])
        self.assertTrue(valid["ok"], valid)
        self.assertEqual(valid["submitted_rows"], 2)

    async def test_cross_batch_row_is_rejected_without_accepting_earlier_valid_row(self):
        self.manager.set_active_batch(self.first["batch_id"])
        await self.assert_invalid_submission_is_atomic([
            self.submission(self.first["row_ids"][0]), self.submission(self.second["row_ids"][0]),
        ], "cross-batch row ID")

    async def test_inactive_batch_and_unknown_batch_are_rejected(self):
        await self.assert_invalid_submission_is_atomic(
            [self.submission(self.first["row_ids"][0])], "active, unfinished batch")
        for name, arguments in (("read_input_batch", {"batch_id": "unknown"}),
                                ("submit_input_rows", {"batch_id": "unknown", "rows": []})):
            with self.subTest(tool=name):
                result = await self.execute(name, **arguments)
                self.assertFalse(result["ok"], result)
                self.assertIn("Unknown batch", result["error"])


if __name__ == "__main__":
    unittest.main()
