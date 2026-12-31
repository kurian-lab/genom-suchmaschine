# Genom Suchmaschine

## LLM provider configuration

Install dependencies with `uv sync`, then create a private `.env` using one of
the snippets below. The command searches for `.env` in the current directory and
its parents. Existing environment variables take precedence. Keep `.env` private;
it is ignored by Git.

Set `LLM_PROVIDER=opencode` or `LLM_PROVIDER=openai` (`codex` is an alias for
`openai`). If `LLM_PROVIDER` is absent:

- OpenAI is inferred only when at least one of `OPENAI_MODEL`,
  `OPENAI_CODEX_HOME` or `OPENAI_CODEX_BIN` is nonempty.
- Otherwise, OpenCode remains the default. `OPENAI_API_KEY` does not select or
  authenticate the OpenAI provider.
- If both providers are configured, ambiguous configuration fails: explicitly set
  `LLM_PROVIDER` to choose one rather than relying on inference.

`get_config_llm()` in `src/config.py` returns the `LLMConfig` union:
`OpenCodeConfig` or `CodexConfig`. OpenCode retains its `client()` /
`async_client()` methods for its OpenAI-compatible API; the Codex configuration
uses the SDK adapter described below. Running the CLI sends the supplied prompt
and workflow evidence to the selected provider and prints Sucher's response.

### OpenCode configuration

```dotenv
LLM_PROVIDER=opencode
OPENCODE_API_KEY=your-own-key
OPENCODE_PLAN=console
# Optional overrides:
# OPENCODE_MODEL=your-plan-supported-model
# OPENCODE_BASE_URL=your-plan-endpoint
# OPENCODE_SESSION_ID=your-session-id
```

Set `OPENCODE_API_KEY` in `.env` to your own key. Use `OPENCODE_PLAN=console`
(the default) or `OPENCODE_PLAN=go` for a Go subscription. Model and endpoint
defaults match the selected plan; override them with `OPENCODE_MODEL` and
`OPENCODE_BASE_URL` if needed. `OPENCODE_SESSION_ID` is optional. API usage may
incur charges under your plan.

### OpenAI / ChatGPT configuration

The OpenAI provider uses the official **`openai-codex==0.180.0` Python SDK over
Codex app-server**, not ACP or the API-key-based OpenAI API. It uses an existing
ChatGPT sign-in, forces `chatgpt` authentication and validates the signed-in
account. There is **no paid API fallback**, and `OPENAI_API_KEY` is not used.
A ChatGPT Plus user can sign in with their ChatGPT account.

```dotenv
LLM_PROVIDER=openai
# Optional: codex-default is the default sentinel, not a literal model ID.
# OPENAI_MODEL=codex-default
# Optional: separate Codex credentials/configuration location.
# OPENAI_CODEX_HOME=/absolute/path/to/dedicated-codex-home
# Optional: compatible Codex runtime executable.
# OPENAI_CODEX_BIN=/absolute/path/to/codex
```

The default `OPENAI_MODEL=codex-default` sentinel leaves model selection to the
SDK's configured default. An explicit `OPENAI_MODEL` must be available to the
signed-in account; an unavailable model is rejected rather than silently replaced.
A model name available in the ChatGPT UI or the OpenAI API is not necessarily
available through Codex. After signing in, inspect the account's advertised model
IDs without sending a prompt or making an inference request:

```sh
uv run gsm-codex-models
# Optional: include catalog entries marked hidden.
uv run gsm-codex-models --include-hidden
```

The catalog is informational, not a guarantee of inference access. Its catalog
default may also differ from the model selected in your saved Codex configuration.
If a turn fails, the CLI preserves the original provider error message, error
information, additional details and unknown fields, including errors labelled
`other` or unrecognized categories. Credentials are redacted; the remaining
payload is printed as JSON and retained in the run's `status.json` reason or
verification error artifacts. JSON escaping prevents terminal control sequences
from being executed. Error text is not truncated or replaced by a guessed
category. Known categories can still add troubleshooting guidance and control
stop behavior. Local structured-output validation failures also retain the
redacted selected response, validation stage, turn/item identifiers and applicable
call index or schema errors. The last explicit final-answer message takes
precedence over later phase-less messages, matching the official SDK. Invalid
outputs still execute no tools; there is no automatic repair or model retry.
Protect these artifacts: error messages may include source or request content
even after credential redaction. Model-unavailable, invalid
request/schema and policy failures stop further decisions; no model is silently
substituted. To remove an explicit model override, set `OPENAI_MODEL=codex-default`.
`OPENAI_CODEX_HOME` optionally separates credentials and configuration from the
usual Codex location. `OPENAI_CODEX_BIN` optionally selects a compatible runtime;
otherwise the pinned runtime is selected automatically. The SDK runs Codex as a
local subprocess using an installed runtime; no Node adapter is needed.

If sign-in is needed, use the project's login command with the same environment
(and `OPENAI_CODEX_HOME`, if set) as the research command:

```sh
uv run gsm-codex-login
# Optional device-code flow and timeout in seconds:
uv run gsm-codex-login --device-code --timeout 300
```

The login command accepts optional `--device-code` and `--timeout 300` arguments
and signs in with a ChatGPT account, not an API key. The research command is
unchanged:

```sh
uv run gsm --prompt "Find human ribosome profiling datasets on hiPSC"
```

ChatGPT Plus has plan limits and may use purchased ChatGPT credits; this is not
unlimited or guaranteed-free usage. Token accounting and configured API-price
estimates are not a Plus bill or a measure of remaining plan allowance (see Model
usage and optional budgets below).

### Why the Codex SDK, not ACP?

| Interface | Role in this project |
|---|---|
| [Official Codex SDK](https://learn.chatgpt.com/docs/codex-sdk) | Pinned Python integration with Codex through its local app-server subprocess and ChatGPT authentication. |
| [Agent Client Protocol (ACP)](https://agentclientprotocol.com/overview/introduction) | A client/agent interoperability protocol; not the transport used by this provider. |
| [Codex app-server, runtime v0.180.0](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/app-server/README.md) | Versioned runtime protocol, isolation and authentication reference. |

The adapter preserves Sucher's **host-managed tool loop**: structured-output
decisions request host tools or return a final answer. Each host decision uses
one fresh, ephemeral, isolated Codex thread. The response must confirm isolation;
if it does not, the adapter fails closed. No Codex-native tools, MCP tools or
shell are exposed to the model. System instructions are supplied separately from
the serialized, untrusted conversation and tool results.

Codex decisions use an object-root envelope, `{"decision": ...}`, with separate
final-answer and tool-call schema branches. Every call contains a tool name and
schema-constrained **argument object**, never an `arguments_json` string. This
removes the extra JSON decoding step that could fail when a model put trailing
text or tool-protocol markers inside an otherwise valid outer response.
Optional argument fields are nullable on the wire and omitted before dispatch
when null. Open maps such as URL query parameters and arbitrary row-result maps
use strict `entries` objects and are decoded back into ordinary dictionaries.
The adapter validates the entire batch before returning any calls, then serializes
arguments once for the existing host runtime, whose validation and execution
controls remain in force. Legacy JSON-in-a-string decisions are rejected, not
trimmed or partially executed. These wire-format changes do not require any
`.env`, prompt, or OpenCode configuration changes.

The SDK's stable high-level interface does not expose custom tool callbacks.
The adapter therefore uses the experimental low-level `isolatedDynamicTools`
capability for containment, rather than handing execution of Sucher's tools to
Codex. This version-sensitive boundary is why the SDK/runtime is pinned.

Existing workflow privacy rules still apply: prompts, source evidence and tool
results go to the chosen provider, and Codex also keeps local authentication
state. Ephemeral threads are **not a promise of zero logs or retention**; protect
local credentials and artifacts and review provider policies. The app-server is
intended for local/open-source integration. Hosted or commercial deployments
require approved authentication as described in the official documentation;
check those requirements before deployment rather than assuming this local
sign-in setup authorizes every use.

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
Attached-table workflows instead use the slim `src/agents/sucher/BATCH.md`
instructions; those instructions do not replace the general discovery schema.

Sucher can now load and execute the ten installed skills in `src/skills/`,
search the web, fetch official source records/APIs, and parse cached evidence.
With OpenCode, the model must support OpenAI-compatible function/tool calling.
With OpenAI, the Codex adapter uses structured-output host decisions as described
above. In both cases, the host executes Sucher's tools and sends results back to
the model until it can produce a final answer.

### Local CSV, TSV and Excel attachments

Attach existing local `.csv`, `.tsv`, `.xlsx` or legacy `.xls` files with
**repeatable `--input` (preferred)** and describe the task in `--prompt`:

```sh
uv run gsm --input ./samples.csv --input ./annotations.xlsx \
  --input-batch-size 25 \
  --prompt "Review every supplied row, preserve original values, and record evidence-backed results or explicit unresolved reasons."
```

For the supplied matched-sample table, run this from the project directory:

```sh
uv run gsm \
  --input ./riboseq_rnaseq_matched_samples_development_stage_unified.completed_FINAL.csv \
  --input-batch-size 25 \
  --prompt "Review every row for source-supported matched Ribo-seq/RNA-seq biological samples, sample/run mappings, development stage, and RNA-seq FASTQ URLs. Use official metadata without downloading raw reads. Preserve all original columns and rows; add findings and cached evidence references. Mark missing, ambiguous, conflicting, or unchecked claims unresolved rather than guessing. Do not equate processing completion with scientific verification."
```

A single prompt can also explicitly name an existing local file; no separate
attachment step is required:

```sh
uv run gsm --prompt "Review every row in ./riboseq_rnaseq_matched_samples_development_stage_unified.completed_FINAL.csv for source-supported matched Ribo-seq/RNA-seq biological samples, sample/run mappings, development stage, and RNA-seq FASTQ URLs. Use official metadata without downloading raw reads. Preserve all original columns and rows; add findings and cached evidence references. Mark missing, ambiguous, conflicting, or unchecked claims unresolved rather than guessing. Do not equate processing completion with scientific verification."
```

Prompt autodetection applies **only when no explicit inputs have been selected**.
It attaches explicitly named, existing supported local tables in first-mention
order, not arbitrary local files. Relative paths resolve from the current working
directory, or from the containing directory of a UTF-8 prompt file passed to
`--prompt`. Quote or backtick paths containing spaces within the prompt. There is
no globbing, directory scan, URL download or symlink traversal; missing or
unsupported names are not attached. Explicit `--input` paths instead receive CLI
existence/readability checks, and staging rejects unsupported formats and symlink
paths. Repeat `--input` for every intended attachment rather than mixing it with
implicit names; repeated identical absolute source paths are deduplicated by the CLI.

Passing a table path directly as `--prompt ./samples.csv` attaches it and uses a
generic structure/data-quality inspection request, not the table bytes as prompt
instructions. For a specific transformation or scientific review, use `--input`
with an explicit task. Other existing prompt-file paths are read as UTF-8 text.

#### All rows, sheets and batches

`--input-batch-size` is a positive integer, default **25 rows per automatic batch,
not a total-row limit**. Staging retains every parsed data row across all supplied
files and all Excel worksheets, in source order. Batches do not cross sheets;
empty sheets remain in the manifest. Each batch gets a separate model conversation
with the original task and its active rows. The host preloads bounded pages and
then aggregates batch reports for one final source-verifier pass. A short report,
page size or batch size does not authorize a shortlist or skipped input rows.
Blank data records and duplicate rows are retained. The model must submit an
outcome for each stable row ID; prose alone is not a submission. Submit outcomes
incrementally, a few rows at a time, with concise findings/reasons and evidence
paths rather than repeated source dumps or original values. Keep batch reports
concise without omitting rows, material uncertainty or source evidence.

For input batches only, deterministic context compaction can run between complete
turns once serialized conversation JSON exceeds **60,000 characters** and new
accepted row outcomes have durable checkpoints. It retains the full initial
prefix (task, initial row deliveries and guards), the three most recent complete
turns and later system/developer guards, plus mechanical checkpoint/pending-row
state and evidence/error references. No model summarizes the history. Before
removing older messages from the live context, the full history is saved under
`context-checkpoints/` with SHA-256 integrity links; source artifacts are not
shortened or replaced. Compaction is skipped if its safety checks fail or it
would not reduce size. The threshold is **not a hard context-size/token bound**,
and these audit checkpoints do not enable automatic resume. Recover older facts
from saved evidence/history rather than inferring them from row status.

Parsing rules are strict, not automatic data cleaning:

- The first logical CSV/TSV record or Excel row 1 is the header; there is no
  preamble detection. Headers must be nonempty text and unique after stripping
  surrounding whitespace for validation; original header spelling/spacing is
  preserved. Empty or non-text headers and duplicates are rejected. Truly empty
  sheets/files and header-only sheets have no data rows and are recorded as such.
- CSV uses commas, TSV uses tabs, with strict quoted-record parsing. Encoding is
  UTF-8 with optional BOM, or UTF-16 **with BOM**; there is no encoding/delimiter
  guessing or legacy-codepage fallback. CSV/TSV values remain strings. Logical
  record numbers, not physical line numbers inside quoted multiline fields,
  identify source rows. Nonblank records must match header width; physically
  blank records are retained as empty-string cells.
- Excel is read in workbook worksheet order using `openpyxl`/`defusedxml` for
  `.xlsx` and `xlrd` for `.xls` (installed by `uv sync`). Missing trailing cells
  become null; nonempty cells beyond the header width are rejected. Dates/times
  become ISO strings, durations become strings, and ordinary numbers, booleans
  and nulls retain their JSON types; unsupported/non-finite values are rejected.
- `.xlsx` formula text is preserved, not evaluated; cached formula results are
  not used. Array/data-table formulas retain typed expressions/metadata. Legacy
  `.xls` exposes cached cell values, **not formula text**; error cells retain
  error text and numeric code. Neither reader executes formulas or macros.
  The original workbook is preserved, but staging is a value/metadata extraction,
  not a formatting-preserving workbook round trip. Malformed input aborts staging
  without publishing a partial manifest.

#### Row results, checkpoints and output layout

The source files are never overwritten. Under the run's unique
`results/sucher_*/` workspace (printed on stderr):

- `inputs/originals/input-NNNNNN.<ext>`: byte copies of the original attachments.
- `inputs/manifest.json`: original names/local source paths, SHA-256 hashes, sizes,
  sheet names/columns, row counts, warnings and ordered batch inventory.
- `inputs/sheets/*.jsonl` and `inputs/batches/batch-NNNNNN.jsonl`: original staged
  values with IDs such as `input-000001:sheet-0001:row-2`, input ID, sheet name
  (`null` for CSV/TSV) and source row number. IDs follow input/sheet order and
  source row position, not cell values; duplicates have distinct IDs. Reordering
  inputs or source rows changes those identities.
- `input-delivery/`: full cached row objects and delivery markers for rows too
  large for a tool preview. Sucher must read the entire cached row in text pages
  before marking it completed, or submit an honest unresolved outcome.
- `inputs/row-submissions/submission-*.jsonl`: durable, append-only transactions
  for validated model submissions and host resolutions, including raw model
  submissions. Only published `.jsonl` checkpoints are committed; leftover
  `.tmp` files are not. A failure after checkpoint publication blocks further
  row writes by that manager to prevent conflicting outcomes.
- `input-row-results.jsonl`: final ordered snapshot of **every** staged row,
  keeping original `values` separate from added `result`, `status`,
  `evidence_files`, `review_origin` and `model_reviewed`. Outcomes are `completed`,
  `unresolved`, `failed`, or `pending` for rows without a recorded outcome.
  Evidence paths must reference existing files inside this workspace; that path
  check does not validate their scientific content.
- `input-batch-reports/batch-NNNNNN.md`: individual batch reports;
  `extraction-report.md`: aggregate before verification; `response.md`: delivered
  report with applicable warnings. Research logs/evidence and `verification/`
  artifacts remain alongside these files. There is no automatic enriched CSV or
  Excel export; ordered machine-readable row results are JSONL.

`status.json` exposes `input_processing`: total/model-submitted/completed/
unresolved/failed/pending rows, batch counts, `all_rows_accounted`,
`all_rows_submitted`, and deferred unread-row counts. A model submission may be
unresolved or failed. After one missing-row correction opportunity per normally
finished batch, the host records remaining omissions as unresolved with
`review_origin: host`, `model_reviewed: false`; these do not count as model
submissions. Merely accounting for every row is not reviewing every row.

**`completed` means model-reported task processing, NOT independent scientific
verification.** Even `input_processing.status: complete` only means all rows were
reported completed. The final verifier is study/project-oriented; it does not
independently audit every attached sample/run pair, URL or row result, and does
not upgrade these row statuses into scientific proof. Shared study IDs, labels,
or attachment assertions alone do not establish matched biological samples.
There is no new deterministic sample-pair verifier.

Interruptions leave accepted checkpoints intact; graceful cleanup attempts to
write row results with unsubmitted/unstarted rows still pending, not reviewed.
A forced kill can leave checkpoints without a final row-result snapshot or
report. **There is no automatic interrupted-job resume or CLI checkpoint-replay
command.** Preserve and inspect the workspace; rerunning `gsm` starts a new
workspace and may repeat work/costs. Completed row-result snapshots are not
silently overwritten. The separate verifier retry command below retries source
verification of a saved extraction; it does not resume input-row processing.

#### Attachment costs and privacy

Local detection, copying and parsing make no model or repository requests.
Research is **not offline**: staged rows and the task are sent to the configured
model as batches, and verification makes additional model/source requests.
Lookups can send identifiers/query terms to external repositories or search
providers. Smaller batches limit rows per conversation, not total work, cost,
context size or scientific uncertainty; large inputs may require many calls,
repeat lookups and substantial time/disk/provider allowances. External calls still
require connectivity, credentials where applicable, and provider availability.

Originals, staged values, raw submissions, evidence and logs persist locally;
they are not anonymized by attachment handling. The manifest includes local
source paths for audit (omitted from `list_inputs` model previews). Do not attach
secrets or sensitive/private sample data unless authorized to share it with the
configured services. Review provider policies and protect the results directory.

### Token efficiency and evidence reuse

Successful, complete `web_fetch` responses are reused within the same run,
including across input batches, for unchanged URL/parameter requests. The model
receives at most a **2,000-character text preview**, not the whole source. Full
saved responses and retrieval provenance remain immutable cache artifacts with
SHA-256 integrity checks. Hashes cover saved redacted/decoded evidence, not
original HTTP wire bytes. Preview clipping is distinct from a partial source;
errors and partial/truncated source responses are saved for audit but not reused
as complete evidence. Missing or changed artifacts invalidate reuse. Direct
`read_result` reads of registered evidence also verify its source/provenance group;
invalidated paths remain rejected even if their bytes are later restored.

- `lookup_evidence` finds literal, case-insensitive accession/source-text matches
  in complete run-cached web evidence. Matches are leads, not identity verdicts.
- `extract_evidence` safely parses complete cached JSON/XML once per artifact and
  format, then applies record-path selection, literal filtering, field projection
  and pagination. It returns whole records within the preview allowance, not
  silently shortened fields. Follow `next_offset`; if no record fits, project
  fewer fields or use `read_result` for the full saved source.
- A narrow read-only RDP `fields`/`samples` cache reuses successful validated
  artifacts across batches, even when only `--output` changes. Query/filter,
  field, limit and other effective settings must remain unchanged. A hit returns
  the **original effective arguments, artifact paths and retrieval provenance**;
  it does not create the newly requested output file. Coverage remains unknown.

This is not a generalized skill cache: Europe PMC skill calls are not cached by
this mechanism, and there is no cross-run cache. Mechanical parsing/projection
and RDP scalar-filter checks are not generalized automatic typed metadata
validation or scientific sample/pair verification. Concise previews/results must
not silently shorten or replace source evidence. Reuse, compact instructions and
context compaction aim to reduce repeated model input; **cost savings have not
been measured and are not guaranteed**.

### Model usage and optional budgets

There is **no token or monetary budget by default**. The `gsm` CLI accepts:

| Option | Value |
|---|---|
| `--max-total-tokens` | Positive integer; shared total-token stop threshold for research and verification. |
| `--max-cost-usd` | Positive finite float; estimated USD stop threshold, requiring both input and output rates at the CLI. |
| `--input-price-per-million` | Nonnegative finite float, USD per million input tokens. |
| `--output-price-per-million` | Nonnegative finite float, USD per million output tokens. |
| `--cached-input-price-per-million` | Optional nonnegative finite float; defaults to the normal input rate. |

Optional token-budget example for the supplied table (starts a new run if you
choose to execute it):

```sh
uv run gsm \
  --input ./riboseq_rnaseq_matched_samples_development_stage_unified.completed_FINAL.csv \
  --input-batch-size 25 \
  --max-total-tokens 1000000 \
  --prompt "Review every supplied row using official metadata. Preserve all original values, submit concise evidence-backed outcomes incrementally, and mark missing, ambiguous or unchecked claims unresolved. Do not equate processing completion with scientific verification."
```

A monetary threshold requires explicitly configuring **both**
`--input-price-per-million` and `--output-price-per-million` along with
`--max-cost-usd`; there is no hardcoded pricing or model-price lookup. Every
reported USD amount is an **estimate from those configured rates, not a provider
bill**. The same rates apply to all models, including a different `VERIFIER_MODEL`;
if they do not represent that model's rates, do not treat its estimate as its
actual cost. Cache-write tokens use the normal input rate; separate provider
cache-write surcharges are not handled. Repository/search charges and other
non-model costs are outside this estimate.

Limits are checked **between host turns, before the next research or verification
model call**, using previously returned usage, without reserving or predicting
the next call. For Codex, they are not checked inside its internal inference;
one SDK turn may involve multiple upstream model requests. An in-flight call
may exceed either threshold; this is **not a hard billing cap**. Missing or
partial core usage under any configured limit stops the next request rather than
assuming zero. Without a limit, incomplete accounting remains
visible but does not itself stop requests. Optional cached-read/cache-write
counters remain unknown when unreported; a different cached-input rate makes the
cost estimate unknown if the cached-read count is unavailable.

The run workspace contains append-only `model-usage.jsonl` request accounting and
`usage.json` totals with per-model/per-phase breakdowns, configured rates, limits
and stop reasons. Counts come from returned response usage (total can be the
exact sum of reported input and output), not token estimates; cached and reasoning
subsets are not added twice. Unknown totals/costs are reported as unknown, not
zero; `known_*` subtotals are only lower bounds when accounting is incomplete.

For Codex, recorded calls count **host-decision SDK turns**, not guaranteed
upstream model request counts. Each fresh thread's returned usage totals are used
once, avoiding cumulative-thread double counting. Tokens are tracked, but
API-price-based USD estimates do not represent ChatGPT Plus billing, remaining
allowance or purchased-credit balances. Codex transport, isolation and cleanup
failures stop further decisions and leave unattempted verification targets pending.
Usage received before a transport failure is preserved, but may be only a lower
bound on the interrupted turn's actual consumption.

Usage records exclude prompt/response bodies and credentials. If a failed or
cancelled call returns no response usage, its tokens/charges are unknown, not
zero; absence from the journal does **not** mean it was unbilled or consumed no
plan allowance.

Accounting storage failures stop further model requests even without a budget.
The affected tracker remains unhealthy: repair storage and explicitly restore a
new tracker from the authoritative journal, rather than retrying the old response's
recording. This is accounting recovery, not automatic input-job resume. Verification
leaves checks interrupted by accounting failure pending, not scientifically failed.

`status.json` and progress snapshots expose `model_usage`, `metadata_cache` and
`context_compactions` counters. These describe observed usage/reuse, not measured
savings or scientific verification. Already-imported Python code in an active
process does not pick up runtime changes automatically. No active run is restarted
automatically; preserve its workspace and decide explicitly whether to start a
new run, which can repeat work and charges.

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
For `gsm`, `--progress-interval` and `--quiet-progress` are mutually exclusive.
Quiet mode alone is valid; the implicit 30-second default is not an explicit setting.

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
processes must finish or be explicitly restarted to load new runtime code; there
is no automatic restart, and their results are not modified just to display progress.
Usage/cache/compaction counters are described under Model usage and optional budgets.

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
providers; source excerpts and tool results are sent to your configured
provider's model. Avoid including private sample metadata or secrets in research
prompts.

### Evidence and execution limits

Each run stores tool logs, source responses, script outputs and final
`response.md` under a unique `results/sucher_*/` directory, printed on stderr.
Cached data can be read with field projection, filtering and pagination. General
discovery stages all search pages before enrichment. By default, every discovered
SeqOut accession and linked project is collected, even if the final report only
ranks a subset.

There are no model-step/tool-call-count caps, no default token/cost budget or
whole-run/per-skill deadline, and no worker-imposed file-size, memory, or CPU ceiling.
Optional token/cost stop thresholds are described above; they do not cap in-flight
charges. Cached JSONL and CSV parsing is incremental, without the former 32 MiB
parsing limit. JSON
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
For attached tables, its study/project inventory and parsed report claims are
not a full audit of `input-row-results.jsonl`: sample/run IDs are not independent
verification targets, and a passed summary does not certify every row, assay
assignment, FASTQ URL or biological pair.

### Verification configuration and cost

By default, the verifier uses the configured extraction model with a separate
session. To select a different model available through the **same provider**
(and available to the signed-in account for OpenAI), set the optional variable:

```dotenv
VERIFIER_MODEL=your-provider-supported-verifier-model
```

This does not route requests to another provider or create new credentials.
Research and verification share the run's usage tracker and optional between-turn
stop thresholds. Configured cost-estimation rates apply to both models, not their
provider bills or ChatGPT plan allowance; there is no automatic per-model pricing
(see Model usage and optional budgets above).
Every resolvable target may cause a host model call, and some official lookups
need multiple calls; a Codex SDK turn is not necessarily one upstream request.
Verifying tens of thousands of datasets can take a long time and consume
substantial provider allowances/cost. There is no 3-lookup/5-claim cap or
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
model and can consume provider allowance or incur charges; they are not an
offline repair of scientific claims.

Standalone deterministic artifact/scientific sample-pair validators and `.xlsx`
**export** remain unimplemented. This is separate from supported CSV/TSV/XLSX/XLS
**input** staging and its structural/row-accounting checks. Explicitly named,
existing local tables can be autodetected within a prompt when no inputs have
already been selected; repeatable `--input` is the preferred, unambiguous method
(see Local CSV, TSV and Excel attachments above). Arbitrary other local files
mentioned in prose are not automatically read.

## Usage

Run the command from the project directory using uv:

```sh
uv run gsm --prompt "Find human ribosome profiling datasets on hiPSC"
```


You can also pass an existing non-table file path to use its UTF-8 contents as the prompt:

```sh
uv run gsm --prompt ./input.txt
```

Arguments that do not point to an existing file are passed as literal prompts;
explicit existing table paths named in that text may still be attached as described
above. A supported table passed directly as `--prompt` is attached for generic
inspection instead of being decoded as prompt text.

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
