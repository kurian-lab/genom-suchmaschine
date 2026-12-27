---
name: ena_database
description: "Access European Nucleotide Archive via API/FTP. Retrieve DNA/RNA sequences, raw reads (FASTQ), genome assemblies by accession, for genomics and bioinformatics pipelines. Supports multiple formats."
---

## Installed tool interface

No runnable scripts are bundled. Use `read_skill("ena_database", "references/api_reference.md")` for bundled references. Paths are relative to this skill directory; script working directory is the project root. All generated files must be under `results/`; installed resources are read-only. The launcher uses prepared dependencies, not `uv` auto-installation. See `src/skills/README.md` and `src/skills/CLI_REFERENCE.md` for runtime caveats and exact options.

# ENA Database

Use for ENA accession lookups (study, sample, run, assembly, sequence, taxonomy) and retrieving metadata or FASTQ/FASTA/EMBL records.

## Documented commands

No bundled scripts. Run from the repository root; documented REST endpoints:

```sh
curl -sG "https://www.ebi.ac.uk/ena/portal/api/search" --data-urlencode "result=sample" --data-urlencode 'query=study_accession="PRJEB1234"' --data-urlencode "format=json" --data-urlencode "limit=100" > results/ena_samples.json
curl -sG "https://www.ebi.ac.uk/ena/portal/api/filereport" --data-urlencode "accession=ERR123456" --data-urlencode "result=read_run" --data-urlencode "fields=run_accession,fastq_ftp,fastq_md5,fastq_bytes" > results/ena_files.tsv
curl -s "https://www.ebi.ac.uk/ena/browser/api/xml/PRJEB1234" > results/ena_record.xml
```

These are the only documented shell network calls for this skill; use available web tools for other endpoints, and never scrape with shell.

`/search` needs `result`+`query`; options `fields`, `format` (tsv/json/xml), `limit`+`offset` (default limit 100000), `sortFields`, `dataPortal` (ena/pathogen/metagenome). `/filereport` needs `accession`+`result` (read_run/analysis). Browser API: `/xml/`, `/text/` (EMBL), `/fasta/` (`range`), `/links/{source}/`. Query syntax: `field="value"`, `*`, ranges, AND/OR/NOT, `tax_eq()`/`tax_tree()`.

No credentials; public archive. Limit 50 req/s (HTTP 429 → exponential backoff), batch queries, check status codes (204 = no data), parse XML with a library, prefer TSV/JSON, cache taxonomy lookups. Bulk files >100 MB: FTP `ftp://ftp.sra.ebi.ac.uk/vol1/fastq/`, Aspera `era-fasp@fasp.sra.ebi.ac.uk:`, `enaDataGet`/`enaGroupGet`, rather than iterated API calls. Cite Study/Project accessions and the sample/run/assembly accessions used. Keep raw responses and bulk metadata in files under `results/`; compact extracts in chat.

## Progressive disclosure

Read only the needed section:

- `references/skill-guide.md`: full original SKILL.md body — data hierarchy, API overview, use cases, pipelines, best practices.
- `references/api_reference.md`: full endpoint parameters, query operators, result types, returnFields/taxonomy/xref/CRAM, HTTP codes, bulk download, optimization.
- `scripts/*.py --help`: exact CLI arguments (none bundled with this skill).
