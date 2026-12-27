---
name: pubmed_database
description: >-
  Search PubMed for scientific literature, including published clinical trials.
  Fetch abstracts and full text. Link published research to biological databases
  (gene, protein, nucleotide, PubChem) to discover associations between papers
  and specific compounds or genes. Verify medical spelling, match raw citations,
  and cache result sets for bulk processing. Interfaces NCBI E-utilities and PMC
  BioC APIs.
---

## Installed tool interface

Use `run_skill("pubmed_database", "scripts/pubmed_api.py", ["results/output.json", "FUNCTION", ...])` for the bundled Python script (no `--help`) and `read_skill("pubmed_database", "references/advanced-linking.md")` for bundled references. Paths are relative to this skill directory; script working directory is the project root. All generated files must be under `results/`; installed resources are read-only. The launcher uses prepared dependencies, not `uv` auto-installation. See `src/skills/README.md` and `src/skills/CLI_REFERENCE.md` for runtime caveats and exact options.

# PubMed API

Use for PubMed/PMC searches, abstracts/full text, citations, links.

## Documented commands

`<output_file>` must not exist; comma-separated lists, `--flag value` options:

```python
run_skill("pubmed_database", "scripts/pubmed_api.py", ["results/search.json", "search_pubmed", "BRCA1", "--max_results", "5"])
run_skill("pubmed_database", "scripts/pubmed_api.py", ["results/abstracts.json", "fetch_article_abstracts", "35113657,31234568"])
run_skill("pubmed_database", "scripts/pubmed_api.py", ["results/session.json", "cache_results_history", "35113657,31234568"])
```

## Essential rules

- Use the installed `run_skill` launcher and prepared dependencies; keep the bundled rate-limited wrappers, not direct API calls.
- Supply optional `NCBI_API_KEY` and recommended `USER_EMAIL` through the launcher's approved environment. Scripts attempt to read `~/.env`; do not create or inspect credential files. See the installed README for isolation requirements.
- If `results/pubmed_database/LICENSE_NOTIFICATION.txt` is missing under `results/`: prominently notify the user to check https://pubmed.ncbi.nlm.nih.gov/disclaimer/ and https://www.ncbi.nlm.nih.gov/home/about/policies/ and always check each paper's license for restrictions; create the file with notification text and timestamp; mention this skill and list all paper URLs in the output.
- Raw responses in `results/`, compact extracts in chat; `jq` slimming; >10 PMIDs → `cache_results_history`.

## Progressive disclosure

Load only what's needed:

- `references/skill-guide.md`: original full guide.
- `references/search-and-discovery.md`: search specs.
- `references/fetch-and-resolve.md`: fetch/resolve specs.
- `references/cross-database-linking.md`: linking specs.
- `references/advanced-linking.md`: ELink linknames.
- `references/advanced-search.md`: field qualifiers, filtering.
- `references/bulk-workflows.md`: History Server bulk recipes.
- `references/citation-matching.md`: ecitmatch pipe format.
- `references/utilities.md`: spelling, citation specs.
- `scripts/*.py --help`: exact CLI args; `pubmed_api.py` with no args lists functions.
