# Genom Suchmaschine

## OpenCode configuration

Install dependencies and create your local configuration:

```sh
uv sync
cp .env.example .env
```

Set `OPENCODE_API_KEY` in `.env` to your own key. Use `OPENCODE_PLAN=console`
(the default) or `OPENCODE_PLAN=go` for a Go subscription. Model and endpoint
defaults match the selected plan; override them with `OPENCODE_MODEL` and
`OPENCODE_BASE_URL` if needed. `OPENCODE_SESSION_ID` is optional.

The command searches for `.env` in the current directory and its parents.
Existing environment variables take precedence. Keep `.env` private; it is
ignored by Git.

`get_config_llm()` in `src/config.py` returns an `OpenCodeConfig` with model
settings and `client()` / `async_client()` methods for OpenCode's
OpenAI-compatible API. Loading configuration does not make an API request.
Running the CLI sends the supplied prompt to the configured OpenCode model and
prints Sucher's response. API usage may incur charges under your plan.

## Sucher agent

`src/agents/sucher/sucher.py` implements `Sucher(config_model).run(prompt)` as an
async operation. The CLI calls it through `asyncio.run()`; no `/discover` command
is needed. Model information goes to stderr; the response goes to stdout.

`src/agents/sucher/AGENTS.md` adapts the primary Sucher instructions from the
original OpenCode workflow: choose discovery, lookup, metadata extraction, or
batch matching based on the request. General biological dataset discovery
without a requested format defaults to an eleven-column Markdown report. The
sample-context fields are Tissue, Cell line, Sample condition, Condition category,
and Development stage, replacing the former combined Cellular context column.
These values must be supported by sample metadata; unknowns are marked Not reported.

Sucher can now load and execute the ten installed skills in `src/skills/`,
search the web, fetch official source records/APIs, and parse cached evidence.
The OpenCode model must support OpenAI-compatible function/tool calling. The
agent sends tool results back to the model until it can produce a final answer.

### Skill prerequisite recovery

Installed skills must still have their `SKILL.md` loaded before execution. If the
model skips that step, the runtime rejects the invocation **without launching a
process** and returns a structured recovery issue. Sucher automatically loads the
instructions, then asks the model to rebuild the same operation with documented
arguments and `retry_of` referencing that issue. It does not guess arguments or
silently execute an unread skill. PubMed dispatcher mistakes receive a usage hint:
`[results/file.json, search_pubmed, QUERY, --max_results, N]` (not `search`,
`--retmax` or `--output`).

Each issue permits one linked substantive retry; help calls, reading instructions,
or unrelated unlinked successes do not count as recovery. Instruction preparation
is performed once per skill/script. If the model tries to finish with a retryable
operation still unexecuted, the proposed answer is saved as `recovery-draft.md`
and it receives one final correction opportunity, not an infinite retry loop.
If recovery remains unsuccessful, `response.md`, the CLI warning and `status.json`
explicitly disclose the invocation-level gap—even if independent verification
passes. This does not mean an entire database was unsearched or that a query
returned zero hits.

`skill-execution.json` is created only when a recoverable preparation issue occurs.
It preserves the original rejection, corrected retry arguments/outcome, and
resolved/unresolved status; `status.json` exposes the same summary under
`skill_execution`. Standalone verification retries preserve and display these
extraction gaps rather than treating verification as a new discovery search.
Ordinary network/skill failures remain in their normal tool logs and coverage;
this recovery ledger is not a certificate of source exhaustion or metadata quality.
Previously saved results are not retroactively changed or rerun.

### Terminal progress

The CLI prints important phase changes and a heartbeat every 30 seconds to stderr,
including elapsed time, the active operation, last-confirmed discovered/catalogued
accessions, pending work and failures. Verification has separate total, attempted,
verified, failed and pending counts. Model waits and long-running skills continue
to produce heartbeat messages; individual records/tool calls are not printed.
stdout remains the final report, so redirecting it does not mix in progress logs.

```sh
uv run gsm --prompt "Find human ribosome profiling datasets" --progress-interval 15
uv run gsm --prompt "Find human ribosome profiling datasets" --quiet-progress
```

Cataloguing counts come from the observed SeqOut coverage ledger, not proof of
all-archive discovery or independent verification. Untracked counts display as
unknown. During a long SeqOut skill invocation, a small telemetry sidecar also
reports live search pages, unique search hits and project records written. These
active-export counts are **not yet committed to the ledger**, are not added to
its totals (which could double-count IDs), and do not certify complete metadata.
Heartbeat polling reads cached counters and the tiny sidecar, not entire exports.

Once enough progress has been observed, estimates use the current phase's
processing rate. Cataloguing ETA applies to the **known backlog** and is provisional
while discovery is incomplete; verification ETA applies only to verification.
Until then, the estimate says estimating/unavailable. No whole-workflow finish time
is promised while future searches, source failures and report work are unknown.

The standalone `python -m agents.verifier` command supports the same
`--progress-interval` and `--quiet-progress` options. Python callers can opt in with
`Sucher(config_model, progress=True, progress_interval=30)`. Existing running
processes must finish or be restarted to load this instrumentation; their results
are not modified just to display progress.

### Research skills

- `ena_database` (documented ENA APIs through `web_fetch`)
- `geo_database`
- `literature_search_arxiv`
- `literature_search_biorxiv`
- `literature_search_europepmc`
- `ncbi_sequence_fetch`
- `ngdc_omix_database`
- `pubmed_database`
- `riboseq-rdp-database`
- `seqout-database`

Skills are copied from the original project, including references, shared HTTP
client, and attribution notices. Instructions load progressively rather than
putting all references into every model request. The runtime exposes metadata
entrypoints, not every bundled downloader. Raw read/PDF downloads, restricted
access, arbitrary shell commands and arbitrary code execution are disabled.

Run `uv sync` after updating. RDP metadata queries use a standard-library HTTP
client directly against `https://rdp.ucc.ie/api/samples` and
`https://rdp.ucc.ie/api/samples/fields/`; no `RDP-Tools` executable or
`RiboSeq-DP-Tools` installation is required. Each samples call discovers live
fields: use `ScientificName` for organism filters, not `ORGANISM` (rejected with
a hint, never silently aliased). The CLI remains `fields` /
`samples --query FIELD=VALUE`; the HTTP request uses the field directly (for example,
`?TISSUE=Heart`), not `?query=TISSUE=Heart`, which prior live probes found ignored
the filter. Returned rows must pass exact scalar filter validation, including
presence of the filter column; this is not biological-match verification.
With `--output`, raw sample bytes, a `.fields.json` discovery body and a
`.provenance.json` completion/validation/error/limit record are saved, including
available bodies on failure; `fields` saves its raw body and provenance. Without
`--output`, the raw main response body goes to stdout. Coverage remains
`unknown` and `pagination_verified` is always false, even for short or empty
results: no pagination or total-count contract has been verified. See
`src/skills/riboseq-rdp-database/SKILL.md` for options and artifact semantics.
This metadata client does not enable raw data downloads in the app.
NCBI clients optionally use `NCBI_API_KEY`, `USER_EMAIL` and `NCBI_TOOL` from
your `.env`/environment. For GEO, the launcher supplies `USER_EMAIL` as `--email`
when configured and no explicit email was given; it is not put into the system prompt.

### Web search

Web search uses **DuckDuckGo** by default without a key. For **Brave Search**,
set `BRAVE_SEARCH_API_KEY` in your `.env` or environment. Brave usage is billed
under your search plan. Search-provider blocks and HTTP errors are returned to
the agent as errors, not reported as zero results. Provider availability is not
guaranteed. Web fetch only accepts public HTTPS URLs, validates redirects and
DNS destinations, and caps response size. Environment proxies are intentionally
ignored by the web tools; direct HTTPS connectivity is required. Bundled skill
clients may follow their upstream proxy/network behavior.

Searches send query terms and public identifiers to external repositories/search
providers; source excerpts and tool results are sent to your configured OpenCode
model. Avoid including private sample metadata or secrets in research prompts.

### Evidence and execution limits

Each run stores tool logs, source responses, script outputs and final
`response.md` under a unique `results/sucher_*/` directory, printed on stderr.
Cached data can be read with field projection, filtering and pagination. General
discovery stages all search pages before enrichment. By default, every discovered
SeqOut accession and linked project is collected, even if the final report only
ranks a subset.

There are no model-step/tool-call budgets, no default whole-run or per-skill
deadline, and no worker-imposed file-size, memory, or CPU ceiling. Cached JSONL
and CSV parsing is incremental, without the former 32 MiB parsing limit. JSON
objects still require memory for one decoded object; whole JSON documents use
standard JSON loading. Model previews remain paginated/bounded, which does not
truncate cached skill exports. Web fetch retains its separate request/body safety
limits and source clients retain request timeouts, retries, rate pacing and
API-required page sizes. These are not assertions of complete retrieval.

SeqOut `--max-pages` is rejected unless you explicitly opt into a partial search:

```sh
uv run gsm --allow-partial-search --prompt "Give me a small preview of human RNA-seq datasets"
```

Without that opt-in, an early model answer is treated as a draft whenever known
SeqOut queries or accessions are incomplete. `complete_collection` retries each
incomplete query without page caps, then attempts all pending accessions,
including new linked projects. A persistent failure is not retried indefinitely
within one completion pass: its IDs and errors stay visible as partial coverage.
The agent is instructed to read the new evidence before returning a revised report. This does
not force a large final table; full raw collection and report length are separate.

For explicit deadlines, use either or both flags (seconds):

```sh
uv run gsm --skill-timeout 600 --timeout 7200 --prompt ./input.txt
```

Cancellation or a configured deadline terminates the worker process group and
preserves partial evidence. The direct RDP metadata client has no default
deadline (`--timeout` defaults to `None`); positive seconds opt in. Network,
protocol and validation errors return nonzero (124 for timeout) while preserving
available raw response bodies. Broad searches can now take a long time and use
substantial disk, RAM, network traffic, API allowances and model charges; narrow criteria only
when justified by the task, or cancel explicitly when necessary.

### Execution status versus coverage

- `execution_status: report_returned` means an answer was produced—not exhaustive
  research. Other execution states include running, failed, timed_out and cancelled.
- `coverage_status` is complete, partial, limited or untracked. Discovery and
  enrichment have separate statuses/counts in `coverage`.
- `collection_complete` is true only for complete collection within the recorded
  `coverage_scope: observed_seqout_queries`. It does not certify every repository,
  publication link, biological match, or independent verification.
- `coverage.json` stores query completion, all observed/requested IDs, pending and
  failed IDs, unavailable sections and historical evidence/errors. Missing final
  export summaries and failed processes never count as completed collection.
- Successful non-SeqOut clients are not automatically certified exhaustive. Their
  current pagination/default-subset limitations are listed in
  `src/skills/COVERAGE_AUDIT.md`.

Scripts run in dedicated working directories with sanitized environments and
Python write auditing; model credentials are not passed to them. Only reviewed
metadata clients can execute. This is **not an OS sandbox**: native dependencies
remain trusted; RDP metadata no longer launches an external executable. Use a
container/egress policy for stronger isolation. Web DNS checks are not a hard
boundary against DNS rebinding.

## Independent source-verifier subagent

After Sucher finishes extraction and its collection-completion attempts, the
pipeline automatically runs `src/agents/verifier/verifier.py` before returning the
report. This adapts the original `verifier-source` policy, but **checks every
recorded dataset rather than taking a capped spot-check**.

The target inventory includes all recorded discovered, requested, linked, pending
and failed dataset accessions, plus dataset IDs in report rows. The append-only
`discovered-datasets.jsonl` manifest also captures explicit dataset discoveries
from repository skills and official web/API results outside SeqOut. It is not
limited to the ranked report shortlist. Each target gets fresh official-source evidence
and a separate model conversation, not Sucher's discovery history:

- GEO (GSE/GDS): paginated NCBI ESearch/ESummary metadata with exact-accession confirmation; searches with more than 100 hits are not silently truncated.
- SRA/ENA/DRA study and supported BioProject IDs: ENA official study/project XML.
- ArrayExpress/BioStudies: official BioStudies record JSON, including the root `accno` identity field.
- CRA/HRA/PRJCA/OMIX: public NGDC metadata; no login/CAPTCHA/access-control bypass.

Unsupported IDs, unavailable/gated records, truncated evidence and unresolved
identities remain failed or unverified. Only the exact source identity and
supported report claims can pass. Cohort rows are checked independently, including
tissue, cell line, sample condition/category and development stage. Supported or
contradicted claims require exact source quotes; invented quotes and missing
claim checks are rejected. Malformed or unstructured report claims remain visible
as parsing limitations rather than silently becoming identity-only passes.
Publication linkage cannot be inferred merely from a
related topic or a missing citation field. A dataset without report claims is
checked for official record identity, not all of its cached sample metadata.
Identity-only outcomes are counted separately from report-claim verified outcomes.
Report accessions are processed first, then the remaining recorded inventory. Own
ENA study/BioProject identifiers are compared against co-reported IDs within the
same authority; conflicting aliases produce a mismatch without model approval.
This does not prove that arbitrary related accessions identify the same study.

The subagent has no discovery, shell, editing or delegation tools. It does not
rerun extraction or silently apply suggested corrections. Original extracted data
and report rows are preserved; disagreements and needed corrections are recorded
for review. A report returned with partial verification is **not** a verified
report. Both the CLI and the delivered `response.md` warn about partial collection
or verification; the unchanged extraction is kept separately for traceability.
The warning takes precedence over any extraction claim that all rows were verified.
A separate model context reduces discovery context bias; it is not a guarantee of
scientific correctness. Compound claims require evidence for every material part.
Study-level presence of both assays, or `OTHER` library strategy alone, does not
establish matched Ribo-seq/RNA-seq biological samples. The verifier still relies on
its fetched source evidence and does not perform a full sample-pairing/QC audit.

### Verification configuration and cost

By default, the verifier uses the configured extraction model with a separate
session. To select a different model available through the **same API provider**,
set the optional variable:

```dotenv
VERIFIER_MODEL=your-provider-supported-verifier-model
```

This does not route requests to another provider or create new credentials.
Every resolvable target may cause a model request, and some official lookups need
multiple requests. Verifying tens of thousands of datasets can take a long time
and consume substantial API allowances/cost. There is no 3-lookup/5-claim cap or
new default whole-run deadline. Per-request timeouts, source rate pacing and
existing web response safeguards still apply. Unsupported or incomplete sources
never become passes just to finish the run.

### Verification artifacts and status

Under the existing `results/sucher_*/` workspace:

- `extraction-report.md`: Sucher's pre-verification report.
- `verification/targets.json`: full assigned inventory and report claims.
- `verification/results.jsonl`: one outcome per attempted dataset, source URL,
  cached evidence path, checks, exact quotes and correction suggestions.
- `verification/summary.json`: total, attempted, checked/unchecked, verified,
  partial, mismatched, unverified, failed and pending counts, plus lookup/model
  counts. Checked includes examined-but-unverified source responses; verified is
  a separate count. `identity_only_verified` and `report_claims_verified` distinguish
  record identity from fully supported report claims (accession outcomes, not
  deduplicated report rows). `all_processed` does not mean `all_verified`.
- `verification/report.md`: per-accession findings, errors, corrections, pending targets and limitations.
- `verification/selection-audit.jsonl`: every known accession, reported/not-reported
  status, source outcome and evidence paths. Eligibility remains `not_assessed`:
  omission from the report is not an exclusion decision, and inclusion does not
  establish sample matching. There is no eleven-dataset limit; eleven is the
  default number of report columns.
- `verification/evidence/`: cached official responses and lookup logs.
- `status.json`: `execution_status: verifying` during the phase, live
  `source_verification` counters and `source_verification_complete`. The existing
  collection coverage and biological-verification scope are not overwritten.

Only all-positive target/claim outcomes produce a passed source-verification
summary. Source/model errors are recorded rather than called negative results.
Fatal authentication errors or cancellation stop the phase with remaining targets
unchecked. Provider HTTP 429 stops after the first failing target, returns an
`interrupted` summary and preserves the remaining targets as pending. The verifier
disables hidden SDK retries for these model requests; it does not wait indefinitely
or spend the rest of the run repeating exhausted-allowance requests. Model excerpt
clipping is explicitly partial and cannot produce a positive verification outcome.

Earlier results and counts are retained. Existing verification artifacts are never
overwritten. Explicit retries create a new `verification_retries/<id>/` attempt,
validate the saved task/report/inventory and evidence snapshots, and reuse only
unchanged supported verified checks with available proof. Legacy report-claim
successes without relationship evidence are rechecked conservatively. Reused
checks are labeled and are not fresh source lookups; all nonverified targets and
previously pending targets are attempted again.

### Verify a previously completed extraction

An already-running Python process will not load this new stage automatically.
Once its extraction/report has finished, you can invoke the verifier separately
without collecting the data again:

```sh
uv run python -m agents.verifier --workspace results/sucher_YOUR_RUN
```

Optionally pass `--task "original research criteria"`. The command refuses a
workspace still marked running/verifying, requires a saved extraction report,
and preserves the extraction data. Do not run competing writers in one workspace.

To recover from an existing partial/interrupted verification after resolving the
provider allowance or source issue:

```sh
uv run python -m agents.verifier --workspace results/sucher_YOUR_RUN --retry-from verification
```

`--retry-from` is a workspace-relative verification directory (for another retry,
use the previous `verification_retries/<id>` path). The task defaults to the saved
original criteria; an explicit different task or changed report/inventory is
rejected rather than silently reusing incompatible checks. A retry preserves the
old `response.md`, extraction and verification artifacts, updates `status.json`
with the latest attempt, and writes a warning-bearing `reviewed-report.md` inside
the new attempt directory. Live retries contact repositories and the configured
model and can incur API usage; they are not an offline repair of scientific claims.

Deterministic artifact validators and `.xlsx` export remain unimplemented.
Other local files mentioned within a prompt are not automatically read; pass the
intended input as the prompt file.

## Usage

Run the command from the project directory using uv:

```sh
uv run gsm --prompt "Find human ribosome profiling datasets on hiPSC"
```


You can also pass an existing file path to use its UTF-8 contents as the prompt:

```sh
uv run gsm --prompt ./input.txt
```

Arguments that do not point to an existing file are passed as literal prompts.

To make `gsm` available outside the project, install it as a uv tool:

```sh
uv tool install .
gsm --prompt "Hello world"
```

If your shell cannot find `gsm`, run `uv tool update-shell` and restart your shell.

For usage information:

```sh
uv run gsm --help
```
