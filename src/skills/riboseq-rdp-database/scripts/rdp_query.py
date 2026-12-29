#!/usr/bin/env python3
"""Query confirmed public RDP metadata endpoints with validated exact filters.

Preserves raw JSON responses. Successful validation does not certify coverage.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

BASE_URL = "https://rdp.ucc.ie/home"
FIELDS_URL = "https://rdp.ucc.ie/api/samples/fields/"
SAMPLES_URL = "https://rdp.ucc.ie/api/samples"
DEFAULT_FIELDS = ("Run", "SRAStudy", "BioProject", "TISSUE", "CELL_LINE", "ScientificName")
_RESERVED = {"query", "fields", "limit", "offset", "page", "per_page", "format", "ordering", "search"}
_LAST_REQUEST: float | None = None


class APIError(RuntimeError):
    def __init__(self, message: str, *, url: str, body: bytes = b"",
                 status: int | None = None, timed_out: bool = False) -> None:
        super().__init__(message)
        self.url = url
        self.body = body
        self.status = status
        self.timed_out = timed_out


class MetadataRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        source, target = urlsplit(request.full_url), urlsplit(new_url)
        # Django normalizes /samples to /samples/. Allow only that exact
        # same-origin normalization, preserving every encoded filter parameter.
        if (code in {301, 308} and source.scheme == target.scheme == "https"
                and source.netloc == target.netloc == "rdp.ucc.ie"
                and source.path == "/api/samples" and target.path == "/api/samples/"
                and source.query == target.query and not target.fragment):
            return super().redirect_request(request, response, code, message, headers, new_url)
        return None


def read_body(response, url: str, status: int) -> bytes:
    chunks = []
    try:
        while chunk := response.read1(64 * 1024):
            chunks.append(chunk)
        if isinstance(getattr(response, "length", None), int) and response.length > 0:
            raise APIError("Incomplete RDP response body", url=url, body=b"".join(chunks), status=status)
    except http.client.IncompleteRead as exc:
        chunks.append(exc.partial)
        raise APIError("Incomplete RDP response body", url=url, body=b"".join(chunks), status=status) from exc
    except http.client.HTTPException as exc:
        raise APIError(f"Invalid RDP HTTP response: {exc}", url=url, body=b"".join(chunks), status=status) from exc
    except OSError as exc:
        raise APIError("RDP response timed out" if isinstance(exc, TimeoutError) else "RDP response read failed",
                       url=url, body=b"".join(chunks), status=status,
                       timed_out=isinstance(exc, TimeoutError)) from exc
    return b"".join(chunks)


def fetch(url: str, timeout: int | None) -> dict:
    global _LAST_REQUEST
    if _LAST_REQUEST is not None:
        time.sleep(max(0, _LAST_REQUEST + 1.1 - time.monotonic()))
    _LAST_REQUEST = time.monotonic()
    # The portal rejects the custom agent identifier; keep urllib's standard
    # request headers, which were used for the confirmed public API probes.
    request = Request(url, headers={"Accept": "application/json"})
    status = None
    try:
        with build_opener(MetadataRedirect()).open(request, timeout=timeout) as response:
            status = response.status
            final_url = getattr(response, "url", url)
            body = read_body(response, final_url, status)
        if status != 200:
            raise APIError(f"RDP returned HTTP {status}; response is not a complete metadata result",
                           url=url, body=body, status=status)
        return {"url": final_url, "status": status, "body": body}
    except HTTPError as exc:
        with exc:
            body = read_body(exc, url, exc.code)
        raise APIError(f"RDP returned HTTP {exc.code}", url=url, body=body, status=exc.code) from exc
    except http.client.IncompleteRead as exc:
        raise APIError("Incomplete RDP response body", url=url, body=exc.partial, status=status) from exc
    except http.client.HTTPException as exc:
        raise APIError(f"Invalid RDP HTTP response: {exc}", url=url, status=status) from exc
    except (TimeoutError, URLError, OSError) as exc:
        timed_out = isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)
        raise APIError("RDP request timed out" if timed_out else f"RDP request failed: {exc}",
                       url=url, status=status, timed_out=timed_out) from exc


def parse_query(query: str) -> tuple[str, str]:
    if "=" not in query:
        raise ValueError("--query must use FIELD=VALUE")
    key, value = query.split("=", 1)
    key = key.strip()
    if not key or not value.strip():
        raise ValueError("--query requires a nonempty FIELD and VALUE")
    if key in _RESERVED:
        raise ValueError(f"{key!r} is an API control parameter, not a supported metadata filter")
    return key, value


def requested_fields(value: str | None) -> list[str]:
    if value is None:
        return list(DEFAULT_FIELDS)
    fields = [field.strip() for field in value.split(",")]
    if not all(fields):
        raise ValueError("--fields requires nonempty comma-separated field names")
    return list(dict.fromkeys(fields))


def decode_fields(raw: bytes) -> list[str]:
    value = json.loads(raw)
    if (not isinstance(value, list) or not value
            or any(not isinstance(field, str) or not field.strip() for field in value)
            or len(set(value)) != len(value)):
        raise ValueError("RDP fields response must be a nonempty JSON list of unique field names")
    return value


def validate_samples(raw: bytes, field: str, value: str, fields: list[str], limit: int,
                     *, audit: dict | None = None) -> int:
    rows = json.loads(raw)
    if audit is not None and isinstance(rows, list):
        audit.update(response_rows=len(rows), limit_reached=len(rows) == limit)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("RDP samples response must be a JSON list of records; pagination/schema is unverified")
    if len(rows) > limit:
        raise ValueError(f"RDP returned {len(rows)} rows, exceeding the requested limit {limit}")
    for number, row in enumerate(rows, 1):
        missing = [key for key in fields if key not in row]
        if missing:
            raise ValueError(f"RDP row {number} is missing requested/filter fields: {', '.join(missing)}")
        actual = row[field]
        if not isinstance(actual, (str, int, float, bool)) or str(actual) != value:
            raise ValueError(
                f"RDP filter contradiction at row {number}: {field}={actual!r}, expected {value!r}; "
                "the server may have ignored the filter. Raw response retained; no local subset is substituted."
            )
    return len(rows)


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    fields = sub.add_parser("fields", help="List fields from the public metadata API")
    samples = sub.add_parser("samples", help="Query and validate sample metadata")
    samples.add_argument("--query", required=True, help="One exact filter, e.g. TISSUE=Heart")
    samples.add_argument("--fields", help="Comma-separated fields; default includes accessions, TISSUE, CELL_LINE, ScientificName")
    samples.add_argument("--limit", type=int, default=100, help="Single-response row cap (default: 100); not exhaustive coverage")
    for command in (fields, samples):
        command.add_argument("--output", type=Path, help="Save exact response bytes and provenance sidecars")
        command.add_argument("--force", action="store_true", help="Overwrite existing output artifacts")
        command.add_argument("--timeout", type=int, default=None,
                             help="Optional positive per-request timeout in seconds (default: no deadline)")
    return parser


def save_bytes(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".part")
    try:
        temporary.write_bytes(raw)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = make_parser()
    args = parser.parse_args(argv)
    if getattr(args, "limit", 100) < 1 or getattr(args, "limit", 100) > 1_000_000:
        parser.error("--limit must be between 1 and 1000000")
    if args.timeout is not None and args.timeout < 1:
        parser.error("--timeout must be positive seconds")
    try:
        field, value = parse_query(args.query) if args.action == "samples" else (None, None)
        fields = requested_fields(args.fields) if args.action == "samples" else []
    except ValueError as exc:
        parser.error(str(exc))

    provenance_path = fields_path = None
    if args.output:
        provenance_path = args.output.with_name(args.output.name + ".provenance.json")
        fields_path = args.output.with_name(args.output.name + ".fields.json") if args.action == "samples" else None
        artifacts = [args.output, provenance_path, *([fields_path] if fields_path else [])]
        if not args.force and any(path.exists() or path.is_symlink() for path in artifacts):
            print("Refusing to overwrite existing output artifacts (use --force)", file=sys.stderr)
            return 2

    raw = fields_raw = b""
    code = 0
    requests = []
    effective_fields = list(dict.fromkeys([*fields, *([field] if field else [])]))
    provenance = {
        "retrieved_utc": datetime.now(timezone.utc).isoformat(),
        "portal": BASE_URL, "tool": "RDP metadata API", "action": args.action,
        "query": getattr(args, "query", None),
        "requested_fields": fields, "effective_fields": effective_fields,
        "query_limit": getattr(args, "limit", None), "timeout_seconds": args.timeout,
        "coverage": "unknown", "pagination_verified": False,
        "response_rows": None, "limit_reached": None,
        "fields_validated": False, "filter_validation": "not_run",
        "timed_out": False, "error": None,
        "note": "Only one samples response is requested. Neither a full, short nor empty response proves exhaustion or biological matching.",
    }
    current_url = FIELDS_URL
    try:
        response = fetch(current_url, args.timeout)
        fields_raw = response["body"]
        if args.action == "fields":
            raw = fields_raw
        requests.append({"url": response["url"], "status": response["status"], "response_bytes": len(fields_raw)})
        available = decode_fields(fields_raw)
        if args.action == "samples":
            unknown = [key for key in effective_fields if key not in available]
            if unknown:
                code = 2
                hint = " Use ScientificName, not ORGANISM." if "ORGANISM" in unknown else ""
                raise ValueError(f"Unknown RDP field(s): {', '.join(unknown)}.{hint} See the fields endpoint for current names.")
            provenance["fields_validated"] = True
            params = {field: value, "fields": ",".join(effective_fields), "limit": args.limit}
            current_url = SAMPLES_URL + "?" + urlencode(params)
            response = fetch(current_url, args.timeout)
            raw = response["body"]
            requests.append({"url": response["url"], "status": response["status"], "response_bytes": len(raw)})
            provenance["filter_validation"] = "failed"
            count = validate_samples(raw, field, value, effective_fields, args.limit, audit=provenance)
            provenance.update(response_rows=count, limit_reached=count == args.limit, filter_validation="passed")
        else:
            provenance["fields_validated"] = True
    except APIError as exc:
        if current_url == FIELDS_URL:
            fields_raw = exc.body
            if args.action == "fields":
                raw = fields_raw
        else:
            raw = exc.body
        requests.append({"url": exc.url, "status": exc.status, "response_bytes": len(exc.body)})
        provenance["timed_out"] = exc.timed_out
        provenance["error"] = str(exc)
        code = 124 if exc.timed_out else 1
    except (ValueError, UnicodeError, RecursionError) as exc:
        provenance["error"] = str(exc)
        code = code or 1
    provenance.update(completed=code == 0, returncode=code, stdout_bytes=len(raw), requests=requests)
    if provenance["error"]:
        print(provenance["error"], file=sys.stderr)
    if args.output:
        save_bytes(args.output, raw)
        if fields_path:
            save_bytes(fields_path, fields_raw)
        save_bytes(provenance_path, (json.dumps(provenance, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
        print(f"Saved {len(raw)} raw response bytes to {args.output}", file=sys.stderr)
        print(f"Provenance: {provenance_path}", file=sys.stderr)
    else:
        sys.stdout.buffer.write(raw)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
