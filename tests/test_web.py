"""Offline tests: mocked HTTP transport and DNS, never real search credentials."""

import asyncio
import gzip
import json
import socket
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from agents.sucher import web


class Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = False
        self.yielded = 0

    async def __aiter__(self):
        for chunk in self.chunks:
            self.yielded += 1
            yield chunk

    async def aclose(self):
        self.closed = True


class WebTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.client_options = []
        self.handler = lambda request: httpx.Response(200, text="public data")
        original_client = httpx.AsyncClient

        def dispatch(request):
            self.requests.append(request)
            return self.handler(request)

        def client(**kwargs):
            self.client_options.append(kwargs)
            return original_client(transport=httpx.MockTransport(dispatch), **kwargs)

        self.dns = AsyncMock(return_value=[
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        ])
        for patcher in (
            patch.object(web.httpx, "AsyncClient", side_effect=client),
            patch.object(asyncio.get_running_loop(), "getaddrinfo", self.dns),
            patch.dict(web.os.environ, {"BRAVE_SEARCH_API_KEY": ""}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_fetch_public_html_and_query_parameters(self):
        self.handler = lambda request: httpx.Response(200, headers={"content-type": "text/html"}, text=(
            "<html><nav>ignore nav</nav><script>secret script</script>"
            "<style>ignore style</style><main><h1>Title</h1><p>Hello  world</p></main></html>"
        ))
        result = await web.web_fetch("https://example.org/data", {"q": "a & b"})
        self.assertEqual(result["status"], 200)
        self.assertEqual(result["content_type"], "text/html")
        self.assertEqual(result["text"], "Title Hello world")
        self.assertIn("<script>", result["content"])
        self.assertEqual(self.requests[0].url.params["q"], "a & b")
        self.assertEqual(result["url"], str(self.requests[0].url))
        self.assertFalse(result["truncated"])
        self.assertFalse(self.client_options[0]["trust_env"])
        self.assertFalse(self.client_options[0]["follow_redirects"])
        self.assertIsInstance(self.client_options[0]["timeout"], httpx.Timeout)
        self.assertNotIn("x-subscription-token", self.requests[0].headers)

    async def test_structured_text_is_preserved(self):
        for mime, content in (
            ("application/json", '{\n  "x": [1, 2], "html": "<nav>keep</nav>"\n}'),
            ("application/xml", '<root><nav>keep</nav></root>'),
            ("text/csv", 'name,value\n"a,b",2\n'),
            ("text/tab-separated-values", "name\tvalue\na\t2\n"),
        ):
            with self.subTest(mime=mime):
                self.handler = lambda request: httpx.Response(200, headers={"content-type": mime}, text=content)
                result = await web.web_fetch("https://example.org/data")
                self.assertEqual(result["content"], content)
                self.assertEqual(result["text"], content)

    async def test_preview_truncation_does_not_truncate_evidence(self):
        content = json.dumps({"data": "x" * (web.MAX_TEXT_CHARS + 10)})
        self.handler = lambda request: httpx.Response(200, text=content)
        result = await web.web_fetch("https://example.org")
        self.assertEqual(json.loads(result["content"])["data"], "x" * (web.MAX_TEXT_CHARS + 10))
        self.assertEqual(len(result["text"]), web.MAX_TEXT_CHARS)
        self.assertTrue(result["truncated"])
        self.assertTrue(result["text_truncated"])
        self.assertFalse(result["partial"])
        self.assertFalse(result["content_truncated"])

    async def test_stream_size_limit_and_cleanup(self):
        stream = Chunks([b"x" * 65536] * 40)
        self.handler = lambda request: httpx.Response(200, stream=stream)
        result = await web.web_fetch("https://example.org")
        self.assertEqual(result["bytes_read"], web.MAX_BYTES)
        self.assertEqual(len(result["content"]), web.MAX_BYTES)
        self.assertTrue(result["content_truncated"])
        self.assertTrue(result["partial"])
        self.assertLess(stream.yielded, 40)
        self.assertTrue(stream.closed)

    async def test_compressed_response_is_rejected_before_decoding(self):
        stream = Chunks([gzip.compress(b"x" * (web.MAX_BYTES + 100))])
        self.handler = lambda request: httpx.Response(200, headers={"content-encoding": "gzip"}, stream=stream)
        with self.assertRaisesRegex(RuntimeError, "Compressed web responses"):
            await web.web_fetch("https://example.org")
        self.assertEqual(self.requests[0].headers["Accept-Encoding"], "identity")
        self.assertEqual(stream.yielded, 0)
        self.assertTrue(stream.closed)

    async def test_http_partial_response_is_marked(self):
        self.handler = lambda request: httpx.Response(206, text="partial data")
        result = await web.web_fetch("https://example.org")
        self.assertTrue(result["partial"])
        self.assertTrue(result["content_truncated"])
        self.assertTrue(result["truncated"])
        self.assertFalse(result["text_truncated"])

    async def test_unknown_charset_falls_back_to_utf8(self):
        self.handler = lambda request: httpx.Response(200, headers={"content-type": "text/plain; charset=not-real"}, content="café".encode())
        self.assertEqual((await web.web_fetch("https://example.org"))["text"], "café")

    async def test_exact_byte_limit_is_not_partial(self):
        self.handler = lambda request: httpx.Response(200, content=b"x" * web.MAX_BYTES)
        result = await web.web_fetch("https://example.org")
        self.assertFalse(result["partial"])
        self.assertTrue(result["text_truncated"])

    async def test_rejects_unsafe_urls_before_request(self):
        urls = [
            "http://example.org", "https://example.org:444", "https://user:secret@example.org",
            "https://@example.org", "https://localhost", "https://foo.localhost.",
            "https://127.0.0.1", "https://0.0.0.0", "https://10.1.2.3", "https://172.16.0.1",
            "https://192.168.1.1", "https://169.254.169.254", "https://100.64.0.1",
            "https://[::1]", "https://[::]", "https://[fc00::1]", "https://[fe80::1]",
            "https://[::ffff:127.0.0.1]", "https://[fe80::1%25eth0]", "https://bad:port",
            "https://224.0.0.1", "https://[ff0e::1]", "https://[4000::1]", 
            "file:///etc/passwd", "https://example.org\n/", "https://example.org\\@localhost",
        ]
        for url in urls:
            with self.subTest(url=url), self.assertRaises(RuntimeError):
                await web.web_fetch(url)
        self.assertEqual(self.requests, [])

    async def test_public_ipv4_and_ipv6_literals(self):
        for url in ("https://93.184.216.34:443/", "https://[2606:4700:4700::1111]/"):
            result = await web.web_fetch(url)
            self.assertEqual(result["status"], 200)
        self.dns.assert_not_awaited()

    async def test_private_or_mixed_dns_answers_are_rejected(self):
        public = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        for address in ("127.0.0.1", "10.0.0.1", "::1", "fc00::1"):
            self.dns.return_value = [public, (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, 443))]
            with self.subTest(address=address), self.assertRaisesRegex(RuntimeError, "non-public"):
                await web.web_fetch("https://example.org")
        self.assertEqual(self.requests, [])

    async def test_dns_failure_is_sanitized(self):
        for error in (socket.gaierror("secret"), asyncio.TimeoutError()):
            self.dns.side_effect = error
            with self.assertRaisesRegex(RuntimeError, "DNS resolution failed") as caught:
                await web.web_fetch("https://example.org/?token=secret")
            self.assertNotIn("secret", str(caught.exception))
        self.dns.side_effect = None
        self.dns.return_value = []
        with self.assertRaises(RuntimeError):
            await web.web_fetch("https://example.org")

    async def test_public_redirect_and_relative_redirect(self):
        def handler(request):
            if request.url.path == "/start":
                return httpx.Response(302, headers={"location": "https://other.example/next"})
            if request.url.path == "/next":
                return httpx.Response(307, headers={"location": "/final"})
            return httpx.Response(200, text="finished")
        self.handler = handler
        result = await web.web_fetch("https://example.org/start", {"secret_query": "only-first"})
        self.assertEqual(result["url"], "https://other.example/final")
        self.assertEqual(self.dns.await_count, 3)
        self.assertNotIn("secret_query", self.requests[1].url.params)

    async def test_every_redirect_is_guarded(self):
        for target in ("http://example.org", "https://127.0.0.1", "https://[::1]",
                       "https://example.org:8443", "https://user:secret@example.org"):
            self.requests.clear()
            self.handler = lambda request: httpx.Response(302, headers={"location": target})
            with self.subTest(target=target), self.assertRaises(RuntimeError):
                await web.web_fetch("https://example.org")
            self.assertEqual(len(self.requests), 1)

    async def test_redirect_dns_is_rechecked(self):
        self.dns.side_effect = [self.dns.return_value, [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.0.1", 443))
        ]]
        self.handler = lambda request: httpx.Response(302, headers={"location": "/next"})
        with self.assertRaisesRegex(RuntimeError, "non-public"):
            await web.web_fetch("https://example.org")
        self.assertEqual(len(self.requests), 1)

    async def test_redirect_limit(self):
        self.handler = lambda request: httpx.Response(302, headers={"location": "/again"})
        with self.assertRaisesRegex(RuntimeError, "5 redirects"):
            await web.web_fetch("https://example.org")
        self.assertEqual(len(self.requests), 6)

    async def test_five_redirects_are_allowed(self):
        self.handler = lambda request: (
            httpx.Response(302, headers={"location": "/again"}) if len(self.requests) <= 5
            else httpx.Response(200, text="done")
        )
        self.assertEqual((await web.web_fetch("https://example.org"))["text"], "done")

    async def test_missing_redirect_location(self):
        self.handler = lambda request: httpx.Response(302)
        with self.assertRaisesRegex(RuntimeError, "Location"):
            await web.web_fetch("https://example.org")

    async def test_http_errors_do_not_expose_secrets(self):
        for status in (401, 403, 429, 500):
            self.handler = lambda request: httpx.Response(status, text="secret body")
            with self.subTest(status=status), self.assertRaisesRegex(RuntimeError, str(status)) as caught:
                await web.web_fetch("https://example.org/?token=secret")
            self.assertNotIn("secret", str(caught.exception))

    async def test_network_errors_do_not_expose_secrets(self):
        def handler(request):
            raise httpx.ReadTimeout("secret token", request=request)
        self.handler = handler
        with self.assertRaisesRegex(RuntimeError, "timeout") as caught:
            await web.web_fetch("https://example.org")
        self.assertNotIn("secret", str(caught.exception))

    async def test_query_params_cannot_set_headers(self):
        await web.web_fetch("https://example.org", {"Authorization": "query-only"})
        self.assertNotIn("authorization", self.requests[0].headers)
        for params in ({"header": {"token": "secret"}}, {"x": 1}, ["x"]):
            with self.assertRaisesRegex(RuntimeError, "mapping"):
                await web.web_fetch("https://example.org", params)

    async def test_ddg_parses_redirect_and_direct_results(self):
        html = '''<div class="result"><a class="result__a"
            href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2Fa%3Fx%3D1%25202">
            A <b>title</b></a><a class="result__snippet">A <b>snippet</b></a></div>
            <div class="result"><a class="result__a" href="https://other.example/">Other</a></div>'''
        self.handler = lambda request: httpx.Response(200, text=html)
        result = await web.web_search("gene & dataset", 2)
        self.assertEqual(result["provider"], "duckduckgo")
        self.assertEqual(result["results"], [
            {"title": "A title", "url": "https://example.org/a?x=1%202", "snippet": "A snippet"},
            {"title": "Other", "url": "https://other.example/", "snippet": ""},
        ])
        self.assertEqual(self.requests[0].url.params["q"], "gene & dataset")
        self.assertNotIn("x-subscription-token", self.requests[0].headers)

    async def test_ddg_blocked_or_empty_html_is_not_no_results(self):
        for html in ("", "<html>captcha</html>", '<form id="challenge-form"></form>',
                     '<div class="anomaly-modal">blocked</div>'):
            self.handler = lambda request: httpx.Response(200, text=html)
            with self.subTest(html=html), self.assertRaisesRegex(RuntimeError, "BRAVE_SEARCH_API_KEY"):
                await web.web_search("dataset")

    async def test_ddg_explicit_no_results(self):
        self.handler = lambda request: httpx.Response(200, text='<div class="no-results">No results</div>')
        self.assertEqual((await web.web_search("dataset"))["results"], [])

    async def test_ddg_truncated_empty_response_is_not_no_results(self):
        self.handler = lambda request: httpx.Response(200, text='<div class="no-results"></div>' + " " * web.MAX_BYTES)
        with self.assertRaisesRegex(RuntimeError, "BRAVE_SEARCH_API_KEY"):
            await web.web_search("dataset")

    async def test_brave_uses_fixed_endpoint_and_key(self):
        self.handler = lambda request: httpx.Response(200, json={"web": {"results": [
            {"title": "A <b>title</b>", "url": "https://example.org", "description": "A snippet"},
            {"title": "Other", "url": "https://other.example"},
        ]}})
        with patch.dict(web.os.environ, {"BRAVE_SEARCH_API_KEY": "fake-test-key"}):
            result = await web.web_search("dataset", 1)
        self.assertEqual(result["provider"], "brave")
        self.assertEqual(len(result["results"]), 1)
        self.assertEqual(result["results"][0]["title"], "A title")
        self.assertEqual(self.requests[0].url.host, "api.search.brave.com")
        self.assertEqual(self.requests[0].headers["x-subscription-token"], "fake-test-key")
        self.assertEqual(self.requests[0].url.params["count"], "1")
        self.assertNotIn("fake-test-key", json.dumps(result))

    async def test_brave_does_not_follow_authenticated_redirects(self):
        self.handler = lambda request: httpx.Response(302, headers={"location": "https://other.example"})
        with patch.dict(web.os.environ, {"BRAVE_SEARCH_API_KEY": "fake-test-key"}):
            with self.assertRaisesRegex(RuntimeError, "redirect refused"):
                await web.web_search("dataset")
        self.assertEqual(len(self.requests), 1)

    async def test_brave_errors_are_sanitized_without_fallback(self):
        self.handler = lambda request: httpx.Response(401, text="fake-test-key")
        with patch.dict(web.os.environ, {"BRAVE_SEARCH_API_KEY": "fake-test-key"}):
            with self.assertRaisesRegex(RuntimeError, "401") as caught:
                await web.web_search("dataset")
        self.assertNotIn("fake-test-key", str(caught.exception))
        self.assertEqual(len(self.requests), 1)

    async def test_brave_uses_the_same_dns_guard(self):
        self.dns.return_value = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443))
        ]
        with patch.dict(web.os.environ, {"BRAVE_SEARCH_API_KEY": "fake-test-key"}):
            with self.assertRaisesRegex(RuntimeError, "non-public"):
                await web.web_search("dataset")
        self.assertEqual(self.requests, [])

    async def test_truncated_brave_response_is_an_error(self):
        self.handler = lambda request: httpx.Response(200, content=b" " * (web.MAX_BYTES + 1))
        with patch.dict(web.os.environ, {"BRAVE_SEARCH_API_KEY": "fake-test-key"}):
            with self.assertRaisesRegex(RuntimeError, "size limit"):
                await web.web_search("dataset")

    async def test_invalid_brave_json(self):
        for body in ("not json", '[]', '{"web":{"results":"bad"}}', '{"error":"secret"}'):
            self.handler = lambda request: httpx.Response(200, text=body)
            with patch.dict(web.os.environ, {"BRAVE_SEARCH_API_KEY": "fake-test-key"}):
                with self.assertRaisesRegex(RuntimeError, "invalid search response"):
                    await web.web_search("dataset")

    async def test_invalid_search_arguments(self):
        for query, count in (("", 5), ("  ", 5), (None, 5), ("a", 0), ("a", 21), ("a", True), ("a", 1.5)):
            with self.subTest(query=query, count=count), self.assertRaises(RuntimeError):
                await web.web_search(query, count)
        self.assertEqual(self.requests, [])


if __name__ == "__main__":
    unittest.main()
