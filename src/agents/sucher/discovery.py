"""Append explicit discovery leads, not inferred mentions, to a workspace manifest.

Callers cache web evidence first and pass only the current skill call's known
output artifacts. This module neither integrates with the runtime nor imports
verification/coverage code. Discovery is not verification of a dataset's claims.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import TextIO
from urllib.parse import parse_qs, urlsplit

_PROJECT = re.compile(r"(?:GSE\d+|GDS\d+|[SED]RP\d+|PRJ[A-Z]+\d+|[CH]RA\d+|OMIX\d+|E-[A-Z]+-\d+|S-BSST\d+)", re.I)
_FIELDS = {"accession", "study_accession", "secondary_study_accession", "project_accession", "acc"}
_MANIFEST = "discovered-datasets.jsonl"


def _project(value: object) -> str | None:
    if isinstance(value, str) and _PROJECT.fullmatch(value.strip()):
        return value.strip().upper()
    return None


def _evidence(workspace: Path, value: str | Path) -> Path | None:
    root = workspace.resolve()
    path = Path(value)
    try:
        path = (path if path.is_absolute() else root / path).resolve(strict=True)
        if path.is_relative_to(root) and path.is_file() and path != root / _MANIFEST:
            return path
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def _official_url(value: object):
    if not isinstance(value, str) or any(ord(char) <= 32 for char in value):
        return None
    try:
        url = urlsplit(value)
        if (url.scheme not in {"http", "https"} or url.username is not None
                or url.password is not None or "\\" in url.netloc
                or url.port not in (None, 80 if url.scheme == "http" else 443)):
            return None
        if url.hostname not in {
            "www.ncbi.nlm.nih.gov", "ncbi.nlm.nih.gov", "eutils.ncbi.nlm.nih.gov",
            "www.ebi.ac.uk", "ebi.ac.uk", "www.ena.ac.uk", "ena.ac.uk",
            "ngdc.cncb.ac.cn", "bigd.big.ac.cn",
            "seqout.org", "www.seqout.org",
        }:
            return None
        return url
    except ValueError:
        return None


def _canonical(value: object) -> str | None:
    url = _official_url(value)
    if url is None:
        return None
    host, path = url.hostname, url.path.rstrip("/")
    candidate = None
    if host in {"www.ncbi.nlm.nih.gov", "ncbi.nlm.nih.gov"}:
        if path == "/geo/query/acc.cgi":
            values = parse_qs(url.query).get("acc", [])
            candidate = values[0] if len(values) == 1 else None
            return candidate.upper() if isinstance(candidate, str) and re.fullmatch(r"G(?:SE|DS)\d+", candidate, re.I) else None
        match = re.fullmatch(r"/(?:bioproject|sra)/([^/]+)", path)
        if match:
            candidate = match[1]
            return _project(candidate) if re.fullmatch(r"(?:PRJ[A-Z]+|[SED]RP)\d+", candidate, re.I) else None
    elif host in {"www.ebi.ac.uk", "ebi.ac.uk", "www.ena.ac.uk", "ena.ac.uk"}:
        match = re.fullmatch(r"/(?:ena/browser/view|biostudies/(?:[^/]+/)?studies|arrayexpress/experiments)/([^/]+)", path)
        if match:
            candidate = match[1]
    elif host in {"ngdc.cncb.ac.cn", "bigd.big.ac.cn"}:
        match = re.fullmatch(r"/(?:gsa/browse|gsa-human/browse|omix/release|bioproject/browse)/([^/]+)", path)
        if match:
            candidate = match[1]
    return _project(candidate)


def _append(workspace: Path, rows: Iterator[dict]) -> None:
    root = workspace.resolve()
    manifest = root / _MANIFEST
    # Never follow an existing manifest symlink, including one into the workspace.
    if manifest.is_symlink():
        return
    seen = set()
    output = None
    try:
        for row in rows:
            key = (row["accession"], row["evidence_file"], row.get("source_url"))
            if key in seen:
                continue
            seen.add(key)
            if output is None:
                output = manifest.open("a", encoding="utf-8")
            output.write(json.dumps(row, ensure_ascii=False) + "\n")
    finally:
        if output is not None:
            output.close()


class _JSONStream:
    """Small incremental JSON reader yielding scalar paths without building exports.

    Completed fields survive a truncated later row. JSONL callers isolate each
    line so a malformed line does not conceal subsequent valid records either.
    """

    def __init__(self, source: TextIO):
        self.source = source
        self.buffer = ""
        self.position = 0
        self.eof = False
        self.decoder = json.JSONDecoder()

    def fill(self) -> None:
        self.buffer = self.buffer[self.position:] + self.source.read(65536)
        self.position = 0
        if not self.buffer:
            self.eof = True

    def peek(self) -> str:
        while True:
            if self.position == len(self.buffer):
                if self.eof:
                    return ""
                self.fill()
                continue
            char = self.buffer[self.position]
            if not char.isspace():
                return char
            self.position += 1

    def expect(self, char: str) -> None:
        if self.peek() != char:
            raise ValueError("Invalid JSON delimiter")
        self.position += 1

    def scalar(self):
        self.peek()
        while True:
            try:
                value, end = self.decoder.raw_decode(self.buffer, self.position)
                if end < len(self.buffer):
                    if self.buffer[end] not in " \t\r\n,:]}":
                        raise ValueError("Invalid JSON scalar")
                    self.position = end
                    return value
                chunk = self.source.read(65536)
                if not chunk:
                    self.position = end
                    self.eof = True
                    return value
                self.buffer += chunk
            except json.JSONDecodeError:
                chunk = self.source.read(65536)
                if not chunk:
                    raise ValueError("Incomplete JSON") from None
                self.buffer = self.buffer[self.position:] + chunk
                self.position = 0

    def values(self, path: tuple = ()) -> Iterator[tuple[tuple, object]]:
        char = self.peek()
        if char == "{":
            self.position += 1
            if self.peek() == "}":
                self.position += 1
                return
            while True:
                if self.peek() != '"':
                    raise ValueError("Invalid JSON key")
                key = self.scalar()
                self.expect(":")
                yield from self.values((*path, key))
                if self.peek() == "}":
                    self.position += 1
                    return
                self.expect(",")
        elif char == "[":
            self.position += 1
            index = 0
            if self.peek() == "]":
                self.position += 1
                return
            while True:
                yield from self.values((*path, index))
                index += 1
                if self.peek() == "]":
                    self.position += 1
                    return
                self.expect(",")
        elif char:
            yield path, self.scalar()
        else:
            raise ValueError("Incomplete JSON")


def _fields(source: TextIO) -> Iterator[tuple[tuple, str]]:
    try:
        for path, value in _JSONStream(source).values():
            if path and isinstance(path[-1], str) and path[-1].lower() in _FIELDS:
                accession = _project(value)
                if accession:
                    yield path, accession
    except (ValueError, RecursionError):
        return


def _web_field(path: tuple, host: str | None, url_path: str) -> bool:
    # Only root rows and the documented API result envelopes; never recursively
    # mine description, snippet, references, or other incidental nested metadata.
    if len(path) == 1 or (len(path) == 2 and isinstance(path[0], int)):
        return True
    if host == "eutils.ncbi.nlm.nih.gov" and url_path.endswith("/esummary.fcgi"):
        return len(path) == 3 and path[0] == "result" and path[-1] == "accession"
    if host in {"seqout.org", "www.seqout.org"}:
        return (len(path) == 3 and path[0] == "results"
                or len(path) == 4 and path[:2] == ("data", "results"))
    return False


def record_web_discoveries(workspace: Path, result: dict, evidence_file: str, kind: str) -> None:
    """Record canonical search leads or explicit official fetched dataset rows."""
    evidence = _evidence(workspace, evidence_file)
    if evidence is None or kind not in {"web_search", "web_fetch", "search", "fetch"}:
        return
    origin = "web_search" if kind in {"web_search", "search"} else "web_fetch"
    relative = evidence.relative_to(workspace.resolve()).as_posix()

    def rows():
        def row(accession, url):
            return {"accession": accession, "evidence_file": relative,
                    "source_url": url, "origin": origin}

        if origin == "web_search":
            items = result.get("results", [])
            for item in items if isinstance(items, list) else []:
                if isinstance(item, dict) and (accession := _canonical(item.get("url"))):
                    yield row(accession, item["url"])
            return
        source_url = result.get("url")
        url = _official_url(source_url)
        if url is None:
            return
        if accession := _canonical(source_url):
            yield row(accession, source_url)
        content = result.get("content")
        if not isinstance(content, str):
            return
        for path, accession in _fields(io.StringIO(content)):
            if _web_field(path, url.hostname, url.path):
                yield row(accession, source_url)

    _append(workspace, rows())


def _artifact_fields(path: Path, geo_text: bool) -> Iterator[str]:
    with path.open(encoding="utf-8", errors="replace", newline="") as source:
        suffix = path.suffix.lower()
        if suffix in {".csv", ".tsv"}:
            for row in csv.DictReader(source, delimiter="\t" if suffix == ".tsv" else ","):
                for key, value in row.items():
                    if (isinstance(key, str) and key.strip().lower() in _FIELDS
                            and (accession := _project(value))):
                        yield accession
            return
        if suffix == ".jsonl":
            for line in source:
                yield from (accession for _, accession in _fields(io.StringIO(line)))
            return
        # stdout may be pretty JSON, JSONL, or GEO's human-readable summaries.
        first = ""
        header = ""
        for line in source:
            if line.strip():
                first = line.lstrip()[0]
                header = line
                break
        source.seek(0)
        if path.name == "stdout.txt" and first not in {"{", "["}:
            delimiter = "\t" if "\t" in header else ","
            columns = next(csv.reader([header], delimiter=delimiter), [])
            if any(column.strip().lower() in _FIELDS for column in columns):
                for row in csv.DictReader(source, delimiter=delimiter):
                    for key, value in row.items():
                        if (isinstance(key, str) and key.strip().lower() in _FIELDS
                                and (accession := _project(value))):
                            yield accession
                return
        if first in {"{", "["}:
            if suffix == ".json":
                yield from (accession for _, accession in _fields(source))
            else:
                # Try a complete JSON document first; the line pass also retains
                # JSONL rows following malformed lines or a logging interruption.
                yield from (accession for _, accession in _fields(source))
                source.seek(0)
                for line in source:
                    yield from (accession for _, accession in _fields(io.StringIO(line)))
        elif geo_text:
            for line in source:
                text = line.strip()
                match = re.fullmatch(r"(?:Accession(?: ID)?|Series(?: accession)?|Dataset(?: accession)?|GEO accession)\s*[:=]\s*(\S+)", text, re.I)
                if match and (accession := _project(match[1])):
                    yield accession
                # URLs must occupy the whole line (with an optional URL label).
                text = re.sub(r"^URL:\s*", "", text, flags=re.I)
                if accession := _canonical(text):
                    yield accession


def record_skill_discoveries(workspace: Path, skill: str, script: str, args: list[str], files: list[Path]) -> None:
    """Read only supplied result artifacts; append leads without modifying exports."""
    if any(arg in {"--help", "-h", "help"} for arg in args):
        return

    def rows():
        for supplied in files:
            path = _evidence(workspace, supplied)
            if path is None or path.name.lower().startswith("stderr"):
                continue
            if path.suffix.lower() not in {".json", ".jsonl", ".csv", ".tsv"} and path.name != "stdout.txt":
                continue
            for accession in _artifact_fields(path, skill == "geo_database"):
                yield {"accession": accession,
                       "evidence_file": path.relative_to(workspace.resolve()).as_posix(),
                       "origin": f"skill:{skill}:{script}"}

    _append(workspace, rows())
