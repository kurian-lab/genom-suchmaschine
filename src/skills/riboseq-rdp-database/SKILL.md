---
name: riboseq-rdp-database
description: Find, filter, retrieve, and document publicly available ribosome-profiling (Ribo-seq) samples and processed data from the University College Cork RiboSeq.Org Data Portal (https://rdp.ucc.ie/home). Use for requests involving RDP, RiboSeq.Org datasets, sample metadata, tissue/organism/inhibitor filters, sample accessions, or FASTA/BAM/BigWig download links.
---

## Installed tool interface

Use `run_skill("riboseq-rdp-database", "scripts/rdp_query.py", ["--help"])` for metadata query options and `read_skill("riboseq-rdp-database", "references/examples.md")` for bundled references. Paths are relative to this skill directory; each call runs in its own fresh working directory. All generated files must be under `results/`; installed resources are read-only. The launcher uses prepared dependencies, not `uv` auto-installation. See `src/skills/README.md` and `src/skills/CLI_REFERENCE.md` for runtime caveats and exact options.

# RiboSeq.Org Data Portal — data retrieval

Use for public Ribo-seq sample metadata and portal-supplied file links. Metadata uses a direct standard-library HTTP client; no `RDP-Tools` executable or `RiboSeq-DP-Tools` installation is required. The separate bundled downloader is unchanged and remains disabled in the app.

## Documented commands

Use the installed tool interface; `--help` lists options. No upstream CLI installation is needed:

```python
run_skill("riboseq-rdp-database", "scripts/rdp_query.py", ["fields", "--output", "results/sample_fields.json"])
run_skill("riboseq-rdp-database", "scripts/rdp_query.py", ["samples", "--query", "ScientificName=Homo sapiens", "--limit", "100", "--output", "results/human_samples.json"])
run_skill("riboseq-rdp-database", "scripts/rdp_query.py", ["samples", "--query", "TISSUE=Heart", "--fields", "Run,ScientificName", "--output", "results/heart_samples.json"])
```

Separate standalone downloader example (not an app-enabled entrypoint):

```python
run_skill("riboseq-rdp-database", "scripts/rdp_download.py", ["--manifest", "results/approved_manifest.csv", "--output-dir", "results/files", "--allow-host", "PORTAL_HOST", "--max-mb", "2048", "--download"])
```

Manifest CSV `url,filename` (skill `templates/download_manifest.csv`); `--url`+`--filename` alternative; `--download` needs approval (default preview).

## Rules

- Python 3.10+, standard library only for metadata. CLI: `fields` or `samples --query FIELD=VALUE [--fields A,B] [--limit N]`; both support `--timeout`, `--output`, `--force`. One nonempty `FIELD=VALUE` filter per call; preserve case; extra filters via portal Filters or separately configured RDP MCP.
- Fetch `https://rdp.ucc.ie/api/samples/fields/` (JSON list of strings) on every samples call. Reject unknown query/selected fields; use `ScientificName`, not `ORGANISM`. Reject `ORGANISM` with a `ScientificName` hint; never alias silently.
- Send direct field parameters to `https://rdp.ucc.ie/api/samples`, e.g. `?TISSUE=Heart`. Prior live probes found `?query=TISSUE=Heart` ignored the filter and returned unrelated rows; direct Heart filtering worked, and a direct impossible tissue value returned `[]`. These observations do not verify pagination or totals.
- Default selected fields: `Run,SRAStudy,BioProject,TISSUE,CELL_LINE,ScientificName`. Always include the filter column in effective fields, even if omitted by `--fields`. Require every returned row to contain an exactly matching scalar filter value; missing, contradictory or non-scalar values are validation errors, not no hits or biological-match evidence.
- Public data only, no bypass. Links from portal **GENERATE LINKS** (**Options** for all filtered) or `get_file_links` MCP; no URLs constructed from accessions, uninspected Bash scripts or unapproved downloads. HTTPS-only downloader needs host allowlist (+`rdp.ucc.ie`).
- `--limit` defaults to 100 (integer range 1–1000000), a query cap, not a total. Coverage is always `unknown`, `pagination_verified` false: no verified pagination/total contract exists, even for short/empty results. Never claim exhaustive portal/global coverage or biological matching. Report query, requested/effective fields, observed rows, accessions, portal links and retrieval time; errors ≠ zero results.
- Preserve exact raw response bytes, including on validation failure. With `--output PATH`, samples save the main body to `PATH`, the raw discovery body to `PATH.fields.json`, and completion/filter-validation/error/limit/coverage information to `PATH.provenance.json`. `fields` saves its raw body and provenance only. Without `--output`, the raw main body goes to stdout. `--force` permits output replacement.
- Query `--timeout` defaults to `None` (no deadline); positive seconds opt in with no arbitrary upper bound. Network/protocol/validation errors return nonzero (124 for timeout), retaining available raw bodies. Failed artifacts (`completed: false`) are not successful results; `completed: true` means successful retrieval and applicable validation only, never exhaustive coverage.
- The Python worker imposes no file-size, address-space or CPU resource caps. Its Python write audit remains in place; it is not an OS sandbox, and external/runtime limits may still apply.
- Prior live probes establish the endpoint/filter behavior above, not universal availability. If unreachable, report the error and offer the browser route; never fabricate results. No registration normally needed; cite `references/sources.md`.
- Outputs under `results/`; keep raw responses in files, compact extracts in chat.

## Progressive disclosure

Read only what's needed:

- `references/skill-guide.md`: full guide: setup, workflows, provenance.
- `references/portal-and-api.md`: UI, direct metadata HTTP contract, CLI, MCP options.
- `references/examples.md`: queries, downloads, troubleshooting.
- `references/sources.md`: official docs, publication links.
- `scripts/*.py --help`: exact CLI arguments.
