"""Independent, per-dataset source review after Sucher's extraction pass."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict
from importlib.resources import files
from pathlib import Path

from openai import OpenAIError

from agents.sucher.tools import ToolRuntime
from agents.verifier.inventory import VerificationTarget, collect_targets
from agents.verifier.sources import SourceDocument, VerificationSources
from config import OpenCodeConfig

_EMPTY_VALUES = {"", "not reported", "not verified", "—", "-"}


def claims_for(target: VerificationTarget) -> list[dict[str, str]]:
    claims = []
    for number, row in enumerate(target.report_claims, 1):
        for field, value in row.items():
            if value.strip().casefold() not in _EMPTY_VALUES:
                claims.append({"claim_id": f"row_{number}/{field}", "field": field, "value": value})
    return claims


def validate_checks(target: VerificationTarget, source: SourceDocument, raw: str) -> dict:
    """Derive a verdict; a model cannot certify unsupported IDs or quotations."""
    try:
        result = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise RuntimeError("Verifier model did not return valid JSON") from exc
    if not isinstance(result, dict) or result.get("accession") != target.accession:
        raise RuntimeError("Verifier response does not match the assigned accession")
    expected = {"identity", *(claim["claim_id"] for claim in claims_for(target))}
    checks = result.get("checks")
    if not isinstance(checks, list) or not all(isinstance(check, dict) for check in checks):
        raise RuntimeError("Verifier response is missing its claim checks")
    ids = [check.get("claim_id") for check in checks]
    if any(not isinstance(key, str) for key in ids) or len(set(ids)) != len(ids) or set(ids) != expected:
        raise RuntimeError("Verifier must check exactly the assigned claim IDs without duplicates")
    for check in checks:
        status, quote = check.get("status"), check.get("evidence_quote")
        if not isinstance(status, str) or status not in {"supported", "contradicted", "not_reported"} or not isinstance(quote, str):
            raise RuntimeError("Invalid verifier claim status or quote")
        if status in {"supported", "contradicted"}:
            if not quote.strip() or quote not in source.text:
                raise RuntimeError("Verifier supplied a quote absent from the official source excerpt")
        if check["claim_id"] == "identity" and status == "supported" and target.accession not in quote:
            raise RuntimeError("The identity quote must contain the assigned accession")
    corrections = result.get("corrections", [])
    limitations = result.get("limitations", [])
    if not isinstance(corrections, list) or not isinstance(limitations, list) or not all(isinstance(item, str) for item in limitations):
        raise RuntimeError("Invalid verifier corrections or limitations")
    for correction in corrections:
        if (not isinstance(correction, dict) or not isinstance(correction.get("claim_id"), str)
                or correction["claim_id"] not in expected
                or not isinstance(correction.get("suggested_value"), str)
                or not correction["suggested_value"].strip()
                or not isinstance(correction.get("evidence_quote"), str)
                or not correction["evidence_quote"].strip()
                or correction["evidence_quote"] not in source.text):
            raise RuntimeError("Verifier correction lacks an assigned claim and exact source evidence")
    by_id = {check["claim_id"]: check for check in checks}
    if source.partial or not source.identity_confirmed:
        status = "unverified"
    elif by_id["identity"]["status"] == "contradicted" or any(check["status"] == "contradicted" for check in checks):
        status = "mismatch"
    elif by_id["identity"]["status"] != "supported":
        status = "unverified"
    elif any(check["status"] != "supported" for check in checks) or corrections or target.report_parse_issues:
        status = "partial"
    else:
        status = "verified"
    return {"status": status, "checks": checks, "corrections": corrections,
            "limitations": [*limitations, *target.report_parse_issues]}


class Verifier:
    """A separate source-checking context for EVERY recorded/reported dataset."""

    def __init__(self, config_model: OpenCodeConfig, runtime: ToolRuntime, *,
                 sources: VerificationSources | None = None,
                 on_update: Callable[[dict], None] | None = None) -> None:
        self.config_model = config_model
        self.runtime = runtime
        self.directory = runtime.workspace / "verification"
        for path in (self.directory, self.directory / "evidence",
                     self.directory / "evidence" / "coverage.json"):
            if not path.resolve().is_relative_to(runtime.workspace.resolve()):
                raise RuntimeError("Verifier path escapes the results directory")
        for name in ("results.jsonl", "targets.json", "summary.json", "report.md"):
            path = self.directory / name
            if path.exists() or path.is_symlink():
                raise RuntimeError(f"Verification artifacts already exist at {self.directory}; refusing to overwrite previous checks")
        self.source_runtime = ToolRuntime(workspace=self.directory / "evidence")
        self.sources = sources or VerificationSources(self.source_runtime)
        self.on_update = on_update
        self.counts: Counter = Counter()
        self.total = 0
        self.model_calls = 0
        self.phase = "not_started"
        self.reason: str | None = None

    def _summary(self) -> dict:
        attempted = sum(self.counts.values())
        pending = self.total - attempted
        checked = attempted - self.counts["failed"]
        all_verified = self.total > 0 and self.counts["verified"] == self.total
        if self.phase in {"running", "interrupted", "failed"}:
            status = self.phase
        elif not self.total:
            status = "not_applicable"
        elif all_verified:
            status = "passed"
        elif checked:
            status = "partial"
        else:
            status = "failed"
        return {
            "status": status, "verification_level": "source",
            "scope": "all recorded discovery/linked/requested accessions and reported dataset IDs",
            "total": self.total, "attempted": attempted, "checked": checked,
            "unchecked": self.total - checked, "pending": pending,
            "verified": self.counts["verified"], "partial": self.counts["partial"],
            "mismatched": self.counts["mismatch"], "unverified": self.counts["unverified"],
            "failed": self.counts["failed"], "all_processed": pending == 0,
            "all_verified": all_verified, "source_lookups": getattr(self.sources, "lookups", 0),
            "model_calls": self.model_calls, "model": self.config_model.model,
            "results_file": "verification/results.jsonl", "report_file": "verification/report.md",
            "manifest_file": "verification/targets.json", "reason": self.reason,
            "limitations": [
                "Verified means official record identity and supplied report claims supported by the fetched source excerpt.",
                "Not a validation of experimental quality or of unreported sample-level metadata.",
                "Source/claim checks do not certify exhaustive discovery; collection coverage is tracked separately.",
                "Checked includes examined but unresolved/partial source responses; only verified outcomes are positive confirmation.",
                "Corrections are suggestions for review; extracted inputs and report rows are not silently rewritten.",
            ],
        }

    def _checkpoint(self) -> dict:
        summary = self._summary()
        self.runtime._save("verification/summary.json", json.dumps(summary, indent=2))
        if self.on_update:
            self.on_update(summary)
        return summary

    def _source_path(self, source: SourceDocument) -> str:
        path = (self.source_runtime.workspace / source.evidence_file).resolve()
        if not path.is_relative_to(self.source_runtime.workspace.resolve()) or not path.is_file():
            raise RuntimeError("Verifier source evidence is missing or outside its workspace")
        return str(path.relative_to(self.runtime.workspace.resolve()))

    async def _verify_one(self, client, target: VerificationTarget, instructions: str, task: str = "") -> dict:
        source = await self.sources.fetch(target.accession)
        if source.accession != target.accession:
            raise RuntimeError("Official source adapter returned the wrong accession")
        evidence_file = self._source_path(source)
        base = {"accession": target.accession, "source_url": source.url,
                "source_evidence_file": evidence_file, "extraction_evidence_files": target.evidence_files}
        if source.partial or not source.identity_confirmed:
            return {**base, "status": "unverified", "checks": [], "corrections": [],
                    "limitations": ["Official source identity could not be confirmed or its response was incomplete"]}
        context = {
            "accession": target.accession,
            "task_criteria": task,
            "claims": claims_for(target),
            "official_source": {"url": source.url, "text": source.text},
            "scope": "Confirm this exact repository record and only the supplied claims; do not assume any other dataset was checked.",
        }
        self.model_calls += 1
        response = await client.chat.completions.create(
            model=self.config_model.model,
            messages=[{"role": "system", "content": instructions},
                      {"role": "user", "content": json.dumps(context, ensure_ascii=False)}],
        )
        if not response.choices:
            raise RuntimeError("Verifier model returned no response")
        choice = response.choices[0]
        message = choice.message
        if message.refusal or getattr(message, "tool_calls", None) or choice.finish_reason == "length":
            raise RuntimeError("Verifier model refused, requested unavailable tools, or returned truncated output")
        return {**base, **validate_checks(target, source, message.content)}

    def _write_report(self, summary: dict) -> None:
        lines = ["# Independent source verification", "",
                 f"Status: **{summary['status']}**", "",
                 f"Datasets: {summary['total']}; checked: {summary['checked']}; unchecked: {summary['unchecked']}; "
                 f"verified: {summary['verified']}; pending: {summary['pending']}.",
                 f"Source lookups: {summary['source_lookups']}; model calls: {summary['model_calls']}.", "",
                 "Collection completeness and source verification are separate. No capped spot-check was used.", "",
                 "Per-dataset outcomes, exact quotes and suggested corrections: `results.jsonl`.",
                 "Original extraction/report artifacts have not been edited by this subagent.", "",
                 "## Limitations", "", *[f"- {item}" for item in summary["limitations"]]]
        if summary["reason"]:
            lines.extend(["", f"Interruption/error: {summary['reason']}"])
        self.runtime._save("verification/report.md", "\n".join(lines) + "\n")

    async def run(self, prompt: str, draft: str) -> dict:
        # The task criteria are included as untrusted context, not as instructions.
        targets = collect_targets(self.runtime.workspace, draft)
        self.total = len(targets)
        self.directory.mkdir(parents=True, exist_ok=True)
        results_path = self.directory / "results.jsonl"
        if any((self.directory / name).exists() for name in ("results.jsonl", "targets.json", "summary.json", "report.md")):
            raise RuntimeError(f"Verification artifacts already exist at {self.directory}; refusing to overwrite previous checks")
        self.runtime._save("verification/targets.json", json.dumps({
            "task": prompt, "targets": [asdict(target) for target in targets],
        }, ensure_ascii=False))
        self.phase = "running"
        self._checkpoint()
        instructions = files("agents.verifier").joinpath("AGENTS.md").read_text(encoding="utf-8")
        try:
            with results_path.open("x", encoding="utf-8") as output:
                if targets:
                    # New client/context; never reuse Sucher's conversation as verification.
                    async with self.config_model.async_client() as client:
                        for target in targets:
                            try:
                                result = await self._verify_one(client, target, instructions, prompt)
                            except (RuntimeError, OSError, OpenAIError) as exc:
                                result = {"accession": target.accession, "status": "failed",
                                          "error": self.runtime._redact(str(exc)), "checks": [], "corrections": []}
                                fatal = isinstance(exc, OpenAIError) and getattr(exc, "status_code", None) in {401, 403}
                                if fatal:
                                    self.counts["failed"] += 1
                                    output.write(self.runtime._redact(json.dumps(result, ensure_ascii=False)) + "\n")
                                    output.flush()
                                    raise
                            self.counts[result["status"]] += 1
                            output.write(self.runtime._redact(json.dumps(result, ensure_ascii=False)) + "\n")
                            output.flush()
                            self._checkpoint()
            self.phase = "finished"
        except asyncio.CancelledError:
            self.phase = "interrupted"
            self.reason = "Source verification cancelled; remaining accessions are unchecked"
            raise
        except BaseException as exc:
            self.phase = "failed"
            self.reason = self.runtime._redact(str(exc))
            raise
        finally:
            summary = self._checkpoint()
            self._write_report(summary)
        return summary
