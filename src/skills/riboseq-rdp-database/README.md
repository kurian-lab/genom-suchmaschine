# riboseq-rdp skill

AI-agent skill for querying public RiboSeq.Org Data Portal metadata directly over HTTP using the Python standard library. The separate bundled downloader is unchanged; raw downloads remain disabled in the app.

**Start here:** [`SKILL.md`](SKILL.md). See [`references/sources.md`](references/sources.md) for official documentation.

## Setup and validation

Python 3.10+; metadata queries need no third-party package, `RDP-Tools`
executable or `RiboSeq-DP-Tools` installation. The direct HTTP client replaces
that subprocess dependency. Bundled offline tests can be run from this skill directory:

```bash
python -m unittest discover -s tests -v
```

## Try it

```python
run_skill("riboseq-rdp-database", "scripts/rdp_query.py", ["fields", "--output", "results/fields.json"])
run_skill("riboseq-rdp-database", "scripts/rdp_query.py", ["samples", "--query", "TISSUE=Heart", "--fields", "Run,ScientificName", "--limit", "100", "--output", "results/heart.json"])
run_skill("riboseq-rdp-database", "scripts/rdp_query.py", ["samples", "--query", "ScientificName=Homo sapiens", "--output", "results/human.json"])
```

### Direct filters, limits and completion

- The CLI stays `fields` / `samples --query FIELD=VALUE [--fields A,B] [--limit N]`, with `--timeout`, `--output` and `--force` supported by both commands. `--force` permits output replacement.
- `fields` reads `https://rdp.ucc.ie/api/samples/fields/`, a JSON list of strings. Every samples call fetches live fields and rejects unknown query/selected fields. Use `ScientificName`, not `ORGANISM`; the latter is rejected with a hint, never silently aliased.
- Samples use `https://rdp.ucc.ie/api/samples` with direct parameters such as `?TISSUE=Heart`, not `?query=TISSUE=Heart`. Prior live probes found the latter ignored the filter; direct Heart filtering worked and an impossible direct tissue value returned `[]`.
- Default selected fields are `Run,SRAStudy,BioProject,TISSUE,CELL_LINE,ScientificName`. The filter column is included in effective fields even if omitted; the Heart example therefore also requests `TISSUE`. Every returned row must contain an exactly matching scalar filter value. Missing, contradictory or non-scalar values fail validation; this check does not establish biological relevance.
- `--timeout` defaults to `None` (no deadline). Specify positive seconds to opt in, for example `--timeout 7200`; there is no arbitrary upper bound.
- `samples --limit` defaults to 100 (accepted: 1–1000000). This is a query cap, not a total count. Coverage is always **unknown**, `pagination_verified` is false: there is no verified pagination/total contract, even for short or empty results.
- With `--output results/heart.json`, save the sample response's exact raw bytes there, the field-discovery raw body in `results/heart.json.fields.json`, and completion/filter-validation/error/limit/coverage information in `results/heart.json.provenance.json`. `fields --output` saves its raw body and provenance only. Without `--output`, the raw main response body goes to stdout.
- Network, protocol and validation errors return nonzero (124 for timeout), preserving available raw bodies even when validation fails. Failed artifacts are evidence, not completed sample results. `completed: true` means successful retrieval and applicable validation only, not exhaustive collection or biological matching.
- The Python worker no longer imposes file-size, address-space, or CPU resource caps. Python write auditing remains enabled, but is not an OS sandbox; limits imposed by the runtime or environment are separate.

Public-only access, portal-provided links, host allowlisting, approval requirements, and existing source request-rate rules remain unchanged.

The following is a separate standalone downloader workflow, not enabled by the app's metadata interface. For files, obtain actual download URLs from the portal using **GENERATE LINKS**, enter them in a two-column CSV (`url,filename`), then run `scripts/rdp_download.py` first in preview mode and, with approval, with `--download`.

The direct client passed small live checks: a three-row Heart query, an empty nonexistent-tissue control, and rejection of `ORGANISM` with a `ScientificName` hint. These checks do not verify pagination, total counts, biological matching or downloader behavior. The client uses urllib's standard headers and permits only the same-origin `/api/samples` → `/api/samples/` canonical redirect with an unchanged query string; other redirects are rejected.
