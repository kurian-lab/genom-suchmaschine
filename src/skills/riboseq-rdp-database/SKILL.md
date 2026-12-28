---
name: riboseq-rdp-database
description: Find, filter, retrieve, and document publicly available ribosome-profiling (Ribo-seq) samples and processed data from the University College Cork RiboSeq.Org Data Portal (https://rdp.ucc.ie/home). Use for requests involving RDP, RiboSeq.Org datasets, sample metadata, tissue/organism/inhibitor filters, sample accessions, or FASTA/BAM/BigWig download links.
---

## Installed tool interface

Use `run_skill("riboseq-rdp-database", "scripts/rdp_download.py", ["--help"])` for bundled Python scripts and `read_skill("riboseq-rdp-database", "references/examples.md")` for bundled references. Paths are relative to this skill directory; script working directory is the project root. All generated files must be under `results/`; installed resources are read-only. The launcher uses prepared dependencies, not `uv` auto-installation. See `src/skills/README.md` and `src/skills/CLI_REFERENCE.md` for runtime caveats and exact options.

# RiboSeq.Org Data Portal — data retrieval

Use for public Ribo-seq sample metadata and portal-supplied file links.

## Documented commands

From repo root; `--help` lists options; `python -m pip install RiboSeq-DP-Tools`:

```python
run_skill("riboseq-rdp-database", "scripts/rdp_query.py", ["fields", "--output", "results/sample_fields.txt"])
run_skill("riboseq-rdp-database", "scripts/rdp_query.py", ["samples", "--query", "TISSUE=Lung", "--fields", "TISSUE,CELL_LINE", "--limit", "100", "--output", "results/lung_samples.txt"])
run_skill("riboseq-rdp-database", "scripts/rdp_download.py", ["--manifest", "results/approved_manifest.csv", "--output-dir", "results/files", "--allow-host", "PORTAL_HOST", "--max-mb", "2048", "--download"])
```

Manifest CSV `url,filename` (skill `templates/download_manifest.csv`); `--url`+`--filename` alternative; `--download` needs approval (default preview).

## Rules

- Python 3.10+; documented `RDP-Tools` via wrapper (`RDP-Tools --help`), no guessed REST paths/flags. One `FIELD=VALUE` filter per call; discover fields with `fields`, preserve case; extra filters via portal Filters or RDP MCP.
- Public data only, no bypass. Links from portal **GENERATE LINKS** (**Options** for all filtered) or `get_file_links` MCP; no URLs constructed from accessions, uninspected Bash scripts or unapproved downloads. HTTPS-only downloader needs host allowlist (+`rdp.ucc.ie`).
- Output is verbatim (format version-dependent). `--limit` defaults to 100 and remains an upstream single-query cap, not a total; choose it explicitly and report it. Coverage is unknown even on success: no documented pagination is implemented, so do not claim full coverage. Report query, fields, rows, accessions, portal links, retrieval time; distinguish not-found from CLI failures; errors ≠ zero results; no success claims without output.
- Query `--timeout` is optional: omitted means no wrapper deadline; an explicit positive integer sets seconds with no arbitrary upper bound. Failed or timed-out queries preserve available stdout (possibly empty/partial). With `--output`, provenance records `completed: false`, exit status and timeout status; never treat those files as successful results. `completed: true` means only that the CLI exited successfully, not exhaustive coverage.
- The Python worker imposes no file-size, address-space or CPU resource caps. Its Python write audit remains in place; it is not an OS sandbox, and external/runtime limits may still apply.
- `/home` was HTTP 403 at creation: REST schemas unverified; if unreachable, offer browser/CLI routes, never fabricate results. No registration normally needed; cite `references/sources.md`.
- Outputs under `results/`; keep raw responses in files, compact extracts in chat.

## Progressive disclosure

Read only what's needed:

- `references/skill-guide.md`: full guide: setup, workflows, provenance.
- `references/portal-and-api.md`: UI, filters, CLI, MCP options.
- `references/examples.md`: queries, downloads, troubleshooting.
- `references/sources.md`: official docs, publication links.
- `scripts/*.py --help`: exact CLI arguments.
