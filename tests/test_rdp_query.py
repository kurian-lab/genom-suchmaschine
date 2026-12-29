"""Offline regression tests for the official RDP samples API wrapper."""

import importlib.util
import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit


ROOT = Path(__file__).resolve().parents[1]
QUERY = ROOT / "src/skills/riboseq-rdp-database/scripts/rdp_query.py"
FIELDS_URL = "https://rdp.ucc.ie/api/samples/fields/"
SAMPLES_URL = "https://rdp.ucc.ie/api/samples"
DEFAULT_FIELDS = ("Run", "SRAStudy", "BioProject", "TISSUE", "CELL_LINE", "ScientificName")


def json_body(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


FIELDS_BODY = json_body(list(DEFAULT_FIELDS) + ["AGE"])


def sample_row(**overrides):
    row = {
        "Run": "SRR000001",
        "SRAStudy": "SRP000001",
        "BioProject": "PRJNA000001",
        "TISSUE": "Heart",
        "CELL_LINE": "",
        "ScientificName": "Homo sapiens",
    }
    row.update(overrides)
    return row


def load_query():
    spec = importlib.util.spec_from_file_location("rdp_query_api_test", QUERY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RdpQueryAPITests(unittest.TestCase):
    def setUp(self):
        self.query = load_query()

    def invoke(self, argv, *, fields_body=FIELDS_BODY, sample_body=b"[]\n",
               field_error=None, sample_error=None):
        """Keep every request offline and inspect the public positional fetch API."""
        def fake_fetch(url, timeout):
            if url == FIELDS_URL:
                if field_error is not None:
                    raise field_error
                body = fields_body
            else:
                parts = urlsplit(url)
                self.assertEqual((parts.scheme, parts.netloc, parts.path),
                                 ("https", "rdp.ucc.ie", "/api/samples"))
                self.assertFalse(parts.fragment)
                if sample_error is not None:
                    raise sample_error
                body = sample_body
            return {"url": url, "status": 200, "body": body}

        stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        stderr = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        with patch.object(self.query, "fetch", side_effect=fake_fetch) as fetch, patch.object(
            self.query.sys, "stdout", stdout,
        ), patch.object(self.query.sys, "stderr", stderr):
            try:
                result = self.query.main(argv)
            except SystemExit as exc:
                # argparse rejects malformed CLI input with SystemExit(2).
                result = exc.code
            stdout.flush()
            stderr.flush()
            captured_stdout = stdout.buffer.getvalue()
            captured_stderr = stderr.buffer.getvalue().decode("utf-8")
        calls = fetch.call_args_list
        for call in calls:
            self.assertEqual(call.kwargs, {})
            self.assertEqual(len(call.args), 2)
        return result, calls, captured_stdout, captured_stderr

    def assert_sample_request(self, calls, *, field="TISSUE", value="Heart",
                              columns=DEFAULT_FIELDS, limit=100, timeout=None):
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0].args, (FIELDS_URL, timeout))
        self.assertEqual(calls[1].args[1], timeout)
        self.assertEqual(parse_qs(urlsplit(calls[1].args[0]).query, keep_blank_values=True), {
            field: [value], "fields": [",".join(columns)], "limit": [str(limit)],
        })

    def assert_provenance(self, output, code, *, rows=None, limit=100,
                          timeout=None, timed_out=False):
        provenance = json.loads(output.with_name(output.name + ".provenance.json").read_text())
        self.assertTrue({
            "completed", "returncode", "timed_out", "timeout_seconds", "query_limit",
            "coverage", "pagination_verified", "response_rows", "error",
        }.issubset(provenance))
        self.assertIs(provenance["completed"], code == 0)
        self.assertEqual(provenance["returncode"], code)
        self.assertIs(provenance["timed_out"], timed_out)
        self.assertEqual(provenance["timeout_seconds"], timeout)
        self.assertEqual(provenance["query_limit"], limit)
        self.assertEqual(provenance["coverage"], "unknown")
        self.assertIs(provenance["pagination_verified"], False)
        if rows is not None:
            self.assertEqual(provenance["response_rows"], rows)
        if code:
            self.assertTrue(provenance["error"])
        else:
            self.assertFalse(provenance["error"])
        return provenance

    def test_transport_uses_public_json_request_and_disallows_redirects(self):
        class Reply(io.BytesIO):
            status = 200
            length = None
        reply = Reply(b'[]\n')
        opener = Mock()
        opener.open.return_value = reply
        with patch.object(self.query, "build_opener", return_value=opener) as factory:
            response = self.query.fetch(SAMPLES_URL, 17)
        self.assertEqual(response, {"url": SAMPLES_URL, "status": 200, "body": b'[]\n'})
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, SAMPLES_URL)
        self.assertEqual(request.get_header("Accept"), "application/json")
        self.assertIsNone(request.get_header("Authorization"))
        self.assertIsNone(request.get_header("User-agent"))
        self.assertEqual(opener.open.call_args.kwargs, {"timeout": 17})
        self.assertIsInstance(factory.call_args.args[0], self.query.MetadataRedirect)
        handler = self.query.MetadataRedirect()
        self.assertIsNone(handler.redirect_request(
            request, None, 302, "Found", {}, "https://untrusted.example/samples",
        ))
        canonical = handler.redirect_request(request, None, 301, "Moved", {}, SAMPLES_URL + "/")
        self.assertEqual(canonical.full_url, SAMPLES_URL + "/")
        query_request = self.query.Request(SAMPLES_URL + "?TISSUE=Heart&limit=3")
        for destination in (SAMPLES_URL + "/?TISSUE=Lung&limit=3", SAMPLES_URL + "/?limit=3",
                            "http://rdp.ucc.ie/api/samples/?TISSUE=Heart&limit=3",
                            "https://rdp.ucc.ie/api/unrelated?TISSUE=Heart&limit=3"):
            self.assertIsNone(handler.redirect_request(query_request, None, 301, "Moved", {}, destination))
        canonical = handler.redirect_request(
            query_request, None, 301, "Moved", {}, SAMPLES_URL + "/?TISSUE=Heart&limit=3",
        )
        self.assertEqual(canonical.full_url, SAMPLES_URL + "/?TISSUE=Heart&limit=3")
        self.assertTrue(reply.closed)

    def test_transport_preserves_partial_body_on_timeout_and_early_eof(self):
        for timed_out in (False, True):
            with self.subTest(timed_out=timed_out):
                self.query._LAST_REQUEST = None
                class Reply(io.BytesIO):
                    status = 200
                    length = 20
                    def read1(inner, size):
                        chunk = super().read1(size)
                        if not chunk and timed_out:
                            raise TimeoutError("slow response")
                        return chunk
                reply = Reply(b'[{"TISSUE":')
                opener = Mock()
                opener.open.return_value = reply
                with patch.object(self.query, "build_opener", return_value=opener):
                    with self.assertRaises(self.query.APIError) as caught:
                        self.query.fetch(SAMPLES_URL, 5)
                self.assertEqual(caught.exception.body, b'[{"TISSUE":')
                self.assertEqual(caught.exception.timed_out, timed_out)
                self.assertEqual(caught.exception.status, 200)
                self.assertTrue(reply.closed)

    def test_transport_protocol_error_retains_collected_bytes(self):
        import http.client
        reply = Mock()
        reply.read1.side_effect = [b'[{"TISSUE":', http.client.LineTooLong("chunk size")]
        with self.assertRaises(self.query.APIError) as caught:
            self.query.read_body(reply, SAMPLES_URL, 200)
        self.assertEqual(caught.exception.body, b'[{"TISSUE":')
        self.assertEqual(caught.exception.status, 200)
        opener = Mock()
        opener.open.side_effect = http.client.BadStatusLine("broken status")
        with patch.object(self.query, "build_opener", return_value=opener):
            with self.assertRaises(self.query.APIError):
                self.query.fetch(SAMPLES_URL, 5)

    def test_transport_preserves_http_error_body(self):
        from urllib.error import HTTPError
        opener = Mock()
        opener.open.side_effect = HTTPError(SAMPLES_URL, 503, "Unavailable", {}, io.BytesIO(b"upstream error"))
        with patch.object(self.query, "build_opener", return_value=opener):
            with self.assertRaises(self.query.APIError) as caught:
                self.query.fetch(SAMPLES_URL, 5)
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(caught.exception.body, b"upstream error")
        self.assertFalse(caught.exception.timed_out)

    def test_parser_defaults(self):
        for action in ("fields", "samples"):
            argv = [action]
            if action == "samples":
                argv += ["--query", "TISSUE=Heart"]
            with self.subTest(action=action):
                args = self.query.make_parser().parse_args(argv)
                self.assertIsNone(args.timeout)
                self.assertFalse(args.force)
                self.assertIsNone(args.output)
                if action == "samples":
                    self.assertEqual(args.limit, 100)

    def test_fields_uses_official_endpoint_and_preserves_stdout_bytes(self):
        body = b' ["Run", "ScientificName", "TISSUE"] \n'
        code, calls, stdout, _ = self.invoke(["fields"], fields_body=body)
        self.assertEqual(code, 0)
        self.assertEqual([call.args for call in calls], [(FIELDS_URL, None)])
        self.assertEqual(stdout, body)

    def test_fields_output_is_exact_and_has_provenance(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / "fields.raw"
            code, calls, _, _ = self.invoke(["fields", "--output", str(output)])
            self.assertEqual(code, 0)
            self.assertEqual([call.args for call in calls], [(FIELDS_URL, None)])
            self.assertEqual(output.read_bytes(), FIELDS_BODY)
            self.assert_provenance(output, 0, limit=None)

    def test_samples_default_projection_uses_scientific_name(self):
        body = json_body([sample_row()])
        code, calls, stdout, _ = self.invoke(
            ["samples", "--query", "TISSUE=Heart"], sample_body=body,
        )
        self.assertEqual(code, 0)
        self.assert_sample_request(calls)
        self.assertEqual(stdout, body)
        self.assertNotIn("ORGANISM", calls[1].args[0])

    def test_filter_values_are_encoded_and_compared_exactly(self):
        for value in ("Heart", "heart muscle", "Heart & Lung", "Heart=Lung",
                      "Cœur & muscle=cardiaque 東京"):
            with self.subTest(value=value):
                code, calls, stdout, _ = self.invoke(
                    ["samples", "--query", "TISSUE=" + value, "--fields", "Run,TISSUE"],
                    sample_body=json_body([{"Run": "SRR1", "TISSUE": value}]),
                )
                self.assertEqual(code, 0)
                self.assert_sample_request(calls, value=value, columns=("Run", "TISSUE"))
                self.assertEqual(json.loads(stdout)[0]["TISSUE"], value)

    def test_explicit_timeout_and_limit_are_forwarded(self):
        for limit in (1, 321, 1_000_000):
            with self.subTest(limit=limit):
                code, calls, _, _ = self.invoke([
                    "samples", "--query", "TISSUE=Heart", "--limit", str(limit),
                    "--timeout", "17",
                ])
                self.assertEqual(code, 0)
                self.assert_sample_request(calls, limit=limit, timeout=17)

    def test_invalid_cli_is_rejected_before_fetch(self):
        invalid = [
            ["samples"],
            ["samples", "--query", "TISSUE"],
            ["samples", "--query", "=Heart"],
            ["samples", "--query", "TISSUE="],
            ["samples", "--query", "   =Heart"],
            ["samples", "--query", "TISSUE=   "],
        ]
        for value in ("0", "-1", "1000001", "1.5", "abc"):
            invalid.append(["samples", "--query", "TISSUE=Heart", "--limit", value])
        for action in ("fields", "samples"):
            for value in ("0", "-1", "1.5", "abc"):
                argv = [action, "--timeout", value]
                if action == "samples":
                    argv += ["--query", "TISSUE=Heart"]
                invalid.append(argv)
        for argv in invalid:
            with self.subTest(argv=argv):
                code, calls, _, _ = self.invoke(argv)
                self.assertEqual(code, 2)
                self.assertEqual(calls, [])

    def test_unknown_query_or_projection_field_never_requests_samples(self):
        for options in (
            ["--query", "UNKNOWN_FIELD=Heart"],
            ["--query", "TISSUE=Heart", "--fields", "Run,UNKNOWN_FIELD"],
        ):
            with self.subTest(options=options):
                code, calls, _, _ = self.invoke(["samples"] + options)
                self.assertEqual(code, 2)
                self.assertEqual([call.args for call in calls], [(FIELDS_URL, None)])

    def test_organism_is_rejected_with_scientific_name_hint_not_aliased(self):
        for options in (
            ["--query", "ORGANISM=Homo sapiens"],
            ["--query", "TISSUE=Heart", "--fields", "Run,ORGANISM"],
        ):
            with self.subTest(options=options):
                code, calls, _, stderr = self.invoke(["samples"] + options)
                self.assertEqual(code, 2)
                self.assertIn("ScientificName", stderr)
                self.assertTrue(all(call.args[0] == FIELDS_URL for call in calls))

    def test_reserved_parameters_cannot_be_filters_even_when_advertised(self):
        reserved = ("fields", "query", "limit", "offset", "page", "per_page")
        fields_body = json_body(list(DEFAULT_FIELDS) + list(reserved))
        for field in reserved:
            with self.subTest(field=field):
                code, calls, _, _ = self.invoke(
                    ["samples", "--query", field + "=Heart"], fields_body=fields_body,
                )
                self.assertEqual(code, 2)
                self.assertTrue(all(call.args[0] == FIELDS_URL for call in calls))

    def test_default_projection_is_validated_against_live_fields(self):
        fields_body = json_body([field for field in DEFAULT_FIELDS if field != "ScientificName"])
        code, calls, _, _ = self.invoke(
            ["samples", "--query", "TISSUE=Heart"], fields_body=fields_body,
        )
        self.assertEqual(code, 2)
        self.assertEqual([call.args for call in calls], [(FIELDS_URL, None)])

    def test_full_short_and_empty_responses_do_not_claim_complete_coverage(self):
        for count in (0, 1, 3):
            with self.subTest(count=count), TemporaryDirectory() as directory:
                output = Path(directory) / "output.raw"
                body = json_body([sample_row(Run="SRR" + str(i)) for i in range(count)])
                code, calls, _, _ = self.invoke([
                    "samples", "--query", "TISSUE=Heart", "--limit", "3",
                    "--output", str(output),
                ], sample_body=body)
                self.assertEqual(code, 0)
                self.assert_sample_request(calls, limit=3)
                self.assertEqual(output.read_bytes(), body)
                self.assertEqual(output.with_name(output.name + ".fields.json").read_bytes(), FIELDS_BODY)
                self.assert_provenance(output, 0, rows=count, limit=3)

    def test_nonexistent_tissue_empty_negative_control_is_valid(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / "empty.raw"
            tissue = "__nonexistent_tissue_regression_control__"
            code, calls, _, _ = self.invoke([
                "samples", "--query", "TISSUE=" + tissue, "--output", str(output),
            ], sample_body=b" [] \n")
            self.assertEqual(code, 0)
            self.assert_sample_request(calls, value=tissue)
            self.assertEqual(output.read_bytes(), b" [] \n")
            self.assert_provenance(output, 0, rows=0)

    def test_ignored_or_nonscalar_filter_is_failure_with_raw_output_preserved(self):
        for value in ("Lung", "heart", "Heart ", None, 1, True, ["Heart"], {"value": "Heart"}):
            with self.subTest(value=value), TemporaryDirectory() as directory:
                output = Path(directory) / "contradiction.raw"
                body = json_body([sample_row(), sample_row(Run="SRR2", TISSUE=value)])
                code, _, _, _ = self.invoke([
                    "samples", "--query", "TISSUE=Heart", "--output", str(output),
                ], sample_body=body)
                self.assertEqual(code, 1)
                self.assertEqual(output.read_bytes(), body)
                self.assertEqual(output.with_name(output.name + ".fields.json").read_bytes(), FIELDS_BODY)
                self.assert_provenance(output, 1)

    def test_numeric_filter_requires_exact_scalar_representation(self):
        for value, expected in (("42", 0), (42, 0), (42.0, 1), (None, 1), ([42], 1)):
            with self.subTest(value=value):
                code, _, _, _ = self.invoke([
                    "samples", "--query", "AGE=42", "--fields", "Run,AGE",
                ], sample_body=json_body([{"Run": "SRR1", "AGE": value}]))
                self.assertEqual(code, expected)

    def test_every_default_column_is_required_in_every_row(self):
        for field in DEFAULT_FIELDS:
            with self.subTest(field=field), TemporaryDirectory() as directory:
                output = Path(directory) / "missing.raw"
                row = sample_row(Run="SRR2")
                del row[field]
                body = json_body([sample_row(), row])
                code, _, _, _ = self.invoke([
                    "samples", "--query", "TISSUE=Heart", "--output", str(output),
                ], sample_body=body)
                self.assertEqual(code, 1)
                self.assertEqual(output.read_bytes(), body)
                self.assert_provenance(output, 1)

    def test_filter_column_is_required_even_when_not_explicitly_projected(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / "missing-filter.raw"
            body = json_body([{"Run": "SRR1"}])
            code, _, _, _ = self.invoke([
                "samples", "--query", "TISSUE=Heart", "--fields", "Run",
                "--output", str(output),
            ], sample_body=body)
            self.assertEqual(code, 1)
            self.assertEqual(output.read_bytes(), body)
            self.assert_provenance(output, 1)

    def test_explicit_projection_column_is_required(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / "missing-projection.raw"
            body = json_body([{"Run": "SRR1", "TISSUE": "Heart"}])
            code, _, _, _ = self.invoke([
                "samples", "--query", "TISSUE=Heart", "--fields", "Run,TISSUE,AGE",
                "--output", str(output),
            ], sample_body=body)
            self.assertEqual(code, 1)
            self.assertEqual(output.read_bytes(), body)
            self.assert_provenance(output, 1)

    def test_invalid_samples_json_or_unknown_pagination_shape_is_preserved(self):
        bodies = (
            b"not json\n", b"<html>upstream error</html>\n", b"\xff\x00",
            b"[" * 2000 + b"]" * 2000,
            b"null", b'"Heart"', b"42", b"{}",
            json_body({"results": [sample_row()], "next": "?page=2"}),
            json_body({"data": [sample_row()], "total": 1}),
            json_body([None]), json_body(["Heart"]), json_body([[sample_row()]]),
            json_body([sample_row(), 42]),
        )
        for body in bodies:
            with self.subTest(body=body), TemporaryDirectory() as directory:
                output = Path(directory) / "invalid.raw"
                code, _, _, _ = self.invoke([
                    "samples", "--query", "TISSUE=Heart", "--output", str(output),
                ], sample_body=body)
                self.assertEqual(code, 1)
                self.assertEqual(output.read_bytes(), body)
                self.assertEqual(output.with_name(output.name + ".fields.json").read_bytes(), FIELDS_BODY)
                self.assert_provenance(output, 1)

    def test_more_rows_than_limit_fails_and_preserves_all_rows(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / "too-many.raw"
            body = json_body([sample_row(), sample_row(Run="SRR2")])
            code, calls, _, _ = self.invoke([
                "samples", "--query", "TISSUE=Heart", "--limit", "1",
                "--output", str(output),
            ], sample_body=body)
            self.assertEqual(code, 1)
            self.assert_sample_request(calls, limit=1)
            self.assertEqual(output.read_bytes(), body)
            self.assert_provenance(output, 1, rows=2, limit=1)

    def test_invalid_field_metadata_is_preserved_and_prevents_sample_request(self):
        bodies = (
            b"not json", b"<html>error</html>", b"\xff", b"null", b'"TISSUE"',
            b"[" * 2000 + b"]" * 2000,
            b"{}", json_body({"fields": list(DEFAULT_FIELDS)}),
            json_body([{"name": "TISSUE"}]), json_body(["TISSUE", 1]),
        )
        for body in bodies:
            with self.subTest(body=body), TemporaryDirectory() as directory:
                output = Path(directory) / "bad-fields.raw"
                code, calls, _, _ = self.invoke([
                    "samples", "--query", "TISSUE=Heart", "--output", str(output),
                ], fields_body=body)
                self.assertEqual(code, 1)
                self.assertEqual([call.args for call in calls], [(FIELDS_URL, None)])
                self.assertEqual(output.with_name(output.name + ".fields.json").read_bytes(), body)
                self.assert_provenance(output, 1)

    def test_fields_action_rejects_non_list_of_strings_and_preserves_raw(self):
        for body in (b"<html>error</html>", b"{}", b"null", b'["Run", 1]', b'[{}]'):
            with self.subTest(body=body), TemporaryDirectory() as directory:
                output = Path(directory) / "fields.raw"
                code, calls, _, _ = self.invoke(
                    ["fields", "--output", str(output)], fields_body=body,
                )
                self.assertEqual(code, 1)
                self.assertEqual([call.args for call in calls], [(FIELDS_URL, None)])
                self.assertEqual(output.read_bytes(), body)
                self.assert_provenance(output, 1, limit=None)

    def test_existing_artifacts_are_not_overwritten_without_force(self):
        for suffix in ("", ".fields.json", ".provenance.json"):
            with self.subTest(suffix=suffix), TemporaryDirectory() as directory:
                output = Path(directory) / "protected.raw"
                protected = output.with_name(output.name + suffix)
                protected.write_bytes(b"existing artifact\x00\n")
                before = {path.name: path.read_bytes() for path in Path(directory).iterdir()}
                code, calls, _, _ = self.invoke([
                    "samples", "--query", "TISSUE=Heart", "--output", str(output),
                ], sample_body=json_body([sample_row()]))
                self.assertEqual(code, 2)
                self.assertEqual(calls, [])
                self.assertEqual(
                    {path.name: path.read_bytes() for path in Path(directory).iterdir()}, before,
                )

    def test_force_replaces_all_sample_artifacts(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / "replace.raw"
            for suffix in ("", ".fields.json", ".provenance.json"):
                output.with_name(output.name + suffix).write_bytes(b"old artifact")
            body = json_body([sample_row()])
            code, calls, _, _ = self.invoke([
                "samples", "--query", "TISSUE=Heart", "--output", str(output), "--force",
            ], sample_body=body)
            self.assertEqual(code, 0)
            self.assert_sample_request(calls)
            self.assertEqual(output.read_bytes(), body)
            self.assertEqual(output.with_name(output.name + ".fields.json").read_bytes(), FIELDS_BODY)
            self.assert_provenance(output, 0, rows=1)

    def test_field_endpoint_403_preserves_denial_without_requesting_samples(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / "denied.raw"
            body = b"<html>403 Forbidden</html>"
            error = self.query.APIError("RDP returned HTTP 403", url=FIELDS_URL, body=body, status=403)
            code, calls, _, stderr = self.invoke([
                "samples", "--query", "TISSUE=Heart", "--output", str(output),
            ], field_error=error)
            self.assertEqual(code, 1)
            self.assertEqual([call.args for call in calls], [(FIELDS_URL, None)])
            self.assertEqual(output.read_bytes(), b"")
            self.assertEqual(output.with_name(output.name + ".fields.json").read_bytes(), body)
            provenance = self.assert_provenance(output, 1)
            self.assertEqual(provenance["requests"][0]["status"], 403)
            self.assertEqual(provenance["filter_validation"], "not_run")
            self.assertIn("403", stderr)

    def test_api_error_preserves_sample_body_and_failure_provenance(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / "http-error.raw"
            body = b"<html>service unavailable</html>\n"
            error = self.query.APIError(
                "HTTP 503", url=SAMPLES_URL, body=body, status=503, timed_out=False,
            )
            self.assertIsInstance(error, RuntimeError)
            code, _, _, _ = self.invoke([
                "samples", "--query", "TISSUE=Heart", "--output", str(output),
            ], sample_error=error)
            self.assertEqual(code, 1)
            self.assertEqual(output.read_bytes(), body)
            self.assertEqual(output.with_name(output.name + ".fields.json").read_bytes(), FIELDS_BODY)
            self.assert_provenance(output, 1)


if __name__ == "__main__":
    unittest.main()
