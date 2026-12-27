---
name: ncbi_sequence_fetch
description: >
  Retrieve protein and nucleotide sequences from NCBI databases using
  E-utilities. Supports direct accession lookup, CDS translation, gene+organism
  search, locus lookup, PubMed-linked sequences, patent protein extraction, and
  organism+length fallback search. Use when you need to fetch biological
  sequences by accession, gene name, locus tag, PubMed ID, or patent number.
---

## Installed tool interface

Use `run_skill("ncbi_sequence_fetch", "scripts/ncbi_fetch.py", ["--help"])` for bundled Python scripts and `read_skill("ncbi_sequence_fetch", "references/skill-guide.md")` for bundled references. Paths are relative to this skill directory; script working directory is the project root. All generated files must be under `results/`; installed resources are read-only. The launcher uses prepared dependencies, not `uv` auto-installation. See `src/skills/README.md` and `src/skills/CLI_REFERENCE.md` for runtime caveats and exact options.

# NCBI Sequence Fetch

Use for protein/nucleotide retrieval by accession, gene+organism, locus, PMID or patent; CDS translation.

## Documented commands

`-o`/`--output FILE` saves JSON (else stdout + summary):

```python
run_skill("ncbi_sequence_fetch", "scripts/ncbi_fetch.py", ["fetch-protein", "XP_022033624", "NP_001234567", "-o", "results/p.json"])
run_skill("ncbi_sequence_fetch", "scripts/ncbi_fetch.py", ["search", "WRR4B[Gene Name] AND Arabidopsis[Organism]", "--database", "protein", "--retmax", "5", "--fetch-sequences", "-o", "results/s.json"])
```

Other subcommands: `fetch-nucleotide ACCESSION`, `cds-translate ACCESSION --target-length N`, `elink ID --dbfrom DB --db DB --fetch-sequences`, `gene-protein GENE --organism O --target-length N`, `locus-protein LOCUS --organism O`, `pubmed-proteins PMID --identifier NAME`, `patent-search --patent-number N` or `--keywords ... --organism O`, `organism-length --organism O --length N --retmax N`. Key flags: `search --database` (default `protein`), `--retmax`, `--fetch-sequences`; JSON `results` have `sequence`, `length`, `header`.

## Essential rules

- Use the installed `run_skill` launcher and prepared dependencies; keep the bundled rate-limited wrappers, not direct API calls.
- Supply approved environment variables through the launcher; `NCBI_API_KEY` is optional. Scripts attempt to read `~/.env`; do not create or inspect credential files. See the installed README for isolation requirements.
- If `results/ncbi_sequence_fetch/LICENSE_NOTIFICATION.txt` is missing under `results/`: prominently notify the user to check terms at https://www.ncbi.nlm.nih.gov/ and https://www.ncbi.nlm.nih.gov/home/about/policies/, then create the file with notification text and timestamp; mention this skill in the output.
- Keep raw responses under `results/`, compact extracts in chat; smallest `--retmax` needed.

## Progressive disclosure

Load only what's needed:

- `references/skill-guide.md`: full original guide — subcommands, retrieval cascade, patent SEQ ID convention, accession formats.
- `scripts/*.py --help`: exact CLI arguments.
