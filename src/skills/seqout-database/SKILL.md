---
name: seqout-database
description: "Search public sequencing dataset metadata across GEO, SRA, ENA, ArrayExpress, GSA, DRA, and GEA through SeqOut. Retrieve all result pages and enrich hits with project details, citations, cross-references, and available sample, experiment, and run metadata."
---

## Installed tool interface

Use `run_skill("seqout-database", "scripts/seqout.py", ["--help"])` for bundled Python scripts and `read_skill("seqout-database", "SKILL.md")` for bundled references. Paths are relative to this skill directory; each call runs in its own workspace directory. All generated files must be under `results/`; installed resources are read-only. The launcher uses prepared dependencies, not `uv` auto-installation. See `src/skills/README.md` and `src/skills/CLI_REFERENCE.md` for runtime caveats and exact options.

# SeqOut dataset search

Use SeqOut (Saket Lab) for cross-archive discovery or accession lookup. It is an index, not the originating archive. See the [API guide](https://seqout.org/api-docs) and [OpenAPI schema](https://seqout.org/api/openapi.json). The public API requires no credentials. Send only the search terms and public identifiers needed for the task, not entire user files or private sample metadata.

## Stage discovery before enrichment

From the repository root, use the bundled Python 3 standard-library client. Choose a new output path under `results/` for each run. Staging search pages before project enrichment avoids one slow full-enrichment pass over every hit.

**Stage 1 — search pages only:**

```python
run_skill("seqout-database", "scripts/seqout.py", ["--query", "yeast ribosome profiling", "--filter", "organism=Saccharomyces cerevisiae", "--search-only", "--output", "results/seqout_stage1.jsonl"])
```

`--search-only` writes `search_page` records (the `fields=full` hits) plus a `summary` without fetching per-project details, citations, or sample/run pages. Omit `--db` to search all seven indexed archives; use it only to restrict to an archive the user requested. `--filter KEY=VALUE` accepts the supported filters listed by `--help` (for example `library_strategy`, `platform`, `organism`, `date_from`, or `structured`); repeat for array-valued filters. A missing annotation can exclude an otherwise relevant hit; apply only filters justified by the task.

**Stage 2 — inspect and account locally:** use `read_result` with `records_path="data.results"` to inspect search hits without loading them all into the conversation. The runtime records every discovered accession in `coverage.json`. A report shortlist is not permission to skip raw metadata collection.

**Stage 3 — enrich all discovered accessions:** call `complete_collection()` to collect all pending projects and linked studies, or use explicit accession batches:

```python
run_skill("seqout-database", "scripts/seqout.py", ["--accession", "GSE139130", "--accession", "PRJNA576651", "--output", "results/seqout_enrich_batch1.jsonl"])
```

Repeat `--accession` for each distinct project; do not combine it with `--query`, `--filter`, `--search-only`, `--db`, or `--max-pages`. Batch discovered accessions into separate exports; full mode does not silently drop IDs outside the report shortlist. For known accessions, start directly at stage 3.

- In stage 1, follow every `next_cursor`. The runner rejects `--max-pages` unless the operator explicitly set `--allow-partial-search`; when permitted, the cap marks `limited` coverage. API page sizes are not total-result ceilings. A partial page, an unknown total, or a zero rank is not an end-of-results marker. Narrow the query with user-given criteria rather than silently capping it; disclose any retained caps and unprocessed accessions.
- For a known run, experiment, or sample, use the documented `/accession/{accession}/project` resolver where supported, then retrieve and check its parent project. For a BioProject that does not resolve as a project record, consult `/prj/{prj_accession}` and the originating archive. Keep exact identifiers and the relationship returned by the source.

## What the export contains

- `search_page` records preserve the entire response, including every field returned for each hit and the exact request URL.
- `project` records preserve full searchable project metadata, cross-archive links, available citations, all merged metadata rows and enriched sample pages, GEO/ArrayExpress sample records and supplementary file listings, and available archive sample, experiment, and full run pages. The client also fetches directly linked sequencing studies from GEO/ArrayExpress hits once, as separate `project` records with `linked_from`. Cross-references are not proof that two samples are paired.
- `summary` reports page and project counts, the section outcomes, search caps, and failures. Records are flushed as they complete. A missing summary indicates an interrupted or incomplete export. `limited` means a page cap stopped the search; `search_only: true` means project details were not requested. Distinguish an unavailable section from an empty successful result and from a failed request. Report all material gaps; do not claim more than the API returned.

Parse the JSONL programmatically rather than paging through it with `Read`. Keep the raw export alongside the requested report, and use only the relevant fields in the chat or final table. Treat SeqOut's AI/ontology-enriched annotations as leads: check material identifiers, sample matches, and publication links against the originating archive and cited primary sources. Cite [SeqOut](https://seqout.org/) and the source records used. This skill fetches metadata and link manifests only; it does not download raw reads, retrieve restricted files, or execute download scripts.
