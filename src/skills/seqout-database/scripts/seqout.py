#!/usr/bin/env python3
"""Export SeqOut search pages and public dataset metadata as JSON Lines."""

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

BASE_URL = "https://seqout.org/api"
DBS = ("geo", "sra", "arrayexpress", "ena", "gsa", "dra", "gea")
PROJECT = re.compile(r"(?:GSE|[SED]RP|PRJ[A-Z]+|CRA|HRA|E-[A-Z]{4}-)\d+")
STUDY = re.compile(r"(?:[SED]RP|PRJ[A-Z]+|CRA|HRA|E-GEAD-)\d+")
ARCHIVE_STUDY = re.compile(r"[SED]RP\d+")
FILTERS = frozenset({
    "organism", "country", "library_strategy", "library_source", "instrument_model",
    "platform", "journal", "multi_platform", "long_read", "year_from", "year_to",
    "date_from", "date_to", "exclude_ontology", "structured", "case_sensitive",
})


class ApiError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def api_url(path, params=None):
    return BASE_URL + path + ("?" + urlencode(params, quote_via=quote) if params else "")


def retry_delay(header, fallback):
    if header:
        try:
            if header.isdigit():
                return int(header)
            return max(0, (parsedate_to_datetime(header) - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            pass
    return fallback


class Client:
    def __init__(self):
        self.opener = build_opener(NoRedirect())
        self.last_request = float("-inf")
        self.last_search = float("-inf")

    def get(self, path, params=None):
        url = api_url(path, params)
        request = Request(url, headers={
            "Accept": "application/json",
            "User-Agent": "genom-suchmaschine-seqout/1.0",
        })
        search = path == "/search"
        for attempt in range(3):
            due = self.last_request + 1.1
            if search:
                due = max(due, self.last_search + 2.1)
            time.sleep(max(0, due - time.monotonic()))
            self.last_request = time.monotonic()
            if search:
                self.last_search = self.last_request
            try:
                with self.opener.open(request, timeout=60) as response:
                    payload = json.load(response)
                if not isinstance(payload, dict):
                    raise ApiError(f"Expected a JSON object at {url}")
                return {"url": url, "data": payload}
            except HTTPError as error:
                delay = retry_delay(error.headers.get("Retry-After"), 2 ** (attempt + 1))
                error.close()
                if error.code not in (429, 500, 502, 503, 504) or attempt == 2 or delay > 120:
                    raise ApiError(f"HTTP {error.code} at {url}", error.code) from error
            except (URLError, TimeoutError, OSError) as error:
                if attempt == 2:
                    raise ApiError(f"Request failed at {url}: {error}") from error
                delay = 2 ** (attempt + 1)
            except ValueError as error:
                raise ApiError(f"Invalid JSON at {url}") from error
            time.sleep(delay)


def rows(page, key):
    data = page["data"]
    if not isinstance(data.get(key), list) or not all(isinstance(row, dict) for row in data[key]):
        raise ApiError(f"Expected a list of {key} objects at {page['url']}")
    return data[key]


def search_pages(client, params, max_pages=None):
    cursor = []
    seen = set()
    count = collected = 0
    while True:
        page = client.get("/search", params + cursor)
        collected += len(rows(page, "results"))
        count += 1
        yield page
        data = page["data"]
        if "next_cursor" not in data or (data["next_cursor"] is None and data.get("has_more")):
            raise ApiError("SeqOut did not supply the next search cursor")
        next_cursor = data["next_cursor"]
        total = data.get("total") if data.get("total_is_known") is True else None
        if type(total) is int and (collected > total or (next_cursor is not None and collected >= total)):
            raise ApiError("Search continuation contradicts the reported total")
        if next_cursor is None and type(total) is int and collected != total:
            raise ApiError(f"Received {collected} of {total} reported search results")
        if next_cursor is not None and data.get("has_more") is False:
            raise ApiError("Search continuation contradicts has_more=false")
        if next_cursor is None or count == max_pages:
            return
        if not isinstance(next_cursor, dict):
            raise ApiError("Malformed search cursor")
        rank, accession = next_cursor.get("rank"), next_cursor.get("accession")
        if type(rank) not in (int, float) or not isinstance(accession, str) or not accession:
            raise ApiError("Search cursor is missing its rank or accession")
        if (rank, accession) in seen:
            raise ApiError("SeqOut repeated a search cursor")
        seen.add((rank, accession))
        cursor = [("cursor_rank", rank), ("cursor_acc", accession)]


def collection_pages(client, path, key, mode, page_size):
    position = collected = 0
    while True:
        params = [("limit", page_size), ("cursor" if mode == "cursor" else "offset", position)]
        if mode == "envelope":
            params.append(("envelope", "true"))
        page = client.get(path, params)
        records = rows(page, key)
        collected += len(records)
        data = page["data"]
        total = data.get({"cursor": "total_rows", "enriched": "n_samples"}.get(mode, "total"))
        yield page
        if mode == "cursor":
            if "next_cursor" not in data:
                raise ApiError(f"Missing continuation field at {path}")
            next_position = data["next_cursor"]
        elif mode == "enriched":
            if type(total) is not int or total < position + len(records):
                raise ApiError(f"Invalid sample count at {path}")
            next_position = position + len(records) if position + len(records) < total else None
        else:
            if type(data.get("has_more")) is not bool:
                raise ApiError(f"Missing pagination status at {path}")
            if data["has_more"] and data.get("next_offset") is None:
                raise ApiError(f"Missing next offset at {path}")
            next_position = data.get("next_offset") if data["has_more"] else None
        if next_position is not None and type(total) is int and collected >= total:
            raise ApiError(f"Continuation contradicts reported {total} {key} at {path}")
        if next_position is None:
            if type(total) is int and collected != total:
                raise ApiError(f"Received {collected} of {total} reported {key} at {path}")
            return
        if type(next_position) is not int or next_position <= position:
            raise ApiError(f"Pagination did not advance at {path}")
        position = next_position


def section(fetch, required=False):
    pages = []
    try:
        for page in fetch():
            pages.append(page)
    except ApiError as error:
        status = "unavailable" if error.status == 404 and not pages and not required else "failed"
        return {"status": status, "pages": pages, "error": str(error)}
    return {"status": "ok", "pages": pages}


def full_runs(client, path):
    page = client.get(path, [("full", "true")])
    runs = rows(page, "runs")
    yield page
    total = page["data"].get("total_runs")
    if type(total) is not int or total != len(runs):
        raise ApiError(f"The full runs response did not contain its reported total at {path}")


def project_record(client, accession, page_size):
    prefix = f"/project/{accession}"
    sections = {}

    def single(name, suffix="", params=None, required=False):
        sections[name] = section(lambda: iter([client.get(prefix + suffix, params)]), required)

    def collection(name, path, key, mode):
        sections[name] = section(lambda: collection_pages(client, path, key, mode, page_size))

    single("project", params=[("fields", "full"), ("include_neighbors", "false")], required=True)
    single("cross_references", "/xref")
    single("citations", "/cite", [("type", "all"), ("format", "json")])
    collection("metadata_rows", prefix + "/metadata/rows", "rows", "cursor")

    project_pages = sections["project"]["pages"]
    project = project_pages[0]["data"] if project_pages else {}
    if project.get("has_enriched") is not False:
        collection("enriched_samples", prefix + "/enriched", "samples", "enriched")
    else:
        sections["enriched_samples"] = {"status": "unavailable", "pages": [], "reason": "Project reports has_enriched=false"}
    if accession.startswith(("GSE", "E-")):
        single("supplementary_files", "/supplementary")
        collection("series_samples", f"/geo/series/{accession}/samples", "samples", "envelope")
    if STUDY.fullmatch(accession):
        collection("experiments", prefix + "/experiments", "experiments", "envelope")
        collection("archive_samples", prefix + "/samples", "samples", "offset")
        sections["runs"] = section(lambda: full_runs(client, prefix + "/runs"))
    return {"type": "project", "accession": accession, "sections": sections}


def linked_studies(record):
    if not record["accession"].startswith(("GSE", "E-")):
        return set()
    studies = set()
    for page in record["sections"]["project"]["pages"]:
        for accession in page["data"].get("linked_accessions") or []:
            if isinstance(accession, str) and ARCHIVE_STUDY.fullmatch(accession):
                studies.add(accession)
    for page in record["sections"]["cross_references"]["pages"]:
        for link in page["data"].get("xref") or []:
            if not isinstance(link, dict) or link.get("link_type") not in ("SRA", "ENA", "DRA"):
                continue
            if str(link.get("source", "")).endswith("_2hop"):
                continue
            accession = link.get("accession")
            if isinstance(accession, str) and ARCHIVE_STUDY.fullmatch(accession):
                studies.add(accession)
    return studies


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def search_filter(value):
    key, _, content = value.partition("=")
    if key not in FILTERS or not content.strip():
        raise argparse.ArgumentTypeError(f"expected KEY=VALUE with one of: {', '.join(sorted(FILTERS))}")
    return key, content


def export(client, args, output):
    progress_file = os.environ.get("SUCHER_PROGRESS_FILE")
    progress = {"search_pages": 0, "search_hits": 0, "projects_written": 0}
    progress_hits = set()

    def emit(record):
        print(json.dumps(record, ensure_ascii=False), file=output, flush=True)
        if not progress_file:
            return
        if record["type"] == "search_page":
            progress["search_pages"] += 1
            for row in record["data"]["results"]:
                accession = row.get("accession")
                if isinstance(accession, str) and PROJECT.fullmatch(accession):
                    progress_hits.add(accession)
            progress["search_hits"] = len(progress_hits)
        elif record["type"] == "project":
            progress["projects_written"] += 1
        # A tiny, atomic telemetry sidecar; never a collection/completeness ledger.
        try:
            path = Path(progress_file)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(progress), encoding="utf-8")
            temporary.replace(path)
        except OSError:
            pass  # Terminal telemetry must not interrupt evidence collection.

    hits = dict.fromkeys(args.accession or [])
    failures = []
    section_counts = Counter()
    page_count = direct_count = linked_count = 0
    hit_rows = 0
    limited = interrupted = False
    try:
        if args.query is not None:
            params = [("q", args.query), ("limit", args.search_page_size), ("fields", "full")]
            if args.db:
                params.append(("db", args.db))
            params.extend(args.filter)
            try:
                for page in search_pages(client, params, args.max_pages):
                    page_count += 1
                    emit({"type": "search_page", "page": page_count, **page})
                    for row in page["data"]["results"]:
                        hit_rows += 1
                        accession = row.get("accession")
                        if isinstance(accession, str) and PROJECT.fullmatch(accession):
                            hits[accession] = None
                        else:
                            failures.append(f"Search row {hit_rows} has no supported project accession")
                    limited = page_count == args.max_pages and page["data"].get("next_cursor") is not None
            except ApiError as error:
                failures.append(str(error))

        if not args.search_only:
            related = {}
            for accession in hits:
                record = project_record(client, accession, args.metadata_page_size)
                emit(record)
                direct_count += 1
                section_counts.update(item["status"] for item in record["sections"].values())
                for study in sorted(linked_studies(record)):
                    if study not in hits:
                        related.setdefault(study, []).append(accession)
            for accession, parents in related.items():
                record = project_record(client, accession, args.metadata_page_size)
                emit({**record, "linked_from": parents})
                linked_count += 1
                section_counts.update(item["status"] for item in record["sections"].values())
    except KeyboardInterrupt:
        interrupted = True

    failed = bool(failures or section_counts["failed"])
    status = "partial" if failed or interrupted else "limited" if limited else "complete"
    emit({"type": "summary", "status": status, "search_only": args.search_only,
          "query": args.query, "archive": args.db, "filters": args.filter,
          "search_pages": page_count, "search_rows": hit_rows, "unique_accessions": len(hits),
          "projects_exported": direct_count, "linked_projects_exported": linked_count,
          "sections": dict(section_counts), "search_limited": limited, "interrupted": interrupted,
          "errors": failures})
    return 130 if interrupted else int(failed)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--query", help="Dataset search keywords or a SeqOut boolean query")
    source.add_argument("--accession", action="append", help="Project accession; repeat for multiple projects")
    parser.add_argument("--db", choices=DBS, help="Restrict search to one archive")
    parser.add_argument("--filter", type=search_filter, action="append", default=[], metavar="KEY=VALUE",
                        help=f"Repeatable search filter. Keys: {', '.join(sorted(FILTERS))}.")
    parser.add_argument("--search-only", action="store_true", help="Write full search pages without fetching project details")
    parser.add_argument("--max-pages", type=positive_int, help="Explicit search page cap; reported as limited if more results exist")
    parser.add_argument("--search-page-size", type=positive_int, default=200)
    parser.add_argument("--metadata-page-size", type=positive_int, default=1000)
    parser.add_argument("--output", type=Path, required=True, help="New JSONL file; existing files are not overwritten")
    args = parser.parse_args(argv)
    if args.search_page_size > 200 or args.metadata_page_size > 1000:
        parser.error("search and metadata page sizes cannot exceed 200 and 1000, respectively")
    if args.query is not None and (not args.query.strip() or len(args.query) > 500):
        parser.error("query must contain 1–500 characters and cannot be blank")
    if args.accession:
        args.accession = [value.strip().upper() for value in args.accession]
        if not all(PROJECT.fullmatch(value) for value in args.accession):
            parser.error("--accession accepts project identifiers such as GSE, SRP, ERP, PRJ, CRA, or E-MTAB")
        if args.db or args.filter or args.search_only or args.max_pages:
            parser.error("search filters, caps, and --search-only require --query")
    try:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8") as output:
            return export(Client(), args, output)
    except OSError as error:
        print(f"Cannot write {args.output}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
