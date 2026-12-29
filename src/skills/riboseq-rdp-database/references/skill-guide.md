
# RiboSeq.Org Data Portal — data retrieval

Use this skill to **request and retrieve public data**, not to submit a private-data access application. The RiboSeq.Org Data Portal (RDP) at <https://rdp.ucc.ie/home> indexes public ribosome-profiling samples and studies. Scripted metadata queries use a **direct standard-library HTTP client**, replacing the `RDP-Tools` subprocess without changing the metadata CLI interface. The separate bundled downloader is unchanged; raw downloads remain disabled in the app.

## Before using this skill

- Determine whether the user wants (a) sample/study discovery, (b) metadata, (c) file download links, or (d) the actual data files.
- Extract explicit organism, tissue, cell line, inhibitor, condition, library type, study accession, run accession, requested fields, file formats, and output location. Do **not** invent fields, accessions, download links, or sample counts.
- If the question can be answered with metadata, do not download large sequencing files.
- Do not claim an API call or download succeeded without real command output. The portal may be unreachable; errors are not "zero results".
- Public datasets normally do not require registration; never attempt to bypass access controls. Only download public files from links supplied by the portal or an authorized user.

## Setup

Python 3.10+ recommended. No external Python dependencies, `RDP-Tools`
executable or `RiboSeq-DP-Tools` installation are needed for metadata querying.
Use `scripts/rdp_query.py --help` or `fields --help` / `samples --help` for
options through the installed tool interface.

```text
scripts/rdp_query.py fields [--timeout SECONDS] [--output PATH] [--force]
scripts/rdp_query.py samples --query FIELD=VALUE [--fields A,B] [--limit N] [--timeout SECONDS] [--output PATH] [--force]
```

## Workflow A: discover fields before filtering

```python
run_skill("riboseq-rdp-database", "scripts/rdp_query.py", ["fields", "--output", "results/sample_fields.json"])
```

`https://rdp.ucc.ie/api/samples/fields/` returns a JSON list of field-name
strings, including `ScientificName`, not `ORGANISM`. Review that live list;
preserve capitalization and check controlled values against observed metadata.
Each samples call fetches live fields again and rejects unknown query/selected
fields. Use `ScientificName` for organism metadata; `ORGANISM` is rejected with
a hint to use `ScientificName`, never silently aliased.

## Workflow B: query sample metadata

Use **one nonempty `FIELD=VALUE` filter** per call. Start with a modest result limit and request useful columns. If `--fields` is omitted, the default is `Run,SRAStudy,BioProject,TISSUE,CELL_LINE,ScientificName`.

```python
run_skill("riboseq-rdp-database", "scripts/rdp_query.py", ["samples", "--query", "ScientificName=Homo sapiens", "--limit", "100", "--output", "results/human_samples.json"])
run_skill("riboseq-rdp-database", "scripts/rdp_query.py", ["samples", "--query", "TISSUE=Heart", "--fields", "Run,ScientificName", "--output", "results/heart_samples.json"])
```

The HTTP request goes to `https://rdp.ucc.ie/api/samples` using direct field
parameters such as `?TISSUE=Heart`, not `?query=TISSUE=Heart`. Prior live probes
found the `query` form ignored the filter and returned unrelated rows; direct
Heart filtering worked and an impossible direct tissue value returned `[]`.
These observations establish filter behavior only, not pagination or totals.

Effective fields always include the filter column, even if not selected
explicitly (`TISSUE` in the Heart example). Validation requires every returned
row to contain an exactly matching scalar filter value. Missing, contradictory
or non-scalar values fail validation rather than being dropped silently. Exact
metadata equality is not verification of biological matching.

For additional filters use the portal website (Samples page → Filters) or a
separately configured RDP MCP client; do not invent multi-filter CLI syntax.

`--limit` defaults to 100 (integer range 1–1000000). Expand it only on user
request or when needed to answer the question. It is a query cap, not proof of
total sample count. Coverage is always `unknown`, `pagination_verified` false:
no verified pagination/total contract exists, even for short or empty results.

`--timeout` defaults to `None` (no deadline); positive seconds explicitly opt in,
with no arbitrary upper bound. Network, protocol and validation errors return
nonzero (124 for timeout), preserving available raw bodies. Do not substitute
empty results for unavailable or invalid responses. `--force` permits output
replacement; otherwise preserve existing artifacts.

## Workflow C: obtain download links

Preferred supported options:

1. In <https://rdp.ucc.ie/home>, open **Samples** (or **Studies**), set filters, select samples, and choose **GENERATE LINKS**. The **Options** menu can generate links for all samples matching selected filters.
2. Alternatively, use an RDP MCP integration with documented `get_file_links` functionality (see `references/portal-and-api.md`).
3. Record the actual URL(s), source sample accession, and desired file type (FASTA/BAM/BigWig/QC). **Do not construct file URLs from accession numbers.**

For a large browser export, the website may provide a Bash download script; inspect it before running. Do not execute downloaded shell scripts automatically.

## Workflow D: download explicitly selected files

This standalone bundled downloader workflow is separate from metadata querying and remains disabled in the app. Its options and safety requirements are unchanged.

Put **portal-supplied** HTTPS links into a CSV with exactly `url,filename` columns (see `templates/download_manifest.csv`). Preview first:

```python
run_skill("riboseq-rdp-database", "scripts/rdp_download.py", ["--manifest", "templates/download_manifest.csv", "--output-dir", "results/files"])
```

Then, after the user has explicitly approved downloading the selected files, run:

```python
run_skill("riboseq-rdp-database", "scripts/rdp_download.py", ["--manifest", "results/approved_manifest.csv", "--output-dir", "results/files", "--allow-host", "ACTUAL_FILE_HOST_FROM_THE_PORTAL", "--max-mb", "2048", "--download"])
```

The downloader accepts HTTPS only, requires an explicit host allowlist (in addition to `rdp.ucc.ie`), checks redirects, avoids overwriting by default, checks size limits, and writes SHA-256 plus metadata to `download_log.jsonl`. It does **not** run shell scripts or infer file URLs. Its default operation is a dry run.

## Workflow E: report results with provenance

With `--output PATH`, samples save the exact raw JSON body to `PATH`, the raw
field-discovery body to `PATH.fields.json`, and completion/filter-validation/
error/limit/coverage information to `PATH.provenance.json`. `fields` saves its
raw body and provenance only. Without `--output`, the raw main response body
goes to stdout. Raw bytes remain unchanged even on validation failure; preserve
all available bodies, without fabricating a body that was never received.

For each result, give applied query/filters, requested and effective fields,
limit, number of rows **actually observed**, accessions where available,
download links *returned by the portal*, and retrieval time. Distinguish
retrieval/filter-validation success from failure: `completed: false` artifacts
are evidence of failure, not completed sample results. `completed: true` means
successful retrieval and applicable validation only, not exhaustive collection.
An observed empty array does not certify absence across RDP. Report unknown
coverage, unverified pagination, metadata-curation limitations and unverified
experimental annotations; never claim biological matching or global coverage.

If live RDP is unavailable, state that clearly and offer the browser route and
official documentation/code repository; do not manufacture results.

## Reference files

- [Portal/UI/API notes](references/portal-and-api.md) — verified portal operations, known filter names, and MCP option.
- [Examples & troubleshooting](references/examples.md) — safe queries, downloading and troubleshooting.
- [Sources](references/sources.md) — original documentation and publication links.

## Tools in this folder

- `scripts/rdp_query.py`: Query metadata directly over HTTP using the standard library, live field discovery and exact scalar filter validation; no external CLI required.
- `scripts/rdp_download.py`: Preview/download user-approved public HTTPS files, with an allowlist, size limit and SHA-256 log.
- `tests/test_scripts.py`: Offline sanity tests; no real portal calls.

**Scope limitation:** The direct endpoint/filter observations above come from prior live probes supplied for this migration, not new checks performed for this documentation update. They do not establish pagination, total counts, global coverage, biological matching or downloader behavior. A saved raw body alone is not a successful result; inspect exit status and completion/filter-validation provenance.
