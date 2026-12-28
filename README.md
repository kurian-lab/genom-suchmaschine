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

Run `uv sync` after updating. RDP metadata queries additionally require the
`RDP-Tools` executable from `RiboSeq-DP-Tools` on `PATH`. If unavailable, install
it in a separate environment and expose its executable. It is not a project
dependency because its upstream package pins a large, older dependency stack.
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
preserves partial evidence. The RDP wrapper also no longer has a hidden default
120-second deadline. Broad searches can now take a long time and use substantial
disk, RAM, network traffic, API allowances and model charges; narrow criteria only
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
and external `RDP-Tools` are trusted. Use a container/egress policy for stronger
isolation. Web DNS checks are not a hard boundary against DNS rebinding.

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

- GEO (GSE/GDS): exact-accession NCBI ESearch/ESummary metadata.
- SRA/ENA/DRA study and supported BioProject IDs: ENA official study/project XML.
- ArrayExpress/BioStudies: official BioStudies record JSON.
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

The subagent has no discovery, shell, editing or delegation tools. It does not
rerun extraction or silently apply suggested corrections. Original extracted data
and report rows are preserved; disagreements and needed corrections are recorded
for review. A report returned with partial verification is **not** a verified
report, and the CLI prints a warning. A separate model context reduces discovery
context bias; it is not a guarantee of scientific correctness.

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
  a separate count. `all_processed` does not mean `all_verified`.
- `verification/report.md`: concise source-check report and limitations.
- `verification/evidence/`: cached official responses and lookup logs.
- `status.json`: `execution_status: verifying` during the phase, live
  `source_verification` counters and `source_verification_complete`. The existing
  collection coverage and biological-verification scope are not overwritten.

Only all-positive target/claim outcomes produce a passed source-verification
summary. Source/model errors are recorded rather than called negative results.
Fatal authentication errors or cancellation stop the phase with remaining targets
unchecked. Earlier results and counts are retained. The verifier refuses to
overwrite existing verification artifacts; automatic resume/reverification is not
implemented yet.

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
