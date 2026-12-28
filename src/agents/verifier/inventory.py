"""Build the complete, offline source-verification inventory without reading exports."""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

# Study/project identifiers, deliberately not sample, run, DOI or PubMed IDs.
_ACCESSION = re.compile(
    r"(?<![A-Z0-9_])(?:GSE\d+|GDS\d+|OMIX\d+|[SED]RP\d+|PRJ[A-Z]+\d+|[CH]RA\d+|E-[A-Z]+-\d+|S-BSST\d+)"
    r"(?![A-Z0-9_])", re.IGNORECASE,
)
_LIST_FIELDS = (
    "discovered", "requested", "search_hits", "linked", "linked_accessions",
    "pending_accessions", "failed_accessions", "missing_accessions",
)


@dataclass
class VerificationTarget:
    accession: str
    evidence_files: list[str] = field(default_factory=list)
    report_claims: list[dict[str, str]] = field(default_factory=list)
    report_parse_issues: list[str] = field(default_factory=list)
    report_accessions: list[str] = field(default_factory=list)


def _ids(text: str) -> set[str]:
    return {match.group().upper() for match in _ACCESSION.finditer(text)}


def _object(value: object, location: str) -> dict:
    if not isinstance(value, dict):
        raise TypeError(f"{location} must be an object")
    return value


def _structured_id(value: str) -> str:
    # These are identifier fields, not free text. Preserve unsupported adapters'
    # identifiers whole instead of extracting a supported-looking substring.
    value = value.strip()
    if not value or any(character.isspace() for character in value):
        raise ValueError("Structured accession must be a nonempty identifier without whitespace")
    return value.upper()


def _list_ids(value: object, location: str) -> set[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"{location} must be a list of accession strings")
    return {_structured_id(item) for item in value}


def _record_ids(record: dict, location: str) -> set[str]:
    accessions: set[str] = set()
    for key in _LIST_FIELDS:
        if key in record:
            accessions.update(_list_ids(record[key], f"{location}.{key}"))
    if "projects" in record:
        projects = _object(record["projects"], f"{location}.projects")
        for accession, project in projects.items():
            _object(project, f"{location}.projects.{accession}")
            accessions.add(_structured_id(accession))
    return accessions


def _snapshot_ids(state: dict) -> set[str]:
    accessions = _record_ids(state, "coverage")
    if "discovery" in state:
        discovery = _object(state["discovery"], "discovery")
        queries = discovery.get("queries", [])
        if not isinstance(queries, list):
            raise ValueError("discovery.queries must be a list")
        for query in queries:
            query = _object(query, "discovery query")
            if "accessions" in query:
                accessions.update(_list_ids(query["accessions"], "query.accessions"))
    if "enrichment" in state:
        enrichment = _object(state["enrichment"], "enrichment")
        # The runtime uses *_accessions alongside numeric counters. Accept older
        # list-valued pending/failed/missing fields as well, but never scan prose.
        for key in ("pending", "failed", "missing"):
            if isinstance(enrichment.get(key), list):
                accessions.update(_list_ids(enrichment[key], f"enrichment.{key}"))
        accessions.update(_record_ids(
            {key: value for key, value in enrichment.items()
             if key in _LIST_FIELDS and key not in {"discovered", "requested"}},
            "enrichment",
        ))
    return accessions


def _evidence_path(workspace: Path, source: str) -> str | None:
    path = Path(source)
    # Runtime sources can be absolute or relative to its working directory;
    # portable ledgers may instead use workspace-relative paths.
    candidates = [path] if path.is_absolute() else [workspace / path, path]
    for candidate in candidates:
        try:
            resolved = candidate.resolve(strict=True)
            resolved.relative_to(workspace)
            if resolved.is_file():
                return resolved.relative_to(workspace).as_posix()
        except (OSError, RuntimeError, ValueError):
            continue
    return None


def _cells(line: str) -> list[str]:
    """Split Markdown cells, respecting backslash-escaped pipes."""
    line = line.strip()
    cells: list[str] = []
    cell: list[str] = []
    backslashes = 0
    for character in line:
        if character == "|" and backslashes % 2 == 0:
            cells.append("".join(cell).strip())
            cell = []
        else:
            if character == "|":
                cell.pop()  # Remove only the pipe's escaping backslash.
            cell.append(character)
        backslashes = backslashes + 1 if character == "\\" else 0
    cells.append("".join(cell).strip())
    if line.startswith("|"):
        cells.pop(0)
    if line.endswith("|") and not cell:
        cells.pop()
    return cells


def _header_key(header: str) -> str:
    return re.sub(r"[^a-z0-9]", "", header.lower())


def _dataset_column(header: str) -> bool:
    return _header_key(header) in {
        "databaseidurl", "databaseid", "datasetidurl", "datasetid",
        "datasetaccession", "datasetaccessions", "accession", "accessions",
    }


def _report_rows(
    draft: str,
) -> tuple[bool, list[tuple[set[str], dict[str, str], list[str]]], list[str]]:
    lines = draft.splitlines()
    rows: list[tuple[set[str], dict[str, str], list[str]]] = []
    outside: list[str] = []
    found_table = False
    index = 0
    while index < len(lines):
        headers = _cells(lines[index])
        separator = _cells(lines[index + 1]) if index + 1 < len(lines) else []
        dataset_columns = [i for i, header in enumerate(headers) if _dataset_column(header)]
        if (len(headers) < 2 or len(separator) != len(headers)
                or not all(re.fullmatch(r":?-{3,}:?", cell) for cell in separator)):
            outside.append(lines[index])
            index += 1
            continue
        found_table = True
        index += 2
        while index < len(lines) and "|" in lines[index] and lines[index].strip():
            line = lines[index].strip()
            values = _cells(line)
            if dataset_columns:
                accessions = set().union(*(
                    _ids(values[i]) for i in dataset_columns if i < len(values)
                ))
                if len(values) != len(headers):
                    # Do not align a broken row's values with biological columns.
                    # Preserve the statement and flag it, then process later rows.
                    claims = {"Unparsed report row": line}
                    issues = [(
                        f"malformed report row at line {index + 1}: "
                        f"expected {len(headers)} cells, found {len(values)}"
                    )]
                else:
                    claims = {
                        header: value for i, (header, value) in enumerate(zip(headers, values))
                        if i not in dataset_columns and _header_key(header) not in {
                            "rank", "dataqualityrank", "qualityrank",
                        }
                    }
                    issues = []
                rows.append((accessions, claims, issues))
            # Unrelated table bodies must never enter the plaintext fallback.
            index += 1
    return found_table, rows, outside


def _identity_only(statement: str) -> bool:
    remainder = re.sub(r"https?://\S+", "", statement, flags=re.IGNORECASE)
    remainder = _ACCESSION.sub("", remainder)
    remainder = re.sub(
        r"\b(?:report\s+shortlist|datasets?|accessions?|and|or)\b",
        "", remainder, flags=re.IGNORECASE,
    )
    return not re.search(r"\w", remainder)


def _explicit_report_statement(statement: str) -> bool:
    if re.search(r"\bdatasets?\s*\*{0,2}\s*:", statement, re.IGNORECASE):
        return True
    if re.search(
        r"\b(?:organism|species|tissue|cell line|sample condition|condition category|"
        r"development stage|dataset description|publication DOI)\s*(?:=|:|\bis\b)",
        statement, re.IGNORECASE,
    ):
        return True
    subject = _ACCESSION.match(statement.lstrip(" -*0123456789.\t"))
    if subject:
        predicate = subject.string[subject.end():].lstrip()
        return bool(re.match(r"(?::|is\b|has\b|contains\b|includes\b)", predicate, re.IGNORECASE))
    return False


def selection_audit(targets: list[VerificationTarget], task: str,
                    outcomes: list[dict]) -> list[dict]:
    """Account for every known accession without inventing exclusion decisions."""
    results = {result["accession"]: result for result in outcomes}
    audit = []
    for target in targets:
        reported = bool(target.report_accessions or target.report_claims)
        result = results.get(target.accession, {})
        audit.append({
            "accession": target.accession,
            "task": task,
            "report_selection": "reported" if reported else "not_reported",
            "selection_reason": (
                "Present in the extraction report; inclusion is not independent confirmation of eligibility."
                if reported else
                "No per-accession exclusion decision recorded; omission from the report does not establish ineligibility."
            ),
            "task_eligibility": "not_assessed",
            "source_verification": result.get("status", "pending"),
            "verification_scope": result.get("verification_scope", "not_checked"),
            "report_claims_verified": result.get("report_claims_verified", False),
            "co_reported_accessions": target.report_accessions,
            "evidence_files": target.evidence_files,
        })
    return audit


def collect_targets(workspace: Path, draft: str) -> list[VerificationTarget]:
    """Return every recorded/reported study, sorted and deduplicated by accession.

    Missing/unsafe evidence is represented by an empty evidence_files list, never
    by omitting the target. Claims preserve report rows (including duplicates)
    and are not independently verified here. Unaligned table rows and unstructured
    assertions retain raw claims with report_parse_issues for the caller to handle.
    coverage.json and the explicit discovery manifest are read; raw
    exports and all existing artifacts remain untouched. Malformed or unsafe
    ledgers raise RuntimeError rather than producing a misleading partial list.
    """
    workspace = Path(workspace).resolve()
    targets: dict[str, VerificationTarget] = {}

    def add(accessions: set[str], evidence: str | None = None) -> None:
        for accession in accessions:
            target = targets.setdefault(accession, VerificationTarget(accession))
            if evidence is not None and evidence not in target.evidence_files:
                target.evidence_files.append(evidence)

    ledger = workspace / "coverage.json"
    try:
        # Check confinement before reading, including dangling/outside symlinks.
        ledger.resolve().relative_to(workspace)
        if ledger.exists() or ledger.is_symlink():
            state = _object(json.loads(ledger.read_text(encoding="utf-8")), "coverage")
            if "version" in state and state["version"] != 1:
                raise ValueError("Unsupported coverage ledger version")
            if not any(key in state for key in ("calls", "discovery", "enrichment")):
                raise ValueError("Unrecognized coverage ledger schema")
            calls = state.get("calls", [])
            if not isinstance(calls, list):
                raise ValueError("coverage.calls must be a list")
            for call in calls:
                call = _object(call, "coverage call")
                if not any(key in call for key in (*_LIST_FIELDS, "projects")):
                    raise ValueError("Coverage call has no accession inventory")
                accessions = _record_ids(call, "coverage call")
                source = call.get("source")
                if source is not None and not isinstance(source, str):
                    raise ValueError("coverage call.source must be a string")
                add(accessions, _evidence_path(workspace, source) if source else None)
            add(_snapshot_ids(state))
    except (OSError, ValueError, TypeError, RuntimeError) as error:
        raise RuntimeError(f"Cannot collect verification targets from {ledger}: {error}") from error

    manifest = workspace / "discovered-datasets.jsonl"
    try:
        manifest.resolve().relative_to(workspace)
        if manifest.exists() or manifest.is_symlink():
            with manifest.open(encoding="utf-8") as stream:
                for number, line in enumerate(stream, 1):
                    if not line.strip():
                        continue
                    record = _object(json.loads(line), f"discovery manifest line {number}")
                    accession = record.get("accession")
                    if not isinstance(accession, str) or not accession.strip() or any(char.isspace() for char in accession):
                        raise ValueError(f"Invalid accession in discovery manifest line {number}")
                    evidence = record.get("evidence_file")
                    if evidence is not None and not isinstance(evidence, str):
                        raise ValueError(f"Invalid evidence path in discovery manifest line {number}")
                    add({accession.strip().upper()}, _evidence_path(workspace, evidence) if evidence else None)
    except (OSError, ValueError, TypeError, RuntimeError) as error:
        raise RuntimeError(f"Cannot collect verification targets from {manifest}: {error}") from error

    found_table, rows, outside = _report_rows(draft)
    for accessions, claims, issues in rows:
        add(accessions)
        for accession in accessions:
            targets[accession].report_accessions = sorted(set(targets[accession].report_accessions) | accessions)
            targets[accession].report_claims.append(dict(claims))
            targets[accession].report_parse_issues.extend(issues)
    for line in outside:
        accessions = _ids(line)
        if not accessions or (found_table and not _explicit_report_statement(line)):
            continue
        add(accessions)
        for accession in accessions:
            # Plaintext identifier lists do not assert that every ID is an alias.
            targets[accession].report_accessions = sorted(set(targets[accession].report_accessions) | {accession})
        if not _identity_only(line):
            for accession in accessions:
                targets[accession].report_claims.append({"Unstructured report statement": line.strip()})
                targets[accession].report_parse_issues.append("unstructured report not fully parsed")
    for target in targets.values():
        target.evidence_files.sort()
    return [targets[accession] for accession in sorted(targets)]
