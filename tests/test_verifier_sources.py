"""Offline official-source tests: runtime mocks persist real evidence, never network."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from agents.verifier.sources import SourceDocument, VerificationSources


class FakeRuntime:
    def __init__(self, workspace, responses, *, wrapper=False):
        self.workspace = workspace
        self.responses = list(responses)
        self.calls = []
        self.wrapper = wrapper

    async def execute(self, name, arguments):
        assert name == "web_fetch"
        args = json.loads(arguments)
        self.calls.append(args)
        item = self.responses.pop(0)
        result = {"url": args["url"], "status": 200, "partial": False,
                  "content_truncated": False, "text_truncated": False, **item}
        evidence = f"web_fetch_{len(self.calls)}.json"
        (self.workspace / evidence).write_text(json.dumps(result), encoding="utf-8")
        preview = {key: value for key, value in result.items() if key != "content"}
        preview.update(ok=True, evidence_file=evidence)
        if self.wrapper:
            name = f"tool_{len(self.calls)}.json"
            (self.workspace / name).write_text(json.dumps(preview), encoding="utf-8")
            return json.dumps({"ok": True, "truncated": True, "preview": "incomplete",
                               "evidence_file": name})
        return json.dumps(preview)


def content(value, **flags):
    return {"content": json.dumps(value) if isinstance(value, dict) else value, **flags}


def search(*uids):
    return content({"esearchresult": {"count": str(len(uids)), "idlist": list(uids)}})


def summary(records):
    return content({"result": {"uids": list(records), **records}})


class VerificationSourcesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name)
        self.now = 0.0
        self.delays = []

    async def sleep(self, delay):
        self.delays.append(delay)
        self.now += delay

    def adapter(self, *responses, wrapper=False):
        self.runtime = FakeRuntime(self.workspace, responses, wrapper=wrapper)
        return VerificationSources(self.runtime, clock=lambda: self.now, sleep=self.sleep)

    async def test_geo_unique_exact_record_and_raw_wrapper_evidence(self):
        adapter = self.adapter(search("1", "2"), summary({
            "1": {"accession": "GDS99", "title": "mentions GSE12"},
            "2": {"accession": "GSE12", "title": "target", "description": "x" * 25_000},
        }), wrapper=True)
        result = await adapter.fetch(" gse12 ")
        self.assertIsInstance(result, SourceDocument)
        self.assertEqual(result.accession, "GSE12")
        self.assertTrue(result.identity_confirmed)
        self.assertFalse(result.partial)
        self.assertEqual(result.evidence_file, "web_fetch_2.json")
        self.assertNotIn("GDS99", result.text)
        self.assertLess(len(result.text), 20_000)
        self.assertEqual(self.runtime.calls[0]["params"]["term"], "GSE12[ACCN]")
        self.assertEqual(self.runtime.calls[1]["params"]["id"], "1,2")
        self.assertEqual(self.delays, [0.35])

    async def test_geo_absent_ambiguous_mismatch_and_incomplete(self):
        cases = [
            [search()],
            [search("1"), summary({"1": {"accession": "GSE120"}})],
            [search("1", "2"), summary({"1": {"accession": "GSE12"}, "2": {"accession": "GSE12"}})],
            [search("1", "2"), summary({"1": {"accession": "GSE12"}})],
            [content({"esearchresult": {"count": "2", "idlist": ["1"]}})],
                        [search("1"), content({"result": {"uids": [["1"]]}})],
        ]
        for responses in cases:
            with self.subTest(responses=responses), self.assertRaises(RuntimeError):
                await self.adapter(*responses).fetch("GSE12")

    async def test_ena_primary_secondary_and_namespaces(self):
        for accession in ("SRP1", "ERP1", "DRP1", "PRJNA1", "PRJEB1", "PRJDB1"):
            xml = f'''<STUDY_SET xmlns="urn:test"><STUDY><IDENTIFIERS>
                <PRIMARY_ID>OTHER</PRIMARY_ID><SECONDARY_ID>{accession}</SECONDARY_ID>
                </IDENTIFIERS><DESCRIPTOR><STUDY_TITLE>target</STUDY_TITLE></DESCRIPTOR>
                </STUDY><STUDY><IDENTIFIERS><PRIMARY_ID>SRP999</PRIMARY_ID></IDENTIFIERS></STUDY></STUDY_SET>'''
            result = await self.adapter(content(xml)).fetch(accession)
            self.assertTrue(result.identity_confirmed)
            self.assertNotIn("SRP999", result.text)
            self.assertEqual(self.runtime.calls[0]["url"], f"https://www.ebi.ac.uk/ena/browser/api/xml/{accession}")
        result = await self.adapter(content('<PROJECT><IDENTIFIERS><PRIMARY_ID>PRJNA2</PRIMARY_ID></IDENTIFIERS></PROJECT>')).fetch("PRJNA2")
        self.assertTrue(result.identity_confirmed)

    async def test_ena_rejects_samples_mentions_duplicates_and_entities(self):
        for xml in (
            '<SAMPLE><IDENTIFIERS><PRIMARY_ID>SRP1</PRIMARY_ID></IDENTIFIERS></SAMPLE>',
            '<STUDY><TITLE>SRP1</TITLE><SAMPLE><IDENTIFIERS><PRIMARY_ID>SRP1</PRIMARY_ID></IDENTIFIERS></SAMPLE></STUDY>',
            '<SET>' + '<STUDY><IDENTIFIERS><PRIMARY_ID>SRP1</PRIMARY_ID></IDENTIFIERS></STUDY>' * 2 + '</SET>',
            '<!DOCTYPE x [<!ENTITY a "SRP1">]><STUDY/>',
            '<broken',
        ):
            with self.subTest(xml=xml), self.assertRaises(RuntimeError):
                await self.adapter(content(xml)).fetch("SRP1")

    async def test_biostudies_root_identity_only(self):
        for accession in ("E-MTAB-1", "E-GEOD-2", "E-MEXP-3"):
            result = await self.adapter(content({"acc": accession, "section": {"title": "Study"}})).fetch(accession)
            self.assertTrue(result.identity_confirmed)
            self.assertIn("/biostudies/api/v1/studies/", result.url)
        for record in ({"acc": "E-MTAB-11"}, {"section": {"acc": "E-MTAB-1"}},
                       {"acc": "E-MTAB-1", "accession": "E-MTAB-2"}):
            with self.subTest(record=record), self.assertRaises(RuntimeError):
                await self.adapter(content(record)).fetch("E-MTAB-1")
        result = await self.adapter(content({"accession": "E-MTAB-1"})).fetch("E-MTAB-1")
        self.assertTrue(result.identity_confirmed)

    async def test_ngdc_browse_families_exact_rows_and_small_text(self):
        for accession, path in (("CRA1", "gsa"), ("HRA1", "gsa-human"), ("PRJCA1", "bioproject")):
            html = f'<html><h1>{accession}</h1><script>secret</script><table><tr><th>Accession:</th><td>{accession}</td></tr></table><p>public metadata</p></html>'
            result = await self.adapter(content(html)).fetch(accession)
            self.assertTrue(result.identity_confirmed)
            self.assertEqual(result.url, f"https://ngdc.cncb.ac.cn/{path}/browse/{accession}")
            self.assertNotIn("<", result.text)
            self.assertNotIn("secret", result.text)
        result = await self.adapter(content('<h1>CRA1</h1><table><tr><th>Accession</th><td>CRA1</td></tr>'
                                            '<tr><th>BioProject accession</th><td>PRJCA2</td></tr></table>')).fetch("CRA1")
        self.assertTrue(result.identity_confirmed)
        result = await self.adapter(content('<h1>PRJCA1</h1><dl><dt>Project accession</dt><dd>PRJCA1</dd></dl>')).fetch("PRJCA1")
        self.assertTrue(result.identity_confirmed)

    async def test_ngdc_redirect_and_related_record_rows_cannot_confirm_identity(self):
        html = '<h1>CRA999</h1><h2>Related studies</h2><table><tr><th>Accession</th><td>CRA1</td></tr></table>'
        with self.assertRaisesRegex(RuntimeError, 'different primary record route'):
            await self.adapter(content(html, url='https://ngdc.cncb.ac.cn/gsa/browse/CRA999')).fetch('CRA1')
        with self.assertRaisesRegex(RuntimeError, 'primary heading'):
            await self.adapter(content(html)).fetch('CRA1')
        only_related = '<h1>CRA1</h1><h2>Related studies</h2><table><tr><th>Accession</th><td>CRA1</td></tr></table>'
        result = await self.adapter(content(only_related)).fetch('CRA1')
        self.assertFalse(result.identity_confirmed)
        ambiguous = '<table><tr><th>Accession</th><td>CRA1</td></tr></table>'
        result = await self.adapter(content(ambiguous)).fetch('CRA1')
        self.assertFalse(result.identity_confirmed)

    async def test_omix_primary_metadata_and_geo_gds_are_supported(self):
        html = '<h1>OMIX123</h1><table><tr><th>OMIX ID</th><td>OMIX123</td></tr></table>'
        result = await self.adapter(content(html)).fetch('OMIX123')
        self.assertTrue(result.identity_confirmed)
        self.assertEqual(result.url, 'https://ngdc.cncb.ac.cn/omix/release/OMIX123')
        result = await self.adapter(search('1'), summary({'1': {'accession': 'GDS1'}})).fetch('GDS1')
        self.assertTrue(result.identity_confirmed)

    async def test_ngdc_mentions_are_not_identity_and_gates_not_bypassed(self):
        result = await self.adapter(content('<p>Related study CRA1. ' + 'x' * 30_000 + '</p>')).fetch("CRA1")
        self.assertFalse(result.identity_confirmed)
        self.assertLess(len(result.text), 20_000)
        for html in ('<tr><th>Accession</th><td>CRA10</td></tr>',
                     '<p>CAPTCHA</p>', '<p>Record not found</p>', '<p>Sign in to access</p>', ''):
            with self.subTest(html=html), self.assertRaises(RuntimeError):
                await self.adapter(content(html)).fetch("CRA1")

    async def test_partial_sources_never_certify(self):
        for flag in ({"partial": True}, {"content_truncated": True}, {"status": 206}):
            for accession, body in (("GSE1", '{"esearchresult":'),
                                    ("SRP1", '<STUDY>'), ("E-MTAB-1", '{"acc":'),
                                    ("CRA1", '<table><tr><th>Accession</th><td>CRA1</td></tr></table>')):
                with self.subTest(flag=flag, accession=accession):
                    result = await self.adapter(content(body, **flag), wrapper=True).fetch(accession)
                    self.assertTrue(result.partial)
                    self.assertFalse(result.identity_confirmed)
        result = await self.adapter(search("1"), summary({"1": {"accession": "GSE1"}}) | {"partial": True}).fetch("GSE1")
        self.assertTrue(result.partial)
        self.assertFalse(result.identity_confirmed)

    async def test_preview_truncation_is_not_source_truncation(self):
        result = await self.adapter(content({"acc": "E-MTAB-1"}, truncated=True,
                                            text_truncated=True), wrapper=True).fetch("E-MTAB-1")
        self.assertTrue(result.identity_confirmed)
        self.assertFalse(result.partial)

    async def test_invalid_accessions_never_fetch(self):
        adapter = self.adapter()
        for accession in ("GSM1", "SRR1", "PRJZZ1", "https://evil.test/GSE1", "GSE1/../../x",
                          "GSE1?url=https://evil.test", "GSE1\nX", "", None):
            with self.subTest(accession=accession), self.assertRaises(RuntimeError):
                await adapter.fetch(accession)
        self.assertEqual(self.runtime.calls, [])

    async def test_official_family_final_host_enforced(self):
        for url in ("https://evil.test/x", "https://www.ebi.ac.uk.evil.test/x",
                    "http://www.ebi.ac.uk/x", "https://www.ebi.ac.uk:444/x",
                    "https://user@www.ebi.ac.uk/x", "https://ngdc.cncb.ac.cn/x"):
            with self.subTest(url=url), self.assertRaises(RuntimeError):
                await self.adapter(content({"acc": "E-MTAB-1"}, url=url)).fetch("E-MTAB-1")

    async def test_unsafe_missing_corrupt_and_oversize_cache(self):
        adapter = self.adapter()
        outside = self.workspace.parent / (self.workspace.name + "-outside.json")
        outside.write_text('{"content":"private"}', encoding="utf-8")
        self.addCleanup(outside.unlink)
        (self.workspace / "link.json").symlink_to(outside)
        for name in (str(outside), "../" + outside.name, "link.json", "missing.json"):
            with self.subTest(name=name), self.assertRaises(RuntimeError):
                adapter._cached(name)
        (self.workspace / "broken.json").write_text("not JSON", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            adapter._cached("broken.json")
        (self.workspace / "large.json").write_bytes(b" " * (16 * 1024 * 1024 + 1))
        with self.assertRaises(RuntimeError):
            adapter._cached("large.json")

    async def test_runtime_failures_and_missing_evidence(self):
        adapter = self.adapter()
        for response in ('not JSON', '{"ok":false,"error":"failure"}',
                         '{"ok":true,"text":"preview only"}', '[]'):
            self.runtime.execute = AsyncMock(return_value=response)
            with self.subTest(response=response), self.assertRaises(RuntimeError):
                await adapter.fetch("SRP1")

    async def test_per_host_pacing_and_serialization(self):
        adapter = self.adapter(content({"acc": "E-MTAB-1"}), content({"acc": "E-MTAB-2"}))
        await asyncio.gather(adapter.fetch("E-MTAB-1"), adapter.fetch("E-MTAB-2"))
        self.assertEqual(self.delays, [1.1])


if __name__ == "__main__":
    unittest.main()
