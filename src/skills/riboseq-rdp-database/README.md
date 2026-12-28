# riboseq-rdp skill

AI-agent skill for querying public RiboSeq.Org Data Portal metadata and safely downloading explicitly selected public files.

**Start here:** [`SKILL.md`](SKILL.md). See [`references/sources.md`](references/sources.md) for official documentation.

## Install and validate

```bash
python -m pip install RiboSeq-DP-Tools
RDP-Tools --help
python -m unittest discover -s tests -v
```

## Try it

```python
run_skill("riboseq-rdp-database", "scripts/rdp_query.py", ["fields", "--output", "results/fields.txt"])
run_skill("riboseq-rdp-database", "scripts/rdp_query.py", ["samples", "--query", "TISSUE=Lung", "--fields", "TISSUE,CELL_LINE", "--limit", "100", "--output", "results/lung.txt"])
```

### Query limits and completion

- `--timeout` is optional for both `fields` and `samples`. By default the wrapper passes `timeout=None` to the subprocess (no deadline). Specify a positive integer number of seconds to opt in, for example `--timeout 7200`; there is no arbitrary upper bound.
- `samples --limit` still defaults to 100, the upstream single-query row cap. Select and report an explicit limit (currently accepted: 1–1000000). This is not a total count, and no undocumented pagination is attempted. Coverage remains **unknown**, including when the CLI succeeds; do not describe a capped query as exhaustive.
- Available stdout is preserved verbatim on success, nonzero exit, or timeout. With `--output`, the output and `.provenance.json` are saved even on failure; stdout may be partial or empty. Provenance includes `completed`, `returncode`, `timed_out`, `timeout_seconds`, `query_limit`, and `coverage`. `completed: false` is not a valid completed result; `completed: true` indicates successful CLI exit only, not full coverage. Failures still return a nonzero status (124 for timeout).
- The Python worker no longer imposes file-size, address-space, or CPU resource caps. Python write auditing remains enabled, but is not an OS sandbox; limits imposed by the runtime or environment are separate.

Public-only access, portal-provided links, host allowlisting, approval requirements, and existing source request-rate rules remain unchanged.

For files, obtain actual download URLs from the portal using **GENERATE LINKS**, enter them in a two-column CSV (`url,filename`), then run `scripts/rdp_download.py` first in preview mode and, with approval, with `--download`.

The scripts have not been tested against the live UCC site in this environment (HTTP 403); tests only validate local safety and argument formatting. Do not treat examples as confirmed live query results.
