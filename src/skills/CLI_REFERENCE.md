# Installed CLI reference

Paths are skill-relative for `run_skill(skill, script, args)`. Extracted statically from the copied Python source. Defaults describe source behavior, not permission to write outside project `results/`. PubMed has a custom dispatcher, not argparse.

## `geo_database` / `scripts/advanced_geo_search.py`

```python
parser.add_argument('accession', nargs='?', default=None, help='GEO accession (GSE/GDS) for --url mode (e.g., GSE12345)')
parser.add_argument('--disease', help="Disease or condition (e.g., 'breast cancer')")
parser.add_argument('--organism', help="Organism (e.g., 'Homo sapiens', 'Mus musculus')")
parser.add_argument('--author', help='Author name')
parser.add_argument('--platform', help="Platform accession (e.g., 'GPL570')")
parser.add_argument('--year', type=int, help='Publication year')
parser.add_argument('--technology', choices=['RNA-seq', 'microarray', 'sequencing'], help='Technology type (note: works better with full GEO Series via search_geo_datasets.py)')
parser.add_argument('--dataset-type', help='Dataset type filter')
parser.add_argument('--retmax', type=int, default=50, help='Maximum results (default: 50)')
parser.add_argument('--output', '-o', help='Output file to save results')
parser.add_argument('--email', default='agent@projector.local', help='Email for NCBI Entrez')
parser.add_argument('--database', choices=['gds'], default='gds', help="Database to search: 'gds' (curated datasets, ~4K studies)")
parser.add_argument('--url', action='store_true', help='Return only the NCBI URL for the accession (use with a single GSE/GDS accession)')
```

## `geo_database` / `scripts/batch_download.py`

**Unavailable until upstream parser repair:** on Python 3.12 even `--help` raises
`ValueError: mutually exclusive arguments must be optional`. Declarations below
are preserved source intent, not a successfully runnable interface.

```python
group.add_argument('gse_ids', nargs='*', help='GEO Series accessions (e.g., GSE12345 GSE67890)')
group.add_argument('--input-file', '-i', help='File containing GSE accessions (one per line)')
parser.add_argument('--output', '-o', default='./batch_geo_data', help='Output directory (default: ./batch_geo_data)')
```

## `geo_database` / `scripts/download_geo_series.py`

```python
parser.add_argument('geo_id', help='GEO Series accession (e.g., GSE123456)')
parser.add_argument('--output', '-o', default='./geo_data', help='Output directory (default: ./geo_data)')
parser.add_argument('--supplementary', '-s', action='store_true', help='Download supplementary files')
```

## `geo_database` / `scripts/search_geo_datasets.py`

```python
parser.add_argument('query', help="Search query (e.g., 'breast cancer', 'TP53 expression')")
parser.add_argument('--retmax', type=int, default=20, help='Maximum number of results to return (default: 20)')
parser.add_argument('--email', default='agent@projector.local', help='Email address for NCBI Entrez (default: agent@projector.local)')
parser.add_argument('--url', action='store_true', help='Return only the NCBI URL for the accession (use with a single GSE/GDS accession)')
```

## `geo_database` / `scripts/search_geo_profiles.py`

```python
parser.add_argument('gene', help='Gene symbol to search for (e.g., TP53, BRCA1)')
parser.add_argument('--organism', default='Homo sapiens', help='Organism name (default: Homo sapiens)')
parser.add_argument('--retmax', type=int, default=100, help='Maximum number of results to return (default: 100)')
parser.add_argument('--email', default='agent@projector.local', help='Email address for NCBI Entrez (default: agent@projector.local)')
parser.add_argument('--url', action='store_true', help='Return only the NCBI URL for the accession (use with a single GSE/GDS accession)')
```

## `literature_search_arxiv` / `scripts/download_paper.py`

```python
parser.add_argument('--id', type=str, required=True, help='arXiv ID (e.g., 2305.10601)')
parser.add_argument('--format', type=str, choices=['pdf', 'html'], required=True, help='Download format')
parser.add_argument('--output', type=str, required=True, help='Output file path')
```

## `literature_search_arxiv` / `scripts/download_paper_source.py`

```python
parser.add_argument('--id', type=str, required=True, help='arXiv ID (e.g., 2010.11645)')
parser.add_argument('--output', type=str, required=True, help='Output file path for the tar.gz file')
```

## `literature_search_arxiv` / `scripts/search_arxiv.py`

```python
parser.add_argument('--query', type=str, help="Search query string (e.g., 'au:einstein AND ti:relativity')")
parser.add_argument('--id_list', type=str, help='Comma-separated list of arXiv IDs')
parser.add_argument('--start', type=int, default=0, help='Pagination offset')
parser.add_argument('--max_results', type=int, default=40, help='Number of results to return')
parser.add_argument('--sort_by', type=str, choices=['relevance', 'lastUpdatedDate', 'submittedDate'], help='Sort by')
parser.add_argument('--sort_order', type=str, choices=['ascending', 'descending'], help='Sort order')
```

## `literature_search_biorxiv` / `scripts/search_by_dates.py`

```python
parser.add_argument('--server', choices=['biorxiv', 'medrxiv'], default='biorxiv', help='The preprint server to query.')
parser.add_argument('--start_date', required=True, help='Start date (YYYY-MM-DD)')
parser.add_argument('--end_date', required=True, help='End date (YYYY-MM-DD)')
parser.add_argument('--category', help='Strict server-side category filter')
parser.add_argument('--author', help='Local author filter (case-insensitive)')
parser.add_argument('--keywords', nargs='+', help='Local keyword filters applied to title and abstract')
parser.add_argument('--match_logic', choices=['AND', 'OR'], default='AND', help='Keyword matching logic')
parser.add_argument('--include_abstracts', action='store_true', help='Include full abstracts in the JSON output')
```

## `literature_search_biorxiv` / `scripts/search_by_doi.py`

```python
parser.add_argument('--server', choices=['biorxiv', 'medrxiv'], default='biorxiv', help='The preprint server to query.')
parser.add_argument('--doi', required=True, help='The DOI of the paper')
parser.add_argument('--include_abstracts', action='store_true', help='Include full abstracts in the JSON output')
```

## `literature_search_europepmc` / `scripts/europepmc_api.py`

```python
sub.add_parser('search', help='Search Europe PMC')
p_search.add_argument('query', help='Search query')
p_search.add_argument('--max_results', type=int, default=40, help='Max results (default 10)')
p_search.add_argument('--result_type', default='core', choices=['core', 'lite'], help='Result detail level (default: core)')
p_search.add_argument('--cursor', default='*', help='Cursor mark for pagination (default: first page)')
p_search.add_argument('--sort', default='', help="Sort order, e.g. 'CITED desc' or 'P_PDATE_D desc'")
p_search.add_argument('--output', required=True, help='Output JSON file path')
sub.add_parser('download_pdf', help='Download PDF by PMCID')
p_dl.add_argument('pmcid', help='PubMed Central ID (e.g. PMC10462087)')
p_dl.add_argument('--output', required=True, help='Output filepath')
sub.add_parser('get_fulltext', help='Retrieve full text by PMCID')
p_ft.add_argument('pmcid', help='PubMed Central ID (e.g. PMC8371605)')
p_ft.add_argument('--format', dest='fmt', default='text', choices=['text', 'xml'], help="Output format: 'text' (stripped plain text) or 'xml' (raw XML)")
p_ft.add_argument('--output', required=True, help='Output file path')
sub.add_parser('get_citations', help='Get articles citing a paper')
p_cit.add_argument('source', help='Source database (e.g. MED, PMC, PPR)')
p_cit.add_argument('article_id', help='Article ID (e.g. PMID or PMCID)')
p_cit.add_argument('--page', type=int, default=1, help='Page number')
p_cit.add_argument('--page_size', type=int, default=25, help='Results per page')
p_cit.add_argument('--output', required=True, help='Output JSON file path')
sub.add_parser('get_references', help='Get reference list of a paper')
p_ref.add_argument('source', help='Source database (e.g. MED, PMC, PPR)')
p_ref.add_argument('article_id', help='Article ID (e.g. PMID or PMCID)')
p_ref.add_argument('--page', type=int, default=1, help='Page number')
p_ref.add_argument('--page_size', type=int, default=25, help='Results per page')
p_ref.add_argument('--output', required=True, help='Output JSON file path')
```

## `ncbi_sequence_fetch` / `scripts/ncbi_fetch.py`

```python
sub.add_parser('fetch-protein', help='Fetch protein by accession')
p.add_argument('accession', nargs='+', help='Protein accession(s)')
p.add_argument('--output', '-o', help='Output JSON file')
sub.add_parser('fetch-nucleotide', help='Fetch nucleotide by accession')
p.add_argument('accession', nargs='+', help='Nucleotide accession(s)')
p.add_argument('--output', '-o', help='Output JSON file')
sub.add_parser('cds-translate', help='Fetch CDS accession and translate to protein')
p.add_argument('accession', nargs='+', help='CDS/nucleotide accession(s)')
p.add_argument('--target-length', type=int, default=0, help='Expected protein length (AA) for best-match selection')
p.add_argument('--output', '-o', help='Output JSON file')
sub.add_parser('search', help='Search an NCBI database')
p.add_argument('query', help='Entrez search query')
p.add_argument('--database', '-d', default='protein', help='Database (protein, nuccore, gene, pubmed, etc.)')
p.add_argument('--retmax', type=int, default=20, help='Maximum results to return')
p.add_argument('--fetch-sequences', action='store_true', help='Also fetch FASTA sequences for returned IDs')
p.add_argument('--output', '-o', help='Output JSON file')
sub.add_parser('elink', help='Follow cross-database links')
p.add_argument('id', help='Source ID')
p.add_argument('--dbfrom', required=True, help='Source database (e.g., pubmed)')
p.add_argument('--db', required=True, help='Target database (e.g., protein)')
p.add_argument('--fetch-sequences', action='store_true', help='Also fetch FASTA sequences for linked IDs')
p.add_argument('--output', '-o', help='Output JSON file')
sub.add_parser('gene-protein', help='Search protein by gene name + organism')
p.add_argument('gene', help='Gene name')
p.add_argument('--organism', required=True, help='Organism name')
p.add_argument('--target-length', type=int, default=0, help='Expected protein length (AA)')
p.add_argument('--retmax', type=int, default=10, help='Max results')
p.add_argument('--output', '-o', help='Output JSON file')
sub.add_parser('locus-protein', help='Search protein by locus tag')
p.add_argument('locus', help='Locus tag or accession')
p.add_argument('--organism', help='Organism name')
p.add_argument('--retmax', type=int, default=10, help='Max results')
p.add_argument('--output', '-o', help='Output JSON file')
sub.add_parser('pubmed-proteins', help='Find protein sequences linked to a PubMed article')
p.add_argument('pmid', help='PubMed ID')
p.add_argument('--identifier', help='Gene/protein name to match')
p.add_argument('--output', '-o', help='Output JSON file')
sub.add_parser('patent-search', help='Search for protein sequences from patents')
p.add_argument('--patent-number', help='Patent number (e.g., US12345678)')
p.add_argument('--keywords', nargs='+', help='Search keywords for patent protein search')
p.add_argument('--organism', help='Organism filter')
p.add_argument('--retmax', type=int, default=50, help='Max results')
p.add_argument('--output', '-o', help='Output JSON file')
sub.add_parser('organism-length', help='Search protein by organism and exact AA length')
p.add_argument('--organism', required=True, help='Organism name')
p.add_argument('--length', type=int, required=True, help='Exact protein length in AA')
p.add_argument('--retmax', type=int, default=50, help='Max results')
p.add_argument('--output', '-o', help='Output JSON file')
```

## `ngdc_omix_database` / `scripts/approved_ftp.py`

```python
target.add_argument('--remote-file', help='Exact approved remote file path, obtained from OMIX')
target.add_argument('--list-dir', help='Directory granted to you; list filenames first')
p.add_argument('--dir', type=Path, default=Path('authorized_omix'))
p.add_argument('--user', default=os.getenv('NGDC_USERNAME'), help='NGDC account username (or NGDC_USERNAME)')
p.add_argument('--allow-plaintext-ftp', action='store_true', help='Explicitly accept unencrypted FTP risk if TLS is unavailable')
```

## `ngdc_omix_database` / `scripts/omix.py`

```python
sub.add_parser('record', help='Fetch accession metadata + public file links')
show.add_argument('accession')
show.add_argument('--output', type=Path, help='Write JSON to file instead of stdout')
sub.add_parser('download', help='Download explicitly selected open-access file(s)')
dl.add_argument('accession')
selector.add_argument('--file-id', action='append', help='Published file ID (repeatable)')
selector.add_argument('--all', action='store_true', help='Select every file in the accession')
dl.add_argument('--yes', action='store_true', help='Confirm potentially large --all batch')
dl.add_argument('--dir', type=Path, default=Path('omix_downloads'))
dl.add_argument('--max-size-gb', type=float, default=1.0, help='Per-file safety limit; default 1 GB')
dl.add_argument('--dry-run', action='store_true', help='Show download plan without transferring')
dl.add_argument('--sha256', help='Optional published SHA-256 for one file')
sub.add_parser('request-draft', help='Prepare a human-reviewed controlled-access request')
req.add_argument('accession')
req.add_argument('--output', type=Path, help='Save Markdown draft')
```

## `pubmed_database` / `scripts/pubmed_api.py`

`args = ["results/output.json", "FUNCTION", ...]`. Parameters may be positional or `--parameter value`; every flag needs a value. Lists are comma-separated strings. No argparse `--help`; existing output files are refused.

```text
search_pubmed(query: str, max_results: int=10, sort_by: str='relevance')
fetch_article_abstracts(pmids: list[str], webenv: str='', query_key: str='')
find_linked_biological_data(source_pmid: str, target_database: str, linkname: str, dbfrom: str='pubmed', mindate: str='', maxdate: str='', webenv: str='', query_key: str='')
discover_available_links(source_id: str, dbfrom: str='pubmed')
get_full_text_pmc(pmid: str)
verify_medical_spelling(term: str)
global_database_discovery(query: str)
match_raw_citations(citation_strings: list[str])
cache_results_history(pmids: list[str])
fetch_database_summary(database: str, id_list: list[str])
```

## `riboseq-rdp-database` / `scripts/rdp_download.py`

Separate bundled downloader, disabled in the app. The direct metadata client
below does not enable raw downloads; these standalone downloader options are unchanged.

```python
source.add_argument('--manifest', type=Path, help='CSV: url,filename')
source.add_argument('--url', help='Single HTTPS download URL copied from portal')
p.add_argument('--filename', help='Destination basename for --url')
p.add_argument('--output-dir', type=Path, default=Path('downloads'))
p.add_argument('--allow-host', action='append', default=[], help='Reviewed HTTPS host; repeat as needed')
p.add_argument('--download', action='store_true', help='Actually download (default: preview only)')
p.add_argument('--max-mb', type=int, default=1024, help='Max MiB per file (default: 1024)')
p.add_argument('--timeout', type=int, default=60, help='Request timeout, seconds')
p.add_argument('--overwrite', action='store_true')
```

## `riboseq-rdp-database` / `scripts/rdp_query.py`

Direct standard-library HTTP metadata client; no `RDP-Tools` executable or
`RiboSeq-DP-Tools` installation is required. The CLI interface is unchanged:

```text
scripts/rdp_query.py fields [--timeout SECONDS] [--output PATH] [--force]
scripts/rdp_query.py samples --query FIELD=VALUE [--fields A,B] [--limit N] [--timeout SECONDS] [--output PATH] [--force]
```

- `--query`: required for `samples`, one nonempty `FIELD=VALUE` filter. Use
  `ScientificName=Homo sapiens` for organism metadata, not `ORGANISM`.
- `--fields`: comma-separated selected fields; default
  `Run,SRAStudy,BioProject,TISSUE,CELL_LINE,ScientificName`. The filter column is
  always included in effective fields, even if not selected explicitly.
- `--limit`: `samples` only, default 100, integer range 1–1000000. A query cap,
  not a total or proof of exhaustion.
- `--timeout`: positive seconds if supplied; default `None` (no deadline), no
  arbitrary upper bound.
- `--output`: save the exact main response bytes at this path. For samples,
  append `.fields.json` for the raw field-discovery response and
  `.provenance.json` for completion, filter-validation, error, limit and coverage
  information. `fields` saves its raw body and `.provenance.json` only. Without
  `--output`, write the raw main response body to stdout.
- `--force`: permit replacement of existing output artifacts.

`fields` requests `https://rdp.ucc.ie/api/samples/fields/` (JSON list of strings).
Each `samples` call fetches that live list and rejects unknown query/selected
fields; `ORGANISM` produces a `ScientificName` hint, never a silent alias.
Samples are requested from `https://rdp.ucc.ie/api/samples` using direct field
parameters, for example `?TISSUE=Heart`. Do not send `?query=TISSUE=Heart`:
prior live probes found that form ignored the filter. Direct `TISSUE=Heart`
worked; an impossible direct tissue value returned `[]`.

Validation requires every returned row's filter column to be present with an
exactly matching scalar value. Missing, contradictory or non-scalar values fail
validation. Raw bodies are never rewritten to hide failures. Network, protocol
and validation errors return nonzero (124 for timeout), preserving available raw
bodies and recording failure in provenance when `--output` is supplied.
`completed: true` means successful retrieval and applicable validation, not a
biological match or exhaustive collection. `coverage` is always `unknown` and
`pagination_verified` is false: no pagination/total contract is verified, even
when a result is short or empty.

## `seqout-database` / `scripts/seqout.py`

```python
source.add_argument('--query', help='Dataset search keywords or a SeqOut boolean query')
source.add_argument('--accession', action='append', help='Project accession; repeat for multiple projects')
parser.add_argument('--db', choices=DBS, help='Restrict search to one archive')
parser.add_argument('--filter', type=search_filter, action='append', default=[], metavar='KEY=VALUE', help=f'Repeatable search filter. Keys: {', '.join(sorted(FILTERS))}.')
parser.add_argument('--search-only', action='store_true', help='Write full search pages without fetching project details')
parser.add_argument('--max-pages', type=positive_int, help='Explicit search page cap; reported as limited if more results exist')
parser.add_argument('--search-page-size', type=positive_int, default=200)
parser.add_argument('--metadata-page-size', type=positive_int, default=1000)
parser.add_argument('--output', type=Path, required=True, help='New JSONL file; existing files are not overwritten')
```
