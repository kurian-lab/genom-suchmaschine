"""Offline tests of the research tool runtime and its trusted Python worker."""

import csv
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from agents.sucher import skill_worker
from agents.sucher.tools import PREVIEW_CHARS, ToolRuntime

EXPECTED_SCRIPTS = {
    "ena_database": [],
    "geo_database": ["scripts/search_geo_datasets.py", "scripts/search_geo_profiles.py",
                     "scripts/advanced_geo_search.py"],
    "literature_search_arxiv": ["scripts/search_arxiv.py"],
    "literature_search_biorxiv": ["scripts/search_by_dates.py", "scripts/search_by_doi.py"],
    "literature_search_europepmc": ["scripts/europepmc_api.py"],
    "ncbi_sequence_fetch": ["scripts/ncbi_fetch.py"],
    "ngdc_omix_database": ["scripts/omix.py"],
    "pubmed_database": ["scripts/pubmed_api.py"],
    "riboseq-rdp-database": ["scripts/rdp_query.py"],
    "seqout-database": ["scripts/seqout.py"],
}


class ToolRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.runtime = ToolRuntime(workspace=self.root / "workspace")

    def write_result(self, name: str, content: str) -> Path:
        path = self.runtime.workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    async def execute(self, name: str, **arguments) -> dict:
        return json.loads(await self.runtime.execute(name, json.dumps(arguments)))

    def fake_skill(self) -> Path:
        # Do not mutate bundled skills to exercise filesystem edge cases.
        self.runtime.skills_root = self.root / "skills"
        root = self.runtime.skills_root / "seqout-database"
        root.mkdir(parents=True)
        (root / "SKILL.md").write_text("Offline skill instructions", encoding="utf-8")
        return root

    async def test_catalog_lists_exact_ten_directory_names_and_scripts(self) -> None:
        result = await self.execute("list_skills")
        self.assertTrue(result.pop("ok"))
        self.assertEqual(set(result), set(EXPECTED_SCRIPTS))
        self.assertEqual(len(result), 10)
        for name, scripts in EXPECTED_SCRIPTS.items():
            with self.subTest(skill=name):
                self.assertEqual(result[name]["scripts"], scripts)
                self.assertTrue(result[name]["description"])
                self.assertIn(f"- {name}: {result[name]['description']}", self.runtime.catalog())
                loaded = self.runtime.read_skill(name)
                source = self.runtime.skills_root / name / "SKILL.md"
                self.assertEqual(loaded["text"], source.read_text(encoding="utf-8")[:10_000])
                self.assertIn(name, self.runtime.loaded)
        self.assertEqual(len(self.runtime.catalog().splitlines()), 10)

    async def test_rdp_metadata_help_does_not_require_external_executable(self) -> None:
        self.runtime.read_skill("riboseq-rdp-database")
        with patch.dict(os.environ, {"PATH": "/nonexistent"}):
            result = await self.execute("run_skill", skill="riboseq-rdp-database",
                                        script="scripts/rdp_query.py", args=["samples", "--help"])
        self.assertTrue(result["ok"], result)
        self.assertIn("ScientificName", result["stdout"])
        self.assertIn("Single-response row cap", result["stdout"])
        self.assertNotIn("--output", result["effective_args"])

    async def test_rdp_launcher_supplies_default_raw_output_path(self) -> None:
        self.runtime.skills_root = self.root / "skills"
        root = self.runtime.skills_root / "riboseq-rdp-database"
        (root / "scripts").mkdir(parents=True)
        (root / "SKILL.md").write_text("Offline metadata fixture")
        (root / "scripts/rdp_query.py").write_text(
            "import argparse\nfrom pathlib import Path\n"
            "p=argparse.ArgumentParser(); p.add_argument('action'); p.add_argument('--output'); a=p.parse_args()\n"
            "Path(a.output).write_text('[]')\n"
        )
        self.runtime.read_skill("riboseq-rdp-database")
        result = await self.execute("run_skill", skill="riboseq-rdp-database",
                                    script="scripts/rdp_query.py", args=["fields"])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["effective_args"], ["fields", "--output", "results/rdp_metadata.json"])
        self.assertTrue(any(path.endswith("results/rdp_metadata.json") for path in result["files"]))
        self.assertEqual(result["coverage"]["status"], "untracked")

    async def test_noncanonical_aliases_are_not_skill_ids(self) -> None:
        for alias in ("seqout_database", "riboseq_rdp_database", "europepmc",
                      "europe-pmc", "seqout", "missing"):
            with self.subTest(alias=alias):
                result = await self.execute("read_skill", skill=alias)
                self.assertFalse(result["ok"])
                self.assertIn("Unsupported skill", result["error"])
        self.assertEqual(self.runtime.loaded, set())

    def test_read_skill_pages_and_only_instructions_unlock_execution(self) -> None:
        root = self.fake_skill()
        text = "a" * 10_000 + "second page"
        (root / "SKILL.md").write_text(text, encoding="utf-8")
        (root / "reference.md").write_text("reference", encoding="utf-8")
        self.assertEqual(self.runtime.read_skill("seqout-database", "reference.md")["text"], "reference")
        self.assertEqual(self.runtime.loaded, set())
        first = self.runtime.read_skill("seqout-database")
        self.assertEqual(first["text"], text[:10_000])
        self.assertEqual(first["next_offset"], 10_000)
        second = self.runtime.read_skill("seqout-database", offset=first["next_offset"])
        self.assertEqual(second["text"], "second page")
        self.assertIsNone(second["next_offset"])
        self.assertEqual(self.runtime.loaded, {"seqout-database"})

    def test_read_skill_rejects_traversal_absolute_paths_and_symlinks(self) -> None:
        root = self.fake_skill()
        outside = self.root / "outside.md"
        outside.write_text("outside", encoding="utf-8")
        (root / "external.md").symlink_to(outside)
        (root / "internal.md").symlink_to(root / "SKILL.md")
        (root / "linked").symlink_to(self.root, target_is_directory=True)
        (root / "unsupported.json").write_text("{}", encoding="utf-8")
        for path in ("../outside.md", str(outside), "external.md", "internal.md",
                     "linked/outside.md", "unsupported.json"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.runtime.read_skill("seqout-database", path)
        for offset in (-1, "0", 1.5):
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                self.runtime.read_skill("seqout-database", offset=offset)
        self.assertEqual(self.runtime.loaded, set())

    async def test_run_requires_loaded_instructions_and_enabled_script(self) -> None:
        with patch("agents.sucher.tools.asyncio.create_subprocess_exec", new_callable=AsyncMock) as spawn:
            result = await self.execute("run_skill", skill="seqout-database",
                                        script="scripts/seqout.py", args=["--help"])
            self.assertFalse(result["ok"])
            self.assertIn("SKILL.md", result["error"])
            self.runtime.read_skill("seqout-database")
            for script in ("seqout.py", "scripts/unknown.py", "../seqout.py", "/tmp/seqout.py"):
                with self.subTest(script=script):
                    result = await self.execute("run_skill", skill="seqout-database", script=script, args=[])
                    self.assertFalse(result["ok"])
                    self.assertIn("not enabled", result["error"])
            self.runtime.read_skill("ena_database")
            result = await self.execute("run_skill", skill="ena_database", script="scripts/ena.py", args=[])
            self.assertFalse(result["ok"])
            spawn.assert_not_awaited()

    async def test_run_rejects_invalid_arguments_before_spawning(self) -> None:
        self.runtime.read_skill("seqout-database")
        invalid = (None, "--help", {}, [1], ["bad\0arg"], ["x"] * 101,
                   ["x" * 20_001], ["--force"], ["--overwrite=true"],
                   ["--download"], ["--supplementary=yes"])
        with patch("agents.sucher.tools.asyncio.create_subprocess_exec", new_callable=AsyncMock) as spawn:
            for args in invalid:
                with self.subTest(args=repr(args)[:100]):
                    result = await self.execute("run_skill", skill="seqout-database",
                                                script="scripts/seqout.py", args=args)
                    self.assertFalse(result["ok"])
                    self.assertTrue(result["error"])
            spawn.assert_not_awaited()

    async def test_run_rejects_invalid_output_flags_and_positional_pubmed_output(self) -> None:
        self.runtime.read_skill("seqout-database")
        with patch("agents.sucher.tools.asyncio.create_subprocess_exec", new_callable=AsyncMock) as spawn:
            for flag in ("--output", "-o", "--dir", "--output-dir"):
                for value in ("/tmp/out.json", "../out.json", "results/../../out.json", "out.json", ""):
                    for args in ([flag, value], [f"{flag}={value}"]):
                        with self.subTest(args=args):
                            result = await self.execute("run_skill", skill="seqout-database",
                                                        script="scripts/seqout.py", args=args)
                            self.assertFalse(result["ok"])
                            self.assertIn("Output paths", result["error"])
                result = await self.execute("run_skill", skill="seqout-database",
                                            script="scripts/seqout.py", args=[flag])
                self.assertFalse(result["ok"])
                self.assertIn("Missing value", result["error"])
            self.runtime.read_skill("pubmed_database")
            for args in ([], ["results/out.json", "unknown_function"],
                         ["../out.json", "search_pubmed"]):
                result = await self.execute("run_skill", skill="pubmed_database",
                                            script="scripts/pubmed_api.py", args=args)
                self.assertFalse(result["ok"])
            spawn.assert_not_awaited()

    async def test_restricted_download_entrypoints_are_rejected(self) -> None:
        with patch("agents.sucher.tools.asyncio.create_subprocess_exec", new_callable=AsyncMock) as spawn:
            for skill, script, args in (
                ("ngdc_omix_database", "omix.py", []),
                ("ngdc_omix_database", "omix.py", ["download", "OMIX1"]),
                ("literature_search_europepmc", "europepmc_api.py", ["download_pdf", "PMC1"]),
            ):
                with self.subTest(skill=skill, args=args):
                    self.runtime.read_skill(skill)
                    result = await self.execute("run_skill", skill=skill, script=f"scripts/{script}", args=args)
                    self.assertFalse(result["ok"])
            spawn.assert_not_awaited()

    async def test_europepmc_rejects_url_like_identifiers(self) -> None:
        self.runtime.read_skill("literature_search_europepmc")
        with patch("agents.sucher.tools.asyncio.create_subprocess_exec", new_callable=AsyncMock) as spawn:
            for args in (
                ["get_fulltext", "//127.0.0.1:8000/probe", "--output", "results/out.txt"],
                ["get_citations", "//evil.example", "123", "--output", "results/out.json"],
                ["get_references", "MED", "//evil.example", "--output", "results/out.json"],
            ):
                result = await self.execute("run_skill", skill="literature_search_europepmc",
                                            script="scripts/europepmc_api.py", args=args)
                self.assertFalse(result["ok"])
            spawn.assert_not_awaited()

    async def test_subprocess_omits_model_credentials_and_inherited_dotenv(self) -> None:
        root = self.fake_skill()
        (root / "scripts").mkdir()
        (root / "scripts/seqout.py").write_text(
            "import json, os; print(json.dumps({key: os.getenv(key) for key in "
            "['OPENCODE_API_KEY', 'BRAVE_SEARCH_API_KEY', 'NCBI_API_KEY', 'PYTHON_DOTENV_DISABLED']}))",
            encoding="utf-8",
        )
        self.runtime.read_skill("seqout-database")
        with patch.dict(os.environ, {"OPENCODE_API_KEY": "model-secret", "BRAVE_SEARCH_API_KEY": "search-secret", "NCBI_API_KEY": "ncbi-secret"}):
            result = await self.runtime.run_skill("seqout-database", "scripts/seqout.py", [])
        self.assertTrue(result["ok"], result)
        captured = json.loads(result["stdout"])
        self.assertIsNone(captured["OPENCODE_API_KEY"])
        self.assertIsNone(captured["BRAVE_SEARCH_API_KEY"])
        self.assertEqual(captured["NCBI_API_KEY"], "[REDACTED]")
        self.assertEqual(captured["PYTHON_DOTENV_DISABLED"], "1")

    async def test_timeout_returns_partial_evidence_paths(self) -> None:
        import asyncio

        root = self.fake_skill()
        (root / "scripts").mkdir()
        (root / "scripts/seqout.py").write_text(
            "from pathlib import Path; import time; "
            "Path('results/partial.json').write_text('{\"partial\": true}'); "
            "print('started', flush=True); time.sleep(20)", encoding="utf-8",
        )
        self.runtime.read_skill("seqout-database")
        self.runtime.skill_timeout = 0.5
        result = await self.execute("run_skill", skill="seqout-database",
                                    script="scripts/seqout.py", args=[])
        self.assertFalse(result["ok"])
        self.assertTrue(result["timed_out"])
        self.assertIn("started", result["stdout"])
        self.assertTrue((self.runtime.workspace / result["stdout_file"]).is_file())
        partial = next(path for path in result["files"] if path.endswith("partial.json"))
        self.assertEqual(self.runtime.read_result(partial)["records"], [{"partial": True}])

    async def test_run_rejects_script_symlink_escape(self) -> None:
        root = self.fake_skill()
        outside = self.root / "outside.py"
        outside.write_text("raise AssertionError('must not execute')", encoding="utf-8")
        (root / "scripts").mkdir()
        (root / "scripts/seqout.py").symlink_to(outside)
        self.runtime.read_skill("seqout-database")
        with patch("agents.sucher.tools.asyncio.create_subprocess_exec", new_callable=AsyncMock) as spawn:
            result = await self.execute("run_skill", skill="seqout-database", script="scripts/seqout.py", args=[])
            self.assertFalse(result["ok"])
            self.assertIn("escapes skill directory", result["error"])
            spawn.assert_not_awaited()

    def test_output_path_accepts_results_and_rejects_symlink_escape(self) -> None:
        cwd = self.root / "call"
        cwd.mkdir()
        self.runtime._output_path("results/nested/out.json", cwd)
        self.assertTrue((cwd / "results/nested").is_dir())
        (cwd / "results/link").symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "escapes"):
            self.runtime._output_path("results/link/out.json", cwd)

    async def test_malformed_tool_json_and_unknown_arguments_return_errors(self) -> None:
        for arguments in ("{", "null", "[]", '"text"', "1", " " * 32_001):
            with self.subTest(arguments=arguments[:50]):
                result = json.loads(await self.runtime.execute("list_skills", arguments))
                self.assertFalse(result["ok"])
                self.assertTrue(result["error"])
        for name, args in (("missing_tool", {}), ("read_skill", {}),
                           ("list_skills", {"extra": True}),
                           ("read_result", {"path": "missing.json"})):
            with self.subTest(name=name, args=args):
                self.assertFalse((await self.execute(name, **args))["ok"])
        lines = (self.runtime.workspace / "tools.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 10)
        self.assertTrue(all(not json.loads(json.loads(line)["result"])["ok"] for line in lines))

    async def test_public_web_tools_cache_raw_content_but_omit_it_from_preview(self) -> None:
        for name, arguments in (("web_fetch", {"url": "https://example.org/data", "params": {"q": "rna"}}),
                                ("web_search", {"query": "rna datasets", "max_results": 2})):
            with self.subTest(tool=name):
                source = {"url": "https://example.org/data", "status": 200,
                          "content": "<html>" + "raw evidence " * 2000 + "</html>",
                          "text": "compact extracted preview", "partial": False,
                          "results": [{"title": "lead", "url": "https://example.org/study"}]}
                with patch(f"agents.sucher.tools.{name}", new_callable=AsyncMock, return_value=source) as web:
                    result = await self.execute(name, **arguments)
                web.assert_awaited_once_with(**arguments)
                self.assertTrue(result["ok"])
                self.assertNotIn("content", result)
                self.assertEqual(result["text"], source["text"])
                self.assertLess(len(json.dumps(result)), 1000)
                evidence = self.runtime.workspace / result["evidence_file"]
                self.assertEqual(json.loads(evidence.read_text()), source)
                self.assertIn("content", source)

    async def test_web_errors_are_structured_and_redacted(self) -> None:
        with patch.dict(os.environ, {"TEST_API_KEY": "unit-secret-value"}), patch(
            "agents.sucher.tools.web_fetch", new_callable=AsyncMock,
            side_effect=RuntimeError("Failed with unit-secret-value password=inline-secret"),
        ):
            result = await self.execute("web_fetch", url="https://example.org/?api_key=unit-secret-value")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "Failed with [REDACTED] password=[REDACTED]")
        log = (self.runtime.workspace / "tools.jsonl").read_text()
        self.assertNotIn("unit-secret-value", log)
        self.assertNotIn("inline-secret", log)

    async def test_oversized_preview_preserves_cached_full_result(self) -> None:
        self.write_result("long.txt", '"' * 10_000)
        result = await self.execute("read_result", path="long.txt")
        self.assertTrue(result["ok"])
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["preview"]), PREVIEW_CHARS)
        evidence = json.loads((self.runtime.workspace / result["evidence_file"]).read_text())
        self.assertEqual(evidence["text"], '"' * 10_000)

    def test_json_jsonl_csv_projection_filtering_and_record_pagination(self) -> None:
        records = [
            {"id": "1", "title": "RNA brain", "metadata": {"organism": "human"}},
            {"id": "2", "title": "rna liver", "metadata": {"organism": "mouse"}},
            {"id": "3", "title": "DNA only", "metadata": {"organism": "human"}},
            {"id": "4", "title": "Rna heart", "metadata": {"organism": "rat"}},
        ]
        stream = io.StringIO()
        writer = csv.DictWriter(stream, fieldnames=["id", "title", "metadata"])
        writer.writeheader()
        writer.writerows({**r, "metadata": json.dumps(r["metadata"])} for r in records)
        sources = {"records.json": json.dumps(records),
                   "records.jsonl": "\n\n".join(json.dumps(r) for r in records) + "\n",
                   "records.csv": stream.getvalue()}
        for name, content in sources.items():
            with self.subTest(format=name):
                self.write_result(name, content)
                first = self.runtime.read_result(name, contains="RnA", limit=1,
                                                 fields=["id", "metadata.organism", "missing"])
                self.assertEqual(first["records"], [{"id": "1", "metadata.organism": "human", "missing": None}])
                self.assertEqual(first["total_matches"], 3)
                self.assertEqual(first["next_offset"], 1)
                second = self.runtime.read_result(name, contains="rna", offset=1, limit=2, fields=["id"])
                self.assertEqual(second["records"], [{"id": "2"}, {"id": "4"}])
                self.assertIsNone(second["next_offset"])
                empty = self.runtime.read_result(name, offset=99)
                self.assertEqual(empty["records"], [])
                self.assertIsNone(empty["next_offset"])

    def test_records_path_flattens_json_and_jsonl_pages_and_decodes_strings(self) -> None:
        pages = [
            {"data": {"results": [{"id": "A", "tags": ["rna"]}, {"id": "B"}]}},
            {"data": json.dumps({"results": json.dumps([{"id": "C"}, {"id": "D"}])})},
            {"data": {"results": {"id": "E"}}},
            {"data": {}},
        ]
        for name, content in (("pages.json", json.dumps(pages)),
                              ("pages.jsonl", "\n".join(json.dumps(p) for p in pages))):
            with self.subTest(format=name):
                self.write_result(name, content)
                result = self.runtime.read_result(name, records_path="data.results", offset=1, limit=3, fields=["id"])
                self.assertEqual(result["records"], [{"id": "B"}, {"id": "C"}, {"id": "D"}])
                self.assertEqual(result["total_matches"], 5)
                self.assertEqual(result["next_offset"], 4)
                filtered = self.runtime.read_result(name, records_path="data.results", contains="RNA",
                                                    fields=["id", "tags.0", "tags.1"])
                self.assertEqual(filtered["records"], [{"id": "A", "tags.0": "rna", "tags.1": None}])
        self.write_result("single.json", json.dumps(pages[0]))
        self.assertEqual(self.runtime.read_result("single.json", records_path="data.results")["total_matches"], 2)

    def test_text_pagination_uses_character_offsets(self) -> None:
        text = "ü" * 10_000 + "tail"
        self.write_result("notes.txt", text)
        first = self.runtime.read_result("notes.txt", limit=1)
        self.assertEqual(first["text"], text[:10_000])
        self.assertEqual(first["next_offset"], 10_000)
        second = self.runtime.read_result("notes.txt", offset=10_000)
        self.assertEqual(second["text"], "tail")
        self.assertIsNone(second["next_offset"])
        self.assertEqual(self.runtime.read_result("notes.txt", offset=20_000)["text"], "")

    def test_read_result_rejects_traversal_and_direct_or_parent_symlinks(self) -> None:
        inside = self.write_result("inside.json", "[]")
        outside = self.root / "outside.json"
        outside.write_text("[]", encoding="utf-8")
        (self.runtime.workspace / "external.json").symlink_to(outside)
        (self.runtime.workspace / "internal.json").symlink_to(inside)
        (self.runtime.workspace / "linked").symlink_to(self.root, target_is_directory=True)
        for name in (str(outside), "../outside.json", "external.json", "internal.json",
                     "linked/outside.json", "missing.json", "."):
            with self.subTest(path=name), self.assertRaises(ValueError):
                self.runtime.read_result(name)

    async def test_invalid_result_arguments_and_contents_return_errors(self) -> None:
        self.write_result("records.json", "[]")
        for arguments in ({"offset": -1}, {"offset": "0"}, {"limit": 0}, {"limit": 21},
                          {"limit": "1"}, {"fields": "id"}, {"fields": [1]},
                          {"contains": []}, {"format": "xml"}):
            with self.subTest(arguments=arguments):
                self.assertFalse((await self.execute("read_result", path="records.json", **arguments))["ok"])
        for name, content in (("bad.json", "{"), ("bad.jsonl", '{}\n{"broken":'),
                              ("binary.txt", None)):
            path = self.write_result(name, content or "")
            if content is None:
                path.write_bytes(b"\xff\xfe")
            self.assertFalse((await self.execute("read_result", path=name))["ok"])
        result = await self.execute("read_result", path="records.json")
        self.assertTrue(result["ok"])


    def test_large_jsonl_is_read_incrementally_without_file_size_ceiling(self) -> None:
        path = self.runtime.workspace / "large.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = 33 * 1024
        with path.open("w", encoding="utf-8") as stream:
            line = ' ' * 1024 + '{"id": 1}\n'
            for _ in range(rows):
                stream.write(line)
        self.assertGreater(path.stat().st_size, 32 * 1024 * 1024)
        with patch.object(Path, "read_text", side_effect=AssertionError("Do not read the entire export")):
            result = self.runtime.read_result("large.jsonl", offset=rows - 2, limit=2)
        self.assertEqual(result["total_matches"], rows)
        self.assertEqual(result["records"], [{"id": 1}, {"id": 1}])
        self.assertIsNone(result["next_offset"])

    async def test_non_string_records_path_returns_error_instead_of_crashing(self) -> None:
        self.write_result("records.json", '[{"data": {"results": []}}]')
        result = await self.execute("read_result", path="records.json", records_path=1)
        self.assertFalse(result["ok"])
        self.assertTrue(result["error"])

    async def test_redaction_applies_to_cached_web_evidence_preview_and_log(self) -> None:
        secret = "unique-environment-credential"
        source = {"content": f"{secret} api_key=query-key access_token=query-token password=query-pass",
                  "text": f"preview {secret}", "url": "https://example.org"}
        with patch.dict(os.environ, {"UNIT_TEST_TOKEN": secret}), patch(
            "agents.sucher.tools.web_fetch", new_callable=AsyncMock, return_value=source,
        ):
            result = await self.execute("web_fetch", url=f"https://example.org/?access_token={secret}")
            self.write_result("raw.json", json.dumps({"credential": secret}))
            read = await self.execute("read_result", path="raw.json")
        self.assertEqual(read["records"], [{"credential": "[REDACTED]"}])
        evidence = (self.runtime.workspace / result["evidence_file"]).read_text()
        log = (self.runtime.workspace / "tools.jsonl").read_text()
        for value in (secret, "query-key", "query-token", "query-pass"):
            self.assertNotIn(value, json.dumps(result) + evidence + log)
        self.assertIn("[REDACTED]", evidence)
        # Reading existing evidence redacts the tool response, not the source file.
        self.assertIn(secret, (self.runtime.workspace / "raw.json").read_text())

    async def test_real_seqout_help_runs_worker_and_captures_output_offline(self) -> None:
        loaded = await self.execute("read_skill", skill="seqout-database")
        self.assertTrue(loaded["ok"])
        result = await self.execute("run_skill", skill="seqout-database",
                                    script="scripts/seqout.py", args=["--help"])
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["succeeded"], result)
        self.assertEqual(result["exit_code"], 0)
        self.assertIn("usage:", result["stdout"].lower())
        self.assertIn("--help", result["stdout"])
        self.assertEqual(result["stderr"], "")
        for key in ("stdout_file", "stderr_file"):
            self.assertIn(result[key], result["files"])
            self.assertTrue((self.runtime.workspace / result[key]).is_file())
        captured = await self.execute("read_result", path=result["stdout_file"])
        self.assertTrue(captured["ok"])
        self.assertEqual(captured["text"], result["stdout"])
        self.assertTrue((self.runtime.workspace / result["working_directory"] / "results").is_dir())
        self.assertFalse(result["files_truncated"])


class SkillWorkerTests(unittest.TestCase):
    def test_worker_allows_workspace_writes_but_denies_outside_write(self) -> None:
        # Run the audit hook in a child: it is irreversible in the test process.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / "workspace"
            workspace.mkdir()
            outside = root / "outside.txt"
            script = root / "fixture.py"
            script.write_text(
                "from pathlib import Path\n"
                "import sys\n"
                "Path('inside.txt').write_text('allowed')\n"
                "print('inside write completed', flush=True)\n"
                "Path(sys.argv[1]).write_text('denied')\n",
                encoding="utf-8",
            )
            process = subprocess.run(
                [sys.executable, "-B", "-s", str(Path(skill_worker.__file__).resolve()), str(script), str(outside)],
                cwd=workspace, capture_output=True, text=True, timeout=15, check=False,
            )
            self.assertNotEqual(process.returncode, 0)
            self.assertEqual((workspace / "inside.txt").read_text(), "allowed")
            self.assertIn("inside write completed", process.stdout)
            self.assertIn("PermissionError", process.stderr)
            self.assertIn("research workspace", process.stderr)
            self.assertFalse(outside.exists())


if __name__ == "__main__":
    unittest.main()
