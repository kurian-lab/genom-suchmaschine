# Recipes, failure modes, and reporting

Metadata examples use the installed `run_skill` interface and write below `results/`. No `RDP-Tools` executable or package installation is needed. The separate standalone downloader examples below are unchanged; raw downloads remain disabled in the app.

## Find usable query fields

```python
run_skill("riboseq-rdp-database", "scripts/rdp_query.py", ["fields", "--output", "results/fields.json"])
```

The fields response is a JSON list of strings from `https://rdp.ucc.ie/api/samples/fields/`. Use `ScientificName` for organism metadata; `ORGANISM` is unknown and rejected with a hint, never silently aliased. Each samples call fetches the live list again and rejects unknown query/selected fields.

For metadata about lung samples:

```python
run_skill("riboseq-rdp-database", "scripts/rdp_query.py", ["samples", "--query", "TISSUE=Lung", "--fields", "TISSUE,CELL_LINE", "--limit", "100", "--output", "results/lung.txt"])
```

To request a larger cap (without verified pagination or a total count):

```python
run_skill("riboseq-rdp-database", "scripts/rdp_query.py", ["samples", "--query", "TISSUE=Lung", "--limit", "500", "--output", "results/lung_500.txt"])
```

The CLI accepts one `--query FIELD=VALUE`; HTTP uses the direct field parameter,
not a `query` parameter. Prior live probes found
`https://rdp.ucc.ie/api/samples?query=TISSUE=Heart` ignored the filter and returned
unrelated rows, while direct `?TISSUE=Heart` worked and an impossible direct
tissue value returned `[]`. These are filter observations, not proof of total coverage.

For organism metadata, omitting `--fields` selects the default
`Run,SRAStudy,BioProject,TISSUE,CELL_LINE,ScientificName`:

```python
run_skill("riboseq-rdp-database", "scripts/rdp_query.py", ["samples", "--query", "ScientificName=Homo sapiens", "--output", "results/human.json"])
```

To select fewer columns while retaining filter validation:

```python
run_skill("riboseq-rdp-database", "scripts/rdp_query.py", ["samples", "--query", "TISSUE=Heart", "--fields", "Run,ScientificName", "--output", "results/heart.json"])
```

Effective fields also include `TISSUE`, although it was omitted from
`--fields`. Every returned row must have an exactly matching scalar filter
value; missing, contradictory or non-scalar values are validation errors.
This verifies returned metadata values only, not biological matching.

### Raw artifacts, errors and coverage

With `--output results/heart.json`:

- `results/heart.json` preserves the exact sample response bytes, even if
  validation fails; it is not a locally filtered or rewritten result.
- `results/heart.json.fields.json` preserves the raw field-discovery body.
- `results/heart.json.provenance.json` records completion, filter validation,
  errors, query limit and coverage information.

`fields --output results/fields.json` saves the raw fields body and
`results/fields.json.provenance.json`, without a duplicate discovery sidecar.
Without `--output`, the raw main response body goes to stdout. `--force`
permits replacement of existing artifacts.

`--limit` defaults to 100, range 1–1000000. Raising it requests a larger cap,
not verified pagination. `--timeout` defaults to `None` (no deadline); positive
seconds explicitly opt in, with no arbitrary upper bound. Network, protocol
and validation errors return nonzero (124 for timeout), preserving any available
raw body. Do not interpret failed or unavailable bodies as zero matches.
`completed: true` means successful retrieval and applicable validation only.
Coverage stays `unknown` and `pagination_verified` false: no verified
pagination/total contract exists, even for short/empty results.

## Multi-dimensional filtering (e.g., human liver + CHX)

Use the website's Samples → Filters panel, or a separately installed and configured RDP MCP integration with `query_samples(ScientificName="Homo sapiens", TISSUE="liver", INHIBITOR="CHX")`. The direct metadata client's CLI accepts one `FIELD=VALUE` query. Do **not** assume comma-separated multi-filter syntax or infer this client's pagination contract from a separate MCP package.

## Get files by sample accession

This is the separate standalone downloader workflow, not an app-enabled metadata operation.

Search by accession/metadata in the portal. Open the sample and click **GENERATE LINKS**. Use actual URLs produced by the site for the requested file types. Do not derive URLs from IDs.

Create a UTF-8 CSV such as:

```csv
url,filename
https://ACTUAL_HOST/ACTUAL_PATH/sample1.bam,sample1.bam
```

The line above is a **template**—replace BOTH placeholders with the actual URL and the desired name. A blank header-only CSV is included at `templates/download_manifest.csv`.

Preview the manifest:

```python
run_skill("riboseq-rdp-database", "scripts/rdp_download.py", ["--manifest", "results/approved_manifest.csv", "--output-dir", "results/files", "--allow-host", "ACTUAL_HOST"])
```

After approval:

```python
run_skill("riboseq-rdp-database", "scripts/rdp_download.py", ["--manifest", "results/approved_manifest.csv", "--output-dir", "results/files", "--allow-host", "ACTUAL_HOST", "--max-mb", "4096", "--download"])
```

Each completed file has a SHA-256 recorded in `results/files/download_log.jsonl`. Any file that exceeds `--max-mb` is aborted and its `.part` temporary file is deleted.

## Errors and limits

| Symptom | Response |
| --- | --- |
| Unknown field (including `ORGANISM`) | Inspect live `fields`; use `ScientificName` for organism metadata. Do not silently alias unknown fields or install an upstream CLI. |
| HTTP 403 / 404 / 5xx | Treat as an access/network/server error, not as empty sample results. Check browser/tutorial and try later. |
| Empty sample array | Report only the observed empty response after successful retrieval/validation; coverage remains unknown, not certified exhaustive absence. Verify case and controlled vocabulary. |
| Missing/contradictory/non-scalar filter column or invalid JSON | Treat as validation/protocol failure with nonzero exit. Inspect raw body and provenance; do not present unvalidated rows as matches. |
| Timeout | Exit 124; inspect preserved available bodies and failure provenance. Default is no deadline; change positive `--timeout` after checking service health. |
| Link host rejected | Confirm the generated link host and explicitly add `--allow-host THAT_HOST`; never broadly trust all hosts. |
| Redirect rejected | Manually verify the target host and include it in `--allow-host` if legitimate. |
| Download too large | Agree on files and storage limits first, then raise `--max-mb` explicitly. |
| File already exists | Compare checksum; use `--overwrite` only after confirmation. |
| Multiple filters needed | Use portal UI filters or a separately configured MCP client; do not make up CLI syntax. |

## Example final user report

"Queried RDP on [retrieval timestamp] using `TISSUE=Heart`, requested fields `Run,ScientificName` (effective fields also include `TISSUE`) and limit 100. The raw sample body, discovery body and provenance were saved under `results/heart.json`, `results/heart.json.fields.json` and `results/heart.json.provenance.json`. Retrieval/filter validation [succeeded / failed with exact error]. Coverage is unknown and pagination is unverified, even for a short/empty response. This does not establish biological matching. Links and sample counts are only provided if actually observed."
