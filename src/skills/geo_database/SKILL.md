---
name: geo_database
description: Access the NCBI GEO gene expression/genome database. Search any kind of sequencing datasets (GSE, GSM, GPL) to obtain SOFT/Matrix files for transcriptomics and expression analysis.
---

## Installed tool interface

Use `run_skill("geo_database", "scripts/advanced_geo_search.py", ["--help"])` for bundled Python scripts and `read_skill("geo_database", "references/geo_reference.md")` for bundled references. Paths are relative to this skill directory; script working directory is the project root. All generated files must be under `results/`; installed resources are read-only. The launcher uses prepared dependencies, not `uv` auto-installation. See `src/skills/README.md` and `src/skills/CLI_REFERENCE.md` for runtime caveats and exact options.

# GEO Database

Use for NCBI GEO accession lookups, dataset searches, and metadata retrieval. Accession types: `GSE` (series/study), `GSM` (sample), `GPL` (platform), `GDS` (curated dataset, ~4,300 entries only), and gene-centric `geoprofiles`.

## Documented commands

Run from the repository root with the script's full path (`run_skill(skill, "scripts/<script>.py", ["--help"])` for all options):

```python
run_skill("geo_database", "scripts/search_geo_datasets.py", ["QUERY", "--retmax", "20"])
run_skill("geo_database", "scripts/search_geo_profiles.py", ["GENE", "--organism", "Homo sapiens", "--retmax", "100"])
run_skill("geo_database", "scripts/advanced_geo_search.py", ["--disease", "D", "--organism", "O", "--output", "results/geo_search.json"])
run_skill("geo_database", "scripts/download_geo_series.py", ["GSE12345", "--output", "results/geo_data"])
run_skill("geo_database", "scripts/batch_download.py", ["--input-file", "results/gse_list.txt", "--output", "results/geo_data"])
```

Scripts require `uv pip install GEOparse biopython pandas numpy`. Pass `--email <valid address>` for NCBI compliance and `--url <accession>` to get an official record URL. Use the smallest `--retmax` that can satisfy the request; save large outputs under `results/` rather than printing them into the conversation. Keep only the fields needed for the deliverable in chat.

`scripts/search_geo_datasets.py` searches the curated GDS subset, not all GEO studies; `advanced_geo_search.py` also uses `gds` and does not provide a separate comprehensive series backend. Rate limits: 3 requests/second without an NCBI API key, 10 with one; scripts handle delays. GEOparse caches downloads locally, so reuse cached files. Prefer GEOparse for series-level access, E-utilities for metadata/batch queries, and FTP for bulk file downloads.

## Progressive disclosure

Load only the section needed for the current step:

- `scripts/README.md`: script options, common workflows, tips, troubleshooting.
- `references/geo_reference.md`: E-utilities API specifications, search field qualifiers, SOFT/MINiML formats, FTP layout, advanced GEOparse usage, platform quirks, best practices.
- `scripts/*.py --help`: exact CLI arguments.

## Evidence and attribution

GEO is user-submitted: verify sample metadata, platform annotations, and experimental design against official records before treating them as facts; check whether expression values are raw or normalized. Matrix and supplementary files can exceed 1 GB, so check sizes before downloading. Cite the original studies and GEO (Barrett et al., 2013, Nucleic Acids Research), and follow NCBI programmatic-access guidelines. Official site: https://www.ncbi.nlm.nih.gov/geo/
