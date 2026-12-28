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

    def test_default_and_explicit_subprocess_deadlines(self) -> None:
        for action in ("fields", "samples"):
            for timeout in (None, 1, 120, 7200):
                with self.subTest(action=action, timeout=timeout), TemporaryDirectory() as directory:
                    output = Path(directory) / "result.txt"
                    argv = [action, "--output", str(output)]
                    if action == "samples":
                        argv += ["--query", "TISSUE=Lung", "--limit", "321"]
                    if timeout is not None:
                        argv += ["--timeout", str(timeout)]
                    process = subprocess.CompletedProcess([], 0, stdout=b"raw\n", stderr=b"")
                    with patch.object(self.query.shutil, "which", return_value="RDP-Tools"), patch.object(
                        self.query.subprocess, "run", return_value=process,
                    ) as run, patch.object(self.query.sys, "stderr", io.StringIO()):
                        self.assertEqual(self.query.main(argv), 0)
                    self.assertEqual(run.call_args.kwargs, {
                        "stdout": subprocess.PIPE, "stderr": subprocess.PIPE,
                        "timeout": timeout, "check": False,
                    })
                    self.assertEqual(output.read_bytes(), b"raw\n")
                    provenance = json.loads(output.with_name(output.name + ".provenance.json").read_text())
                    self.assertTrue(provenance["completed"])
                    self.assertEqual(provenance["timeout_seconds"], timeout)
                    self.assertEqual(provenance["coverage"], "unknown")
                    if action == "samples":
                        self.assertEqual(run.call_args.args[0][-2:], ["--limit", "321"])
                        self.assertEqual(provenance["query_limit"], 321)

    def test_default_upstream_single_query_limit_is_preserved(self) -> None:
        args = self.query.make_parser().parse_args(["samples", "--query", "TISSUE=Lung"])
        self.assertIsNone(args.timeout)
        self.assertEqual(self.query.build_cli_args(args)[-2:], ["--limit", "100"])

    def test_timeout_requires_positive_integer_before_execution(self) -> None:
        for action in ("fields", "samples"):
            for value in ("0", "-1", "1.5"):
                argv = [action, "--timeout", value]
                if action == "samples":
                    argv += ["--query", "TISSUE=Lung"]
                with self.subTest(action=action, value=value), patch.object(
                    self.query.subprocess, "run",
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
                failure = subprocess.TimeoutExpired("RDP-Tools", 5, output=partial, stderr=b"details\n")
                process = subprocess.CompletedProcess([], 7, stdout=partial, stderr=b"details\n")
                with patch.object(self.query.shutil, "which", return_value="RDP-Tools"), patch.object(
                    self.query.subprocess, "run", side_effect=failure if timed_out else None,
                    return_value=process,
                ), patch.object(self.query.sys, "stderr", io.TextIOWrapper(io.BytesIO())):
                    result = self.query.main(["fields", "--timeout", "5", "--output", str(output)])
                self.assertEqual(result, 124 if timed_out else 7)
                self.assertEqual(output.read_bytes(), partial)
                provenance = json.loads(output.with_name(output.name + ".provenance.json").read_text())
                self.assertFalse(provenance["completed"])
                self.assertEqual(provenance["returncode"], result)
                self.assertEqual(provenance["timed_out"], timed_out)
                self.assertEqual(provenance["coverage"], "unknown")

    def test_timeout_without_output_forwards_partial_stdout(self) -> None:
        stdout = io.TextIOWrapper(io.BytesIO())
        stderr = io.TextIOWrapper(io.BytesIO())
        with patch.object(self.query.shutil, "which", return_value="RDP-Tools"), patch.object(
            self.query.subprocess, "run",
            side_effect=subprocess.TimeoutExpired("RDP-Tools", 5, output=b"partial\n"),
        ), patch.object(self.query.sys, "stdout", stdout), patch.object(self.query.sys, "stderr", stderr):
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
