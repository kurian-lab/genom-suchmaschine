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
without a requested format defaults to the seven-column Markdown report.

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
discovery stages search pages before shortlisting and batched enrichment.

There is no model-step limit and no total or per-response tool-call count limit.
The agent continues until the model returns a final answer, the run is cancelled,
or an error/timeout interrupts it. Tool calls run sequentially. Existing safeguards
remain: 15 minutes per agent run, 120 seconds per script, 32 MiB per output file
and a bounded model preview. Model steps and tool calls are counted in
`status.json` for observability, not enforcement. There is no forced finalization
based on counts. If the overall time limit is reached, the command reports an
error and records partial status; cached evidence remains available even when
no final report was produced. A script runs in
its own working directory with a sanitized environment; model credentials are
not passed to it. Only reviewed bundled metadata scripts can be executed. Python
write auditing and Linux resource limits provide defense in depth, **not an OS
sandbox**; native dependencies and external `RDP-Tools` are trusted. Use a
container/egress policy for stronger isolation. Web DNS checks also are not a
hard network boundary against DNS rebinding.

Independent verifier agents, deterministic artifact validators, and `.xlsx`
export are still not connected. Sucher checks sources directly and must disclose
unchecked claims or incomplete coverage. Other local files mentioned within a
prompt are not automatically read; pass the intended input as the prompt file.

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
