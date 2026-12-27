"""Research tools for trusted bundled skills; not an OS security sandbox."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import re
import shutil
import signal
import sys
import uuid
from datetime import datetime, timezone
from importlib.resources import files
from pathlib import Path

from agents.sucher.web import web_fetch, web_search

SKILLS = {
    "ena_database": "ENA project, sample, run, sequence and file metadata (use web_fetch).",
    "geo_database": "NCBI GEO dataset and sample metadata searches.",
    "literature_search_arxiv": "arXiv literature search and metadata.",
    "literature_search_biorxiv": "bioRxiv/medRxiv preprint discovery by dates or DOI.",
    "literature_search_europepmc": "Europe PMC literature, abstracts, citations and references.",
    "ncbi_sequence_fetch": "NCBI sequences, accessions, Entrez searches and cross-links.",
    "ngdc_omix_database": "NGDC OMIX public metadata and access-request drafts.",
    "pubmed_database": "PubMed search, abstracts, summaries and biological data links.",
    "riboseq-rdp-database": "RiboSeq.Org Data Portal metadata through RDP-Tools.",
    "seqout-database": "Cross-archive sequencing discovery and batched accession enrichment.",
}
SCRIPTS = {
    "ena_database": (),
    "geo_database": ("search_geo_datasets.py", "search_geo_profiles.py", "advanced_geo_search.py"),
    "literature_search_arxiv": ("search_arxiv.py",),
    "literature_search_biorxiv": ("search_by_dates.py", "search_by_doi.py"),
    "literature_search_europepmc": ("europepmc_api.py",),
    "ncbi_sequence_fetch": ("ncbi_fetch.py",),
    "ngdc_omix_database": ("omix.py",),
    "pubmed_database": ("pubmed_api.py",),
    "riboseq-rdp-database": ("rdp_query.py",),
    "seqout-database": ("seqout.py",),
}
PUBMED_FUNCTIONS = {
    "search_pubmed", "fetch_article_abstracts", "find_linked_biological_data",
    "discover_available_links", "get_full_text_pmc", "verify_medical_spelling",
    "global_database_discovery", "match_raw_citations", "cache_results_history",
    "fetch_database_summary",
}
PREVIEW_CHARS = 12_000
MAX_FILE_BYTES = 32 * 1024 * 1024


def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties,
                       "required": required, "additionalProperties": False},
    }}


TOOLS = [
    _tool("list_skills", "List installed research skills and executable scripts.", {}, []),
    _tool("read_skill", "Read a skill's SKILL.md before running it; load references progressively.", {
        "skill": {"type": "string", "enum": list(SKILLS)},
        "path": {"type": "string", "description": "Skill-relative path; default SKILL.md."},
        "offset": {"type": "integer", "minimum": 0},
    }, ["skill"]),
    _tool("run_skill", "Execute an allowlisted skill Python client, not shell code. Runs in a fresh directory; use relative results/ outputs. Returns cached files and bounded stdout/stderr. Read SKILL.md and script --help first. Raw downloads are disabled.", {
        "skill": {"type": "string", "enum": list(SKILLS)},
        "script": {"type": "string", "description": "e.g. scripts/seqout.py"},
        "args": {"type": "array", "items": {"type": "string"}},
    }, ["skill", "script", "args"]),
    _tool("web_search", "Search the public web (Brave if configured, otherwise DuckDuckGo). Snippets are leads, not verified evidence.", {
        "query": {"type": "string"}, "max_results": {"type": "integer", "minimum": 1, "maximum": 20},
    }, ["query"]),
    _tool("web_fetch", "Fetch a public HTTPS source or structured API; use params for API query parameters. Saves source evidence and returns compact text. Follow repository skills and access restrictions.", {
        "url": {"type": "string"},
        "params": {"type": "object", "additionalProperties": {"type": "string"}},
    }, ["url"]),
    _tool("read_result", "Read cached evidence. JSON/JSONL/CSV support projection by dotted fields and case-insensitive contains filtering; text supports character offset. Never execute code for parsing.", {
        "path": {"type": "string", "description": "Workspace-relative path returned by a tool."},
        "format": {"type": "string", "enum": ["auto", "text", "json", "jsonl", "csv"]},
        "offset": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 20},
        "fields": {"type": "array", "items": {"type": "string"}},
        "contains": {"type": "string"},
        "records_path": {"type": "string", "description": "Dotted path to nested records, e.g. data.results for SeqOut search JSONL. Arrays are flattened across pages; JSON strings are decoded."},
    }, ["path"]),
]


def _validate_value(value: object, schema: dict, name: str) -> None:
    types = {"string": str, "integer": int, "array": list, "object": dict}
    expected = types.get(schema.get("type"))
    if expected and (not isinstance(value, expected) or (expected is int and isinstance(value, bool))):
        raise ValueError(f"{name} must be of type {schema['type']}")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"Unsupported {name}")
    if isinstance(value, int) and (value < schema.get("minimum", value) or value > schema.get("maximum", value)):
        raise ValueError(f"{name} is outside the allowed range")
    if isinstance(value, list):
        for item in value:
            _validate_value(item, schema.get("items", {}), name)
    if isinstance(value, dict) and isinstance(schema.get("additionalProperties"), dict):
        for item in value.values():
            _validate_value(item, schema["additionalProperties"], name)


class ToolRuntime:
    def __init__(self, workspace: Path | None = None) -> None:
        run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ_") + uuid.uuid4().hex[:8]
        self.workspace = (workspace or Path.cwd() / "results" / f"sucher_{run_id}").absolute()
        self.skills_root = Path(str(files("skills"))).resolve()
        self.loaded: set[str] = set()

    def catalog(self) -> str:
        return "\n".join(f"- {name}: {description}" for name, description in SKILLS.items())

    @staticmethod
    def _redact(text: str) -> str:
        for key, value in os.environ.items():
            if value and any(part in key.upper() for part in ("API_KEY", "TOKEN", "PASSWORD", "SECRET")):
                text = text.replace(value, "[REDACTED]")
        return re.sub(r"(?i)(api_key|access_token|password)=([^&\s\"<>]+)", r"\1=[REDACTED]", text)

    def _save(self, name: str, content: str) -> str:
        self.workspace.mkdir(parents=True, exist_ok=True)
        path = self.workspace / name
        path.write_text(self._redact(content), encoding="utf-8")
        return name

    async def execute(self, name: str, arguments: str) -> str:
        try:
            if len(arguments) > 32_000:
                raise ValueError("Tool arguments exceed 32000 characters")
            args = json.loads(arguments)
            if not isinstance(args, dict):
                raise ValueError("Tool arguments must be a JSON object")
            schema = next((t["function"]["parameters"] for t in TOOLS if t["function"]["name"] == name), None)
            if schema is None:
                raise ValueError(f"Unknown tool: {name}")
            if set(args) - schema["properties"].keys() or set(schema["required"]) - args.keys():
                raise ValueError("Unexpected or missing tool arguments")
            for key, value in args.items():
                _validate_value(value, schema["properties"][key], key)
            if name == "list_skills":
                result = {key: {"description": value, "scripts": [f"scripts/{s}" for s in SCRIPTS[key]]}
                          for key, value in SKILLS.items()}
            elif name == "read_skill":
                result = self.read_skill(**args)
            elif name == "run_skill":
                result = await self.run_skill(**args)
            elif name in {"web_search", "web_fetch"}:
                result = await (web_search(**args) if name == "web_search" else web_fetch(**args))
                evidence = self._save(f"{name}_{uuid.uuid4().hex[:10]}.json", json.dumps(result, ensure_ascii=False))
                result = {key: value for key, value in result.items() if key != "content"}
                result["evidence_file"] = evidence
            else:
                result = self.read_result(**args)
            result = {"ok": True, **result}
        except TimeoutError:
            result = {"ok": False, "error": "Skill exceeded the 120s execution limit; inspect partial cached results and narrow or split the query"}
        except (ValueError, TypeError, OSError, RuntimeError, csv.Error, UnicodeError) as exc:
            result = {"ok": False, "error": str(exc)}
        serialized = self._redact(json.dumps(result, ensure_ascii=False))
        if len(serialized) > PREVIEW_CHARS:
            evidence = self._save(f"tool_{uuid.uuid4().hex[:10]}.json", serialized)
            serialized = json.dumps({"ok": result["ok"], "truncated": True,
                                     "preview": serialized[:PREVIEW_CHARS], "evidence_file": evidence})
        self.workspace.mkdir(parents=True, exist_ok=True)
        with (self.workspace / "tools.jsonl").open("a", encoding="utf-8") as log:
            log.write(self._redact(json.dumps({"tool": name, "arguments": arguments, "result": serialized})) + "\n")
        return serialized

    def read_skill(self, skill: str, path: str = "SKILL.md", offset: int = 0) -> dict:
        if skill not in SKILLS:
            raise ValueError("Unknown skill")
        if not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be a nonnegative integer")
        root = self.skills_root / skill
        resource = root / path
        if Path(path).is_absolute() or ".." in Path(path).parts or resource.is_symlink():
            raise ValueError("Skill path must remain inside the selected skill")
        resolved = resource.resolve()
        if not resolved.is_relative_to(root.resolve()) or resolved.suffix not in {".md", ".txt", ".py", ".csv"}:
            raise ValueError("Unsupported skill resource path")
        text = resolved.read_text(encoding="utf-8")
        if resolved == root / "SKILL.md":
            self.loaded.add(skill)
        end = offset + 10_000
        return {"skill": skill, "path": path, "text": text[offset:end],
                "next_offset": end if end < len(text) else None}

    @staticmethod
    def _output_path(value: str, cwd: Path) -> None:
        path = Path(value)
        if path.is_absolute() or ".." in path.parts or not path.parts or path.parts[0] != "results":
            raise ValueError("Output paths must be relative paths under results/")
        if not (cwd / path).resolve().is_relative_to(cwd.resolve()):
            raise ValueError("Output path escapes the skill working directory")
        (cwd / path).parent.mkdir(parents=True, exist_ok=True)

    async def run_skill(self, skill: str, script: str, args: list[str]) -> dict:
        if skill not in self.loaded:
            raise ValueError("Read this skill's SKILL.md before executing it")
        if script not in [f"scripts/{s}" for s in SCRIPTS[skill]]:
            raise ValueError("Script is not enabled. Use list_skills for metadata entrypoints; ENA uses web_fetch")
        if not isinstance(args, list) or not all(isinstance(arg, str) and "\0" not in arg for arg in args):
            raise ValueError("args must be an array of strings")
        if len(args) > 100 or sum(map(len, args)) > 20_000:
            raise ValueError("Too many skill arguments")
        if skill == "ngdc_omix_database" and (not args or args[0] not in {"record", "request-draft", "--help"}):
            raise ValueError("Only OMIX metadata and request drafts are enabled; restricted downloads require human approval")
        if skill == "literature_search_europepmc":
            if not args or args[0] not in {"search", "get_fulltext", "get_citations", "get_references", "--help"}:
                raise ValueError("Use Europe PMC search, get_fulltext, get_citations or get_references; PDF downloads are disabled")
            if "--help" not in args and args[0] == "get_fulltext":
                if len(args) < 2 or not re.fullmatch(r"PMC\d+", args[1]):
                    raise ValueError("get_fulltext requires a PMCID such as PMC123456")
            if "--help" not in args and args[0] in {"get_citations", "get_references"}:
                if len(args) < 3 or args[1] not in {"MED", "PMC", "PPR", "AGR", "CBA", "CTX", "ETH", "HIR", "PAT", "NBK"} or not re.fullmatch(r"[A-Za-z0-9._-]+", args[2]):
                    raise ValueError("Use a documented Europe PMC source code and an article ID, not a URL")
        if skill == "geo_database" and os.getenv("USER_EMAIL") and not any(arg.split("=", 1)[0] == "--email" for arg in args):
            args = [*args, "--email", os.environ["USER_EMAIL"]]
        if any(arg.split("=", 1)[0] in {"--force", "--overwrite", "--download", "--supplementary"} for arg in args):
            raise ValueError("Overwrites and bulk downloads are disabled")
        if skill == "pubmed_database" and (len(args) < 2 or args[1] not in PUBMED_FUNCTIONS):
            raise ValueError("PubMed expects [results/file.json, FUNCTION, ...]; read SKILL.md for function names")
        call_dir = self.workspace / "runs" / uuid.uuid4().hex[:10]
        call_dir.mkdir(parents=True)
        (call_dir / "results").mkdir()
        for index, arg in enumerate(args):
            flag, separator, value = arg.partition("=")
            if flag in {"--output", "-o", "--dir", "--output-dir"}:
                if not separator:
                    if index + 1 >= len(args):
                        raise ValueError(f"Missing value for {flag}")
                    value = args[index + 1]
                self._output_path(value, call_dir)
        if skill == "pubmed_database":
            self._output_path(args[0], call_dir)
        script_path = (self.skills_root / skill / script).resolve()
        if not script_path.is_relative_to(self.skills_root / skill):
            raise ValueError("Script path escapes skill directory")
        env = {key: value for key, value in os.environ.items() if key in {
            "PATH", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
            "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
            "NCBI_API_KEY", "USER_EMAIL", "NCBI_TOOL", "SCIENCE_SKILLS_USER_AGENT",
        }}
        home = call_dir / "home"
        home.mkdir()
        env.update(HOME=str(home), TMPDIR=str(call_dir), PYTHONPATH=str(self.skills_root),
                   PYTHON_DOTENV_DISABLED="1", PYTHONUNBUFFERED="1", PYTHONDONTWRITEBYTECODE="1",
                   OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1")
        env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", os.defpath)
        if skill == "riboseq-rdp-database" and not shutil.which("RDP-Tools", path=env["PATH"]):
            raise RuntimeError("RDP-Tools is not installed on PATH; install RiboSeq-DP-Tools in a separate environment and expose its executable")
        stdout_path, stderr_path = call_dir / "stdout.txt", call_dir / "stderr.txt"
        worker = Path(__file__).with_name("skill_worker.py")
        timed_out = False
        with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-s", str(worker), str(script_path), *args,
                cwd=call_dir, env=env, stdin=asyncio.subprocess.DEVNULL,
                stdout=stdout, stderr=stderr, start_new_session=True,
            )
            try:
                await asyncio.wait_for(process.wait(), timeout=120)
            except TimeoutError:
                timed_out = True
            finally:
                # Stop the whole group on timeout/cancellation, including wrapper descendants.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await process.wait()
                stdout.flush()
                stderr.flush()
                for path in (stdout_path, stderr_path):
                    path.write_text(self._redact(path.read_text(encoding="utf-8", errors="replace")), encoding="utf-8")
        artifacts = [str(p.relative_to(self.workspace)) for p in call_dir.rglob("*") if p.is_file()]
        return {"ok": process.returncode == 0 and not timed_out,
                "exit_code": process.returncode, "succeeded": process.returncode == 0 and not timed_out,
                "timed_out": timed_out,
                "error": "Skill exceeded 120s; inspect partial evidence and split the query" if timed_out else ("Skill exited with an error; inspect stderr" if process.returncode else None),
                "stdout": stdout_path.read_text(encoding="utf-8")[:5000],
                "stderr": stderr_path.read_text(encoding="utf-8")[:3000],
                "stdout_file": str(stdout_path.relative_to(self.workspace)),
                "stderr_file": str(stderr_path.relative_to(self.workspace)),
                "files": artifacts[:100], "files_truncated": len(artifacts) > 100,
                "working_directory": str(call_dir.relative_to(self.workspace))}

    def read_result(self, path: str, format: str = "auto", offset: int = 0,
                    limit: int = 10, fields: list[str] | None = None, contains: str = "",
                    records_path: str = "") -> dict:
        resource = self.workspace / path
        if Path(path).is_absolute() or ".." in Path(path).parts or resource.is_symlink():
            raise ValueError("Result path must remain inside this run's workspace")
        resolved = resource.resolve()
        if not resolved.is_relative_to(self.workspace.resolve()) or not resolved.is_file():
            raise ValueError("Result file not found inside this run's workspace")
        if not isinstance(offset, int) or offset < 0 or not isinstance(limit, int) or not 1 <= limit <= 20:
            raise ValueError("Use offset >= 0 and limit between 1 and 20")
        if fields is not None and (not isinstance(fields, list) or not all(isinstance(f, str) for f in fields)):
            raise ValueError("fields must be an array of dotted field names")
        if not isinstance(contains, str):
            raise ValueError("contains must be text")
        if resolved.stat().st_size > MAX_FILE_BYTES:
            raise ValueError("Result is larger than the 32 MiB parsing limit; narrow the source query")
        text = resolved.read_text(encoding="utf-8")
        if format == "auto":
            format = {".json": "json", ".jsonl": "jsonl", ".csv": "csv"}.get(resolved.suffix, "text")
        if format == "text":
            return {"path": path, "text": text[offset:offset + 10_000],
                    "next_offset": offset + 10_000 if len(text) > offset + 10_000 else None}
        if format == "json":
            data = json.loads(text)
            records = data if isinstance(data, list) else [data]
        elif format == "jsonl":
            records = [json.loads(line) for line in text.splitlines() if line.strip()]
        elif format == "csv":
            records = list(csv.DictReader(io.StringIO(text)))
        else:
            raise ValueError("Unsupported result format")
        def project(record: object, key: str) -> object:
            value = record
            for part in key.split("."):
                if isinstance(value, str):
                    try:
                        value = json.loads(value)
                    except ValueError:
                        return None
                if isinstance(value, dict):
                    value = value.get(part)
                elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
                    value = value[int(part)]
                else:
                    return None
            return value

        if records_path:
            nested = []
            for record in records:
                selected = project(record, records_path)
                if isinstance(selected, str):
                    try:
                        selected = json.loads(selected)
                    except ValueError:
                        pass
                if selected is not None:
                    nested.extend(selected if isinstance(selected, list) else [selected])
            records = nested
        if contains:
            records = [r for r in records if contains.casefold() in json.dumps(r, ensure_ascii=False).casefold()]
        total = len(records)
        records = records[offset:offset + limit]
        if fields:
            records = [{field: project(record, field) for field in fields} for record in records]
        return {"path": path, "records": records, "total_matches": total,
                "next_offset": offset + limit if offset + limit < total else None}
