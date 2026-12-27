import importlib.util
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from agents.sucher.tools import ToolRuntime
from skills.scienceskillscommon.http_client import HttpClient


class SkillClientTests(unittest.TestCase):
    def test_api_references_cannot_change_origin(self) -> None:
        client = HttpClient("https://www.ebi.ac.uk/europepmc/webservices/rest/", qps=1)
        for url in (
            "//127.0.0.1:8000/probe/fullTextXML",
            "https://www.ebi.ac.uk.evil.example/search",
            "https://evil.example/",
            "https://user@www.ebi.ac.uk/search",
            "https://www.ebi.ac.uk:444/search",
            "http://www.ebi.ac.uk/search",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                client._resolve_url(url)
        self.assertEqual(
            client._resolve_url("PMC123/fullTextXML"),
            "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC123/fullTextXML",
        )

    def test_arxiv_emits_one_json_object_for_zero_or_multiple_hits(self) -> None:
        with TemporaryDirectory() as directory:
            runtime = ToolRuntime(workspace=Path(directory))
            script = runtime.skills_root / "literature_search_arxiv/scripts/search_arxiv.py"
            spec = importlib.util.spec_from_file_location("arxiv_test_client", script)
            module = importlib.util.module_from_spec(spec)
            with patch.object(sys, "path", [str(runtime.skills_root), *sys.path]):
                spec.loader.exec_module(module)
            self.assertTrue(module._BASE_URL.startswith("https://"))
            args = SimpleNamespace(query="hiPSC", id_list=None, start=0,
                                   max_results=2, sort_by=None, sort_order=None)
            for count in (0, 2):
                entries = "".join(f"<entry><id>https://arxiv.org/abs/{i}</id><title>Paper {i}</title></entry>" for i in range(count))
                xml = f'<feed xmlns="http://www.w3.org/2005/Atom">{entries}</feed>'.encode()
                output = io.StringIO()
                with patch.object(module._CLIENT, "fetch_bytes", return_value=xml), redirect_stdout(output):
                    module.search_arxiv(args)
                parsed = json.loads(output.getvalue())
                self.assertEqual(parsed["results_count"], count)
                self.assertEqual(len(parsed["papers"]), count)
                (runtime.workspace / "stdout.txt").write_text(output.getvalue(), encoding="utf-8")
                result = runtime.read_result("stdout.txt", format="json", records_path="papers")
                self.assertEqual(result["total_matches"], count)


if __name__ == "__main__":
    unittest.main()
