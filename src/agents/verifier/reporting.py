"""Attach deterministic workflow findings without rewriting extracted claims."""


def reviewed_report(content: str, coverage: dict, verification: dict,
                    skill_execution: dict | None = None) -> str:
    unresolved = skill_execution.get("unresolved", []) if skill_execution else []
    collection_partial = coverage.get("status") in {"partial", "limited"}
    verification_partial = verification.get("status") not in {"passed", "not_applicable"}
    identity_only = verification.get("identity_only_verified", 0) > 0
    if not collection_partial and not verification_partial and not identity_only and not unresolved:
        return content

    notice = (
        "> **Provisional report — not a fully verified, exhaustive dataset inventory.**"
        if collection_partial or verification_partial or unresolved else
        ("> **Identity checks only — biological eligibility and sample matching were not verified.**"
         if verification.get("report_claims_verified", 0) == 0 else
         "> **Some accessions have identity-only checks — they are not verified biological matches.**")
    )
    lines = ["# Workflow review", "", notice, ""]
    if collection_partial:
        enrichment = coverage.get("enrichment", {})
        lines.append(
            f"- Collection: **{coverage['status']}**; "
            f"{enrichment.get('completed', 'unknown')} accessions collected, "
            f"{enrichment.get('pending', 'unknown')} incomplete. See `coverage.json`."
        )
    if unresolved:
        not_executed = sum(issue["status"] == "not_executed" for issue in unresolved)
        failed = sum(issue["status"] == "failed" for issue in unresolved)
        lines.append(
            f"- Extraction skill invocations remain unresolved: **{not_executed} not executed**, "
            f"**{failed} failed**. See `skill-execution.json`."
        )
        for issue in unresolved:
            lines.append(
                f"  - Affected source/skill `{issue['skill']}`, script `{issue['script']}` "
                f"(issue `{issue['id']}`): **{issue['status']}**; "
                f"retry attempts: {issue['retry_attempts']}; error code: `{issue['error_code']}`."
            )
        lines.append(
            "- These are invocation-level gaps, not evidence that an entire database was unsearched "
            "or that a query returned zero hits. Repository coverage cannot be inferred from this ledger; "
            "successful verification of recorded accessions does not resolve these extraction gaps."
        )
    lines.append(
        f"- Independent source verification: **{verification.get('status', 'not_started')}**; "
        f"{verification.get('checked', 0)}/{verification.get('total', 0)} accessions checked, "
        f"{verification.get('pending', 0)} pending."
    )
    if "identity_only_verified" in verification:
        lines.append(
            f"- Identity-only verified outcomes: {verification['identity_only_verified']}; "
            f"report-claim verified accession outcomes: {verification.get('report_claims_verified', 0)}. "
            "Identity confirmation alone does not establish tissue, assay matching or sample-level pairing."
        )
    if verification.get("reason"):
        lines.append(f"- Verification stopped: {verification['reason']}")
    lines.extend([
        f"- Findings and suggested corrections: `{verification.get('report_file', 'verification/report.md')}` "
        f"and `{verification.get('results_file', 'verification/results.jsonl')}`.",
        "- The extraction below is preserved for traceability. Its assertions of verification or completeness "
        "are not authoritative where they conflict with this review; unsupported claims have not been silently corrected.",
        "", "## Unmodified extraction report", "", content,
    ])
    return "\n".join(lines)
