"""Verify an existing, finished extraction without rerunning discovery."""

import argparse
import asyncio
import json
from pathlib import Path

from openai import OpenAIError

from agents.sucher.tools import ToolRuntime
from agents.verifier.verifier import Verifier
from config import get_config_llm, get_verifier_config


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=Path,
                        help="Existing results/sucher_* directory after extraction has ended.")
    parser.add_argument("--task", default="Verify each extracted dataset against its official source.",
                        help="Original research criteria, when needed to interpret report claims.")
    args = parser.parse_args(argv)
    workspace = args.workspace.resolve()
    if not workspace.is_dir():
        parser.error("Workspace directory does not exist")
    try:
        for name in ("status.json", "extraction-report.md", "response.md", "coverage.json",
                     "discovered-datasets.jsonl", "verification"):
            path = workspace / name
            if not path.resolve().is_relative_to(workspace):
                raise RuntimeError("Workspace report/status path escapes the results directory")
        status_path = workspace / "status.json"
        status = json.loads(status_path.read_text(encoding="utf-8")) if status_path.exists() else {}
        if not isinstance(status, dict):
            raise RuntimeError("Invalid workspace status")
        if status.get("execution_status", status.get("status")) in {"running", "verifying"}:
            parser.error("Extraction or verification is still running; wait for it to finish before verifying this workspace")
        report = workspace / "extraction-report.md"
        if not report.exists():
            report = workspace / "response.md"
        if not report.is_file():
            parser.error("No completed extraction report found; expected extraction-report.md or response.md")
        draft = report.read_text(encoding="utf-8")
        runtime = ToolRuntime(workspace=workspace)

        def update(summary: dict) -> None:
            status["source_verification"] = summary
            status["source_verification_complete"] = summary.get("all_verified", False)
            if summary["status"] in {"partial", "failed", "interrupted"}:
                status["status"] = "partial"
                status["reason"] = "Independent source verification is incomplete or found unsupported claims; inspect verification/report.md"
            runtime._save("status.json", json.dumps(status, indent=2))

        verifier = Verifier(get_verifier_config(get_config_llm()), runtime, on_update=update)
        summary = asyncio.run(verifier.run(args.task, draft))
    except (RuntimeError, OSError, ValueError, OpenAIError) as exc:
        parser.error(ToolRuntime._redact(str(exc)))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
