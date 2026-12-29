# Skill collection and coverage audit

This audit describes the installed clients, not a promise that an external
service exposes every matching record. A process returning zero or a model
returning a report is not evidence of exhaustive collection.

## Enforced full-collection path

For SeqOut, the runtime rejects `--max-pages` without the operator's
`--allow-partial-search` opt-in. The client follows search/metadata pagination.
`complete_collection` retries incomplete observed queries uncapped, then attempts
every pending accession, including observed linked projects. It does not silently
restrict raw collection to the final report's ranked shortlist.

`coverage.json` independently records discovery and enrichment, failures,
missing/interrupted summaries, unresolved IDs, and unavailable sections. Its
scope is **observed SeqOut queries**, not all possible searches or originating
archives. Collection completion is not biological relevance/publication-link
verification. Persistent errors remain partial instead of being called no hits.

## Other clients: do not infer exhaustive coverage

| Skill/client | Existing result behavior | Required interpretation |
|---|---|---|
| GEO dataset search | One ESearch, `--retmax 20`; advanced search defaults to 50. Both use `db=gds`. | Returned IDs are a subset when the reported Count is larger. Neither script automatically paginates all GEO studies. |
| GEO profiles | One ESearch, `--retmax 100`; organism defaults to Homo sapiens. | Preserve source scope and Count; not archive-wide coverage. |
| arXiv | One page, `--start 0 --max_results 40`; output omits feed totals. | Manually advancing offsets is possible; a short response alone does not certify exhaustion. |
| bioRxiv/medRxiv dates | Loops date-range pages until an empty/short page, then applies local filters. | No local total-hit cap, but its stopping rule is not independently reconciled against a total. Source/parse errors must not be called zero hits. |
| bioRxiv DOI | Selects the first returned collection item. | A single-record lookup, not exhaustive version enumeration. |
| Europe PMC search | One page by default, 40 results, returns hitCount and nextCursorMark; adds an open-access filter. | Follow cursors and preserve the OA scope. The 1000-record page clamp is not a total-result limit. |
| Europe PMC citations/references | One page by default, 25 records; page can be advanced. | Reconcile accumulated records with hitCount; one successful page is not exhaustive. |
| PubMed | `search_pubmed` defaults to 10 IDs and discards total/continuation metadata. | Do not certify a PMID-only result as complete discovery. Raising the count is not equivalent to robust pagination. |
| NCBI sequence search | One ESearch, generally 20 IDs; gene/locus defaults to 10; patent/length defaults to 50. Some cross-link commands hardcode 100 or 10 IDs. | Some outputs retain totals, others do not. Mark unknown/partial coverage and inspect exact commands; fetch batching does not recover omitted search IDs. |
| RDP | Direct standard-library metadata HTTP client; each samples call discovers live fields, sends one direct `FIELD=VALUE` filter and validates exact scalar equality in every row. `--limit` defaults to 100 (range 1–1000000); no verified pagination/total contract. | Coverage is always `unknown`, `pagination_verified` false, even for short/empty results. Successful retrieval/filter validation is neither exhaustive portal retrieval nor biological matching. No `RDP-Tools` required; no default client deadline. |
| OMIX | One accession HTML page and its parsed file table. | No numeric metadata cap, but no pagination/count reconciliation; file-list completeness is unknown. |
| ENA | Documentation-only; web_fetch can call documented limit/offset APIs. | Pagination must be driven explicitly; one API response is not evidence of complete discovery. |

These clients were audited, not all rewritten into new paginated APIs. Their
successful calls return untracked coverage in the runner. SeqOut completion does
not upgrade these other sources to complete. Never claim an exhaustive combined
catalog merely because the SeqOut ledger is complete.

### RDP validation and retained evidence

The fields endpoint `https://rdp.ucc.ie/api/samples/fields/` returns a JSON list
of strings including `ScientificName`, not `ORGANISM`. Unknown query/selected
fields are rejected; `ORGANISM` gets a `ScientificName` hint, never an alias.
Default fields are `Run,SRAStudy,BioProject,TISSUE,CELL_LINE,ScientificName`;
the filter column is included in effective fields even if omitted by the caller.
Missing, contradictory or non-scalar filter values are validation errors, not
no-hit results.

Prior live probes found `https://rdp.ucc.ie/api/samples?query=TISSUE=Heart`
ignored the filter and returned unrelated rows; direct `?TISSUE=Heart` worked
and a direct impossible tissue value returned `[]`. These observations justify
direct field parameters and row-level validation, not an exhaustion criterion.
No short/empty response certifies complete discovery or global coverage.

With `--output`, samples retain exact raw response bytes, a `.fields.json`
raw discovery body and `.provenance.json` with completion, filter validation,
errors, limit and coverage information; `fields` retains its raw body and
provenance. Available bodies survive validation/network/protocol errors and
timeouts, which return nonzero (124 for timeout). Without `--output`, the raw
main body goes to stdout. `completed: true` is retrieval/validation success only;
`completed: false` artifacts are failure evidence, not completed sample results.
This metadata path does not enable the app's disabled raw downloads.

## Execution versus network controls

- No default whole-agent, outer skill, or direct RDP metadata client deadline.
  RDP `--timeout` defaults to `None`; positive seconds explicitly opt in.
- Optional `gsm --timeout SECONDS` and `--skill-timeout SECONDS` remain available.
- Worker file-size, address-space and CPU caps were removed; JSONL/CSV result
  reading is incremental and has no former 32 MiB parsing ceiling.
- Read-result pagination and model previews bound conversation size, not the
  contents of cached exports. JSON decoding still needs memory for a document
  or individual JSONL record.
- API-required page sizes, per-request connect/read timeouts, finite retry policy,
  rate-limit pacing/backoff/Retry-After, credentials and access restrictions are
  intentionally preserved. They must not be bypassed to claim more coverage.
- Web-fetch body/redirect safeguards and restrictions on raw/restricted downloads
  remain separate from metadata collection accounting.

Source failures, explicit previews and provider constraints can still prevent
full coverage. Record and disclose them; never invent completion.
