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
| RDP | One upstream CLI query, `--limit 100`, no known offset/cursor implementation. | No default wrapper deadline remains. Successful CLI exit/provenance explicitly says coverage unknown; it does not certify complete portal retrieval. |
| OMIX | One accession HTML page and its parsed file table. | No numeric metadata cap, but no pagination/count reconciliation; file-list completeness is unknown. |
| ENA | Documentation-only; web_fetch can call documented limit/offset APIs. | Pagination must be driven explicitly; one API response is not evidence of complete discovery. |

These clients were audited, not all rewritten into new paginated APIs. Their
successful calls return untracked coverage in the runner. SeqOut completion does
not upgrade these other sources to complete. Never claim an exhaustive combined
catalog merely because the SeqOut ledger is complete.

## Execution versus network controls

- No default whole-agent, outer skill, or RDP-wrapper job deadline.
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
