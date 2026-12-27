---
name: literature_search_europepmc
description: >
  Search Europe PMC for scientific literature and download open-access full
  texts and PDFs. Retrieve full-text XML/plain text by PMCID, get citation
  lists and bibliography.
---

## Installed tool interface

Use `run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["--help"])` for bundled Python scripts and `read_skill("literature_search_europepmc", "references/skill-guide.md")` for bundled references. Paths are relative to this skill directory; script working directory is the project root. All generated files must be under `results/`; installed resources are read-only. The launcher uses prepared dependencies, not `uv` auto-installation. See `src/skills/README.md` and `src/skills/CLI_REFERENCE.md` for runtime caveats and exact options.

# Europe PMC Database

Use for open-access literature searches, PMCID full texts/PDFs, and citation/reference lists.

## Documented commands

```python
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["search", "CRISPR", "--max_results", "100", "--sort", "P_PDATE_D desc", "--output", "results/epmc.json"])
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["download_pdf", "PMC8371605", "--output", "results/paper.pdf"])
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["get_fulltext", "PMC8371605", "--format", "xml", "--output", "results/fulltext.xml"])
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["get_citations", "MED", "34265844", "--page_size", "25", "--output", "results/cites.json"])
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["get_references", "MED", "34265844", "--page_size", "100", "--output", "results/refs.json"])
```

`--output` is required; `search` returns `hitCount`, `nextCursorMark`, `results`. Flags: `--max_results` (max 1000), `--result_type core|lite`, `--cursor` (pass `nextCursorMark`), `--sort`; `--format text|xml`; `--page`/`--page_size`; sources `MED|PMC|PPR|PAT`.

## Essential rules

- Use the installed `run_skill` launcher and prepared dependencies; keep the bundled rate-limited wrappers, not direct API calls.
- Open access only: `OPEN_ACCESS:y` is auto-appended — never remove/override; full text/PDFs only for the PMC Open Access Subset; on failure check `isOpenAccess`, fall back to the abstract, and verify PDFs aren't empty/corrupt.
- If `results/literature_search_europepmc/LICENSE_NOTIFICATION.txt` is missing under `results/`: prominently notify the user to check terms at https://europepmc.org/ and always check each paper's license for restrictions, then create the file recording notification text and timestamp. Mention this skill and list all paper URLs used in the output.
- Never use `/tmp/`; all generated files stay under `results/`; keep raw responses in files, compact extracts in chat, read output files separately.

## Progressive disclosure

Load only what's needed:

- `references/skill-guide.md`: full original guide — search syntax, output schemas, date filtering, workflows (DOI→PDF, PMID→full text, citations, pagination).
- `scripts/*.py --help`: exact CLI arguments.
