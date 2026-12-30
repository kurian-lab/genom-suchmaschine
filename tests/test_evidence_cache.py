"""Run-local metadata reuse tests: no network, models, or real child processes."""

import copy
import hashlib
import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

from agents.sucher.discovery import record_skill_discoveries
from agents.sucher.evidence import EvidenceCache, web_key
from agents.sucher.inputs import TabularInputs
from agents.sucher.tools import PREVIEW_CHARS, WEB_PREVIEW_CHARS, ToolRuntime


class EvidenceCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = ToolRuntime(self.root / "workspace")
        self.web = self.enterContext(patch("agents.sucher.tools.web_fetch", new_callable=AsyncMock))
        self.process = self.enterContext(patch("agents.sucher.tools.asyncio.create_subprocess_exec",
                                               new_callable=AsyncMock,
                                               side_effect=AssertionError("Child process forbidden")))
        self.enterContext(patch("agents.sucher.tools.os.killpg"))
        for name in ("connect", "connect_ex"):
            self.enterContext(patch.object(socket.socket, name, side_effect=AssertionError("Network forbidden")))
        self.enterContext(patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS forbidden")))
        self.web.return_value = self.source()

    @staticmethod
    def source(content=None, **changes):
        if content is None:
            content = json.dumps({"samples": [
                {"run": "SRR101", "study": "SRP100", "sample": "SAMN101", "tissue": "heart", "large": "A" * 4000},
                {"run": "SRR102", "study": "SRP100", "sample": "SAMN102", "tissue": "brain", "large": "B" * 4000},
            ]})
        return {"url": "https://example.org/data", "status": 200,
                "content": content, "text": content[:20000], "content_type": "application/json",
                "partial": False, "content_truncated": False, "text_truncated": len(content) > 20000,
                "truncated": len(content) > 20000, **changes}

    async def execute(self, name, **args):
        return json.loads(await self.runtime.execute(name, json.dumps(args)))

    async def fetch(self, **args):
        return await self.execute("web_fetch", **({"url": "https://example.org/data"} | args))

    async def test_complete_source_is_shared_across_real_table_batches(self):
        source = self.root / "input.csv"
        source.write_text("study,sample\nSRP100,SAMN101\nSRP100,SAMN102\n")
        self.runtime.inputs = TabularInputs(self.runtime.workspace, batch_size=1)
        self.runtime.inputs.stage([source])
        batches = list(self.runtime.inputs.iter_batches())
        self.runtime.inputs.set_active_batch(batches[0]["batch_id"])
        first = await self.fetch()
        path = self.runtime.workspace / first["evidence_file"]
        raw = path.read_bytes()
        provenance = (self.runtime.workspace / first["provenance_file"]).read_bytes()
        first_result = await self.execute("extract_evidence", path=first["evidence_file"],
                                          records_path="samples", fields=["run"], contains="SAMN101")
        row = {"row_id": batches[0]["row_ids"][0], "status": "completed", "result": {"run": "SRR101"}}
        self.runtime.inputs.submit_rows(batches[0]["batch_id"], [row])
        self.runtime.inputs.set_active_batch(batches[1]["batch_id"])
        second = await self.fetch()
        second_result = await self.execute("extract_evidence", path=second["evidence_file"],
                                           records_path="samples", fields=["run"], contains="SAMN102")
        self.assertFalse(first["cache_hit"])
        self.assertTrue(second["cache_hit"])
        self.assertEqual(first["evidence_file"], second["evidence_file"])
        self.assertEqual(first["origin"], second["origin"])
        self.assertEqual(first_result["records"], [{"run": "SRR101"}])
        self.assertEqual(second_result["records"], [{"run": "SRR102"}])
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual((self.runtime.workspace / first["provenance_file"]).read_bytes(), provenance)
        self.web.assert_awaited_once_with(url="https://example.org/data")
        self.assertEqual(self.runtime.metadata_cache_summary()["parse_count"], 1)
        self.assertEqual(self.runtime.metadata_cache_summary()["hits"], 1)

    def test_new_artifacts_are_exclusive_and_cannot_overwrite_existing_evidence(self):
        cache = EvidenceCache(self.runtime.workspace)
        cache.save("source.json", "original source")
        with self.assertRaises(FileExistsError):
            cache.save("source.json", "replacement")
        self.assertEqual(cache.read("source.json"), b"original source")
        for path in ("../escape.json", "nested/source.json", "/tmp/escape.json"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                cache.save(path, "not written")

    async def test_preview_is_small_but_saved_source_and_hashes_are_complete(self):
        source = copy.deepcopy(self.web.return_value)
        result = await self.fetch()
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["text"]), WEB_PREVIEW_CHARS)
        self.assertTrue(result["preview_truncated"])
        self.assertTrue(result["text_truncated"])
        self.assertTrue(result["truncated"])
        self.assertFalse(result["source_partial"])
        self.assertFalse(result["partial"])
        self.assertFalse(result["content_truncated"])
        self.assertNotIn("content", result)
        self.assertLess(len(json.dumps(result)), PREVIEW_CHARS)
        path = self.runtime.workspace / result["evidence_file"]
        self.assertEqual(json.loads(path.read_bytes()), source)
        self.assertEqual(self.web.return_value, source)
        self.assertEqual(result["evidence_sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(result["source_sha256"], hashlib.sha256(source["content"].encode()).hexdigest())
        provenance = json.loads((self.runtime.workspace / result["provenance_file"]).read_bytes())
        self.assertEqual(provenance["origin"]["url"], source["url"])
        self.assertIn("retrieved_utc", provenance["origin"])

    async def test_short_preview_and_upstream_preview_limit_are_honest(self):
        self.web.return_value = self.source("{\"a\":1}")
        short = await self.fetch(url="https://example.org/short")
        self.assertFalse(short["preview_truncated"])
        self.assertFalse(short["source_partial"])
        self.web.return_value = self.source("{}", text="short extracted", text_truncated=True, truncated=True)
        limited = await self.fetch(url="https://example.org/limited")
        self.assertTrue(limited["preview_truncated"])
        self.assertFalse(limited["source_partial"])
        cached = await self.fetch(url="https://example.org/limited")
        self.assertTrue(cached["cache_hit"])

    async def test_canonical_origin_and_fragments_hit_without_collapsing_filters(self):
        first = await self.fetch(url="https://EXAMPLE.org:443/data#one", params={"query": "Heart"})
        same = await self.fetch(url="https://example.org/data#two", params={"query": "Heart"})
        self.assertTrue(same["cache_hit"])
        self.assertEqual(first["evidence_file"], same["evidence_file"])
        different = await self.fetch(params={"query": "heart"})
        self.assertFalse(different["cache_hit"])
        changed_fields = await self.fetch(params={"query": "Heart", "fields": "run"})
        self.assertFalse(changed_fields["cache_hit"])
        self.assertEqual(self.web.await_count, 3)

    def test_keys_preserve_potentially_semantic_url_and_parameter_differences(self):
        cases = [
            ("https://example.org/A", None, "https://example.org/a", None),
            ("https://example.org/%2F", None, "https://example.org//", None),
            ("https://example.org/?q=a+b", None, "https://example.org/?q=a%20b", None),
            ("https://example.org/?a=1&a=2", None, "https://example.org/?a=2&a=1", None),
            ("https://example.org/?a=1&b=2", None, "https://example.org/?b=2&a=1", None),
            ("https://example.org/", None, "https://example.org/?", None),
            ("https://example.org/?x=1", None, "https://example.org/", {"x": "1"}),
            ("https://example.org/", None, "https://example.org/", {}),
            ("https://example.org/", {"a": "1", "b": "2"}, "https://example.org/", {"b": "2", "a": "1"}),
        ]
        for left_url, left_params, right_url, right_params in cases:
            with self.subTest(left=left_url, right=right_url):
                self.assertNotEqual(web_key(left_url, left_params), web_key(right_url, right_params))
        for url in ("http://example.org/", "https://user@example.org/", "https://example.org:444/", "https://example.org/\n"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                web_key(url)

    async def test_runtime_and_credentials_do_not_share_cache_entries(self):
        await self.fetch(params={"access_token": "one"})
        changed = await self.fetch(params={"access_token": "two"})
        self.assertFalse(changed["cache_hit"])
        other = ToolRuntime(self.runtime.workspace)
        result = json.loads(await other.execute("web_fetch", json.dumps({"url": "https://example.org/data"})))
        self.assertFalse(result["cache_hit"])
        self.assertEqual(other.metadata_cache_summary()["hits"], 0)
        self.assertEqual(self.web.await_count, 3)

    async def test_failures_and_partial_sources_are_never_reused_or_extractable(self):
        variants = [
            {"status": 206}, {"partial": True}, {"content_truncated": True},
            {"status": 500}, {"ok": False, "error": "failed"},
        ]
        for index, changes in enumerate(variants):
            with self.subTest(changes=changes):
                self.web.return_value = self.source(**changes)
                first = await self.fetch(url=f"https://example.org/{index}")
                second = await self.fetch(url=f"https://example.org/{index}")
                self.assertFalse(first["cache_hit"])
                self.assertFalse(second["cache_hit"])
                self.assertNotEqual(first["evidence_file"], second["evidence_file"])
                extraction = await self.execute("extract_evidence", path=first["evidence_file"])
                self.assertFalse(extraction["ok"])
        self.web.side_effect = RuntimeError("network failure")
        for _ in range(2):
            self.assertFalse((await self.fetch())["ok"])
        self.assertEqual(self.web.await_count, 12)
        self.assertEqual(self.runtime.metadata_cache_summary()["web_entries"], 0)

    async def test_integrity_failure_missing_file_and_symlinks_refetch_without_rewriting_old_source(self):
        for mode in ("corrupt", "missing", "symlink_inside", "symlink_outside", "provenance"):
            with self.subTest(mode=mode):
                first = await self.fetch(url=f"https://example.org/{mode}")
                path = self.runtime.workspace / first["evidence_file"]
                if mode == "corrupt":
                    path.write_text("{}")
                elif mode == "missing":
                    path.unlink()
                elif mode == "provenance":
                    (self.runtime.workspace / first["provenance_file"]).write_text("{}")
                else:
                    target = (self.runtime.workspace if mode == "symlink_inside" else self.root) / f"target_{mode}.json"
                    target.write_bytes(path.read_bytes())
                    path.unlink()
                    path.symlink_to(target)
                second = await self.fetch(url=f"https://example.org/{mode}")
                self.assertFalse(second["cache_hit"])
                self.assertNotEqual(first["evidence_file"], second["evidence_file"])
                for name in (first["evidence_file"], first["provenance_file"]):
                    await self.assert_registered_read_rejected(name)
                if mode == "corrupt":
                    self.assertEqual(path.read_text(), "{}")
                if mode.startswith("symlink"):
                    self.assertTrue(path.is_symlink())
        self.assertEqual(self.web.await_count, 10)
        self.assertEqual(self.runtime.metadata_cache_summary()["invalidations"], 5)

    async def test_tampering_is_rechecked_after_parse_and_lookup_reports_invalid_entries(self):
        fetched = await self.fetch()
        arguments = {"path": fetched["evidence_file"], "records_path": "samples", "fields": ["run"]}
        parsed = await self.execute("extract_evidence", **arguments)
        self.assertTrue(parsed["ok"])
        (self.runtime.workspace / fetched["evidence_file"]).write_text("{}")
        lookup = await self.execute("lookup_evidence", contains="SRP100")
        self.assertEqual(lookup["matches"], [])
        self.assertEqual(lookup["invalidated_entries"], 1)
        self.assertFalse((await self.execute("extract_evidence", **arguments))["ok"])
        self.assertEqual(self.runtime.metadata_cache_summary()["parsed_entries"], 0)

    def test_evidence_reader_rejects_parent_symlink_and_workspace_retargeting(self):
        cache = EvidenceCache(self.runtime.workspace)
        self.runtime.workspace.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "data.json").write_text("{}")
        (self.runtime.workspace / "alias").symlink_to(outside, target_is_directory=True)
        for path in ("alias/data.json", "../outside/data.json", str(outside / "data.json")):
            with self.subTest(path=path), self.assertRaises(ValueError):
                cache.read(path)
        moved = self.root / "moved"
        self.runtime.workspace.rename(moved)
        self.runtime.workspace.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            cache.read("data.json")

    async def test_lookup_is_local_and_returns_full_origin_hash_and_evidence_links(self):
        first = await self.fetch()
        for term in ("SRP100", "SAMN101", "SRR102"):
            result = await self.execute("lookup_evidence", contains=term.lower())
            self.assertTrue(result["ok"])
            self.assertEqual(result["total_matches"], 1)
            match = result["matches"][0]
            for key in ("evidence_file", "provenance_file", "origin", "source_sha256", "evidence_sha256"):
                self.assertEqual(match[key], first[key])
        self.web.assert_awaited_once()
        self.assertFalse((await self.execute("lookup_evidence", contains=""))["ok"])

    async def test_json_projection_filters_before_projection_parse_once_and_detaches_values(self):
        fetched = await self.fetch()
        cache = self.runtime._evidence_cache
        path = fetched["evidence_file"]
        first = cache.extract(path, records_path="samples", fields=["run"], contains="HEART")
        self.assertEqual(first["records"], [{"run": "SRR101"}])
        first["records"][0]["run"] = "MUTATED"
        second = cache.extract(path, records_path="samples", fields=["run", "tissue"], contains="brain")
        third = cache.extract(path, records_path="samples", fields=["run"], contains="heart")
        self.assertEqual(second["records"], [{"run": "SRR102", "tissue": "brain"}])
        self.assertEqual(third["records"], [{"run": "SRR101"}])
        self.assertEqual(cache.parse_count, 1)
        self.assertEqual(cache.extract(path, records_path="absent")["records"], [])
        nested = cache.extract(path, records_path="samples.0", fields=["run", "absent"])
        self.assertEqual(nested["records"], [{"run": "SRR101", "absent": None}])

    async def test_extraction_bounds_whole_records_without_losing_source_or_hiding_pagination(self):
        fetched = await self.fetch()
        path = fetched["evidence_file"]
        full = await self.execute("extract_evidence", path=path, records_path="samples", characters=100)
        self.assertTrue(full["ok"])
        self.assertEqual(full["records"], [])
        self.assertEqual(full["next_offset"], 0)
        self.assertTrue(full["preview_truncated"])
        self.assertFalse(full["source_partial"])
        projected = await self.execute("extract_evidence", path=path, records_path="samples", fields=["run"], limit=1)
        self.assertEqual(projected["records"], [{"run": "SRR101"}])
        self.assertEqual(projected["next_offset"], 1)
        following = await self.execute("extract_evidence", path=path, records_path="samples", fields=["run"], offset=1)
        self.assertEqual(following["records"], [{"run": "SRR102"}])
        self.assertIsNone(following["next_offset"])
        self.assertNotIn("verdict", following)
        self.assertNotIn("paired", following)

    async def test_xml_safe_parse_projection_and_reuse(self):
        xml = '<SAMPLE_SET><SAMPLE accession="SAMN101"><TITLE>Heart</TITLE></SAMPLE><SAMPLE accession="SAMN102"><TITLE>Brain</TITLE></SAMPLE></SAMPLE_SET>'
        self.web.return_value = self.source(xml, content_type="application/xml")
        fetched = await self.fetch()
        args = {"path": fetched["evidence_file"], "records_path": "SAMPLE_SET.SAMPLE", "fields": ["@accession", "TITLE"]}
        first = await self.execute("extract_evidence", **args, contains="heart")
        second = await self.execute("extract_evidence", **args, contains="SAMN102")
        self.assertEqual(first["records"], [{"@accession": "SAMN101", "TITLE": "Heart"}])
        self.assertEqual(second["records"], [{"@accession": "SAMN102", "TITLE": "Brain"}])
        self.assertEqual(self.runtime.metadata_cache_summary()["parse_count"], 1)
        self.assertEqual(json.loads((self.runtime.workspace / fetched["evidence_file"]).read_text())["content"], xml)

    async def test_unsafe_or_malformed_xml_json_cannot_become_zero_matches(self):
        bad = [
            '<!DOCTYPE x [<!ENTITY leak SYSTEM "file:///etc/passwd">]><x>&leak;</x>',
            '<!DOCTYPE x [<!ENTITY a "boom">]><x>&a;</x>',
            '<!DOCTYPE x SYSTEM "https://example.org/dtd"><x/>',
            '<root><broken>', '{"rows":[',
        ]
        for index, content in enumerate(bad):
            self.web.return_value = self.source(content)
            fetched = await self.fetch(url=f"https://example.org/unsafe/{index}")
            result = await self.execute("extract_evidence", path=fetched["evidence_file"])
            self.assertFalse(result["ok"], content)
            self.assertNotIn("total_matches", result)
            self.assertIn("safe, complete JSON/XML", result["error"])
        self.assertEqual(self.runtime.metadata_cache_summary()["parse_count"], 0)

    async def test_redaction_is_preserved_in_raw_and_provenance_without_credential_key_collisions(self):
        secret = "OFFLINE_PRIVATE_TOKEN"
        self.web.return_value = self.source(json.dumps({"token": secret}), url=f"https://example.org/?access_token={secret}")
        with patch.dict(os.environ, {"UNIT_TEST_TOKEN": secret}):
            fetched = await self.fetch(params={"access_token": secret})
            reused = await self.fetch(params={"access_token": secret})
        self.assertTrue(reused["cache_hit"])
        for path in (fetched["evidence_file"], fetched["provenance_file"], "tools.jsonl"):
            self.assertNotIn(secret, (self.runtime.workspace / path).read_text())
        self.assertNotIn(secret, json.dumps(self.runtime.metadata_cache_summary()))

    def tamper(self, path, mode):
        if mode == "mutation":
            path.write_text('{"tampered": "MUST_NOT_BE_DELIVERED"}')
        elif mode == "missing":
            path.unlink()
        else:
            parent = self.root if mode == "symlink_outside" else self.runtime.workspace
            target = parent / ("target_" + hashlib.sha256(str(path).encode()).hexdigest() + ".json")
            target.write_bytes(path.read_bytes())
            path.unlink()
            path.symlink_to(target)

    async def assert_registered_read_rejected(self, path):
        result = await self.execute("read_result", path=path, format="text")
        self.assertFalse(result["ok"], result)
        self.assertIn("Cached evidence", result["error"])
        self.assertNotIn("text", result)
        self.assertNotIn("records", result)
        self.assertNotIn("MUST_NOT_BE_DELIVERED", json.dumps(result))

    async def test_direct_web_reads_check_source_and_sidecar_before_any_cache_hit_and_keep_tombstones(self):
        self.web.return_value = self.source('{"study": "SRP100"}')
        for mode in ("mutation", "missing", "symlink_inside", "symlink_outside"):
            for tampered_key in ("evidence_file", "provenance_file"):
                for read_key in ("evidence_file", "provenance_file"):
                    with self.subTest(mode=mode, tampered=tampered_key, read=read_key):
                        url = f"https://example.org/{mode}/{tampered_key}/{read_key}"
                        fetched = await self.fetch(url=url)
                        self.assertFalse(fetched["cache_hit"])
                        paths = [fetched["evidence_file"], fetched["provenance_file"]]
                        original = {name: (self.runtime.workspace / name).read_bytes() for name in paths}
                        target = self.runtime.workspace / fetched[tampered_key]
                        self.tamper(target, mode)
                        # No lookup, extraction or repeated fetch precedes this direct read.
                        await self.assert_registered_read_rejected(fetched[read_key])
                        for name in paths:
                            await self.assert_registered_read_rejected("./" + name)
                        if target.is_symlink():
                            target.unlink()
                        target.write_bytes(original[fetched[tampered_key]])
                        # Restoring identical bytes must not revive an invalid registration.
                        for name in paths:
                            with self.assertRaisesRegex(ValueError, "Cached evidence"):
                                self.runtime.read_result(name)
                        fresh = await self.fetch(url=url)
                        self.assertFalse(fresh["cache_hit"])
                        self.assertNotEqual(fresh["evidence_file"], fetched["evidence_file"])
                        self.assertNotEqual(fresh["provenance_file"], fetched["provenance_file"])
                        self.assertEqual(self.runtime.read_result(fresh["evidence_file"])["records"], [self.web.return_value])
                        for name in paths:
                            await self.assert_registered_read_rejected(name)
        self.assertEqual(self.runtime.metadata_cache_summary()["hits"], 0)
        self.assertEqual(self.runtime.metadata_cache_summary()["invalidations"], 16)

    async def test_direct_web_read_rejects_source_and_self_consistently_rewritten_sidecar(self):
        self.web.return_value = self.source('{"study": "SRP100"}')
        fetched = await self.fetch()
        source_path = self.runtime.workspace / fetched["evidence_file"]
        sidecar_path = self.runtime.workspace / fetched["provenance_file"]
        source = json.loads(source_path.read_bytes())
        source.update(content='{"tampered": "MUST_NOT_BE_DELIVERED"}', text="MUST_NOT_BE_DELIVERED")
        source_path.write_text(json.dumps(source))
        sidecar = json.loads(sidecar_path.read_bytes())
        sidecar.update(evidence_sha256=hashlib.sha256(source_path.read_bytes()).hexdigest(),
                       source_sha256=hashlib.sha256(source["content"].encode()).hexdigest())
        sidecar_path.write_text(json.dumps(sidecar))
        await self.assert_registered_read_rejected(fetched["evidence_file"])
        await self.assert_registered_read_rejected(fetched["provenance_file"])
        await self.assert_registered_read_rejected(fetched["evidence_file"])
        self.web.assert_awaited_once()

    async def test_registered_source_cannot_bypass_hashes_through_directory_alias(self):
        fetched = await self.fetch()
        (self.runtime.workspace / "alias").symlink_to(self.runtime.workspace, target_is_directory=True)
        (self.runtime.workspace / fetched["evidence_file"]).write_text('{"tampered": "MUST_NOT_BE_DELIVERED"}')
        await self.assert_registered_read_rejected("alias/" + fetched["evidence_file"])
        await self.assert_registered_read_rejected(fetched["evidence_file"])
        await self.assert_registered_read_rejected(fetched["provenance_file"])

    async def test_registered_delivery_uses_verified_snapshot_not_reopened_mutable_file(self):
        self.web.return_value = self.source('{"study": "SRP100"}')
        fetched = await self.fetch()
        source_path = self.runtime.workspace / fetched["evidence_file"]
        read_registered = self.runtime._evidence_cache.read_registered

        def read_then_mutate(path):
            raw = read_registered(path)
            if path == fetched["evidence_file"]:
                source_path.write_text('{"tampered": "MUST_NOT_BE_DELIVERED"}')
            return raw

        with patch.object(self.runtime._evidence_cache, "read_registered", side_effect=read_then_mutate):
            delivered = self.runtime.read_result(fetched["evidence_file"])
        self.assertEqual(delivered["records"], [self.web.return_value])
        await self.assert_registered_read_rejected(fetched["evidence_file"])

    def test_ordinary_mutable_log_and_input_reads_are_not_registered_or_tombstoned(self):
        for name in ("tools.jsonl", "inputs/full_row.txt"):
            with self.subTest(path=name):
                path = self.runtime.workspace / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("original\n")
                self.assertEqual(self.runtime.read_result(name, format="text")["text"], "original\n")
                path.write_text("updated\n")
                self.assertEqual(self.runtime.read_result(name, format="text")["text"], "updated\n")
                self.assertIsNone(self.runtime._evidence_cache.read_registered(name))
        self.assertFalse(self.runtime._evidence_cache.invalid_artifacts)

    async def test_direct_rdp_reads_validate_all_artifacts_without_cache_hit_and_keep_tombstones(self):
        self.prepare_rdp()
        counter = 0
        for mode in ("mutation", "missing", "symlink_inside", "symlink_outside"):
            for tampered_name in ("source", "provenance", "fields", "stdout", "stderr"):
                with self.subTest(mode=mode, tampered=tampered_name):
                    counter += 1
                    args = ["samples", "--query", f"SRAStudy=SRP{counter}", "--fields", "Run,SRAStudy"]
                    first = await self.rdp(args)
                    self.assertTrue(first["ok"], first)
                    self.assertFalse(first["cache_hit"])
                    source = next(name for name in first["files"] if name.endswith("rdp_metadata.json"))
                    artifacts = {"source": source, "provenance": source + ".provenance.json",
                                 "fields": source + ".fields.json", "stdout": first["stdout_file"],
                                 "stderr": first["stderr_file"]}
                    original = {name: (self.runtime.workspace / name).read_bytes() for name in artifacts.values()}
                    target = self.runtime.workspace / artifacts[tampered_name]
                    self.tamper(target, mode)
                    # Cross-check source against sidecar and vice versa, before any cache reuse.
                    reader = artifacts["provenance"] if tampered_name == "source" else source
                    await self.assert_registered_read_rejected(reader)
                    for name in artifacts.values():
                        await self.assert_registered_read_rejected(name)
                    if target.is_symlink():
                        target.unlink()
                    target.write_bytes(original[artifacts[tampered_name]])
                    for name in artifacts.values():
                        with self.assertRaisesRegex(ValueError, "Cached evidence"):
                            self.runtime.read_result(name, format="text")
                    fresh = await self.rdp(args)
                    self.assertTrue(fresh["ok"], fresh)
                    self.assertFalse(fresh["cache_hit"])
                    self.assertNotEqual(fresh["working_directory"], first["working_directory"])
                    new_source = next(name for name in fresh["files"] if name.endswith("rdp_metadata.json"))
                    self.assertEqual(self.runtime.read_result(new_source)["records"], json.loads(original[source]))
                    for name in artifacts.values():
                        await self.assert_registered_read_rejected(name)
        self.assertEqual(self.runtime.metadata_cache_summary()["rdp_hits"], 0)
        self.assertEqual(self.runtime.metadata_cache_summary()["rdp_invalidations"], 20)

    async def test_direct_rdp_read_rejects_simultaneously_rewritten_source_and_sidecars(self):
        self.prepare_rdp()
        first = await self.rdp(["samples", "--query", "SRAStudy=SRP100", "--fields", "Run,SRAStudy"])
        source = next(name for name in first["files"] if name.endswith("rdp_metadata.json"))
        (self.runtime.workspace / source).write_text("[]")
        provenance_path = self.runtime.workspace / (source + ".provenance.json")
        provenance = json.loads(provenance_path.read_bytes())
        provenance.update(stdout_bytes=2, response_rows=0, limit_reached=False)
        provenance_path.write_text(json.dumps(provenance))
        (self.runtime.workspace / (source + ".fields.json")).write_text('["Run", "SRAStudy"]')
        for name in (source + ".provenance.json", source, source + ".fields.json", source):
            await self.assert_registered_read_rejected(name)
        self.assertEqual(self.process.await_count, 1)

    def prepare_rdp(self):
        self.runtime.skills_root = self.root / "skills"
        skill = self.runtime.skills_root / "riboseq-rdp-database"
        (skill / "scripts").mkdir(parents=True)
        (skill / "SKILL.md").write_text("Offline fixture instructions")
        (skill / "scripts/rdp_query.py").write_text("# Audited fixture client\n")
        self.runtime.read_skill("riboseq-rdp-database")
        self.rdp_fail = False
        self.rdp_bad_provenance = False
        self.process.side_effect = self.fake_rdp

    async def fake_rdp(self, *command, cwd, stdout, stderr, **kwargs):
        args = list(command[4:])
        if "--help" not in args:
            output = self.runtime._argument_value(args, "--output")
            path = cwd / output
            path.parent.mkdir(parents=True, exist_ok=True)
            action = args[0]
            query = self.runtime._argument_value(args, "--query")
            fields_arg = self.runtime._argument_value(args, "--fields")
            fields = fields_arg.split(",") if fields_arg else ["Run", "SRAStudy", "BioProject", "TISSUE", "CELL_LINE", "ScientificName"]
            available = ["Run", "SRAStudy", "BioProject", "TISSUE", "CELL_LINE", "ScientificName"]
            requests = [{"url": "https://rdp.ucc.ie/api/samples/fields/", "status": 200}]
            data = available
            effective = fields
            limit = None
            if action == "samples":
                key, value = query.split("=", 1)
                effective = list(dict.fromkeys([*fields, key]))
                limit = int(self.runtime._argument_value(args, "--limit") or "100")
                data = [{field: {"Run": "SRR101", "SRAStudy": "SRP100", "BioProject": "PRJNA100", "ScientificName": "Homo sapiens"}.get(field, "") for field in effective}]
                data[0][key] = value
                requests.append({"url": "https://rdp.ucc.ie/api/samples/?" + urlencode({key: value, "fields": ",".join(effective), "limit": limit}), "status": 200})
                path.with_name(path.name + ".fields.json").write_text(json.dumps(available))
            raw = json.dumps(data).encode()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
            provenance = {"completed": not self.rdp_fail, "returncode": 1 if self.rdp_fail else 0,
                          "fields_validated": True, "error": "failed" if self.rdp_fail else None,
                          "timed_out": False, "action": action, "stdout_bytes": len(raw),
                          "query": query, "query_limit": limit, "timeout_seconds": None,
                          "requested_fields": fields, "effective_fields": effective,
                          "filter_validation": "passed", "response_rows": len(data) if action == "samples" else None,
                          "coverage": "unknown", "pagination_verified": False,
                          "limit_reached": len(data) == limit if action == "samples" else None,
                          "note": "Only one samples response is requested. Neither a full, short nor empty response proves exhaustion or biological matching.",
                          "retrieved_utc": "2026-01-01T00:00:00+00:00", "requests": requests}
            if self.rdp_bad_provenance:
                provenance["filter_validation"] = "failed"
                provenance["fields_validated"] = False
            path.with_name(path.name + ".provenance.json").write_text(json.dumps(provenance))
        return SimpleNamespace(pid=12345678, returncode=1 if self.rdp_fail else 0, wait=AsyncMock())

    async def rdp(self, args):
        return await self.execute("run_skill", skill="riboseq-rdp-database", script="scripts/rdp_query.py", args=args)

    async def test_rdp_reuses_verified_metadata_ignoring_only_output_location_and_keeps_provenance(self):
        self.prepare_rdp()
        args = ["samples", "--query", "SRAStudy=SRP100", "--fields", "Run,SRAStudy"]
        first = await self.rdp([*args, "--output", "results/first.json"])
        self.assertTrue(first["ok"], first)
        original = {name: (self.runtime.workspace / name).read_bytes() for name in first["files"]}
        second = await self.rdp([*args, "--output=results/next_batch.json"])
        self.assertTrue(second["cache_hit"], second)
        self.assertEqual(self.process.await_count, 1)
        self.assertEqual(first["files"], second["files"])
        self.assertEqual(first["effective_args"], second["effective_args"])
        self.assertIn("--output=results/next_batch.json", second["requested_args"])
        self.assertEqual(second["coverage"]["status"], "untracked")
        for name, raw in original.items():
            self.assertEqual((self.runtime.workspace / name).read_bytes(), raw)
        for change in (["samples", "--query", "SRAStudy=SRP101", "--fields", "Run,SRAStudy"],
                       [*args, "--limit", "5"], ["samples", "--query", "SRAStudy=SRP100", "--fields", "Run"]):
            result = await self.rdp(change)
            self.assertFalse(result["cache_hit"])
        self.assertEqual(self.process.await_count, 4)
        self.assertEqual(self.runtime.metadata_cache_summary()["rdp_hits"], 1)

    async def test_rdp_reuse_preserves_capped_or_short_subset_provenance_not_complete_coverage(self):
        self.prepare_rdp()
        for limit, reached in ((1, True), (2, False)):
            with self.subTest(limit=limit):
                args = ["samples", "--query", "SRAStudy=SRP100", "--fields", "Run,SRAStudy", "--limit", str(limit)]
                first = await self.rdp([*args, "--output", "results/first.json"])
                self.assertTrue(first["ok"], first)
                provenance_path = next(name for name in first["files"] if name.endswith(".provenance.json"))
                original = (self.runtime.workspace / provenance_path).read_bytes()
                first_provenance = self.runtime.read_result(provenance_path)["records"][0]
                second = await self.rdp([*args, "--output", "results/new_batch.json"])
                self.assertTrue(second["cache_hit"], second)
                reused_provenance = self.runtime.read_result(provenance_path)["records"][0]
                self.assertEqual(reused_provenance, first_provenance)
                self.assertEqual((self.runtime.workspace / provenance_path).read_bytes(), original)
                self.assertTrue(reused_provenance["completed"])
                self.assertEqual(reused_provenance["coverage"], "unknown")
                self.assertFalse(reused_provenance["pagination_verified"])
                self.assertIs(reused_provenance["limit_reached"], reached)
                self.assertEqual(reused_provenance["query_limit"], limit)
                self.assertEqual(reused_provenance["response_rows"], 1)
                self.assertIn("Neither a full, short nor empty response proves exhaustion", reused_provenance["note"])
                self.assertEqual(second["coverage"]["status"], "untracked")
                self.assertEqual(first["files"], second["files"])
        self.assertEqual(self.process.await_count, 2)

    async def test_rdp_fields_help_prerequisites_and_recovery_are_not_bypassed(self):
        self.prepare_rdp()
        first = await self.rdp(["fields"])
        self.assertTrue(first["ok"])
        self.assertTrue((await self.rdp(["fields", "--output", "results/again.json"]))["cache_hit"])
        await self.rdp(["fields", "--help"])
        await self.rdp(["fields", "--help"])
        self.assertEqual(self.process.await_count, 3)
        self.runtime.loaded.clear()
        rejected = await self.rdp(["fields"])
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["error_code"], "skill_not_loaded")
        self.runtime.read_skill("riboseq-rdp-database")
        recovered = await self.execute("run_skill", skill="riboseq-rdp-database", script="scripts/rdp_query.py",
                                       args=["fields"], retry_of=rejected["recovery"]["issue_id"])
        self.assertTrue(recovered["ok"])
        self.assertTrue(recovered["cache_hit"])
        self.assertEqual(self.runtime.skill_execution_summary()["recovered"], 1)
        rejected_path = await self.rdp(["fields", "--output", "../bad.json"])
        self.assertFalse(rejected_path["ok"])
        self.assertEqual(self.process.await_count, 3)

    async def test_rdp_missing_symlink_or_changed_provenance_evidence_refetches(self):
        self.prepare_rdp()
        for mode in ("missing", "symlink", "provenance"):
            with self.subTest(mode=mode):
                query = ["samples", "--query", f"SRAStudy=SRP{100 + len(mode)}", "--fields", "Run,SRAStudy"]
                first = await self.rdp(query)
                self.assertTrue(first["ok"])
                output = next(name for name in first["files"] if name.endswith("rdp_metadata.json"))
                path = self.runtime.workspace / output
                if mode == "missing":
                    path.unlink()
                elif mode == "symlink":
                    target = self.root / "external_rdp.json"
                    target.write_bytes(path.read_bytes())
                    path.unlink()
                    path.symlink_to(target)
                else:
                    path.with_name(path.name + ".provenance.json").write_text("{}")
                second = await self.rdp(query)
                self.assertFalse(second["cache_hit"])
                self.assertNotEqual(first["working_directory"], second["working_directory"])
                for name in first["files"]:
                    await self.assert_registered_read_rejected(name)
        self.assertEqual(self.runtime.metadata_cache_summary()["rdp_invalidations"], 3)

    async def test_rdp_discovery_provenance_is_retained_and_changed_client_code_misses(self):
        self.prepare_rdp()
        args = ["samples", "--query", "SRAStudy=SRP100", "--fields", "Run,SRAStudy"]
        discovery = self.enterContext(patch("agents.sucher.tools.record_skill_discoveries", wraps=record_skill_discoveries))
        first = await self.rdp(args)
        discovery.assert_called_once()
        original_files = discovery.call_args.args[-1]
        self.assertTrue(all(path.is_relative_to(self.runtime.workspace / first["working_directory"]) for path in original_files))
        second = await self.rdp(args)
        self.assertTrue(second["cache_hit"])
        self.assertEqual(first["files"], second["files"])
        discovery.assert_called_once()
        script = self.runtime.skills_root / "riboseq-rdp-database/scripts/rdp_query.py"
        script.write_text("# Changed fixture client\n")
        changed = await self.rdp(args)
        self.assertFalse(changed["cache_hit"])
        self.assertEqual(self.process.await_count, 2)

    async def test_rdp_bad_provenance_failures_and_changed_artifacts_never_hit(self):
        self.prepare_rdp()
        self.rdp_fail = True
        for _ in range(2):
            self.assertFalse((await self.rdp(["fields"]))["ok"])
        self.assertEqual(self.runtime.metadata_cache_summary()["rdp_entries"], 0)
        self.rdp_fail = False
        self.rdp_bad_provenance = True
        for _ in range(2):
            self.assertFalse((await self.rdp(["fields"]))["cache_hit"])
        self.assertEqual(self.runtime.metadata_cache_summary()["rdp_entries"], 0)
        self.rdp_bad_provenance = False
        first = await self.rdp(["fields"])
        output = next(name for name in first["files"] if name.endswith("rdp_metadata.json"))
        (self.runtime.workspace / output).write_text("[]")
        changed = await self.rdp(["fields"])
        self.assertFalse(changed["cache_hit"])
        self.assertNotEqual(first["working_directory"], changed["working_directory"])
        self.assertEqual(self.runtime.metadata_cache_summary()["rdp_invalidations"], 1)

    def test_rdp_unknown_or_ambiguous_arguments_cannot_select_cached_metadata(self):
        self.prepare_rdp()
        script = self.runtime.skills_root / "riboseq-rdp-database/scripts/rdp_query.py"
        invalid = [["samples"], ["fields", "--help"], ["fields", "--timeout", "0"],
                   ["fields", "--unknown", "x"], ["fields", "--output", "results/a", "--output", "results/b"],
                   ["samples", "--query", "limit=10"], ["samples", "--query", "TISSUE=Heart", "--limit", "0"],
                   ["samples", "--query", "TISSUE=Heart", "--fields", "Run,"]]
        for args in invalid:
            with self.subTest(args=args):
                self.assertIsNone(self.runtime._rdp_cache_key("riboseq-rdp-database", script, args))
        self.assertIsNone(self.runtime._rdp_cache_key("literature_search_europepmc", script, ["fields"]))


if __name__ == "__main__":
    unittest.main()
