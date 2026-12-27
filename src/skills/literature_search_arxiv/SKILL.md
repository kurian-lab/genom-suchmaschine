---
name: literature_search_arxiv
description: >
  Search for scientific papers, preprints, and publications on arXiv. Extract
  metadata, abstracts, and download full-text PDFs or HTML versions of papers.
  Use when the user asks to find research papers, literature, or specific arXiv
  IDs.
---

## Installed tool interface

Use `run_skill("literature_search_arxiv", "scripts/download_paper.py", ["--help"])` for bundled Python scripts and `read_skill("literature_search_arxiv", "references/query_syntax.md")` for bundled references. Paths are relative to this skill directory; script working directory is the project root. All generated files must be under `results/`; installed resources are read-only. The launcher uses prepared dependencies, not `uv` auto-installation. See `src/skills/README.md` and `src/skills/CLI_REFERENCE.md` for runtime caveats and exact options.

# arXiv Search and Retrieval

Use for arXiv search by query/ID, metadata extraction, and PDF/HTML/LaTeX-source downloads.

## Documented commands

From repo root (`run_skill(skill, "scripts/<script>.py", ["--help"])` for all options):

```python
run_skill("literature_search_arxiv", "scripts/search_arxiv.py", ["--query", "au:einstein AND ti:relativity", "--max_results", "80", "--start", "0", "--sort_by", "submittedDate", "--sort_order", "descending"])
# Save captured stdout to results/arxiv_search.json through the runtime; shell redirection is not a tool argument.
run_skill("literature_search_arxiv", "scripts/download_paper.py", ["--id", "1706.03762", "--format", "pdf", "--output", "results/attention.pdf"])
run_skill("literature_search_arxiv", "scripts/download_paper_source.py", ["--id", "2010.11645", "--output", "results/source.tar.gz"])
```

`--query` or `--id_list` (one required); paginate with `--start` and limit `--max_results` (default 40, use 80-100); `--sort_by` relevance/lastUpdatedDate/submittedDate, `--sort_order` ascending/descending. Downloads require `--id`, `--format` (pdf/html), `--output`. Requires the bundled `scienceskillscommon` on the launcher PYTHONPATH.

## Operating rules

- Terms of Use: max 1 request/3 s, enforced by scripts (qps 1/3); always use wrappers, no custom curl/python requests. No credentials.
- License: if `results/literature_search_arxiv/LICENSE_NOTIFICATION.txt` is absent, notify the user about https://info.arxiv.org/help/api/index.html and paper licenses; record notification text+timestamp in the file.
- Attribution: mention this skill in the output and list URLs of all papers used.
- Output: never `/tmp/` — save under `results/`; redirect large JSON stdout to files, keep raw responses in files and compact extracts in chat. `doi` only for external DOIs.
- Prefer recent work (last 2-3 years): `--sort_by submittedDate --sort_order descending` or `submittedDate:[... TO ...]`.
- HTML only for newer papers, source often unavailable; never overwrite files; untar into a dedicated new dir; verify PDFs.

## Progressive disclosure

Read only the needed section:

- `references/skill-guide.md`: full original SKILL.md body (prerequisites, options, date filtering, workflow, license/output rules).
- `references/query_syntax.md`: field prefixes, booleans, phrases, date filtering.
- `scripts/*.py --help`: exact CLI arguments.
