# RDP portal and API reference

Portal/UI notes were checked against public documentation on 2026-11-08. The direct metadata client passed small live Heart, nonexistent-tissue and invalid-field checks. These establish the observed field/filter behavior, not pagination, totals, biological relevance or downloader behavior. The client permits only the same-origin canonical `/api/samples` → `/api/samples/` redirect with an unchanged query; other redirects are rejected.

## What the site contains

RDP is the RiboSeq.Org Data Portal hosted by University College Cork. It indexes ribosome-profiling studies and samples with standardized metadata and processed data links. Public RiboSeq.Org resources do not require user registration.

## Browser route (official tutorial)

1. Go to <https://rdp.ucc.ie/home> and select **Samples** or **Studies**.
2. Open **Filters** to choose relevant sample/study attributes.
3. Click a sample accession for full sample details, or a study accession for study information.
4. Select rows and click **DOWNLOAD METADATA** to export metadata for those rows.
5. Click **GENERATE LINKS** for files and browser visualization; **Options** can export metadata/links for all currently filtered results.
6. The Links page offers individual download links and visualization via GWIPS-viz or Trips-Viz.

The official website also includes a **Download All Samples** tutorial describing a downloadable Bash script to orchestrate bulk downloads. Inspect such a script before running it.

## Direct metadata HTTP client

`scripts/rdp_query.py` uses only the Python standard library. It replaces the
`RDP-Tools` subprocess; no `RDP-Tools` executable or `RiboSeq-DP-Tools`
installation is required.

| Operation | Endpoint / contract |
| --- | --- |
| Discover fields | `https://rdp.ucc.ie/api/samples/fields/`; JSON list of strings including `ScientificName`, not `ORGANISM`. |
| Query samples | `https://rdp.ucc.ie/api/samples`; send direct field parameters such as `?TISSUE=Heart`. |

Prior live probes found `https://rdp.ucc.ie/api/samples?query=TISSUE=Heart`
ignored the filter and returned unrelated rows. Direct `?TISSUE=Heart` worked;
a direct impossible `TISSUE` value returned `[]`. Do not send the CLI's `--query`
as an HTTP `query` parameter. No verified pagination or total-count contract is
established by these observations.

Every samples call fetches live fields and rejects unknown query/selected
fields. Use `ScientificName=Homo sapiens`, not `ORGANISM=Homo sapiens`;
`ORGANISM` is rejected with a `ScientificName` hint, never silently aliased.
Default selected fields are
`Run,SRAStudy,BioProject,TISSUE,CELL_LINE,ScientificName`. The filter column
is included in effective fields even if omitted from `--fields`.
Every returned row must contain that column with an exactly matching scalar
value; missing, contradictory or non-scalar values fail validation. This is
metadata equality checking, not biological-match verification.

## Unchanged metadata CLI interface

```text
scripts/rdp_query.py fields [--timeout SECONDS] [--output PATH] [--force]
scripts/rdp_query.py samples --query FIELD=VALUE [--fields A,B] [--limit N] [--timeout SECONDS] [--output PATH] [--force]
```

Use the installed interface, for example:

```python
run_skill("riboseq-rdp-database", "scripts/rdp_query.py", ["fields", "--output", "results/fields.json"])
run_skill("riboseq-rdp-database", "scripts/rdp_query.py", ["samples", "--query", "ScientificName=Homo sapiens", "--output", "results/human.json"])
```

One `FIELD=VALUE` filter per call. `--limit` defaults to 100, integer range
1–1000000; this is a query cap, not a total. `--timeout` defaults to `None`
(no deadline); positive seconds opt in without an arbitrary upper bound.
`--force` permits output replacement.

With `--output PATH`, samples preserve exact raw response bytes at `PATH`, the
raw discovery body at `PATH.fields.json`, and completion/filter-validation/error/
limit/coverage information at `PATH.provenance.json`. `fields` preserves its raw
body and provenance only. Without `--output`, the raw main response body goes
to stdout. Available raw bodies are preserved even on failure; validation never
rewrites the body or silently drops contradictory rows. Network, protocol and
validation errors return nonzero, including 124 for timeout. Failed artifacts
are not completed sample results.

`completed: true` means successful retrieval and applicable validation only.
Coverage is always `unknown`, `pagination_verified` false: a short or empty
response does not certify exhaustive retrieval or global coverage.

## Separate MCP alternative

The 2025 RiboSeq.Org publication describes a REST API built with Django REST
Framework; it serves JSON metadata and can expose file download links. The
metadata endpoints above do not enable raw data downloads in the app. The
bundled standalone downloader and its safety requirements are unchanged.

A separately published `RDP-MCP` package advertises the following tools:

- `list_available_fields`
- `count_samples`
- `query_samples` (filters include `ScientificName`, `TISSUE`, `CELL_LINE`, `INHIBITOR`, `LIBRARYTYPE`, `CONDITION`; paginated with `limit` and `offset`)
- `get_sample_details` (run accession)
- `get_file_links` (FASTA, BAM, forward/reverse BigWig and QC links)
- `search_by_organism`

The MCP package is not installed or automatically called by these scripts. Its own installation documentation should be checked for the currently supported client/server configuration. Its advertised pagination/count tools do not verify a pagination or total-count contract for this direct metadata client.

## File format notes

RDP data may be distributed in collapsed representations to minimize storage. The publisher's RDP-Tools package includes FASTA/BAM **inflate** commands to recover read multiplicity, as well as FASTQ collapse. Inflating FASTA to FASTQ assigns artificial high-quality values; those are **not** recovered original sequencing quality scores. Review method requirements before running analyses.

## Attribution and integrity

Record run/study accessions, portal retrieval date, filters and any downstream transformations. Cite the RiboSeq.Org portal and the original study associated with each sample where applicable. Check the portal metadata and quality-control files before drawing biological conclusions.
