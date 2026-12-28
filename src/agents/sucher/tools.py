"""Research tools for trusted bundled skills; not an OS security sandbox."""

from __future__ import annotations

import asyncio
import csv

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

from agents.sucher.coverage import CoverageLedger
from agents.sucher.discovery import record_skill_discoveries, record_web_discoveries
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



def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties,
                       "required": required, "additionalProperties": False},
    }}


TOOLS = [
    _tool("check_coverage", "Check query exhaustion, discovered IDs, pending enrichment and failures. Complete coverage refers only to observed SeqOut queries, not biological verification or every archive.", {}, []),
    _tool("complete_collection", "Finish incomplete observed SeqOut searches without page caps, then enrich ALL pending accessions, including newly discovered linked projects. Each query/accession is attempted once per call; persistent failures remain explicit. May take a long time. Not a tool for fetching private data.", {}, []),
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
    expected = types.get(str(schema.get("type", "")))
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
    def __init__(self, workspace: Path | None = None, *, allow_partial_search: bool = False,
                 skill_timeout: float | None = None) -> None:
        if skill_timeout is not None and skill_timeout <= 0:
            raise ValueError("skill_timeout must be positive when supplied")
        run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ_") + uuid.uuid4().hex[:8]
        self.workspace = (workspace or Path.cwd() / "results" / f"sucher_{run_id}").absolute()
        self.skills_root = Path(str(files("skills"))).resolve()
        self.loaded: set[str] = set()
        self.allow_partial_search = allow_partial_search
        self.skill_timeout = skill_timeout
        self.coverage = CoverageLedger(self.workspace)
        self.collection_pass_finished = False
        self.activity: str | None = None
        self.progress_phase = "research"
        self.progress_coverage: dict = {}
        self.on_progress = None
        self.active_progress_file: Path | None = None

    def export_progress(self) -> dict:
        if self.active_progress_file is None:
            return {}
        try:
            with self.active_progress_file.open(encoding="utf-8") as stream:
                value = json.loads(stream.read(4096))
            keys = ("search_pages", "search_hits", "projects_written")
            if isinstance(value, dict) and all(type(value.get(key)) is int and value[key] >= 0 for key in keys):
                return {key: value[key] for key in keys}
        except (OSError, ValueError):
            pass
        return {}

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
        previous = self.activity
        # Progress labels never include prompts, URLs, credentials or arbitrary args.
        self.activity = name if name in {tool["function"]["name"] for tool in TOOLS} else "unknown tool"
        try:
            args = json.loads(arguments)
            if name == "complete_collection":
                self.progress_phase = "collection"
            elif name == "run_skill" and isinstance(args, dict):
                skill = args.get("skill")
                if isinstance(skill, str) and skill in SKILLS:
                    self.activity = f"running {skill}"
                    if skill == "seqout-database" and isinstance(args.get("args"), list):
                        self.progress_phase = "discovery" if "--search-only" in args["args"] else "collection"
        except (ValueError, TypeError):
            pass
        try:
            if self.on_progress:
                self.on_progress()
            return await self._execute(name, arguments)
        finally:
            self.active_progress_file = None
            self.activity = previous
            if self.on_progress:
                self.on_progress()

    async def _execute(self, name: str, arguments: str) -> str:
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
            if name == "check_coverage":
                result = self.coverage_summary()
            elif name == "complete_collection":
                result = await self.complete_collection()
            elif name == "list_skills":
                result = {key: {"description": value, "scripts": [f"scripts/{s}" for s in SCRIPTS[key]]}
                          for key, value in SKILLS.items()}
            elif name == "read_skill":
                result = self.read_skill(**args)
            elif name == "run_skill":
                result = await self.run_skill(**args)
            elif name in {"web_search", "web_fetch"}:
                result = await (web_search(**args) if name == "web_search" else web_fetch(**args))
                result = json.loads(self._redact(json.dumps(result, ensure_ascii=False)))
                evidence = self._save(f"{name}_{uuid.uuid4().hex[:10]}.json", json.dumps(result, ensure_ascii=False))
                record_web_discoveries(self.workspace, result, evidence, name)
                result = {key: value for key, value in result.items() if key != "content"}
                result["evidence_file"] = evidence
            else:
                result = self.read_result(**args)
            result = {"ok": True, **result}
        except TimeoutError:
            result = {"ok": False, "error": "A configured execution deadline expired; inspect cached partial evidence"}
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

    @staticmethod
    def _argument_value(args: list[str], flag: str) -> str | None:
        for index, arg in enumerate(args):
            name, equal, value = arg.partition("=")
            if name == flag:
                return value if equal else (args[index + 1] if index + 1 < len(args) else None)
        return None

    @staticmethod
    def _preview_file(path: Path, characters: int) -> str:
        with path.open(encoding="utf-8", errors="replace") as stream:
            return stream.read(characters)

    def _redact_file(self, path: Path) -> None:
        temporary = path.with_name(path.name + ".redacted")
        try:
            with path.open(encoding="utf-8", errors="replace") as source, temporary.open("w", encoding="utf-8") as target:
                for line in source:
                    target.write(self._redact(line))
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    def coverage_summary(self) -> dict:
        snapshot = self.coverage.snapshot()
        discovery, enrichment = snapshot["discovery"], snapshot["enrichment"]
        summary = {
            "status": snapshot["status"], "coverage_scope": snapshot["coverage_scope"],
            "biological_verification": snapshot["biological_verification"],
            "discovery": {"status": discovery["status"], "hits": discovery["hits"],
                          "queries": [{key: value for key, value in query.items() if key != "accessions"}
                                      for query in discovery["queries"]]},
            "enrichment": {key: value for key, value in enrichment.items()
                           if key not in {"pending_accessions", "failed_accessions", "missing_accessions", "unavailable_sections"}},
            "pending_preview": enrichment["pending_accessions"][:20],
            "unavailable_section_projects": len(enrichment["unavailable_sections"]),
            "active_issues": [issue for issue in snapshot["issues"] if issue["active"]][-10:],
            "coverage_file": "coverage.json",
        }
        self.progress_coverage = summary
        return summary

    async def complete_collection(self) -> dict:
        """Exhaust known queries, then collect all pending projects once per call."""
        self.collection_pass_finished = False
        if "seqout-database" not in self.loaded:
            self.read_skill("seqout-database")
        attempted_queries = 0
        query_errors = []
        for query in self.coverage.snapshot()["discovery"]["queries"]:
            if query["status"] == "complete" or (query["status"] == "limited" and self.allow_partial_search):
                continue
            if (not isinstance(query["query"], str) or not query["query"].strip()
                    or not all(isinstance(pair, list) and len(pair) == 2
                               and all(isinstance(value, str) for value in pair)
                               for pair in query["filters"])):
                query_errors.append({"query": query["key"], "error": "Invalid query/filter arguments require correction; pending enrichment will still run"})
                continue
            args = ["--query", query["query"], "--search-only", "--output", "results/complete_search.jsonl"]
            if query["archive"]:
                args.extend(["--db", query["archive"]])
            for key, value in query["filters"]:
                args.extend(["--filter", f"{key}={value}"])
            await self.execute("run_skill", json.dumps({
                "skill": "seqout-database", "script": "scripts/seqout.py", "args": args,
            }))
            attempted_queries += 1
        attempted: set[str] = set()
        while True:
            pending = set(self.coverage.pending_accessions()) - attempted
            if not pending:
                break
            for accession in sorted(pending):
                attempted.add(accession)
                await self.execute("run_skill", json.dumps({
                    "skill": "seqout-database", "script": "scripts/seqout.py",
                    "args": ["--accession", accession, "--output", f"results/enrich_{accession}.jsonl"],
                }))
        summary = self.coverage_summary()
        self.collection_pass_finished = True
        return {"ok": summary["status"] == "complete", "coverage": summary,
                "query_errors": query_errors,
                "attempted_queries": attempted_queries, "attempted_accessions": len(attempted),
                "tool_log": "tools.jsonl",
                "note": "Persistent errors remain partial; no accession was silently excluded. Read cached evidence before final reporting."}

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
        if skill == "seqout-database" and not self.allow_partial_search:
            if any(arg.partition("=")[0] == "--max-pages" for arg in args):
                reason = "Search page caps require explicit --allow-partial-search consent. Omit --max-pages to exhaust the query."
                self.coverage.record_rejected_invocation(args, reason)
                raise ValueError(reason)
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
        if skill == "seqout-database" and "--help" not in args and not any(arg.partition("=")[0] == "--output" for arg in args):
            args = [*args, "--output", "results/seqout_export.jsonl"]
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
        if skill == "seqout-database" and "--help" not in args:
            self.active_progress_file = call_dir / "progress.json"
            env["SUCHER_PROGRESS_FILE"] = str(self.active_progress_file)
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
                if self.skill_timeout is None:
                    await process.wait()
                else:
                    await asyncio.wait_for(process.wait(), timeout=self.skill_timeout)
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
                    self._redact_file(path)
                if skill == "seqout-database" and "--help" not in args:
                    output = self._argument_value(args, "--output")
                    if output:
                        self.coverage.observe_seqout(call_dir / output, args, process.returncode, timed_out)
        artifact_paths = [p for p in call_dir.rglob("*") if p.is_file()]
        record_skill_discoveries(self.workspace, skill, script, args, artifact_paths)
        artifacts = [str(p.relative_to(self.workspace)) for p in artifact_paths]
        return {"ok": process.returncode == 0 and not timed_out,
                "exit_code": process.returncode, "succeeded": process.returncode == 0 and not timed_out,
                "timed_out": timed_out,
                "error": f"Skill exceeded the configured {self.skill_timeout:g}s deadline; partial evidence retained" if timed_out else ("Skill exited with an error; inspect stderr" if process.returncode else None),
                "stdout": self._preview_file(stdout_path, 5000),
                "stderr": self._preview_file(stderr_path, 3000),
                "stdout_file": str(stdout_path.relative_to(self.workspace)),
                "stderr_file": str(stderr_path.relative_to(self.workspace)),
                "files": artifacts[:100], "files_truncated": len(artifacts) > 100,
                "working_directory": str(call_dir.relative_to(self.workspace)),
                "effective_args": args,
                "coverage": self.coverage_summary() if skill == "seqout-database" else {
                    "status": "untracked", "reason": "This client's query exhaustion is not certified; successful exit is not exhaustive coverage",
                }}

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
        if format == "auto":
            format = {".json": "json", ".jsonl": "jsonl", ".csv": "csv"}.get(resolved.suffix, "text")
        if format == "text":
            with resolved.open(encoding="utf-8") as stream:
                remaining = offset
                while remaining:
                    chunk = stream.read(min(remaining, 64 * 1024))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                text = stream.read(10_001)
            return {"path": path, "text": text[:10_000],
                    "next_offset": offset + 10_000 if len(text) > 10_000 else None}
        if format not in {"json", "jsonl", "csv"}:
            raise ValueError("Unsupported result format")

        def source_records():
            with resolved.open(encoding="utf-8") as stream:
                if format == "json":
                    data = json.load(stream)
                    yield from data if isinstance(data, list) else [data]
                elif format == "jsonl":
                    for line in stream:
                        if line.strip():
                            yield json.loads(line)
                else:
                    csv.field_size_limit(sys.maxsize)
                    yield from csv.DictReader(stream)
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

        def selected_records():
            for record in source_records():
                selected = project(record, records_path) if records_path else record
                if records_path and isinstance(selected, str):
                    try:
                        selected = json.loads(selected)
                    except ValueError:
                        pass
                if records_path and selected is None:
                    continue
                if records_path and isinstance(selected, list):
                    yield from selected
                else:
                    yield selected

        total = 0
        records = []
        for record in selected_records():
            if contains and contains.casefold() not in json.dumps(record, ensure_ascii=False).casefold():
                continue
            if offset <= total < offset + limit:
                records.append({field: project(record, field) for field in fields} if fields else record)
            total += 1
        return {"path": path, "records": records, "total_matches": total,
                "next_offset": offset + limit if offset + limit < total else None}
