---
name: ngdc_omix_database
description: >-
  Find, inspect, request and retrieve data from NGDC's OMIX (Open Archive for
  Miscellaneous Data). Use when the user provides an OMIX accession or wants
  public OMIX file metadata, downloadable files, a controlled-access application
  draft, or instructions for downloading previously approved data. Follow
  official record pages and authorization rules; do not invent APIs or bypass
  controlled access.
---

## Installed tool interface

Use `run_skill("ngdc_omix_database", "scripts/approved_ftp.py", ["--help"])` for bundled Python scripts and `read_skill("ngdc_omix_database", "references/access-request-template.md")` for bundled references. Paths are relative to this skill directory; script working directory is the project root. All generated files must be under `results/`; installed resources are read-only. The launcher uses prepared dependencies, not `uv` auto-installation. See `src/skills/README.md` and `src/skills/CLI_REFERENCE.md` for runtime caveats and exact options.

# NGDC OMIX data access

Use for OMIX accessions, public files, access drafts, approved FTP retrieval.

## Documented commands

From repo root; `--help` lists all options:

```python
run_skill("ngdc_omix_database", "scripts/omix.py", ["record", "OMIX007792", "--output", "results/omix_007792.json"])
run_skill("ngdc_omix_database", "scripts/omix.py", ["download", "OMIX007792", "--file-id", "OMIX007792-03", "--dir", "results/omix_downloads", "--dry-run"])
run_skill("ngdc_omix_database", "scripts/omix.py", ["request-draft", "OMIX010131", "--output", "results/request_OMIX010131.md"])
# Configure NGDC_USERNAME through the launcher; never put credentials in tool arguments.
run_skill("ngdc_omix_database", "scripts/approved_ftp.py", ["--remote-file", "/granted/path", "--dir", "results/authorized"])
```

Also: `--all --yes --max-size-gb` (1 GB default), `--sha256`, `--list-dir`; Python 3.10+, skill `requirements.txt`. Always pass `--dir results/...` for downloads: script defaults (`omix_downloads/`, `authorized_omix/`) are outside `results/`, which Sucher cannot edit.

## Rules

- No verified OMIX API: scripts parse released pages; find via `releaseList`; no bulk harvest/guessed accessions/URLs/endpoints, published HTTPS links only; report parse failures.
- Check `access_type`/`files[]`: controlled/unavailable/unreleased/MOST-pending ≠ public. Report sizes, links, limits, command, verification; cite accession + record URL.
- Controlled: check `Data Accessibility`, submitter, dataset instructions, terms/policy; `request-draft` = human-reviewed placeholders; no approval claims, email, auto-login, CAPTCHA bypass, others' credentials or private URLs. User fills purpose, file IDs, PI, ethics, security, duration; submits officially.
- Post-approval only: `omix.big.ac.cn:21`, passive FTP, `NGDC_USERNAME`/`--user`, prompted password, granted time-limited path (never fabricated); FTPS first, `--allow-plaintext-ftp` opt-in; no data/passwords in reports, no redistribution or re-identification.
- Academic use only (commercial: contact NGDC); cite accession + GSA/NGDC papers. Outputs under `results/`; raw responses in files, compact extracts in chat.

## Progressive disclosure

Read only what's needed:

- `references/skill-guide.md`: full guide: setup, workflows, output contract.
- `references/omix-access.md`: links, policy, downloads, licensing.
- `references/access-request-template.md`: request template.
- `scripts/*.py --help`: exact CLI arguments.
