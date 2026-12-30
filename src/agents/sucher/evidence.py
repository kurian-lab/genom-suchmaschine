"""Run-local, integrity-checked evidence reuse and non-interpretive extraction.

The index is deliberately in memory, never restored from a previous run. Raw
artifacts and retrieval provenance are append-only; projections are detached
copies and never replace evidence. Hashes describe the saved (redacted) evidence,
not unobserved wire bytes. This is not a filesystem security sandbox.
"""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from xml.etree.ElementTree import ParseError

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException


def sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def web_key(url: str, params: dict[str, str] | None = None) -> str:
    """Normalize only HTTPS origin spelling/default port and unsent fragments.

    Preserve path case, escapes, query ordering/duplicates, and parameter order.
    Do not merge explicit params with URL queries: the HTTP client's treatment
    of these differs from concatenation. False misses are safer than false hits.
    """
    try:
        parsed = urlsplit(url)
        if (parsed.scheme.lower() != "https" or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.port not in (None, 443) or "\\" in parsed.netloc
                or any(ord(char) <= 32 or ord(char) == 127 for char in url)):
            raise ValueError
        host = parsed.hostname.lower()
        origin = f"[{host}]" if ":" in host else host
        canonical = urlunsplit(("https", origin, parsed.path, parsed.query, ""))
        if "?" in url.split("#", 1)[0] and not parsed.query:
            canonical += "?"
    except (ValueError, TypeError):
        raise ValueError("Only public HTTPS URLs on port 443 without userinfo are allowed") from None
    # Keep None distinct from an explicitly empty mapping (client semantics).
    return sha256(json.dumps([canonical, list(params.items()) if params is not None else None],
                             ensure_ascii=False).encode("utf-8"))


@dataclass(frozen=True)
class Evidence:
    path: str
    digest: str
    provenance_file: str
    provenance_digest: str
    source_digest: str
    origin_json: str


class EvidenceCache:
    def __init__(self, workspace: Path):
        self.workspace = workspace
        self.root = workspace.resolve()
        self.entries: dict[str, Evidence] = {}
        # Keep original digests after eviction: known invalid paths must never
        # fall back to ordinary mutable-artifact reads, even if later restored.
        self.artifacts: dict[str, tuple[tuple[str, str], ...]] = {}
        self.invalid_artifacts: set[str] = set()
        self.web: dict[str, str] = {}
        self.parsed: dict[tuple[str, str], object] = {}
        self.hits = 0
        self.misses = 0
        self.invalidations = 0
        self.parse_count = 0

    def check_workspace(self) -> None:
        if self.workspace.is_symlink() or self.workspace.resolve() != self.root:
            raise ValueError("Evidence workspace identity changed")

    def save(self, path: str, content: str) -> str:
        """Publish a new artifact, never overwrite a raw source or its sidecar."""
        self.check_workspace()
        relative = Path(path)
        if relative.name != path or path in {"", ".", ".."}:
            raise ValueError("New evidence artifacts require a workspace-local filename")
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.check_workspace()
        with (self.workspace / relative).open("x", encoding="utf-8") as stream:
            stream.write(content)
        return path

    def read(self, path: str) -> bytes:
        self.check_workspace()
        relative = Path(path)
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise ValueError("Evidence must remain inside this run's workspace")
        resource = self.workspace
        for part in ("", *relative.parts):
            resource = resource / part
            if resource.is_symlink():
                raise ValueError("Evidence symlinks are not reusable")
        if not resource.resolve(strict=True).is_relative_to(self.workspace.resolve(strict=True)):
            raise ValueError("Evidence must remain inside this run's workspace")
        if not resource.is_file():
            raise ValueError("Evidence file not found inside this run's workspace")
        return resource.read_bytes()

    def register_artifacts(self, digests: dict[str, str]) -> None:
        group = tuple((Path(path).as_posix(), digest) for path, digest in digests.items())
        if any(path in self.artifacts for path, _ in group):
            raise ValueError("Evidence paths cannot be registered again; create fresh artifacts")
        for path, _ in group:
            self.artifacts[path] = group

    def read_registered(self, path: str) -> bytes | None:
        """Verify the entire evidence/provenance group and return a snapshot.

        Only unregistered paths return None. Invalid registrations are permanent
        tombstones for this run, including their provenance and sibling files.
        """
        path = Path(path).as_posix()
        group = self.artifacts.get(path)
        if group is None:
            return None
        error = "Cached evidence is missing, changed, or outside this workspace; fetch it again using fresh paths"
        if path in self.invalid_artifacts:
            raise ValueError(error)
        raw = None
        try:
            for member, digest in group:
                content = self.read(member)
                if sha256(content) != digest:
                    raise ValueError("Cached evidence integrity check failed")
                if member == path:
                    raw = content
        except (OSError, ValueError, RuntimeError) as exc:
            self.invalid_artifacts.update(member for member, _ in group)
            for member, _ in group:
                entry = self.entries.pop(member, None)
                if entry is not None:
                    self.parsed = {key: value for key, value in self.parsed.items() if key[0] != entry.digest}
                    self.invalidations += 1
            raise ValueError(error) from exc
        return raw

    def register(self, path: str, provenance_file: str, origin: dict, source_digest: str) -> Evidence:
        entry = Evidence(path, sha256(self.read(path)), provenance_file,
                         sha256(self.read(provenance_file)), source_digest,
                         json.dumps(origin, ensure_ascii=False))
        self.register_artifacts({path: entry.digest, provenance_file: entry.provenance_digest})
        self.entries[path] = entry
        return entry

    def verified(self, path: str) -> tuple[Evidence, bytes]:
        raw = self.read_registered(path)
        entry = self.entries.get(path)
        if entry is None or raw is None:
            raise ValueError("Unknown cached evidence path; use a path returned by web_fetch or lookup_evidence")
        return entry, raw

    def get_web(self, key: str) -> tuple[Evidence, dict] | None:
        path = self.web.get(key)
        if path is not None:
            try:
                entry, raw = self.verified(path)
                result = json.loads(raw)
            except ValueError:
                self.web.pop(key, None)
            else:
                self.hits += 1
                return entry, result
        self.misses += 1
        return None

    @staticmethod
    def provenance(entry: Evidence) -> dict:
        return {"evidence_file": entry.path, "evidence_sha256": entry.digest,
                "source_sha256": entry.source_digest, "provenance_file": entry.provenance_file,
                "origin": json.loads(entry.origin_json)}

    def summary(self) -> dict:
        return {"scope": "run", "web_entries": sum(path in self.entries for path in self.web.values()),
                "hits": self.hits, "misses": self.misses, "invalidations": self.invalidations,
                "parsed_entries": len(self.parsed), "parse_count": self.parse_count}

    def lookup(self, contains: str, offset: int = 0, limit: int = 10) -> dict:
        matches = []
        invalid_before = self.invalidations
        for path in list(self.entries):
            try:
                entry, raw = self.verified(path)
            except ValueError:
                continue
            if contains.casefold() in raw.decode("utf-8").casefold():
                matches.append(self.provenance(entry))
        return {"matches": matches[offset:offset + limit], "total_matches": len(matches),
                "next_offset": offset + limit if offset + limit < len(matches) else None,
                "invalidated_entries": self.invalidations - invalid_before,
                "note": "Literal cached-source matches only; not source, sample, or pairing verification."}

    def extract(self, path: str, format: str = "auto", records_path: str = "",
                fields: list[str] | None = None, contains: str = "", offset: int = 0,
                limit: int = 10, characters: int = 2000) -> dict:
        entry, raw = self.verified(path)
        envelope = json.loads(raw)
        content = envelope["content"]
        if format == "auto":
            format = "xml" if content.lstrip().startswith("<") else "json"
        key = (entry.digest, format)
        if key not in self.parsed:
            try:
                if format == "json":
                    parsed = json.loads(content)
                elif format == "xml":
                    root = ElementTree.fromstring(content, forbid_dtd=True, forbid_entities=True, forbid_external=True)
                    parsed = {root.tag: _xml_value(root)}
                else:
                    raise ValueError("Use json or xml for structured evidence extraction")
            except (ValueError, ParseError, DefusedXmlException, RecursionError) as exc:
                raise ValueError("Evidence is not safe, complete JSON/XML; use read_result for the saved source") from exc
            self.parsed[key] = parsed
            self.parse_count += 1
        data = self.parsed[key]
        selected = _project(data, records_path) if records_path else data
        if selected is None:
            records = []
        else:
            records = selected if isinstance(selected, list) else [selected]
        matches = [record for record in records if not contains or contains.casefold() in
                   json.dumps(record, ensure_ascii=False).casefold()]
        page = [{field: _project(record, field) for field in fields} if fields else record
                for record in matches[offset:offset + limit]]
        # Bound JSON *after* escaping, without returning silently clipped fields.
        delivered = []
        for record in page:
            if len(json.dumps([*delivered, record], ensure_ascii=False)) > characters:
                break
            delivered.append(copy.deepcopy(record))
        following = offset + len(delivered)
        return {**self.provenance(entry), "format": format, "records": delivered,
                "total_matches": len(matches),
                "next_offset": following if following < len(matches) else None,
                "preview_truncated": len(delivered) < len(page), "source_partial": False,
                "partial": False, "projection": fields or [],
                "note": "Mechanical extraction only, not a source or pairing verdict. Full evidence remains at evidence_file. "
                        "If no record fits, project fewer fields or use read_result to read the full saved source."}


def _project(value: object, path: str) -> object:
    for part in path.split("."):
        if isinstance(value, dict):
            value = value.get(part)
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            return None
    return value


def _xml_value(node) -> object:
    # Tags retain namespace URIs. Attributes use @name; mixed text uses #text.
    result = {"@" + key: value for key, value in node.attrib.items()}
    for child in node:
        value = _xml_value(child)
        if child.tag in result:
            if not isinstance(result[child.tag], list):
                result[child.tag] = [result[child.tag]]
            result[child.tag].append(value)
        else:
            result[child.tag] = value
    text = ((node.text or "") + "".join(child.tail or "" for child in node)).strip()
    if not result:
        return text
    if text:
        result["#text"] = text
    return result
