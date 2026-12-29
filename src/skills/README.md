# Installed scientific skills

Imported from the existing local skill collection, without changing its source.
Only these ten skills are installed: `ena_database`, `geo_database`,
`literature_search_arxiv`, `literature_search_biorxiv`,
`literature_search_europepmc`, `ncbi_sequence_fetch`, `ngdc_omix_database`,
`pubmed_database`, `riboseq-rdp-database`, and `seqout-database`.
`scienceskillscommon` is their shared library, **not an invocable skill**.
The Europe PMC directory and tool ID are exactly `literature_search_europepmc`.
Upstream license headers, notification files, references, templates, requirements,
packaging metadata, and tests are preserved. No cache, secret, symlink, or virtual
environment is part of this import.

## Tool contract

```python
read_skill("geo_database", "SKILL.md")
read_skill("geo_database", "references/geo_reference.md")
run_skill("geo_database", "scripts/search_geo_datasets.py", ["TP53", "--retmax", "5"])
run_skill("seqout-database", "scripts/seqout.py", [
    "--query", "ribosome profiling", "--search-only",
    "--output", "results/seqout_discovery.jsonl",
])
```

- `skill` is the installed **directory name**, not an upstream display alias.
- `script` and `read_skill` resource paths are relative to that skill directory.
  Resolve and validate them against that directory; refuse traversal and symlinks.
- `args` is an argument vector of strings, **not a shell command**. No shell
  expansion, pipes, redirects, environment assignments, or command substitution.
  Examples containing `$PMCID`, `$CURSOR`, or other placeholders require values
  obtained from previous results; the tool will not interpolate them.
- The launcher runs Python in a **fresh per-call working directory** under
  `results/sucher_*/runs/`, with a prepared interpreter/environment and the installed
  `skills` directory on
  `PYTHONPATH`. Installed imports use `from scienceskillscommon import http_client`.
  The upstream inline `uv` headers and shared `pyproject.toml` are retained as
  provenance, not as instructions to install a wheel or fetch dependencies.
- **Every generated artifact must be below the per-call `results/`.** Supply explicit
  output arguments; several copied defaults are unsafe for this contract. The
  launcher must create needed parent directories and enforce this rule, including
  resolved paths, input-derived filenames, sidecars, temporary files, and caches.
  Scripts do not provide a complete filesystem sandbox themselves.
- Cache stdout/stderr in full and return bounded model previews. arXiv search, bioRxiv search, and GEO
  searches have stdout-only results. If a durable output is needed, persist the
  captured stream below `results/` using the runtime's supported mechanism; do not
  invent an `--output` argument or pass `>` in `args`.
- Read bundled references with `read_skill`. Generated results are not skill
  resources: parse them through the application's result-processing facilities.
- Use `--help` for argparse clients, and `SUBCOMMAND --help` where applicable.
  **PubMed is a custom dispatcher with no argparse `--help`**; its syntax is below
  and all callable signatures are in [CLI_REFERENCE.md](CLI_REFERENCE.md).
- ENA has no Python entrypoint. Use the runtime's `web_fetch` tool for its
  documented public HTTPS APIs. Curl/FTP/Aspera commands are not executable.
- The runtime enables metadata entrypoints only (see `list_skills`). Bulk/PDF/
  restricted downloads and the broken GEO batch downloader are not exposed.
- `read_result` parses cached outputs with projection/filtering/pagination; paths
  are relative to the run workspace and are returned by `run_skill`. JSONL/CSV
  are read incrementally without the former file-size parsing limit.
- `check_coverage` reports observed-query discovery/enrichment status;
  `complete_collection` finishes known SeqOut collection work instead of limiting
  exports to a report shortlist. SeqOut page caps need operator opt-in via
  `gsm --allow-partial-search`. No job deadline applies unless configured.
- See [COVERAGE_AUDIT.md](COVERAGE_AUDIT.md) before claiming other clients are
  exhaustive; many still return one page or a default subset.

## Dependencies (source-declared constraints, not new runtime dependencies)

Python **3.10+** is declared by the shared-client scripts; the shared HTTP client
also requires Unix `fcntl`. No dependency installation was performed by this import.

| Skill / scripts | Required distributions or executables |
| --- | --- |
| ENA | None for reading docs. curl / ENA tools / Aspera only for external documented workflows, not `run_skill`. |
| GEO `search_geo_datasets.py`, `search_geo_profiles.py`, `advanced_geo_search.py` | `biopython` (`Bio.Entrez`), no source version pin. |
| GEO `download_geo_series.py` | `GEOparse`, no source version pin; its dependencies provide pandas/numpy. |
| GEO `batch_download.py` | `GEOparse`, `pandas`, no source version pins. GEO docs recommend `GEOparse biopython pandas numpy`. |
| arXiv (3 scripts), bioRxiv (2 scripts), Europe PMC | Local `scienceskillscommon`; otherwise standard library. |
| NCBI sequence, PubMed | Local `scienceskillscommon` plus `python-dotenv`, unpinned. |
| OMIX `omix.py` | `requests>=2.31,<3`, `beautifulsoup4>=4.12,<5` (copied `requirements.txt`). |
| OMIX `approved_ftp.py` | Standard library only; interactive credentials and FTP/FTPS support required. |
| RDP `rdp_query.py` | Standard-library direct metadata HTTP client; no `RDP-Tools` executable or `RiboSeq-DP-Tools` dependency. |
| RDP `rdp_download.py`, SeqOut | Standard library only. |
| Shared package | `http_client.py` itself needs no third-party packages. Its preserved upstream `pyproject.toml` declares unpinned `selenium` and `webdriver-manager`, with `hatchling` as build backend. These are **not imported by the copied clients** and are not needed for direct local imports. |

## Entrypoints and important options

All paths below are skill-relative. [CLI_REFERENCE.md](CLI_REFERENCE.md) records
all argparse declarations (including defaults/choices) and exact PubMed signatures.

| Skill | Entrypoints / relevant arguments |
| --- | --- |
| `ena_database` | No scripts. Portal `/search`, `/filereport` and Browser APIs are documented in references. |
| `geo_database` | `scripts/search_geo_datasets.py QUERY [--retmax 20] [--email EMAIL] [--url]`; `scripts/search_geo_profiles.py GENE [--organism ORGANISM] [--retmax 100] [--email EMAIL] [--url]`; `scripts/advanced_geo_search.py [ACCESSION] [--disease D] [--organism O] [--author A] [--platform GPL] [--year YEAR] [--technology RNA-seq\|microarray\|sequencing] [--dataset-type T] [--database gds] [--retmax 50] [--email EMAIL] [--url] [--output results/file.txt]`; `scripts/download_geo_series.py GSE --output results/geo [--supplementary]`; `scripts/batch_download.py GSE... --output results/geo` or `--input-file results/accessions.txt`. |
| `literature_search_arxiv` | `scripts/search_arxiv.py --query QUERY` or `--id_list IDS`, with `--start`, `--max_results` (40), `--sort_by relevance\|lastUpdatedDate\|submittedDate`, `--sort_order ascending\|descending`; `scripts/download_paper.py --id ID --format pdf\|html --output results/file`; `scripts/download_paper_source.py --id ID --output results/source.tar.gz`. |
| `literature_search_biorxiv` | `scripts/search_by_dates.py --start_date YYYY-MM-DD --end_date YYYY-MM-DD [--server biorxiv\|medrxiv] [--category C] [--author A] [--keywords WORD...] [--match_logic AND\|OR] [--include_abstracts]`; `scripts/search_by_doi.py --doi DOI [--server ...] [--include_abstracts]`. |
| `literature_search_europepmc` | `scripts/europepmc_api.py`: `search QUERY [--max_results 40] [--result_type core\|lite] [--cursor CURSOR] [--sort SORT]`; `download_pdf PMCID`; `get_fulltext PMCID [--format text\|xml]`; `get_citations SOURCE ID` / `get_references SOURCE ID` with `--page` (1) / `--page_size` (25). **All require `--output results/file`.** |
| `ncbi_sequence_fetch` | `scripts/ncbi_fetch.py`: `fetch-protein ACCESSION...`, `fetch-nucleotide ACCESSION...`, `cds-translate ACCESSION... [--target-length N]`, `search QUERY [--database DB] [--retmax N] [--fetch-sequences]`, `elink ID --dbfrom DB --db DB [--fetch-sequences]`, `gene-protein GENE --organism O [--target-length N] [--retmax N]`, `locus-protein LOCUS [--organism O] [--retmax N]`, `pubmed-proteins PMID [--identifier NAME]`, `patent-search [--patent-number N] [--keywords WORD...] [--organism O] [--retmax N]`, `organism-length --organism O --length N [--retmax N]`. All accept `--output` / `-o`. |
| `pubmed_database` | `scripts/pubmed_api.py results/file.json FUNCTION ARGS...`; named parameters use `--parameter value`, lists use comma-separated strings. Functions: `search_pubmed`, `fetch_article_abstracts`, `find_linked_biological_data`, `discover_available_links`, `get_full_text_pmc`, `verify_medical_spelling`, `global_database_discovery`, `match_raw_citations`, `cache_results_history`, `fetch_database_summary`. No `--help` support; consult exact signatures. |
| `ngdc_omix_database` | `scripts/omix.py record ACCESSION [--output results/file.json]`; `request-draft ACCESSION [--output results/request.md]`; `download ACCESSION (--file-id ID [repeatable]\|--all) --dir results/omix [--yes] [--max-size-gb 1] [--dry-run] [--sha256 HEX]`. `scripts/approved_ftp.py (--remote-file /APPROVED/PATH\|--list-dir /APPROVED/DIR) [--user USER] --dir results/authorized [--allow-plaintext-ftp]`. Interactive helper should not be exposed by a noninteractive bounded launcher. |
| `riboseq-rdp-database` | `scripts/rdp_query.py fields` or `samples --query FIELD=VALUE [--fields A,B] [--limit 100]` (range 1–1000000), both support `--output results/file`, `--force`, optional positive `--timeout SECONDS` (default `None`, no deadline). Default sample fields: `Run,SRAStudy,BioProject,TISSUE,CELL_LINE,ScientificName`; use `ScientificName`, not `ORGANISM`. Separate bundled downloader (disabled in the app): `scripts/rdp_download.py (--manifest CSV\|--url URL) [--filename NAME] --output-dir results/files [--allow-host HOST repeatable] [--download] [--max-mb 1024] [--timeout 60] [--overwrite]`. Preview is default. |
| `seqout-database` | `scripts/seqout.py (--query QUERY\|--accession ACCESSION [repeatable]) --output results/file.jsonl [--db geo\|sra\|arrayexpress\|ena\|gsa\|dra\|gea] [--filter KEY=VALUE repeatable] [--search-only] [--max-pages N] [--search-page-size 200] [--metadata-page-size 1000]`. Accessions cannot be combined with search-only/query/filter/db/max-pages. |

## Runtime safety and network quirks

These are source observations, not exhaustive-coverage guarantees. The current
launcher retains write-path policies, credential redaction and subprocess-tree
cleanup, with optional operator deadlines. It no longer imposes file/memory/CPU
or default job-time caps; deploy OS/container quotas explicitly if required.

### Shared clients (arXiv, bioRxiv, Europe PMC, NCBI, PubMed)

- Rate limiting writes `/tmp/science-skills-HOST.lock` using `fcntl.flock`.
  `TMPDIR` does not relocate it: the path is hardcoded. A strict `results/`-only
  write sandbox will reject requests unless lock storage is addressed separately.
  Locks are shared per hostname across processes; blocking lock acquisition is
  not bounded by the HTTP request timeout.
- Default HTTP timeout is 60 s per request with **7 retries (8 attempts)**,
  exponential delays from 3 s capped at 180 s, jitter, and `Retry-After` handling.
  This is not a total-runtime bound; complete queries can take much longer.
- urllib follows redirects and accepts absolute URLs; a base URL is **not a host
  allowlist**. Responses/PDFs are often read fully into memory, without byte caps.
  Proxy environment variables may affect routing. Optional
  `SCIENCE_SKILLS_USER_AGENT` is supported; some clients send an upstream skill
  Referer. Errors/request URLs can disclose NCBI keys supplied as query parameters;
  sanitize diagnostics before returning them to the model.
- NCBI sequence and PubMed call `dotenv.load_dotenv(os.path.expanduser("~/.env"))`
  even on their CLI usage path. This reads outside the project. Provide a sanitized
  environment/home and consider `PYTHON_DOTENV_DISABLED=1` **only if the deployed
  python-dotenv version supports it**; otherwise isolation must prevent that read.
  Do not read/copy credentials into tools or docs. `NCBI_API_KEY` is optional (3/s
  without, 10/s with); PubMed also forwards `USER_EMAIL` and `NCBI_TOOL`.
- The imported arXiv search was updated to **HTTPS** and emits a single JSON
  document, including zero-hit responses. The shared HTTP client now rejects
  references that change the configured API origin. PDF/HTML use `https://arxiv.org/`, sources use
  `https://export.arxiv.org/`. arXiv rate is 1 request / 3 s per host, not a global
  cross-host budget. Downloads refuse existing paths but use check-then-write.
- bioRxiv uses `https://api.biorxiv.org/` at 1/s. Author/keyword filters are local,
  after retrieving all date-range pages; use narrow dates and category filters.
- Europe PMC uses `https://www.ebi.ac.uk/europepmc/webservices/rest/` and
  `https://europepmc.org/`, at 1/s per host. Searches append `OPEN_ACCESS:y`.
  Output writes use `w`/`wb` and can overwrite existing files.
- NCBI uses `https://eutils.ncbi.nlm.nih.gov/`; PubMed full text also uses
  `https://www.ncbi.nlm.nih.gov/research/bionlp/RESTful/pmcoa.cgi/BioC_json`.
  NCBI sequence output overwrites. PubMed refuses existing output (non-atomic
  existence check) and does not create its parent. NCBI's stdout summary is not
  pure JSON even when the JSON is also printed there.

### GEO

- Entrez searches use NCBI endpoints, default to placeholder email
  `agent@projector.local`, and need a real `--email` when available. They do not
  explicitly configure an API key from the environment. Search code operates on
  `gds` / `geoprofiles`; **advanced_geo_search also uses `gds`**, not a separate
  comprehensive GEO-series backend as some upstream prose suggests.
- GEOparse chooses its own HTTP/FTP transports and downloads/caches SOFT and
  supplementary data. Matrix conversion can consume substantial RAM/disk; no byte
  limit exists in these wrappers. Review dependency behavior for final allowlists.
- Defaults `./geo_data` and `./batch_geo_data` are outside `results/`: always pass
  `--output`. CSV/metadata/summary files can be overwritten. Accessions from input
  lists are not comprehensively filename-validated by these wrappers.
- **Known upstream blocker:** `batch_download.py --help` fails on the available
  Python 3.12 interpreter with `ValueError: mutually exclusive arguments must be
  optional`: a positional `gse_ids` argument is added to a mutually exclusive
  group. The source script is preserved, not repaired as part of this import.
  Do not enable this entrypoint until that parser issue is resolved.
- Batch code is sequential with 2 s between series; internal `timeout=300` and
  `max_concurrent=3` parameters do **not** implement download bounds/concurrency.
  Several errors are caught and printed, so inspect summaries as well as exit codes.

### OMIX

- `omix.py` scrapes published public HTML, not a stable REST API. Record requests
  follow redirects **before** checking the final hostname. Public downloads require
  HTTPS `download.cncb.ac.cn/OMIX/` and reject redirects. Request timeouts are
  `(15, 90)` connect/read, not total time. `--dry-run` still fetches metadata.
- `--max-size-gb` checks published metadata, **not bytes streamed**; unknown or
  misleading sizes require runtime limits. Transfers retain/resume `.part` files,
  then rename and write `.sha256` sidecars. Metadata/draft writes overwrite files.
  Defaults `omix_downloads` and `authorized_omix` violate the output contract.
- `approved_ftp.py` prompts with `getpass`, reads `NGDC_USERNAME`, and uses
  `omix.big.ac.cn:21` with passive data ports. FTPS is default; explicit
  `--allow-plaintext-ftp` sends credentials/content unencrypted. It cannot work
  through a normal HTTPS-only proxy and can hang awaiting terminal input.
  Files use exclusive `.part` creation (0600), directories request 0700, and
  existing destinations are refused. Leave this helper disabled for automated runs.

### RDP

- Metadata queries use standard-library HTTP, not an external subprocess.
  Field discovery is `https://rdp.ucc.ie/api/samples/fields/`, a JSON list of
  strings. Each samples call fetches live fields and rejects unknown query or
  selected fields. `ScientificName` is valid; `ORGANISM` is rejected with a
  `ScientificName` hint, never silently aliased.
- Samples use `https://rdp.ucc.ie/api/samples` with direct field parameters
  (for example `?TISSUE=Heart`). Prior live probes found that
  `?query=TISSUE=Heart` ignored the filter and returned unrelated rows; direct
  `?TISSUE=Heart` worked and an impossible direct `TISSUE` value returned `[]`.
  These observations do not establish pagination, total counts or biological relevance.
- The CLI still accepts one `--query FIELD=VALUE`. Default selected fields are
  `Run,SRAStudy,BioProject,TISSUE,CELL_LINE,ScientificName`. The filter column is
  included in effective fields even if omitted from `--fields`; every returned
  row must contain that column with an exactly matching scalar value. Missing,
  contradictory or non-scalar filter values fail validation, not become zero hits.
- `--limit` defaults to 100 (range 1–1000000); it is a query cap, not a total.
  `--timeout` defaults to `None` (no deadline); positive seconds opt in, with no
  arbitrary upper bound. Network/protocol/validation failures return nonzero,
  including 124 for timeout, and preserve available raw bodies.
- With `--output`, samples save exact raw JSON response bytes, an appended
  `.fields.json` sidecar with the raw discovery body, and `.provenance.json`
  recording completion, filter validation, errors, limit and coverage. `fields`
  saves its raw body plus provenance. Bodies remain raw even on validation failure;
  missing bodies must not be fabricated as empty results. Without `--output`,
  the raw main response body goes to stdout. `--force` permits output replacement.
- `completed: true` means successful retrieval and applicable validation, not
  exhaustive discovery or biological matching. Coverage is always `unknown`,
  `pagination_verified` is false: no verified pagination/total contract exists,
  even for a short or empty response.
- The following downloader is separate from metadata access and remains disabled
  in the app; its standalone behavior and safety requirements are unchanged.
- Downloads are preview-only unless `--download` is given. HTTPS only, exact host
  allowlisting (`rdp.ucc.ie` initially), up to six validated redirect hops, no IP
  literal/local-host URLs. Hostname checks do **not** pin DNS or reject every
  hostname resolving to a private address; enforce network isolation separately.
- Default output `downloads` is outside `results/`; pass `--output-dir`. Filenames
  are validated, `.part` uses exclusive creation, hashes/audit logs are produced,
  and `--max-mb` is enforced during streaming. `--overwrite` permits replacement.

### SeqOut and ENA

- SeqOut uses only `https://seqout.org/api`, rejects redirects, waits at least
  1.1 s between requests / 2.1 s between searches **per process**, and retries up
  to three attempts with 60 s request timeout. Large `Retry-After` (>120 s) fails.
  Search/enrichment can paginate extensively; `--max-pages` bounds search only.
  Responses have no byte cap. JSONL output uses exclusive creation, but may be
  partial when interrupted: require a summary record before claiming completion.
- SeqOut filter keys: `organism`, `country`, `library_strategy`, `library_source`,
  `instrument_model`, `platform`, `journal`, `multi_platform`, `long_read`,
  `year_from`, `year_to`, `date_from`, `date_to`, `exclude_ontology`, `structured`,
  `case_sensitive`. Treat indexed/enriched annotations as leads, not primary evidence.
- ENA references document EBI REST, FTP, Aspera, and bulk retrieval. No bundled
  script applies those limits or implements those transports. Do not silently add
  shell execution to support it.

## Attribution and notification files

Preserve paper-specific terms and cite original records. Copied notification files
are historical upstream material, not proof this application's user was notified.
If a notice is required, notify the current user and record text/timestamp under
`results/<skill>/LICENSE_NOTIFICATION.txt`; never modify installed resources.
References retain scientific/API guidance, with execution examples adapted to the
installed tool interface. Remaining shell/parsing snippets are explanatory, not
commands accepted by `run_skill`; resolve placeholders explicitly and keep all
new outputs under `results/`.

## Offline import validation

- Compiled all 24 installed Python files in memory, without generating bytecode.
- Ran all 18 script usage checks from the project root with `src/skills` on
  `PYTHONPATH`: 16 argparse help checks passed; PubMed printed its expected custom
  usage (exit 1); GEO batch help failed with the upstream parser error above.
- All 21 bundled tests passed: OMIX 5, RDP 7, SeqOut 9.
- Validation blocked socket connections/DNS, used an isolated HOME, disabled
  bytecode, and restricted file writes to `src/skills/`; temporary fixtures were
  removed. No live endpoint or authenticated FTP operation was exercised.
- Compared copied files with the source: the only Python changes are eight
  shared-client import replacements. Other non-documentation source files,
  including licenses/notifications, tests, requirements, and shared packaging
  metadata, remain byte-identical. Documentation changes adapt installed paths,
  launcher usage, output locations, and credential guidance.
