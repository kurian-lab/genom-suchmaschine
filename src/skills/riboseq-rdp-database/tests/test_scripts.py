"""Tests that never contact the live RDP website."""
from __future__ import annotations

import json
import importlib.util
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


q = load("rdp_query", "rdp_query.py")
d = load("rdp_download", "rdp_download.py")


class QueryTests(unittest.TestCase):
    def test_fields_response(self):
        self.assertEqual(q.decode_fields(b'["TISSUE", "ScientificName"]'), ["TISSUE", "ScientificName"])
        self.assertIn("ScientificName", q.DEFAULT_FIELDS)
        self.assertNotIn("ORGANISM", q.DEFAULT_FIELDS)

    def test_samples_filter_preserves_values(self):
        self.assertEqual(q.parse_query("TISSUE=Brain tissue"), ("TISSUE", "Brain tissue"))
        raw = json.dumps([{"TISSUE": "Brain tissue", "CELL_LINE": ""}]).encode()
        self.assertEqual(q.validate_samples(raw, "TISSUE", "Brain tissue", ["TISSUE", "CELL_LINE"], 100), 1)

    def test_invalid_query(self):
        for query in ("TISSUE=", "TISSUE", "=Heart", "fields=Heart"):
            with self.subTest(query=query), self.assertRaises(ValueError):
                q.parse_query(query)


class DownloadTests(unittest.TestCase):
    def test_safe_url(self):
        self.assertEqual(d.safe_url("https://rdp.ucc.ie/dataset", {"rdp.ucc.ie"}),
                         "https://rdp.ucc.ie/dataset")
        for url in ("http://rdp.ucc.ie/file", "https://localhost/file", "https://evil.test/file",
                    "https://rdp.ucc.ie:444/file", "https://user:pass@rdp.ucc.ie/file",
                    "file:///etc/passwd", "https://127.0.0.1/file"):
            with self.subTest(url=url), self.assertRaises(d.DownloadError):
                d.safe_url(url, {"rdp.ucc.ie"})

    def test_path_traversal(self):
        for name in ("../evil", "C:\\test", "", ".secret", "x/y"):
            with self.subTest(name=name), self.assertRaises(d.DownloadError):
                d.safe_filename(name)
        self.assertEqual(d.safe_filename("SRR12345.bam"), "SRR12345.bam")

    def test_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.csv"
            path.write_text("url,filename\nhttps://rdp.ucc.ie/a,S1.bam\n", encoding="utf-8")
            self.assertEqual(d.read_manifest(path), [("https://rdp.ucc.ie/a", "S1.bam")])
            path.write_text("url,filename\nhttps://rdp.ucc.ie/a,../bad\n", encoding="utf-8")
            with self.assertRaises(d.DownloadError):
                d.read_manifest(path)

    def test_empty_manifest_is_not_downloadable(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.csv"
            path.write_text("url,filename\n", encoding="utf-8")
            with self.assertRaises(d.DownloadError):
                d.read_manifest(path)


if __name__ == "__main__":
    unittest.main()
