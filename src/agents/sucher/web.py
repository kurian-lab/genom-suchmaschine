"""Bounded, model-free web tools.

``content`` retains decoded source (up to MAX_BYTES); ``text`` is an extracted
preview (up to MAX_TEXT_CHARS). Structured formats are not reformatted: use
``content`` for parsing, and check ``content_truncated`` before doing so.
``truncated`` includes preview truncation; ``partial`` means source bytes were
lost or the server returned HTTP 206. The runtime should persist content as
evidence and omit it from the normal
model preview. Search results are leads, not verified evidence.

Every request/redirect is checked against public DNS addresses. trust_env=False
is intentional: environment proxies could bypass these destination checks.
This is defense in depth, NOT OS network isolation: resolution and connection
are separate, so DNS rebinding remains possible. Deploy with network egress
controls for a hard SSRF boundary. Tests replace both DNS and HTTP transport;
no external network, proxy configuration, or real API key is needed.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import socket
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

MAX_BYTES = 2 * 1024 * 1024
MAX_TEXT_CHARS = 20_000
MAX_REDIRECTS = 5
BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"
DDG_URL = "https://html.duckduckgo.com/html/"
_REDIRECTS = {301, 302, 303, 307, 308}


async def _validate_url(url: str) -> str:
    """Reject unsafe URLs, and require *all* resolved addresses to be global."""
    try:
        if not isinstance(url, str) or any(ord(c) < 33 or ord(c) == 127 for c in url):
            raise ValueError
        parsed = urlsplit(url)
        host = parsed.hostname
        if (parsed.scheme.lower() != "https" or not host or "@" in parsed.netloc
                or parsed.port not in (None, 443) or "\\" in parsed.netloc):
            raise ValueError
        canonical = httpx.URL(url)
        host = canonical.host.rstrip(".").lower()
        if not host or host == "localhost" or host.endswith(".localhost") or "%" in host:
            raise ValueError
    except (ValueError, TypeError, httpx.InvalidURL):
        raise RuntimeError("Only public HTTPS URLs on port 443 without userinfo are allowed") from None
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            records = await asyncio.wait_for(
                asyncio.get_running_loop().getaddrinfo(
                    host, 443, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM
                ), timeout=5,
            )
            addresses = [ipaddress.ip_address(record[4][0]) for record in records]
        except (OSError, ValueError, asyncio.TimeoutError):
            raise RuntimeError("Public host DNS resolution failed") from None
    if not addresses or any(
        not address.is_global or address.is_multicast or address.is_reserved or (
        isinstance(address, ipaddress.IPv6Address)
        and address.ipv4_mapped is not None and not address.ipv4_mapped.is_global
    ) for address in addresses):
        raise RuntimeError("URL resolves to a non-public address")
    return str(canonical.copy_with(fragment=None))


def _html_text(content: str) -> str:
    soup = BeautifulSoup(content, "html.parser")
    for element in soup.select("script, style, nav, noscript, template"):
        element.decompose()
    return " ".join(soup.get_text(" ", strip=True).split())


async def _request(url: str, params: dict[str, str] | None = None,
                   *, brave_key: str | None = None) -> dict:
    """Keys are only sent to the fixed Brave endpoint; authenticated redirects fail."""
    if brave_key is not None and url != BRAVE_URL:
        raise RuntimeError("Search authentication is restricted to the Brave endpoint")
    try:
        async with asyncio.timeout(45):
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(15, connect=5), follow_redirects=False,
                trust_env=False, headers={"User-Agent": "SucherWeb/1.0", "Accept-Encoding": "identity"},
            ) as client:
                current = url
                for redirects in range(MAX_REDIRECTS + 1):
                    current = await _validate_url(current)
                    headers = {"X-Subscription-Token": brave_key} if brave_key is not None else {}
                    async with client.stream("GET", current, params=params, headers=headers) as response:
                        params = None
                        if response.status_code in _REDIRECTS:
                            if brave_key is not None:
                                raise RuntimeError("Authenticated Brave search redirect refused")
                            if redirects == MAX_REDIRECTS:
                                raise RuntimeError("Web request exceeded 5 redirects")
                            location = response.headers.get("location")
                            if not location:
                                raise RuntimeError("Web redirect is missing a Location header")
                            try:
                                current = str(response.url.join(location))
                            except (ValueError, httpx.InvalidURL):
                                raise RuntimeError("Invalid web redirect URL") from None
                            continue
                        if not 200 <= response.status_code < 300:
                            # Never include bodies, URLs, headers, or underlying exception messages.
                            raise RuntimeError(f"Web request failed with HTTP {response.status_code}")
                        if response.headers.get("content-encoding", "identity").strip().lower() not in {"", "identity"}:
                            raise RuntimeError("Compressed web responses are refused to enforce the memory limit")
                        body = bytearray()
                        partial = response.status_code == 206
                        async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                            remaining = MAX_BYTES - len(body)
                            body.extend(chunk[:remaining])
                            if len(chunk) > remaining:
                                partial = True
                                break
                        try:
                            content = body.decode(response.encoding or "utf-8", errors="replace")
                        except LookupError:
                            content = body.decode("utf-8", errors="replace")
                        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                        extracted = _html_text(content) if content_type in (
                            "text/html", "application/xhtml+xml"
                        ) else content
                        text = extracted[:MAX_TEXT_CHARS]
                        return {
                            "url": str(response.url), "status": response.status_code,
                            "content_type": content_type, "content": content, "text": text,
                            "truncated": partial or len(extracted) > MAX_TEXT_CHARS,
                            "content_truncated": partial,
                            "text_truncated": len(extracted) > MAX_TEXT_CHARS,
                            "partial": partial, "bytes_read": len(body),
                        }
    except (httpx.HTTPError, httpx.InvalidURL, asyncio.TimeoutError):
        raise RuntimeError("Web request failed (network, decoding, or timeout error)") from None
    raise RuntimeError("Web request could not be completed")


async def web_fetch(url: str, params: dict[str, str] | None = None) -> dict:
    """Fetch public HTTPS text; params are query strings, never headers/options."""
    if params is not None and (not isinstance(params, dict) or any(
        not isinstance(key, str) or not isinstance(value, str) for key, value in params.items()
    )):
        raise RuntimeError("params must be a mapping of strings to strings")
    return await _request(url, params)


def _result_url(href: str) -> str | None:
    """Unwrap DDG's already percent-decoded uddg value exactly once."""
    try:
        target = urljoin(DDG_URL, href)
        parsed = urlsplit(target)
        if parsed.hostname in {"duckduckgo.com", "html.duckduckgo.com", "www.duckduckgo.com"}:
            target = parse_qs(parsed.query).get("uddg", [target])[0]
            parsed = urlsplit(target)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or "@" in parsed.netloc:
            return None
        return target
    except ValueError:
        return None


async def web_search(query: str, max_results: int = 5) -> dict:
    """Search Brave when configured, otherwise DDG HTML; no model calls."""
    if not isinstance(query, str) or not query.strip():
        raise RuntimeError("Search query must be a non-empty string")
    if isinstance(max_results, bool) or not isinstance(max_results, int) or not 1 <= max_results <= 20:
        raise RuntimeError("max_results must be an integer between 1 and 20")
    key = os.environ.get("BRAVE_SEARCH_API_KEY", "").strip()
    if key:
        source = await _request(BRAVE_URL, {"q": query, "count": str(max_results)}, brave_key=key)
        if source["partial"]:
            raise RuntimeError("Brave search response exceeded the size limit; narrow the query")
        try:
            payload = json.loads(source["content"])
            if not isinstance(payload, dict) or payload.get("error"):
                raise ValueError
            items = payload.get("web", {}).get("results", [])
            if not isinstance(items, list):
                raise ValueError
            results = []
            for item in items:
                target = _result_url(item["url"])
                if target:
                    results.append({"title": _html_text(item.get("title", "")), "url": target,
                                    "snippet": _html_text(item.get("description", ""))})
        except (ValueError, KeyError, TypeError, AttributeError):
            raise RuntimeError("Brave returned an invalid search response") from None
        provider = "brave"
    else:
        source = await _request(DDG_URL, {"q": query})
        soup = BeautifulSoup(source["content"], "html.parser")
        if soup.select_one(".anomaly-modal, #challenge-form, #anomaly-form"):
            raise RuntimeError("DuckDuckGo blocked the search; retry later or configure BRAVE_SEARCH_API_KEY")
        results = []
        for block in soup.select(".result"):
            anchor = block.select_one("a.result__a")
            if anchor is None:
                continue
            target = _result_url(anchor.get("href", ""))
            if target:
                snippet = block.select_one(".result__snippet")
                results.append({"title": anchor.get_text(" ", strip=True), "url": target,
                                "snippet": snippet.get_text(" ", strip=True) if snippet else ""})
        if not results and (source["partial"] or not soup.select_one(".no-results, .result--no-result")):
            raise RuntimeError("DuckDuckGo returned empty or unrecognized/blocked HTML; retry later or configure BRAVE_SEARCH_API_KEY")
        provider = "duckduckgo"
    return {"query": query, "provider": provider, "results": results[:max_results],
            "url": source["url"], "status": source["status"],
            "partial": source["partial"], "truncated": source["partial"]}
