---
name: literature_search_biorxiv
description: >
  Browse, filter, and download life sciences, biology, and medical preprints
  from bioRxiv and medRxiv. Supports fetching paper metadata by DOI,
  and browsing by date range with category and keyword filters. Keyword
  filtering is local, so date ranges MUST be narrow (1-4 weeks) with a
  category to prevent timeouts.
---

## Installed tool interface

Use `run_skill("literature_search_biorxiv", "scripts/search_by_dates.py", ["--help"])` for bundled Python scripts and `read_skill("literature_search_biorxiv", "references/skill-guide.md")` for bundled references. Paths are relative to this skill directory; script working directory is the project root. All generated files must be under `results/`; installed resources are read-only. The launcher uses prepared dependencies, not `uv` auto-installation. See `src/skills/README.md` and `src/skills/CLI_REFERENCE.md` for runtime caveats and exact options.

# bioRxiv and medRxiv Literature Search

Use for bioRxiv/medRxiv metadata by DOI/date range; PDFs: `literature-search-europepmc`.

## Documented commands

From repo root (`run_skill(skill, "scripts/<script>.py", ["--help"])`):

```python
run_skill("literature_search_biorxiv", "scripts/search_by_dates.py", ["--server", "biorxiv", "--start_date", "2024-06-05", "--end_date", "2024-06-19", "--category", "neuroscience"])
# Save captured stdout to results/biorxiv_recent.json through the runtime; shell redirection is not a tool argument.
run_skill("literature_search_biorxiv", "scripts/search_by_doi.py", ["--doi", "10.1101/2023.08.15.551388", "--include_abstracts"])
# Save captured stdout to results/paper_info.json through the runtime; shell redirection is not a tool argument.
```

`--start_date`/`--end_date` YYYY-MM-DD required; `--server` biorxiv/medrxiv; optional `--category` (validated), `--keywords`, `--match_logic` AND/OR, `--author`, `--include_abstracts`; `search_by_doi.py`: `--doi`. Requires `uv`.

## Operating rules

- Not a keyword engine: DOI → `search_by_doi.py`, date+category → `search_by_dates.py`, topics → keyword-capable skill for DOIs. Prefer recent dates.
- Filtering is local after fetching ALL range metadata: with `--keywords`/`--author` MUST use 1-4 weeks AND `--category`; broad ranges → thousands of calls, timeouts, abuse blocks.
- Scripts enforce ~1 req/s with backoff; use only wrappers, no custom `curl`. No credentials.
- API pages of 100; `search_by_dates.py` fetches all (progress on stderr), printing the complete filtered set.
- License/attribution: if `results/literature_search_biorxiv/LICENSE_NOTIFICATION.txt` is absent, notify the user of https://api.biorxiv.org/ and https://www.biorxiv.org/content/about-biorxiv terms and paper licenses, then record notification text+timestamp in the file. Mention this skill and paper URLs in the output.
- Output: redirect JSON to `results/` (never `/tmp/`); raw responses in files, compact extracts in chat. Abstracts stripped by default (`--include_abstracts` to keep). PDFs: `literature-search-europepmc` (DOI → PMCID → PDF).

## Progressive disclosure

Read only needed sections:

- `references/skill-guide.md`: full original SKILL.md body — strategy, rules, categories, PDF workaround.
- `scripts/*.py --help`: exact CLI arguments; `search_by_dates.py` holds categories.
