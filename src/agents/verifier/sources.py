"""Targeted public archive evidence, independent of discovery and SeqOut.

Identity here means repository-record identity, not biological truth. Semantic
claims still need the parent verifier. No search, login, or raw-data tools run.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from agents.sucher.tools import ToolRuntime

_PREVIEW = 19_500
_CACHE_BYTES = 16 * 1024 * 1024
_ACCESSION = re.compile(r"(?:G(?:SE|DS)\d+|[SED]RP\d+|PRJ(?:NA|EB|DB|CA)\d+|[CH]RA\d+|OMIX\d+|E-[A-Z]+-\d+|S-BSST\d+)")
_NCBI = "eutils.ncbi.nlm.nih.gov"
_ENA = "www.ebi.ac.uk"
_NGDC = "ngdc.cncb.ac.cn"


@dataclass
class SourceDocument:
    accession: str
    url: str
    evidence_file: str
    text: str
    identity_confirmed: bool
    partial: bool = False
    record_accessions: tuple[str, ...] = ()


class VerificationSources:
    def __init__(self, runtime: ToolRuntime, *, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self.runtime = runtime
        self._clock = clock
        self._sleep = sleep
        self._last_request: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self.lookups = 0

    def _cached(self, name: object) -> dict:
        if not isinstance(name, str) or not name:
            raise RuntimeError("Official source has no cached evidence file; retry web_fetch")
        root = Path(self.runtime.workspace).resolve()
        path = (root / name).resolve()
        if not path.is_relative_to(root) or path == root:
            raise RuntimeError("Official source evidence file escapes the runtime workspace")
        try:
            with path.open("rb") as stream:
                raw = stream.read(_CACHE_BYTES + 1)
            if len(raw) > _CACHE_BYTES:
                raise RuntimeError("Official source cached JSON exceeds the safe read limit")
            value = json.loads(raw)
        except (OSError, ValueError) as exc:
            raise RuntimeError("Cannot read official source cached JSON; retry web_fetch") from exc
        if not isinstance(value, dict):
            raise RuntimeError("Official source cached result must be a JSON object")
        return value

    @staticmethod
    def _official(url: object, host: str) -> str:
        try:
            if not isinstance(url, str) or any(ord(c) < 33 for c in url):
                raise ValueError
            parsed = urlsplit(url)
            if (parsed.scheme != "https" or parsed.hostname != host
                    or parsed.port not in (None, 443) or parsed.username is not None
                    or parsed.password is not None or "\\" in parsed.netloc):
                raise ValueError
        except ValueError:
            raise RuntimeError("Official source redirected outside its allowed HTTPS host") from None
        return url

    async def _fetch(self, url: str, host: str, params: dict[str, str] | None = None) -> tuple[dict, str]:
        self._official(url, host)
        lock = self._locks.setdefault(host, asyncio.Lock())
        async with lock:
            interval = 0.35 if host == _NCBI else 1.1
            if host in self._last_request:
                delay = interval - (self._clock() - self._last_request[host])
                if delay > 0:
                    await self._sleep(delay)
            self._last_request[host] = self._clock()
            args: dict = {"url": url}
            if params is not None:
                args["params"] = params
            self.lookups += 1
            serialized = await self.runtime.execute("web_fetch", json.dumps(args))
        try:
            result = json.loads(serialized)
        except (TypeError, ValueError) as exc:
            raise RuntimeError("web_fetch returned invalid JSON for official source") from exc
        partial = False
        # tool_*.json contains the complete tool result; web_fetch_*.json
        # contains the underlying response including source content.
        for _ in range(4):
            if not isinstance(result, dict) or result.get("ok") is False:
                raise RuntimeError("Official source fetch failed; check public availability and retry")
            partial |= bool(result.get("partial") or result.get("content_truncated"))
            evidence = result.get("evidence_file")
            if isinstance(result.get("content"), str):
                break
            if evidence is None:
                raise RuntimeError("Official source has no full cached content; retry web_fetch")
            next_result = self._cached(evidence)
            if isinstance(next_result.get("content"), str):
                # Preserve the raw response path, not its tool preview wrapper.
                next_result = {**next_result, "evidence_file": evidence}
            result = next_result
        else:
            raise RuntimeError("Official source evidence wrappers are too deeply nested")
        if not isinstance(evidence, str):
            raise RuntimeError("Official source is missing its persisted evidence file")
        # Also validate the path when content was directly included in a result.
        self._cached(evidence)
        result["url"] = self._official(result.get("url"), host)
        status = result.get("status", 200)
        if not isinstance(status, int) or not 200 <= status < 300:
            raise RuntimeError("Official source returned an unsuccessful HTTP status")
        result["partial"] = partial or status == 206
        return result, evidence

    @staticmethod
    def _json(response: dict) -> dict:
        try:
            value = json.loads(response["content"])
            if not isinstance(value, dict):
                raise ValueError
            return value
        except (ValueError, TypeError) as exc:
            raise RuntimeError("Official archive returned invalid JSON; retry or check record availability") from exc

    @staticmethod
    def _document(accession: str, response: dict, evidence: str, text: str,
                  matched: bool, record_accessions: tuple[str, ...] = ()) -> SourceDocument:
        partial = response["partial"] or len(text) > _PREVIEW
        return SourceDocument(accession, response["url"], evidence, text[:_PREVIEW],
                              matched and not partial, partial,
                              record_accessions if matched and not response["partial"] else ())

    async def fetch(self, accession: str) -> SourceDocument:
        if not isinstance(accession, str):
            raise RuntimeError("Provide a supported study/project accession, not a URL")
        accession = accession.strip().upper()
        if not _ACCESSION.fullmatch(accession):
            raise RuntimeError(f"Unsupported or invalid accession {accession!r}; provide an official study/project ID")
        if accession.startswith(("GSE", "GDS")):
            return await self._geo(accession)
        if accession.startswith(("SRP", "ERP", "DRP", "PRJNA", "PRJEB", "PRJDB")):
            return await self._ena(accession)
        if accession.startswith(("E-", "S-BSST")):
            response, evidence = await self._fetch(
                f"https://{_ENA}/biostudies/api/v1/studies/{accession}", _ENA)
            if response["partial"]:
                return self._document(accession, response, evidence, "Partial BioStudies source; identity unconfirmed.", False)
            record = self._json(response)
            ids = [record[key] for key in ("accno", "acc", "accession") if key in record]
            if not ids or any(value != accession for value in ids):
                raise RuntimeError(f"BioStudies root accession does not match {accession}; check public record")
            return self._document(accession, response, evidence, json.dumps(record, ensure_ascii=False), True,
                                  (accession,))
        return await self._ngdc(accession)

    async def _geo(self, accession: str) -> SourceDocument:
        base = f"https://{_NCBI}/entrez/eutils/"
        page_size = 100

        def number(value: object) -> int:
            if not isinstance(value, (str, int)) or isinstance(value, bool) or not re.fullmatch(r"[0-9]+", str(value)):
                raise RuntimeError("GEO search has invalid pagination metadata; retry official source")
            return int(value)

        ids: list[str] = []
        seen: set[str] = set()
        count = None
        while count is None or len(ids) < count:
            offset = len(ids)
            search, evidence = await self._fetch(base + "esearch.fcgi", _NCBI, {
                "db": "gds", "term": f"{accession}[ACCN]", "retmode": "json",
                "retmax": str(page_size), "retstart": str(offset)})
            if search["partial"]:
                return self._document(accession, search, evidence, "Partial GEO search; identity unconfirmed.", False)
            result = self._json(search).get("esearchresult")
            if not isinstance(result, dict):
                raise RuntimeError("GEO search is missing its results; retry official source")
            page_count = number(result.get("count"))
            if count is not None and page_count != count:
                raise RuntimeError("GEO search result count changed between pages; retry official source")
            count = page_count
            expected = min(page_size, count - offset)
            if (("retstart" in result and number(result["retstart"]) != offset)
                    or ("retmax" in result and number(result["retmax"]) != expected)):
                raise RuntimeError("GEO search has inconsistent pagination metadata; retry official source")
            page_ids = result.get("idlist")
            if (not isinstance(page_ids, list) or not page_ids or len(page_ids) != expected
                    or any(not isinstance(uid, str) or not re.fullmatch(r"[0-9]+", uid) for uid in page_ids)):
                raise RuntimeError(f"GEO search for {accession} is empty or incomplete; check accession/public availability")
            if len(set(page_ids)) != len(page_ids) or seen.intersection(page_ids):
                raise RuntimeError("GEO search has duplicate UIDs within or between pages; retry official source")
            ids.extend(page_ids)
            seen.update(page_ids)

        # All search hits must be inspected, even after an exact match: another
        # page could contain a second matching record or an incomplete response.
        matches = []
        for offset in range(0, len(ids), page_size):
            page_ids = ids[offset:offset + page_size]
            response, evidence = await self._fetch(base + "esummary.fcgi", _NCBI, {
                "db": "gds", "id": ",".join(page_ids), "retmode": "json"})
            if response["partial"]:
                return self._document(accession, response, evidence, "Partial GEO summary; identity unconfirmed.", False)
            summary = self._json(response).get("result", {})
            uids = summary.get("uids") if isinstance(summary, dict) else None
            if (not isinstance(uids, list) or any(not isinstance(uid, str) for uid in uids)
                    or len(uids) != len(page_ids) or len(set(uids)) != len(uids) or set(uids) != set(page_ids)
                    or set(summary) != {"uids", *page_ids}):
                raise RuntimeError("GEO summary has missing or inconsistent UIDs; retry official source")
            for uid in uids:
                record = summary.get(uid)
                if (not isinstance(record, dict) or not isinstance(record.get("accession"), str)
                        or not record["accession"] or ("uid" in record and record["uid"] != uid)):
                    raise RuntimeError("GEO summary is missing or has an inconsistent requested record; retry official source")
                if record["accession"] == accession:
                    matches.append((record, response, evidence))
        if len(matches) != 1:
            raise RuntimeError(f"GEO did not return one unique exact record for {accession}")
        record, response, evidence = matches[0]
        return self._document(accession, response, evidence, json.dumps(record, ensure_ascii=False), True,
                              (accession,))

    async def _ena(self, accession: str) -> SourceDocument:
        response, evidence = await self._fetch(f"https://{_ENA}/ena/browser/api/xml/{accession}", _ENA)
        if response["partial"]:
            return self._document(accession, response, evidence, "Partial ENA XML; identity unconfirmed.", False)
        content = response["content"]
        if re.search(r"<!\s*(?:DOCTYPE|ENTITY)", content, re.IGNORECASE):
            raise RuntimeError("ENA XML contains unsupported entity/DOCTYPE declarations")
        try:
            root = ET.fromstring(content)
        except ET.ParseError as exc:
            raise RuntimeError("ENA returned invalid XML; check public record availability") from exc
        local = lambda node: node.tag.rsplit("}", 1)[-1]
        matches = []
        for record in root.iter():
            if local(record) not in {"STUDY", "PROJECT"}:
                continue
            own_ids = [identifier.text.strip() for child in record if local(child) == "IDENTIFIERS"
                       for identifier in child if local(identifier) in {"PRIMARY_ID", "SECONDARY_ID"}
                       and identifier.text]
            if accession in own_ids:
                aliases = tuple(dict.fromkeys(value for value in own_ids
                                              if re.fullmatch(r"(?:[SED]RP|PRJ(?:NA|EB|DB))[0-9]+", value)))
                matches.append((record, aliases))
        if len(matches) != 1:
            raise RuntimeError(f"ENA did not return one unique STUDY/PROJECT identity for {accession}")
        record, aliases = matches[0]
        return self._document(accession, response, evidence, ET.tostring(record, encoding="unicode"), True, aliases)

    async def _ngdc(self, accession: str) -> SourceDocument:
        if accession.startswith("CRA"):
            path = f"gsa/browse/{accession}"
        elif accession.startswith("HRA"):
            path = f"gsa-human/browse/{accession}"
        elif accession.startswith("OMIX"):
            path = f"omix/release/{accession}"
        else:
            path = f"bioproject/browse/{accession}"
        response, evidence = await self._fetch(f"https://{_NGDC}/{path}", _NGDC)
        if urlsplit(response["url"]).path.rstrip("/") != "/" + path:
            raise RuntimeError("NGDC redirected to a different primary record route")
        soup = BeautifulSoup(response["content"], "html.parser")
        for element in soup.select("script, style, nav, noscript, template"):
            element.decompose()
        text = " ".join(soup.get_text(" ", strip=True).split())
        if re.search(r"captcha|verify (?:that )?you are human|sign in to (?:view|access)|record not found", text, re.I):
            raise RuntimeError(f"NGDC public record {accession} is unavailable or gated; use public metadata, not login/CAPTCHA bypass")
        # A related-record row cannot establish the primary page's identity.
        headings = " ".join(node.get_text(" ", strip=True) for node in soup.select("title, h1"))
        heading_ids = set(_ACCESSION.findall(headings))
        if heading_ids and accession not in heading_ids:
            raise RuntimeError("NGDC primary heading identifies a different record")
        primary_heading = accession in heading_ids

        def related(node) -> bool:
            for ancestor in node.parents:
                markers = str(ancestor.get("id", "")) + " " + " ".join(ancestor.get("class", []))
                if re.search(r"related|recommend|similar|citation|reference", markers, re.I):
                    return True
            table = node.find_parent("table")
            caption = table.find("caption") if table else None
            heading = node.find_previous(["h1", "h2", "h3", "h4", "h5", "h6"])
            return any(re.search(r"related|recommend|similar|citation|reference", item.get_text(" ", strip=True), re.I)
                       for item in (caption, heading) if item is not None)

        values = []
        labels = {"accession", "accession number", "accession id", "study accession"}
        if accession.startswith("PRJCA"):
            labels.update({"project accession", "bioproject accession", "bioproject id"})
        elif accession.startswith("CRA"):
            labels.update({"gsa accession", "gsa accession id"})
        elif accession.startswith("OMIX"):
            labels.update({"omix accession", "omix accession id", "omix id"})
        else:
            labels.update({"gsa-human accession", "gsa-human accession id"})
        for row in soup.select("tr"):
            if related(row):
                continue
            cells = row.find_all(["td", "th"], recursive=False)
            if len(cells) == 2 and cells[0].get_text(" ", strip=True).lower().rstrip(":").strip() in labels:
                values.append(cells[1].get_text(" ", strip=True))
        for term in soup.select("dt"):
            if related(term):
                continue
            value = term.find_next_sibling("dd")
            if value is not None and term.get_text(" ", strip=True).lower().rstrip(":").strip() in labels:
                values.append(value.get_text(" ", strip=True))
        if values and any(value != accession for value in values) and not response["partial"]:
            raise RuntimeError(f"NGDC accession row does not match {accession}; check official public record")
        # No labeled identity row: the parent may assess the compact public text,
        # but must not mistake this adapter's result for deterministic confirmation.
        if not text:
            raise RuntimeError(f"NGDC returned no public metadata for {accession}")
        return self._document(accession, response, evidence, text, primary_heading and bool(values) and all(v == accession for v in values))
