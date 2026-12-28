"""Durable, offline coverage accounting for observed SeqOut JSONL exports.

This is collection accounting, not biological verification. Only the latest
attempt for a logical query or accession determines its current status; earlier
IDs and diagnostic history are retained. Writers must be serialized by the caller
(one ledger owner per workspace). Raw exports are never modified.
"""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
from pathlib import Path

_PROJECT = re.compile(r"(?:GSE|[SED]RP|PRJ[A-Z]+|CRA|HRA|E-[A-Z]{4}-)\d+")
_SUMMARY_FIELDS = {"status", "query", "archive", "filters", "search_only",
                   "search_limited", "interrupted", "errors"}


def _accession(value: object) -> str | None:
    if isinstance(value, str):
        value = value.strip().upper()
        if _PROJECT.fullmatch(value):
            return value
    return None


def _options(args: list[str]) -> dict:
    """Read only source-selection options, accepting both argparse spellings."""
    values: dict[str, list[str]] = {}
    index = 0
    while index < len(args):
        flag, equal, value = args[index].partition("=")
        if flag in {"--query", "--db", "--filter", "--accession"}:
            if not equal and index + 1 < len(args):
                index += 1
                value = args[index]
            values.setdefault(flag, []).append(value)
        index += 1
    return {
        "query": values.get("--query", [None])[-1],
        "archive": values.get("--db", [None])[-1],
        "filters": [value.split("=", 1) for value in values.get("--filter", [])],
        "requested": sorted({acc for value in values.get("--accession", [])
                             if (acc := _accession(value))}),
        "search_only": "--search-only" in args,
    }


def _search_key(query: object, archive: object, filters: list[list[str]]) -> str:
    # Do not case-fold or collapse internal whitespace: SeqOut supports
    # case_sensitive filters, quoted phrases and boolean query syntax.
    normalized = {
        "query": query.strip() if isinstance(query, str) else query,
        "archive": archive.strip().lower() if isinstance(archive, str) else archive,
        "filters": sorted({tuple(pair) for pair in filters}),
    }
    return json.dumps(normalized, sort_keys=True, ensure_ascii=False)


def _valid_summary(summary: dict) -> bool:
    filters = summary.get("filters")
    return (
        _SUMMARY_FIELDS <= summary.keys()
        and summary["status"] in ("complete", "partial", "limited")
        and (summary["query"] is None or isinstance(summary["query"], str))
        and (summary["archive"] is None or isinstance(summary["archive"], str))
        and isinstance(filters, list)
        and all(isinstance(pair, list) and len(pair) == 2
                and all(isinstance(value, str) for value in pair) for pair in filters)
        and all(type(summary[key]) is bool
                for key in ("search_only", "search_limited", "interrupted"))
        and isinstance(summary["errors"], list)
        and all(isinstance(error, str) for error in summary["errors"])
    )


def _project(record: dict) -> tuple[dict, set[str]]:
    """Reduce a project to IDs, section states and page counts, never metadata."""
    sections = record.get("sections")
    reduced = {}
    parents = record.get("linked_from")
    linked = {_accession(value) for value in parents} if isinstance(parents, list) else set()
    if not isinstance(sections, dict):
        sections = {}
    for name, section in sections.items():
        if not isinstance(section, dict):
            reduced[name] = {"status": "failed", "pages": 0, "error": "Malformed section"}
            continue
        pages = section.get("pages")
        valid = (section.get("status") in ("ok", "failed", "unavailable")
                 and isinstance(pages, list)
                 and all(isinstance(page, dict) and isinstance(page.get("data"), dict)
                         for page in pages))
        reduced[name] = {
            "status": section["status"] if valid else "failed",
            "pages": len(pages) if isinstance(pages, list) else 0,
        }
        for field in ("error", "reason"):
            if field in section:
                reduced[name][field] = section[field]
        if not valid:
            reduced[name]["error"] = "Malformed section status/pages"
        if name not in {"project", "cross_references"} or not isinstance(pages, list):
            continue
        for page in pages:
            data = page.get("data", {}) if isinstance(page, dict) else {}
            if not isinstance(data, dict):
                continue
            links = data.get("linked_accessions") if name == "project" else data.get("xref")
            if not isinstance(links, list):
                continue
            for link in links:
                if name == "cross_references":
                    if (not isinstance(link, dict) or link.get("link_type") not in ("SRA", "ENA", "DRA")
                            or str(link.get("source", "")).endswith("_2hop")):
                        continue
                    link = link.get("accession")
                linked.add(_accession(link))
    core = reduced.get("project", {})
    failed = sorted(name for name, section in reduced.items() if section["status"] == "failed")
    if core.get("status") != "ok" or not core.get("pages"):
        failed = sorted(set(failed) | {"project"})
    return {"sections": reduced, "failed_sections": failed,
            "unavailable_sections": sorted(name for name, section in reduced.items()
                                           if section["status"] == "unavailable")}, {acc for acc in linked if acc is not None}


class CoverageLedger:
    """Persist compact call evidence and expose independent coverage dimensions.

    ``completed`` counts structurally successful project exports, including those
    with optional unavailable sections. Such gaps make enrichment ``limited``,
    not ``complete``; they are not retried by ``pending_accessions``. A bad call
    (including missing summary, timeout or search cap) cannot complete projects.
    Enrichment cannot be complete while an observed query is incomplete: its
    target set is not yet known. A later accession attempt replaces its earlier
    state, independently of other accessions. A later query attempt replaces its
    exhaustion state, but never removes previously discovered IDs. No exclusions
    or implicit hit caps exist.
    """

    def __init__(self, workspace: Path):
        self.workspace = Path(workspace)
        self.path = self.workspace / "coverage.json"
        self._calls: list[dict] = []
        if self.path.exists():
            try:
                state = json.loads(self.path.read_text(encoding="utf-8"))
                if state.get("version") != 1 or not isinstance(state.get("calls"), list):
                    raise ValueError("Unsupported coverage ledger format")
                self._calls = state["calls"]
                self.snapshot()  # Reject corrupt state rather than silently reset it.
            except (ValueError, KeyError, TypeError, AttributeError) as error:
                raise ValueError(f"Cannot load coverage ledger {self.path}: {error}") from error

    def record_rejected_invocation(self, args: list[str], reason: str) -> None:
        """Keep a requested query visible even when local policy prevents execution."""
        options = _options(args)
        if options["query"] is None and not options["requested"]:
            return
        query = None
        if options["query"] is not None:
            query = {key: options[key] for key in ("query", "archive", "filters")}
            query["key"] = _search_key(**query)
        call = {
            "source": "local invocation validation (not executed)",
            "return_code": None, "timed_out": False,
            "requested": options["requested"], "discovered": [], "search_hits": [],
            "search_only": options["search_only"], "projects": {}, "summary": None,
            "issues": [reason], "search_pages": 0, "search_rows": 0,
            "query": query, "status": "partial",
        }
        self._persist([*self._calls, call])

    def observe_seqout(self, path: Path, args: list[str], return_code: int | None,
                       timed_out: bool = False) -> None:
        """Stream one finished/checkpointed export and atomically persist it.

        Relative paths are workspace-relative. Missing/unreadable files are
        recorded as failed attempts, not raised as parse failures. Persistence
        errors propagate. Do not pass an export that is still being written.
        """
        path = Path(path)
        if not path.is_absolute():
            path = self.workspace / path
        if path.resolve() == self.path.resolve():
            raise ValueError("coverage.json is a ledger, not raw SeqOut evidence")
        options = _options(args)
        call = {"source": str(path), "return_code": return_code, "timed_out": timed_out,
                "requested": options["requested"], "discovered": [], "search_hits": [],
                                "search_only": options["search_only"], "projects": {},
                "summary": None, "issues": [], "search_pages": 0, "search_rows": 0,
                "query": None, "status": "partial"}
        discovered: set[str] = set()
        search_hits: set[str] = set()
        summaries = 0
        last_type = None
        try:
            # Binary line iteration preserves earlier records even on invalid UTF-8.
            with path.open("rb") as stream:
                for number, line in enumerate(stream, 1):
                    if not line.strip():
                        continue
                    try:
                        record = json.loads(line)
                        if not isinstance(record, dict):
                            raise TypeError("Expected a JSON object")
                    except (ValueError, TypeError) as error:
                        call["issues"].append(f"Line {number}: {error}")
                        last_type = "malformed"
                        continue
                    last_type = record.get("type")
                    if last_type == "search_page":
                        call["search_pages"] += 1
                        data = record.get("data")
                        rows = data.get("results") if isinstance(data, dict) else None
                        if not isinstance(rows, list):
                            call["issues"].append(f"Line {number}: malformed search results")
                            continue
                        call["search_rows"] += len(rows)
                        for row in rows:
                            acc = _accession(row.get("accession")) if isinstance(row, dict) else None
                            if acc:
                                discovered.add(acc)
                                search_hits.add(acc)
                            else:
                                call["issues"].append(f"Line {number}: search hit missing valid accession")
                    elif last_type == "project":
                        acc = _accession(record.get("accession"))
                        if not acc:
                            call["issues"].append(f"Line {number}: project missing valid accession")
                            continue
                        project, links = _project(record)
                        call["projects"][acc] = project
                        discovered.update({acc} | links)
                    elif last_type == "summary":
                        summaries += 1
                        # Keep all reported errors, even from malformed/duplicate summaries.
                        errors = record.get("errors")
                        if errors:
                            call["issues"].append(f"Summary errors: {json.dumps(errors, ensure_ascii=False)}")
                        if _valid_summary(record):
                            call["summary"] = {key: record[key] for key in _SUMMARY_FIELDS}
                            for key in ("search_pages", "search_rows", "unique_accessions",
                                        "projects_exported", "linked_projects_exported", "sections"):
                                if key in record:
                                    call["summary"][key] = record[key]
                        else:
                            call["issues"].append(f"Line {number}: malformed summary")
                    else:
                        call["issues"].append(f"Line {number}: unknown record type {last_type!r}")
        except OSError as error:
            call["issues"].append(f"Cannot read export: {error}")
        summary = call["summary"]
        if summaries != 1 or summary is None or last_type != "summary":
            call["issues"].append("Expected exactly one valid final summary")
        if return_code != 0:
            call["issues"].append(f"Process return code: {return_code}")
        if timed_out:
            call["issues"].append("Process timed out")
        query_source = summary if summary else options
        if options["query"] is not None or query_source["query"] is not None or call["search_pages"]:
            query = {key: query_source[key] for key in ("query", "archive", "filters")}
            query["key"] = _search_key(**query)
            call["query"] = query
            if options["query"] is not None and summary:
                expected = _search_key(options["query"], options["archive"], options["filters"])
                if expected != query["key"]:
                    call["issues"].append("Summary query does not match invocation")
                    # Attribute the failure to the invocation, not an unrelated query.
                    call["query"] = {key: options[key] for key in ("query", "archive", "filters")}
                    call["query"]["key"] = expected
            if not call["search_pages"] or query["query"] is None:
                call["issues"].append("Search has no observed pages or query identity")
        if summary:
            if summary["interrupted"]:
                call["issues"].append("Export interrupted")
            if summary["search_only"] != options["search_only"]:
                call["issues"].append("Summary search_only does not match invocation")
            if not call["issues"] and not summary["interrupted"]:
                if summary["search_limited"]:
                    call["status"] = "limited"
                elif summary["status"] == "complete":
                    call["status"] = "complete"
            if summary["status"] != "complete" or summary["search_limited"]:
                call["issues"].append(f"Export status: {summary['status']}; search_limited={summary['search_limited']}")
        for acc, project in call["projects"].items():
            project["status"] = ("complete" if call["status"] == "complete"
                                 and not project["failed_sections"] else "failed")
            if project["failed_sections"]:
                call["issues"].append(f"{acc}: failed sections {', '.join(project['failed_sections'])}")
            if project["unavailable_sections"]:
                call["issues"].append(f"{acc}: unavailable sections {', '.join(project['unavailable_sections'])}")
        call["discovered"] = sorted(discovered)
        call["search_hits"] = sorted(search_hits)
        self._persist([*self._calls, call])

    def pending_accessions(self) -> list[str]:
        """All discovered or requested IDs without a successful latest export."""
        return self.snapshot()["enrichment"]["pending_accessions"]

    def snapshot(self) -> dict:
        """Return a detached JSON-serializable view; counts are unique IDs.

        Discovery complete means exhaustion of *observed logical queries only*.
        Enrichment complete means successful SeqOut collection, not confirmation
        of biological relevance, pairing, publications, or archive correctness.
        ``issues`` includes resolved historical diagnostics with ``active=False``.
        """
        discovered: set[str] = set()
        search_hits: set[str] = set()
        requested: set[str] = set()
        queries: dict[str, dict] = {}
        projects: dict[str, dict] = {}
        for index, call in enumerate(self._calls):
            discovered.update(call["discovered"])
            search_hits.update(call["search_hits"])
            requested.update(call["requested"])
            query = call["query"]
            if query:
                previous = queries.get(query["key"], {})
                hits = set(previous.get("accessions", [])) | set(call["search_hits"])
                queries[query["key"]] = {**query, "status": call["status"], "call": index,
                                         "hits": len(hits), "accessions": sorted(hits),
                                         "search_pages": call["search_pages"],
                                         "summary": call["summary"]}
            attempted = set(call["requested"]) | set(call["projects"])
            if not call["search_only"]:
                attempted.update(call["search_hits"])
            for acc in attempted:
                project = call["projects"].get(acc)
                projects[acc] = {"call": index, "status": project["status"] if project else "failed",
                                 "unavailable_sections": project["unavailable_sections"] if project else [],
                                 "missing": project is None}
        targets = discovered | requested
        completed = {acc for acc in targets if projects.get(acc, {}).get("status") == "complete"}
        pending = targets - completed
        failed = {acc for acc in pending if acc in projects}
        gaps = {acc: projects[acc]["unavailable_sections"] for acc in sorted(completed)
                if projects[acc]["unavailable_sections"]}
        query_list = list(queries.values())
        statuses = {query["status"] for query in query_list}
        discovery_status = ("untracked" if not queries else "partial" if "partial" in statuses
                            else "limited" if "limited" in statuses else "complete")
        enrichment_status = (
            "partial" if pending or discovery_status == "partial" else
            "limited" if gaps or discovery_status == "limited" else
            "complete" if targets or queries else
            "partial" if self._calls else "untracked"
        )
        active = {query["call"] for query in query_list} | {project["call"] for project in projects.values()}
        issues = [{"call": index, "source": call["source"], "active": index in active,
                   "message": message}
                  for index, call in enumerate(self._calls) for message in call["issues"]]
        # Unidentified failed calls must not silently disappear from overall coverage.
        unidentified = any(not call["query"] and not call["requested"] and not call["projects"]
                           for call in self._calls)
        overall = ("untracked" if not self._calls else
                   "partial" if unidentified or discovery_status in {"partial", "untracked"}
                   or enrichment_status == "partial" else
                   "limited" if "limited" in {discovery_status, enrichment_status} else "complete")
        return copy.deepcopy({
            "status": overall, "coverage_scope": "observed_seqout_queries",
            "biological_verification": "not_assessed",
            "discovery": {"status": discovery_status, "queries": query_list,
                          "hits": len(search_hits)},
            "enrichment": {"status": enrichment_status, "discovered": len(discovered),
                           "requested": len(requested), "completed": len(completed),
                           "pending": len(pending), "failed": len(failed),
                           "pending_accessions": sorted(pending), "failed_accessions": sorted(failed),
                           "missing_accessions": sorted(acc for acc in failed if projects[acc]["missing"]),
                           "unavailable_sections": gaps},
            "issues": issues,
        })

    def _persist(self, calls: list[dict]) -> None:
        self.workspace.mkdir(parents=True, exist_ok=True)
        previous = self._calls
        self._calls = calls
        try:
            state = {"version": 1, **self.snapshot(), "calls": calls}
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.workspace,
                                             prefix=".coverage-", suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                try:
                    json.dump(state, stream, ensure_ascii=False, indent=2)
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                    os.replace(temporary, self.path)
                finally:
                    temporary.unlink(missing_ok=True)
            descriptor = os.open(self.workspace, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        except BaseException:
            self._calls = previous
            raise
