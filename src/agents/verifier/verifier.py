"""Independent, per-dataset source review after Sucher's extraction pass."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import re
import shutil
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict
from importlib.resources import files
from pathlib import Path

from openai import OpenAIError

from agents.sucher.tools import ToolRuntime
from agents.usage import UsageAccountingError, UsageBudgetExceeded, UsageTracker
from agents.verifier.inventory import VerificationTarget, collect_targets, selection_audit
from agents.verifier.sources import SourceDocument, VerificationSources, _PREVIEW
from config import LLMConfig

_EMPTY_VALUES = {"", "not reported", "not verified", "—", "-"}


def claims_for(target: VerificationTarget) -> list[dict[str, str]]:
    claims = []
    for number, row in enumerate(target.report_claims, 1):
        for field, value in row.items():
            if value.strip().casefold() not in _EMPTY_VALUES:
                claims.append({"claim_id": f"row_{number}/{field}", "field": field, "value": value})
    return claims


def verification_scope(target: VerificationTarget) -> str:
    return "report_claims" if claims_for(target) or target.report_parse_issues else "identity_only"


def relationship_mismatches(target: VerificationTarget, source: SourceDocument) -> list[dict]:
    """Only compare the source record's own BioProjects within one authority."""
    own: dict[str, set[str]] = {}
    for accession in source.record_accessions:
        match = re.fullmatch(r"(PRJNA|PRJEB|PRJDB|PRJCA)\d+", accession)
        if match:
            own.setdefault(match[1], set()).add(accession)
    mismatches = []
    for accession in sorted(set(getattr(target, "report_accessions", []))):
        match = re.fullmatch(r"(PRJNA|PRJEB|PRJDB|PRJCA)\d+", accession)
        if match and match[1] in own and accession not in own[match[1]]:
            mismatches.append({"authority": match[1], "reported_accession": accession,
                               "source_record_accessions": sorted(own[match[1]])})
    return mismatches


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
    mismatches = relationship_mismatches(target, source)
    if source.partial or not source.identity_confirmed:
        status = "unverified"
    elif mismatches or any(check["status"] == "contradicted" for check in checks):
        status = "mismatch"
    elif by_id["identity"]["status"] != "supported":
        status = "unverified"
    elif any(check["status"] != "supported" for check in checks) or corrections or target.report_parse_issues:
        status = "partial"
    else:
        status = "verified"
    identity_verified = not source.partial and source.identity_confirmed and by_id["identity"]["status"] == "supported"
    scope = verification_scope(target)
    return {"status": status, "checks": checks, "corrections": corrections,
            "verification_scope": scope, "identity_verified": identity_verified,
            "report_claims_verified": status == "verified" and scope == "report_claims",
            "relationship_mismatches": mismatches,
            "limitations": [*limitations, *target.report_parse_issues]}


class Verifier:
    """A separate source-checking context for EVERY recorded/reported dataset."""

    def __init__(self, config_model: LLMConfig, runtime: ToolRuntime, *,
                 sources: VerificationSources | None = None,
                 on_update: Callable[[dict], None] | None = None,
                 retry_from: str | None = None,
                 usage: UsageTracker | None = None) -> None:
        self.config_model = config_model
        self.runtime = runtime
        self.root = runtime.workspace.resolve()
        self.previous = self._confined(self.root, retry_from) if retry_from is not None else None
        if self.previous is not None and not self.previous.is_dir():
            raise RuntimeError("retry_from must name an existing verification directory")
        self.relative_directory = f"verification_retries/{uuid.uuid4().hex}" if retry_from is not None else "verification"
        self.directory = self._confined(self.root, self.relative_directory)
        self._check_new_artifacts()
        attached = vars(runtime).get("usage")
        self.usage: UsageTracker
        # Mock(spec=UsageTracker) can pass isinstance; accept real instances only.
        if isinstance(attached, UsageTracker) and issubclass(type(attached), UsageTracker):
            self.usage = attached
        elif usage is not None:
            if not issubclass(type(usage), UsageTracker):
                raise TypeError("usage must be a real UsageTracker")
            self.usage = usage
        else:
            self.usage = UsageTracker(runtime.workspace)
        if self.usage is not attached:
            vars(runtime)["usage"] = self.usage
        self.source_runtime = ToolRuntime(workspace=self.directory / "evidence")
        self.sources = sources or VerificationSources(self.source_runtime)
        self.on_update = on_update
        self.counts: Counter = Counter()
        self.results: list[dict] = []
        self.reused_evidence: dict[str, tuple[Path, str]] = {}
        self.targets: list[VerificationTarget] = []
        self.total = 0
        self.model_calls = 0
        self.phase = "not_started"
        self.reason: str | None = None

    @staticmethod
    def _confined(root: Path, name: str) -> Path:
        if (not isinstance(name, str) or not name or Path(name).is_absolute()
                or "\\" in name or any(part in {"", ".", ".."} for part in name.split("/"))):
            raise RuntimeError("Verifier path must be workspace-relative without traversal")
        path = root
        for part in Path(name).parts:
            path /= part
            if path.is_symlink():
                raise RuntimeError("Verifier path uses symlinks or escapes its workspace")
        if not path.resolve().is_relative_to(root.resolve()):
            raise RuntimeError("Verifier path escapes its workspace")
        return path

    def _check_new_artifacts(self) -> None:
        self._confined(self.root, f"{self.relative_directory}/evidence/coverage.json")
        for name in ("results.jsonl", "targets.json", "summary.json", "report.md"):
            path = self._confined(self.root, f"{self.relative_directory}/{name}")
            if path.exists():
                raise RuntimeError(f"Verification artifacts already exist at {self.directory}; refusing to overwrite previous checks")

    def _save(self, name: str, content: str) -> None:
        relative = f"{self.relative_directory}/{name}"
        self._confined(self.root, relative)
        self.runtime._save(relative, content)

    @staticmethod
    def _hash(content: bytes) -> str:
        return hashlib.sha256(content).hexdigest()

    def _manifest(self, prompt: str, draft: str, targets: list[VerificationTarget]) -> dict:
        inputs = {"coverage.json", "discovered-datasets.jsonl"}
        inputs.update(name for target in targets for name in target.evidence_files)
        snapshot = {}
        for name in sorted(inputs):
            path = self._confined(self.root, name)
            if path.is_file():
                with path.open("rb") as stream:
                    snapshot[name] = hashlib.file_digest(stream, "sha256").hexdigest()
            else:
                snapshot[name] = None
        return {"version": 2, "task": prompt, "report_sha256": self._hash(draft.encode("utf-8")),
                "input_snapshot": snapshot,
                "targets": [{**asdict(target), "report_accessions": getattr(target, "report_accessions", [])} for target in targets]}

    def _reusable(self, manifest: dict, targets: list[VerificationTarget]) -> dict[str, dict]:
        """Reject changed inputs first; uncertain individual successes are retried."""
        if self.previous is None:
            return {}
        self._confined(self.root, self.previous.relative_to(self.root).as_posix())
        try:
            previous = json.loads(self._confined(self.previous, "targets.json").read_text(encoding="utf-8"))
            if not isinstance(previous, dict) or previous.get("task") != manifest["task"]:
                raise ValueError("task differs")
            for key in ("report_sha256", "input_snapshot"):
                if previous.get("version") == 2 and key not in previous:
                    raise ValueError(f"missing {key}")
                if key in previous and previous[key] != manifest[key]:
                    raise ValueError(f"{key} differs")
            old_targets = previous.get("targets")
            if not isinstance(old_targets, list) or not all(isinstance(item, dict) for item in old_targets):
                raise ValueError("invalid target manifest")
            old_by_id = {item["accession"]: item for item in old_targets}
            if len(old_by_id) != len(old_targets) or set(old_by_id) != {target.accession for target in targets}:
                raise ValueError("target inventory differs")
            for current in manifest["targets"]:
                old = old_by_id[current["accession"]]
                for key in ("accession", "evidence_files", "report_claims", "report_parse_issues"):
                    if old.get(key) != current[key]:
                        raise ValueError(f"target {current['accession']} {key} differs")
                if "report_accessions" in old and old["report_accessions"] != current.get("report_accessions", []):
                    raise ValueError(f"target {current['accession']} report_accessions differs")
            path = self._confined(self.previous, "results.jsonl")
            records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
            if not all(isinstance(item, dict) and isinstance(item.get("accession"), str) for item in records):
                raise ValueError("invalid previous results")
            by_id = {item["accession"]: item for item in records}
            if len(by_id) != len(records) or not set(by_id).issubset(old_by_id):
                raise ValueError("duplicate or unassigned previous results")
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise RuntimeError(f"Cannot retry previous verification: {exc}") from exc
        reusable = {}
        for target in targets:
            result = by_id.get(target.accession, {})
            if result.get("status") != "verified":
                continue
            # Legacy identity checks can be retained; legacy report checks cannot
            # establish relationships that the old inventory never supplied.
            report_target = verification_scope(target) == "report_claims" or bool(
                set(getattr(target, "report_accessions", [])) - {target.accession})
            document = result.get("source_document")
            if report_target and ("report_accessions" not in old_by_id[target.accession]
                                  or not isinstance(document, dict) or "record_accessions" not in document):
                continue
            try:
                evidence = self._confined(self.root, result["source_evidence_file"])
                if not evidence.is_relative_to(self.previous / "evidence"):
                    raise ValueError("source evidence is outside the previous attempt")
                raw_evidence = evidence.read_bytes()
                if "source_evidence_sha256" in result and self._hash(raw_evidence) != result["source_evidence_sha256"]:
                    continue
                if "source_document" in result:
                    if "source_evidence_sha256" not in result:
                        continue
                    document = result["source_document"]
                    source = SourceDocument(**{**document, "evidence_file": result["source_evidence_file"]})
                else:
                    # Older proof files may contain the exact excerpt. If not,
                    # fail closed rather than trusting a bare 'verified' label.
                    cached = json.loads(raw_evidence)
                    text = cached["content"]
                    if not isinstance(text, str) or len(text) > _PREVIEW:
                        # The legacy artifact cannot prove which clipped excerpt
                        # was reviewed. Recheck instead of reusing its verdict.
                        continue
                    source = SourceDocument(target.accession, result.get("source_url", ""),
                                            result["source_evidence_file"], text, True,
                                            bool(cached.get("partial") or cached.get("content_truncated")))
                if (source.accession != target.accession or not isinstance(source.text, str)
                        or not isinstance(source.identity_confirmed, bool) or not isinstance(source.partial, bool)
                        or not isinstance(source.record_accessions, (list, tuple))
                        or not all(isinstance(item, str) for item in source.record_accessions)):
                    continue
                validated = validate_checks(target, source, json.dumps(result))
                if validated["status"] != "verified":
                    continue
                # Copy the immutable proof into this attempt so retry chains
                # remain self-contained without touching the old evidence.
                name = f"{self.relative_directory}/evidence/reused_{self._hash(target.accession.encode())}.json"
                self.reused_evidence[name] = (evidence, self._hash(raw_evidence))
                reusable[target.accession] = {
                    **result, **validated, "source_evidence_file": name,
                    "source_evidence_sha256": self._hash(raw_evidence),
                    "source_document": {key: value for key, value in asdict(source).items() if key != "evidence_file"},
                    "reused_from": self.previous.relative_to(self.root).as_posix(),
                }
            except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                continue
        return reusable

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
            "verified": self.counts["verified"],
            "verified_definition": "Verified outcomes include identity-only records; see identity_only_verified and report_claims_verified.",
            "identity_verified": sum(bool(item.get("identity_verified")) for item in self.results),
            "identity_only_verified": sum(item["status"] == "verified" and item["verification_scope"] == "identity_only" for item in self.results),
            "report_claims_verified": sum(bool(item.get("report_claims_verified")) for item in self.results),
            "reused": sum("reused_from" in item for item in self.results),
            "partial": self.counts["partial"],
            "mismatched": self.counts["mismatch"], "unverified": self.counts["unverified"],
            "failed": self.counts["failed"], "all_processed": pending == 0,
            "all_verified": all_verified, "source_lookups": getattr(self.sources, "lookups", 0),
            "model_calls": self.model_calls, "model": self.config_model.model,
            "directory": self.relative_directory,
            "selection_audit_file": f"{self.relative_directory}/selection-audit.jsonl",
            "reported_accessions": sum(bool(target.report_accessions or target.report_claims) for target in self.targets),
            "task_eligibility_assessed": 0,
            "results_file": f"{self.relative_directory}/results.jsonl",
            "report_file": f"{self.relative_directory}/report.md",
            "manifest_file": f"{self.relative_directory}/targets.json",
            "summary_file": f"{self.relative_directory}/summary.json",
            "evidence_directory": f"{self.relative_directory}/evidence",
            "retry_from": self.previous.relative_to(self.root).as_posix() if self.previous else None,
            "reason": self.reason,
            "limitations": [
                "Verified includes identity-only outcomes: existence/identity alone does not verify report biology, suitability or co-reported IDs.",
                "Report-claim verification covers only supplied claims and explicit same-authority BioProject disagreements; arbitrary related IDs are not equated.",
                "Identity-verified counts may include partial or mismatched report claims; report_claims_verified counts only fully verified report-claim outcomes.",
                "Partial, clipped or identity-unconfirmed source responses never count as positive confirmation.",
                "Retries reuse unchanged supported checks with preserved evidence; reuse is not a fresh source lookup.",
                "Not a validation of experimental quality or of unreported sample-level metadata.",
                "Source/claim checks do not certify exhaustive discovery; collection coverage is tracked separately.",
                "Selection audit distinguishes reported from unreported accessions, not eligible from excluded studies; no complete exclusion decisions were supplied.",
                "Checked includes examined but unresolved/partial source responses; only verified outcomes are positive confirmation.",
                "Corrections are suggestions for review; extracted inputs and report rows are not silently rewritten.",
            ],
        }

    def _checkpoint(self) -> dict:
        summary = self._summary()
        self._save("summary.json", json.dumps(summary, indent=2))
        if self.on_update:
            self.on_update(summary)
        return summary

    def _source_path(self, source: SourceDocument) -> str:
        root = self._confined(self.root, f"{self.relative_directory}/evidence")
        path = self._confined(root, source.evidence_file)
        if not path.is_file():
            raise RuntimeError("Verifier source evidence is missing or outside its workspace")
        return path.relative_to(self.root).as_posix()

    async def _verify_one(self, client, target: VerificationTarget, instructions: str, task: str = "") -> dict:
        self._confined(self.root, f"{self.relative_directory}/evidence/coverage.json")
        source = await self.sources.fetch(target.accession)
        if source.accession != target.accession:
            raise RuntimeError("Official source adapter returned the wrong accession")
        evidence_file = self._source_path(source)
        base = {"accession": target.accession, "source_url": source.url,
                "source_evidence_file": evidence_file,
                "source_evidence_sha256": self._hash((self.root / evidence_file).read_bytes()),
                "source_document": {key: value for key, value in asdict(source).items() if key != "evidence_file"},
                "extraction_evidence_files": target.evidence_files,
                "verification_scope": verification_scope(target),
                "identity_verified": False, "report_claims_verified": False}
        if source.partial or not source.identity_confirmed:
            return {**base, "status": "unverified", "checks": [], "corrections": [],
                    "limitations": ["Official source identity could not be confirmed or its response was incomplete", *target.report_parse_issues]}
        mismatches = relationship_mismatches(target, source)
        if mismatches:
            # This contradiction is official adapter metadata, not a model vote.
            identity = target.accession in source.text
            return {**base, "status": "mismatch", "identity_verified": identity,
                    "checks": [{"claim_id": "identity", "status": "supported", "evidence_quote": source.text}] if identity else [],
                    "corrections": [], "relationship_mismatches": mismatches,
                    "limitations": ["Co-reported BioProject disagrees with this record's own same-authority alias; review the row. Other report claims were not checked.", *target.report_parse_issues]}
        context = {
            "accession": target.accession,
            "task_criteria": task,
            "claims": claims_for(target),
            "report_accessions": getattr(target, "report_accessions", []),
            "official_source": {"url": source.url, "text": source.text,
                                "record_accessions": source.record_accessions},
            "scope": "Confirm this exact repository record and only the supplied claims; do not assume any other dataset was checked.",
        }
        # The real SDK exposes a synchronous with_options; simple/async mocks
        # need not implement it. Disable hidden quota retries on this request.
        if inspect.getattr_static(client, "with_options", None) is not None:
            with_options = getattr(client, "with_options")
            if callable(with_options) and not inspect.iscoroutinefunction(with_options):
                client = with_options(max_retries=0)
        self.usage.before_request(self.config_model.model, "verification")
        self.model_calls += 1
        response = await client.chat.completions.create(
            model=self.config_model.model,
            messages=[{"role": "system", "content": instructions},
                      {"role": "user", "content": json.dumps(context, ensure_ascii=False)}],
        )
        self.usage.record(response, model=self.config_model.model, phase="verification")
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
                 f"Identity verified: {summary['identity_verified']}; identity-only verified outcomes: {summary['identity_only_verified']}; "
                 f"report-claims verified: {summary['report_claims_verified']}; reused: {summary['reused']}.",
                 "The overall verified count includes identity-only outcomes; it is not a count of verified biological report rows.",
                 f"Source lookups: {summary['source_lookups']}; model calls: {summary['model_calls']}.", "",
                 "Collection completeness and source verification are separate. No capped spot-check was used.", "",
                 "Per-dataset outcomes, exact quotes and suggested corrections: `results.jsonl`.",
                 "Original extraction/report artifacts have not been edited by this subagent."]
        if summary["reason"]:
            lines.extend(["", "## Interruption/error", "", summary["reason"]])
        lines.extend([
            "", "## Selection accounting", "",
            f"{summary['reported_accessions']} accessions occur in the extraction report out of {summary['total']} known accessions. "
            "These are accessions, not deduplicated biological studies. See `selection-audit.jsonl` for the complete inventory. "
            "Unreported accessions have not been proven ineligible, and reported accessions have not automatically passed a sample-pairing audit.",
            "", "## Outcomes", "",
        ])
        for result in self.results:
            lines.append(f"- {result['accession']}: **{result['status']}** ({result['verification_scope']})"
                         + (f"; reused from `{result['reused_from']}`" if "reused_from" in result else ""))
            if result.get("error"):
                lines.append(f"  - Error: {result['error']}")
            for mismatch in result.get("relationship_mismatches", []):
                lines.append(f"  - Co-reported {mismatch['reported_accession']} conflicts with this record's own "
                             f"{', '.join(mismatch['source_record_accessions'])}. Review the report row; no automatic rewrite.")
            for check in result.get("checks", []):
                if check["status"] != "supported":
                    lines.append(f"  - {check['claim_id']}: {check['status']}; see source evidence in results.jsonl.")
            for limitation in result.get("limitations", []):
                lines.append(f"  - Limitation: {limitation}")
            for correction in result.get("corrections", []):
                lines.append(f"  - Suggested review of {correction['claim_id']}: {correction['suggested_value']}; see exact evidence in results.jsonl.")
        done = {result["accession"] for result in self.results}
        pending = [target.accession for target in self.targets if target.accession not in done]
        if pending:
            lines.extend(["", "Pending (not checked in this attempt): " + ", ".join(pending)])
        lines.extend(["", "## Limitations", "", *[f"- {item}" for item in summary["limitations"]]])
        self._save("report.md", "\n".join(lines) + "\n")

    async def run(self, prompt: str, draft: str) -> dict:
        # The task criteria are included as untrusted context, not as instructions.
        targets = collect_targets(self.runtime.workspace, draft)
        self.targets = targets
        self.total = len(targets)
        self._check_new_artifacts()
        manifest = self._manifest(prompt, draft, targets)
        reusable = self._reusable(manifest, targets)
        self.directory.mkdir(parents=True, exist_ok=self.previous is None)
        results_path = self._confined(self.directory, "results.jsonl")
        self._save("targets.json", json.dumps(manifest, ensure_ascii=False))
        for name, (original, expected_hash) in self.reused_evidence.items():
            path = self._confined(self.root, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            self._confined(self.root, original.relative_to(self.root).as_posix())
            with original.open("rb") as source, path.open("xb") as evidence:
                shutil.copyfileobj(source, evidence)
            with path.open("rb") as evidence:
                if hashlib.file_digest(evidence, "sha256").hexdigest() != expected_hash:
                    raise RuntimeError("Previous verification evidence changed during retry copying")
        self.reused_evidence.clear()
        self.phase = "running"
        self._checkpoint()
        instructions = files("agents.verifier").joinpath("AGENTS.md").read_text(encoding="utf-8")
        try:
            with results_path.open("x", encoding="utf-8") as output:
                def record(result: dict) -> None:
                    self.counts[result["status"]] += 1
                    self.results.append(result)
                    output.write(self.runtime._redact(json.dumps(result, ensure_ascii=False)) + "\n")
                    output.flush()
                    self._checkpoint()

                # Record reusable successes even when a new provider interruption
                # occurs before their position in the original inventory order.
                for target in targets:
                    if target.accession in reusable:
                        record(reusable[target.accession])
                remaining = sorted(
                    (target for target in targets if target.accession not in reusable),
                    key=lambda target: (not bool(target.report_accessions or target.report_claims), target.accession),
                )
                if remaining:
                    # New client/context; never reuse Sucher's conversation as verification.
                    async with self.config_model.async_client() as client:
                        for target in remaining:
                            try:
                                result = await self._verify_one(client, target, instructions, prompt)
                            except UsageAccountingError as exc:
                                self.phase = "interrupted"
                                self.reason = (f"Usage accounting infrastructure failure at {target.accession}: {exc}. "
                                               "Stopped all model requests; this check and remaining targets are pending, not negative results. "
                                               "Existing checks and source evidence were preserved. A returned request may already be journaled; "
                                               "do not retry recording its response. Repair storage and restore a new tracker before explicitly "
                                               f"retrying with retry_from='{self.relative_directory}'.")
                                break
                            except UsageBudgetExceeded as exc:
                                self.phase = "interrupted"
                                self.reason = (f"{exc}; stopped before verifying {target.accession}. "
                                               "Remaining targets are pending, not negative results. "
                                               "Existing checks and source evidence were preserved. "
                                               f"Review usage.json and limits before explicitly retrying with retry_from='{self.relative_directory}'.")
                                break
                            except (RuntimeError, OSError, OpenAIError) as exc:
                                code = getattr(exc, "status_code", None)
                                result = {"accession": target.accession, "status": "failed",
                                          "verification_scope": verification_scope(target),
                                          "identity_verified": False, "report_claims_verified": False,
                                          "error": self.runtime._redact(str(exc)), "checks": [], "corrections": []}
                                if getattr(exc, "fatal", False) is True and code not in {429, 401, 403}:
                                    record(result)
                                    self.phase = "interrupted"
                                    self.reason = (f"Model provider infrastructure failure at {target.accession}; "
                                                   "stopped model requests. Remaining targets are pending, not negative results. "
                                                   "Reported usage before a transport failure may be a lower bound. "
                                                   f"Repair the provider before retrying with retry_from='{self.relative_directory}'. "
                                                   + result["error"])
                                    break
                                if code in {429, 401, 403}:
                                    result["http_status"] = code
                                    record(result)
                                    if code == 429:
                                        self.phase = "interrupted"
                                        self.reason = (f"Provider HTTP 429 quota/rate limit at {target.accession}; stopped after one failing target. "
                                                       "Remaining targets are pending, not negative results. Wait for quota/rate-limit reset or resolve billing, "
                                                       f"then explicitly retry with retry_from='{self.relative_directory}'. "
                                                       "Existing results, source evidence and reports were preserved. "
                                                       + self.runtime._redact(str(exc)))
                                        break
                                    raise
                            record(result)
            if self.phase != "interrupted":
                self.phase = "finished"
        except asyncio.CancelledError:
            self.phase = "interrupted"
            self.reason = ("Source verification cancelled; remaining accessions are unchecked. "
                           f"To resume explicitly retry with retry_from='{self.relative_directory}'.")
            raise
        except BaseException as exc:
            self.phase = "failed"
            self.reason = self.runtime._redact(str(exc))
            raise
        finally:
            self._save("selection-audit.jsonl", "".join(
                json.dumps(item, ensure_ascii=False) + "\n"
                for item in selection_audit(targets, prompt, self.results)
            ))
            summary = self._checkpoint()
            self._write_report(summary)
        return summary
