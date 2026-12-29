"""Offline regression tests for opt-in query deadlines and uncapped workers."""

import importlib.util
import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "src/agents/sucher/skill_worker.py"
QUERY = ROOT / "src/skills/riboseq-rdp-database/scripts/rdp_query.py"


def load_query():
    spec = importlib.util.spec_from_file_location("rdp_query_limits_test", QUERY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RdpQueryLimitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.query = load_query()

    def test_default_and_explicit_request_deadlines(self) -> None:
        fields = json.dumps(list(self.query.DEFAULT_FIELDS)).encode()
        for action in ("fields", "samples"):
            for timeout in (None, 1, 120, 7200):
                with self.subTest(action=action, timeout=timeout), TemporaryDirectory() as directory:
                    output = Path(directory) / "result.txt"
                    argv = [action, "--output", str(output)]
                    if action == "samples":
                        argv += ["--query", "TISSUE=Lung", "--limit", "321"]
                    if timeout is not None:
                        argv += ["--timeout", str(timeout)]
                    def response(url, deadline):
                        return {"url": url, "status": 200,
                                "body": fields if url == self.query.FIELDS_URL else b"[]\n"}
                    with patch.object(self.query, "fetch", side_effect=response) as fetch, patch.object(
                        self.query.sys, "stderr", io.StringIO(),
                    ):
                        self.assertEqual(self.query.main(argv), 0)
                    self.assertTrue(all(call.args[1] == timeout for call in fetch.call_args_list))
                    self.assertEqual(fetch.call_count, 2 if action == "samples" else 1)
                    self.assertEqual(output.read_bytes(), b"[]\n" if action == "samples" else fields)
                    provenance = json.loads(output.with_name(output.name + ".provenance.json").read_text())
                    self.assertTrue(provenance["completed"])
                    self.assertEqual(provenance["timeout_seconds"], timeout)
                    self.assertEqual(provenance["coverage"], "unknown")
                    self.assertFalse(provenance["pagination_verified"])
                    if action == "samples":
                        self.assertIn("limit=321", fetch.call_args.args[0])
                        self.assertEqual(provenance["query_limit"], 321)

    def test_default_single_response_limit_is_preserved(self) -> None:
        args = self.query.make_parser().parse_args(["samples", "--query", "TISSUE=Lung"])
        self.assertIsNone(args.timeout)
        self.assertEqual(args.limit, 100)

    def test_timeout_requires_positive_integer_before_execution(self) -> None:
        for action in ("fields", "samples"):
            for value in ("0", "-1", "1.5"):
                argv = [action, "--timeout", value]
                if action == "samples":
                    argv += ["--query", "TISSUE=Lung"]
                with self.subTest(action=action, value=value), patch.object(
                    self.query, "fetch",
                ) as run, patch.object(self.query.sys, "stderr", io.StringIO()):
                    with self.assertRaises(SystemExit) as exc:
                        self.query.main(argv)
                    self.assertEqual(exc.exception.code, 2)
                    run.assert_not_called()

    def test_failed_and_timed_out_output_has_incomplete_provenance(self) -> None:
        for timed_out in (False, True):
            with self.subTest(timed_out=timed_out), TemporaryDirectory() as directory:
                output = Path(directory) / "partial.txt"
                partial = b"partial\x00stdout\n"
                failure = self.query.APIError("timeout" if timed_out else "HTTP 503", url=self.query.FIELDS_URL,
                                              body=partial, timed_out=timed_out,
                                              status=None if timed_out else 503)
                with patch.object(self.query, "fetch", side_effect=failure), patch.object(
                    self.query.sys, "stderr", io.StringIO(),
                ):
                    result = self.query.main(["fields", "--timeout", "5", "--output", str(output)])
                self.assertEqual(result, 124 if timed_out else 1)
                self.assertEqual(output.read_bytes(), partial)
                provenance = json.loads(output.with_name(output.name + ".provenance.json").read_text())
                self.assertFalse(provenance["completed"])
                self.assertEqual(provenance["returncode"], result)
                self.assertEqual(provenance["timed_out"], timed_out)
                self.assertEqual(provenance["coverage"], "unknown")

    def test_timeout_without_output_forwards_partial_stdout(self) -> None:
        stdout = io.TextIOWrapper(io.BytesIO())
        stderr = io.TextIOWrapper(io.BytesIO())
        with patch.object(self.query, "fetch", side_effect=self.query.APIError(
            "timeout", url=self.query.FIELDS_URL, body=b"partial\n", timed_out=True,
        )), patch.object(self.query.sys, "stdout", stdout), patch.object(self.query.sys, "stderr", stderr):
            self.assertEqual(self.query.main(["fields", "--timeout", "5"]), 124)
            self.assertEqual(stdout.buffer.getvalue(), b"partial\n")


class WorkerLimitTests(unittest.TestCase):
    def test_worker_allows_sparse_output_larger_than_32_mib(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            script = root / "large_output.py"
            script.write_text(
                "from pathlib import Path\n"
                "with Path('large.bin').open('wb') as output:\n"
                "    output.truncate(33 * 1024 * 1024)\n",
                encoding="utf-8",
            )
            process = subprocess.run(
                [sys.executable, "-B", "-s", str(WORKER), str(script)],
                cwd=workspace, capture_output=True, text=True, timeout=15, check=False,
            )
            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertEqual((workspace / "large.bin").stat().st_size, 33 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
