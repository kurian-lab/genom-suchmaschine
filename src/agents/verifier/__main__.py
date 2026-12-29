"""Verify an existing, finished extraction without rerunning discovery."""

import argparse
import asyncio
import json
from pathlib import Path

from openai import OpenAIError

from agents.progress import ProgressReporter
from agents.sucher.tools import ToolRuntime
from agents.verifier.reporting import reviewed_report
from agents.verifier.verifier import Verifier
from config import get_config_llm, get_verifier_config


def _load_skill_execution(workspace: Path) -> dict | None:
    """Read saved extraction gaps without relying on a fresh runtime's history."""
    path = workspace / "skill-execution.json"
    if path.is_symlink() or not path.resolve().is_relative_to(workspace):
        raise RuntimeError("Skill execution ledger path escapes the workspace or uses a symlink")
    if not path.exists():
        return None
    summary = json.loads(path.read_text(encoding="utf-8"))
    invalid = "Invalid skill-execution.json summary"
    if (not isinstance(summary, dict)
            or not isinstance(summary.get("status"), str)
            or summary["status"] not in {"untracked", "complete", "partial"}
            or not isinstance(summary.get("issues"), list)
            or not isinstance(summary.get("unresolved"), list)
            or type(summary.get("recovered")) is not int or summary["recovered"] < 0
            or summary.get("file") != "skill-execution.json"):
        raise RuntimeError(invalid)
    for issue in [*summary["issues"], *summary["unresolved"]]:
        if (not isinstance(issue, dict)
                or any(not isinstance(issue.get(key), str) or not issue[key].strip()
                       for key in ("id", "skill", "script", "status"))
                or issue["status"] not in {"not_executed", "failed", "recovered"}
                or not isinstance(issue.get("original_args"), list)
                or not all(isinstance(arg, str) for arg in issue["original_args"])
                or type(issue.get("retry_attempts")) is not int or issue["retry_attempts"] < 0
                or any(key not in issue or (issue[key] is not None and not isinstance(issue[key], str))
                       for key in ("error_code", "error"))):
            raise RuntimeError(invalid)
    issues = summary["issues"]
    unresolved = [issue for issue in issues if issue["status"] != "recovered"]
    expected_status = "untracked" if not issues else ("partial" if unresolved else "complete")
    if (len({issue["id"] for issue in issues}) != len(issues)
            or summary["unresolved"] != unresolved
            or summary["recovered"] != len(issues) - len(unresolved)
            or summary["status"] != expected_status):
        raise RuntimeError(invalid)
    return summary


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=Path,
                        help="Existing results/sucher_* directory after extraction has ended.")
    parser.add_argument("--task", default=None,
                        help="Original research criteria; retries default to the saved task.")
    parser.add_argument("--retry-from", default=None,
                        help="Workspace-relative previous verification directory. Writes a new attempt without overwriting it.")
    parser.add_argument("--progress-interval", type=float, default=30.0,
                        help="Seconds between stderr progress updates (default: 30).")
    parser.add_argument("--quiet-progress", action="store_true", help="Hide progress messages.")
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
        task = args.task
        if args.retry_from is not None:
            previous = Verifier._confined(workspace, args.retry_from)
            manifest_path = Verifier._confined(previous, "targets.json")
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(manifest, dict) or not isinstance(manifest.get("task"), str):
                raise RuntimeError("Previous verification has no valid saved task")
            if task is None:
                task = manifest["task"]
        if task is None:
            task = "Verify each extracted dataset against its official source."
        skill_execution = _load_skill_execution(workspace)
        unresolved = skill_execution["unresolved"] if skill_execution else []
        runtime = ToolRuntime(workspace=workspace)

        coverage = runtime.coverage_summary()
        enrichment = coverage["enrichment"] if coverage["status"] != "untracked" else {}
        current = {"phase": "verifying", "activity": "checking official sources and report claims",
                   "scope": coverage["coverage_scope"],
                   "discovered": enrichment.get("discovered"), "catalogued": enrichment.get("completed"),
                   "pending": enrichment.get("pending"), "failed": enrichment.get("failed"),
                   "discovery_complete": coverage["discovery"]["status"] == "complete"}
        progress = ProgressReporter(lambda: current, interval=args.progress_interval,
                                    enabled=not args.quiet_progress)

        def update(summary: dict) -> None:
            current["verification"] = summary
            if summary["status"] not in {"not_started", "running"}:
                current["phase"] = f"verification_{summary['status']}"
            progress.report()
            status["source_verification"] = summary
            status["source_verification_complete"] = summary.get("all_verified", False)
            if skill_execution is not None:
                status["skill_execution"] = skill_execution
            if summary["status"] in {"partial", "failed", "interrupted"}:
                status["status"] = "partial"
                status["reason"] = (
                    f"Independent source verification is {summary['status']}; "
                    f"inspect {summary.get('report_file', 'verification/report.md')}. "
                    + (summary.get("reason") or "Unsupported or unchecked claims remain.")
                )
            elif summary["status"] in {"passed", "not_applicable"}:
                if unresolved:
                    status["status"] = "partial"
                    status["reason"] = (
                        f"{len(unresolved)} extraction skill invocation(s) remain unresolved; "
                        "inspect skill-execution.json. Successful source verification does not resolve "
                        "these extraction gaps."
                    )
                    if status.get("collection_complete") is False:
                        status["reason"] += " Collection completeness remains unconfirmed; inspect coverage.json."
                elif status.get("collection_complete"):
                    status["status"] = status.get("execution_status", "report_returned")
                    status["reason"] = None
                elif status.get("collection_complete") is False:
                    status["status"] = "partial"
                    status["reason"] = (
                        "Collection completeness remains unconfirmed; inspect coverage.json. "
                        "See the latest source verification summary for its scope."
                    )
            runtime._save("status.json", json.dumps(status, indent=2))

        retry_options = {"retry_from": args.retry_from} if args.retry_from is not None else {}
        verifier = Verifier(get_verifier_config(get_config_llm()), runtime,
                            on_update=update, **retry_options)
        async def run() -> dict:
            async with progress:
                return await verifier.run(task, draft)

        summary = asyncio.run(run())
        directory = summary.get("directory")
        if directory:
            reviewed_path = f"{directory}/reviewed-report.md"
            Verifier._confined(workspace, reviewed_path)
            runtime._save(reviewed_path, reviewed_report(draft, coverage, summary, skill_execution))
            status["reviewed_response_file"] = reviewed_path
            runtime._save("status.json", json.dumps(status, indent=2))
    except (RuntimeError, OSError, ValueError, OpenAIError) as exc:
        parser.error(ToolRuntime._redact(str(exc)))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
