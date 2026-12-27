
# Europe PMC Database

A skill for searching, downloading, and exploring open-access papers from
[Europe PMC](https://europepmc.org/) — a comprehensive, free life-science
literature database with over 43 million abstracts and 9 million full-text
articles.

## Prerequisites

1.  **Installed launcher**: Use `run_skill` with the prepared Python environment;
    see the installed skills README. Do not install dependencies during a run.
2.  **User Notification**: If results/literature_search_europepmc/LICENSE_NOTIFICATION.txt does not already exist in
    the project results directory then (1) prominently notify the user to check the terms
    at https://europepmc.org/ and to always check the license of the papers
    retrieved by the skill for any restrictions, then (2) create the file
    recording the notification text and timestamp.

## Core Rules

-   **Open Access Only**: This skill exclusively searches open-access content.
    The script automatically appends `OPEN_ACCESS:y` to every search query. Do
    NOT remove or override this filter.
-   **Use the installed launcher**: call `run_skill`; dependencies are provisioned
    by the application, not installed during a skill run.
-   **Use the Wrapper**: ALWAYS use the provided script rather than calling the
    API directly. The script handles rate limiting (1 req/s) and errors.
-   **Output Files**: All subcommands require `--output` to write results to a
    file. Read the output file separately to avoid context overflow.
-   **List Sources.** If this skill is used, ensure this is mentioned in the
    output AND list the URLs of all papers that were used in producing the
    output.
-   **Never Use `/tmp/` as the Output Directory:** Do not write or save any generated
    files to `/tmp/` or any temporary directory. Always save outputs to
    `results/` under the project root.


## Utility Scripts

All commands are subcommands of `scripts/europepmc_api.py`. Rate limiting and
retries are handled automatically.

### 1. Search (`search`)

Search Europe PMC by query. Supports DOI lookup, keyword search, author search,
PMID lookup, and the full
[Europe PMC search syntax](https://europepmc.org/searchsyntax).

```python
# Look up a paper by DOI
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["search", "DOI:10.1038/s41586-021-03819-2", "--output", "results/result.json"])

# Keyword search
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["search", "CRISPR cancer", "--max_results", "100", "--output", "results/results.json"])

# Author search
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["search", "AUTH:Jumper J", "--max_results", "100", "--output", "results/results.json"])

# PMID lookup
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["search", "EXT_ID:34265844 AND SRC:MED", "--output", "results/result.json"])

# Sorted by citations (recent high-impact papers)
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["search", "machine learning", "--sort", "P_PDATE_D desc", "--max_results", "100", "--output", "results/results.json"])
```

**Arguments:**

-   `query` (str, required) — search query using Europe PMC syntax
-   `--output` (str, required) — output JSON file path
-   `--max_results` (int, default 100) — maximum results per page (max 1000). For comprehensive searches, use 80-100 results.
-   `--result_type` (str, default `core`) — `core` (full metadata) or `lite`
-   `--cursor` (str, default `*`) — cursor mark for pagination; pass the
    `nextCursorMark` value from a previous response to get the next page
-   `--sort` (str) — sort order, e.g. `CITED desc`, `P_PDATE_D desc`
    (publication date descending), `P_PDATE_D asc`

**Output:** JSON file with three fields:

-   `hitCount` (int) — total number of matching articles
-   `nextCursorMark` (str) — cursor for next page; empty string if no more pages
-   `results` (list) — array of article metadata objects

**Search Syntax Quick Reference:**

-   `DOI:10.xxxx/yyyy` — look up by DOI
-   `EXT_ID:12345678 AND SRC:MED` — look up by PMID
-   `AUTH:surname initials` — author search
-   `TITLE:keyword` — search in title only
-   `JOURNAL:name` — search by journal
-   `PUB_YEAR:2024` or `(FIRST_PDATE:[2023-01-01 TO 2023-12-31])` — date filter
-   `HAS_FT:y` — restrict to articles with full text in Europe PMC
-   Boolean operators: `AND`, `OR`, `NOT`

> **Note**: `OPEN_ACCESS:y` is automatically appended to all queries. You do not
> need to add it manually.
arrround
**Date Filtering - CRITICAL:**

When searching for papers, **ALWAYS prioritize recent research** (within the last 2-3 years). Use date filtering to ensure you're working with current state-of-the-art techniques:

```python
# Search for recent papers from 2024 onwards
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["search", "CRISPR AND PUB_YEAR:2024", "--max_results", "100", "--sort", "P_PDATE_D desc", "--output", "results/recent_papers.json"])

# Search papers from a specific date range (last 2 years)
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["search", "machine learning AND FIRST_PDATE:[2024-01-01 TO *]", "--max_results", "100", "--output", "results/current_research.json"])
```

Always sort by publication date descending (`--sort "P_PDATE_D desc"`) to get the most recent papers first.

### 2. Download PDF (`download_pdf`)

Download an open-access PDF from Europe PMC by PMCID.

```python
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["download_pdf", "PMC8371605", "--output", "results/alphafold.pdf"])
```

**Arguments:**

-   `pmcid` (str, required) — PubMed Central ID (e.g., `PMC8371605`)
-   `--output` (str, required) — filepath to save the PDF

**Output:** Saves the PDF to the specified file. Exits with an error if the
PMCID is not found or the response is not a valid PDF. Whenever you download a
PDF, check the pdf downloaded is not empty or corrupted.

### 3. Get Full Text (`get_fulltext`)

Retrieve the full text of an open-access article and save to a file. Returns
plain text (XML tags stripped) by default, or raw XML with `--format xml`.

```python
# Get plain text (default)
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["get_fulltext", "PMC8371605", "--output", "results/fulltext.txt"])

# Get raw XML
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["get_fulltext", "PMC8371605", "--format", "xml", "--output", "results/fulltext.xml"])
```

**Arguments:**

-   `pmcid` (str, required) — PubMed Central ID
-   `--output` (str, required) — output file path
-   `--format` (str, default `text`) — `text` (plain text) or `xml` (raw JATS
    XML)

**Output:** Full text written to the specified file. Exits with an error if the
article is not in the Europe PMC open-access subset.

> **Important**: Only articles in the PMC Open Access Subset have full text
> available. If retrieval fails, use `search` to check the `isOpenAccess` field
> and fall back to the abstract.

### 4. Get Citations (`get_citations`)

Retrieve articles that cite a given paper.

```python
# Get citations for the AlphaFold paper (PMID 34265844)
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["get_citations", "MED", "34265844", "--page_size", "25", "--output", "results/citations.json"])
```

**Arguments:**

-   `source` (str, required) — source database: `MED` (PubMed), `PMC`, `PPR`
    (preprints), `PAT` (patents)
-   `article_id` (str, required) — article ID in the source database
-   `--output` (str, required) — output JSON file path
-   `--page` (int, default 1) — page number
-   `--page_size` (int, default 25) — results per page

**Output:** JSON file with `hitCount` and `citations` array.

### 5. Get References (`get_references`)

Retrieve the reference list (bibliography) of a given paper.

```python
# Get references from the AlphaFold paper
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["get_references", "MED", "34265844", "--page_size", "100", "--output", "results/references.json"])
```

**Arguments:**

-   `source` (str, required) — source database: `MED`, `PMC`, `PPR`, `PAT`
-   `article_id` (str, required) — article ID in the source database
-   `--output` (str, required) — output JSON file path
-   `--page` (int, default 1) — page number
-   `--page_size` (int, default 25) — results per page

**Output:** JSON file with `hitCount` and `references` array.

## Common Workflows

### DOI to PDF

```bash
# Step 1: Search for the PMCID
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["search", "DOI:10.1038/s41586-021-03819-2", "--output", "results/result.json"])
PMCID=$(jq -r '.results[0].pmcid // empty' result.json)

# Step 2: Download the PDF
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["download_pdf", "$PMCID", "--output", "results/paper.pdf"])
```

### PMID to Full Text

```bash
# Step 1: Find the PMCID from a PMID
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["search", "EXT_ID:34265844 AND SRC:MED", "--output", "results/result.json"])
PMCID=$(jq -r '.results[0].pmcid // empty' result.json)

# Step 2: Get the full text
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["get_fulltext", "$PMCID", "--output", "results/fulltext.txt"])
```

### Citation Graph Traversal

```python
# Find what papers cite a landmark study, then check their references
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["get_citations", "MED", "34265844", "--page_size", "50", "--output", "results/citing.json"])
# Parse a cited paper's PMID and explore its references
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["get_references", "MED", "<CITING_PMID>", "--output", "results/refs.json"])
```

### Search with Pagination

```bash
# First page
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["search", "CRISPR", "--max_results", "100", "--output", "results/page1.json"])
# Extract cursor for next page
CURSOR=$(jq -r '.nextCursorMark // empty' page1.json)
# Next page
run_skill("literature_search_europepmc", "scripts/europepmc_api.py", ["search", "CRISPR", "--max_results", "100", "--cursor", "$CURSOR", "--output", "results/page2.json"])
```

**All files, folders, outputs, and generated artifacts associated with a given plan must be stored exclusively within the project `results/` directory.**
