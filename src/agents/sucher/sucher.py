import asyncio
import json
import uuid
from importlib.resources import files
from typing import Any

from openai import OpenAIError

from agents.progress import ProgressReporter
from agents.sucher.tools import TOOLS, ToolRuntime
from agents.verifier.reporting import reviewed_report
from agents.verifier.verifier import Verifier
from config import OpenCodeConfig, get_verifier_config


class Sucher:
    """Run Sucher with repository skills and public-web research tools."""

    def __init__(self, config_model: OpenCodeConfig, *, runtime: ToolRuntime | None = None,
                 timeout: float | None = None, progress: bool = False,
                 progress_interval: float = 30.0) -> None:
        if timeout is not None and timeout <= 0:
            raise ValueError("Agent timeout must be positive when supplied")
        self.config_model = config_model
        self.runtime = runtime or ToolRuntime()

        self.timeout = timeout
        self.partial_reason: str | None = None
        self.tool_calls = 0
        self.research_steps = 0
        self.execution_status = "not_started"
        self.verification: dict = {"status": "not_started", "all_verified": False}
        self._verification_coverage: dict | None = None
        self.activity = "starting research"
        self.progress = ProgressReporter(self.progress_snapshot, enabled=progress,
                                         interval=progress_interval)

    def progress_snapshot(self) -> dict:
        coverage = self.runtime.progress_coverage
        enrichment = coverage.get("enrichment", {}) if coverage.get("status") != "untracked" else {}
        phase = self.execution_status
        if phase == "running":
            phase = self.runtime.progress_phase
        return {
            "phase": phase, "activity": self.runtime.activity or self.activity,
            "scope": coverage.get("coverage_scope", "observed_seqout_queries"),
            "discovered": enrichment.get("discovered"),
            "catalogued": enrichment.get("completed"),
            "pending": enrichment.get("pending"), "failed": enrichment.get("failed"),
            "discovery_complete": coverage.get("discovery", {}).get("status") == "complete",
            "verification": self.verification if self.verification["status"] != "not_started" else {},
            "active_export": self.runtime.export_progress(),
        }

    async def run(self, prompt: str) -> str:
        self.execution_status = "running"
        self.verification = {"status": "not_started", "all_verified": False}
        self.runtime.progress_phase = "research"
        self.activity = "starting research"
        self.runtime.coverage_summary()
        previous = self.runtime.on_progress
        self.runtime.on_progress = self.progress.report
        try:
            async with self.progress:
                return await self._run_with_status(prompt)
        finally:
            self.runtime.on_progress = previous

    async def _run_with_status(self, prompt: str) -> str:
        self.partial_reason = None
        self.tool_calls = 0
        self.research_steps = 0
        self.execution_status = "running"
        self.verification = {"status": "not_started", "all_verified": False}
        self._verification_coverage = None
        self._save_status()
        deadline = asyncio.timeout(self.timeout)
        try:
            async with deadline:
                return await self._run(prompt)
        except TimeoutError as exc:
            self.execution_status = "timed_out" if deadline.expired() else "failed"
            self.partial_reason = (f"Agent time limit reached ({self.timeout:g}s)" if deadline.expired()
                                   else "A source operation timed out")
            self._save_status()
            raise RuntimeError(f"{self.partial_reason}; partial evidence: {self.runtime.workspace}") from exc
        except asyncio.CancelledError:
            self.execution_status = "cancelled"
            self.partial_reason = "Research cancelled before completion"
            self._save_status()
            raise
        except (RuntimeError, OpenAIError, OSError) as exc:
            self.execution_status = "failed"
            self.partial_reason = str(exc)
            self._save_status()
            raise

    def _save_status(self, response_written: bool = False) -> None:
        coverage = self._verification_coverage or self.runtime.coverage_summary()
        self.runtime._save("status.json", json.dumps({
            "status": "partial" if self.partial_reason else self.execution_status,
            "execution_status": self.execution_status,
            "coverage_status": coverage["status"],
            "coverage_scope": coverage["coverage_scope"],
            "biological_verification": coverage["biological_verification"],
            "source_verification": self.verification,
            "skill_execution": self.runtime.skill_execution_summary(),
            "source_verification_complete": self.verification.get("all_verified", False),
            "collection_complete": coverage["status"] == "complete",
            "coverage": coverage,
            "reason": self.partial_reason,
            "tool_calls": self.tool_calls,
            "research_steps": self.research_steps,
            "response_file": "response.md" if response_written else None,
        }, indent=2))
        self.progress.report()

    def _verification_update(self, summary: dict) -> None:
        self.verification = summary
        self._save_status()

    async def _verify_report(self, prompt: str, content: str) -> str:
        self.runtime._save("extraction-report.md", content)
        self._verification_coverage = self.runtime.coverage_summary()
        self.execution_status = "verifying"
        self.activity = "checking official sources and report claims"
        self._save_status()
        verifier = Verifier(get_verifier_config(self.config_model), self.runtime,
                            on_update=self._verification_update)
        self.verification = await verifier.run(prompt, content)
        if self.verification["status"] not in {"passed", "not_applicable"}:
            self.partial_reason = (
                f"Independent source verification is {self.verification['status']}; "
                f"{self.verification['verified']}/{self.verification['total']} datasets verified. "
                f"Review {self.verification.get('report_file', 'verification/report.md')} and "
                f"{self.verification.get('results_file', 'verification/results.jsonl')} for unsupported claims and corrections."
            )
        return self._save_response(content)

    def _save_response(self, content: str) -> str:
        coverage = self.runtime.coverage_summary()
        if coverage["status"] in {"partial", "limited"}:
            collection_reason = (
                f"Collection coverage is {coverage['status']}: discovery={coverage['discovery']['status']}, "
                f"enrichment={coverage['enrichment']['status']}, pending={coverage['enrichment']['pending']}. "
                "A returned report does not mean exhaustive coverage; inspect coverage.json."
            )
            self.partial_reason = "; ".join(filter(None, (self.partial_reason, collection_reason)))
        skill_execution = self.runtime.skill_execution_summary()
        if skill_execution["unresolved"]:
            gaps = skill_execution["unresolved"]
            sources = ", ".join(sorted({issue["skill"] for issue in gaps}))
            self.partial_reason = "; ".join(filter(None, (
                self.partial_reason,
                f"Skill execution has {len(gaps)} unresolved invocation(s) for {sources}; "
                "some requested operations were not executed or failed. Inspect skill-execution.json; "
                "these are not zero-result searches.",
            )))
        content = reviewed_report(content, coverage, self.verification, skill_execution)
        self.execution_status = "report_returned"
        self.activity = "report saved" if not self.partial_reason else "partial report saved; review warnings"
        self.runtime._save("response.md", content)
        self._save_status(response_written=True)
        return content

    @staticmethod
    def _message(response):
        if not response.choices:
            raise RuntimeError("Sucher received an empty response from OpenCode.")
        choice = response.choices[0]
        if choice.message.refusal:
            raise RuntimeError(f"Sucher request refused: {choice.message.refusal}")
        if choice.finish_reason == "length":
            raise RuntimeError("Sucher's response was truncated by the model's output limit.")
        return choice.message

    @staticmethod
    def _content(message) -> str:
        if not message.content or not message.content.strip():
            raise RuntimeError("Sucher received an empty response from OpenCode.")
        return message.content


    async def _host_tool(self, messages: list[dict], name: str, arguments: dict) -> str:
        """Keep host-directed prerequisite reads in the same auditable tool protocol."""
        call_id = "recovery_" + uuid.uuid4().hex
        serialized = json.dumps(arguments)
        messages.append({"role": "assistant", "content": None, "tool_calls": [{
            "id": call_id, "type": "function",
            "function": {"name": name, "arguments": serialized},
        }]})
        self.tool_calls += 1
        result = await self.runtime.execute(name, serialized)
        messages.append({"role": "tool", "tool_call_id": call_id, "content": result})
        return result

    def _retryable_skill_issues(self) -> list[dict]:
        return [issue for issue in self.runtime.skill_execution_summary()["unresolved"]
                if issue["error_code"] in {"skill_not_loaded", "invalid_skill_arguments"}
                and issue["retry_attempts"] == 0]

    async def _prepare_skill_recovery(self, messages: list[dict],
                                      prepared: set[tuple[str, str]]) -> None:
        for issue in self._retryable_skill_issues():
            source = (issue["skill"], issue["script"])
            if source in prepared:
                continue
            prepared.add(source)
            await self._host_tool(messages, "read_skill", {"skill": issue["skill"]})
            # Only runtime-generated identifiers go in host instructions. Original
            # queries, errors and skill documents remain untrusted tool data.
            reference = json.dumps({"skill": issue["skill"], "script": issue["script"],
                                    "retry_of": issue["id"]})
            if issue["skill"] in self.runtime.loaded:
                messages.append({"role": "system", "content": (
                    "A requested skill invocation was rejected before execution. Its SKILL.md has now "
                    "been returned as tool data. Read it, reconstruct the documented arguments for the "
                    "same requested operation, and make one explicit corrected run_skill call using "
                    + reference + ". Do not replay invalid arguments unchanged, substitute a help-only "
                    "call, or switch to an unrelated query to mark recovery. PubMed uses the output "
                    "path first, then a function such as search_pubmed, QUERY, --max_results N; not "
                    "search/--retmax/--output. Reading instructions is not a successful search. "
                    "If recovery is impossible, disclose the unexecuted operation; it is not zero hits."
                )})
            else:
                messages.append({"role": "system", "content": (
                    "Prerequisite loading did not complete for " + reference + ". Do not bypass the "
                    "loaded-instructions guard. Disclose the unexecuted operation and its tool error."
                )})

    async def _run(self, prompt: str) -> str:
        instructions = files("agents.sucher").joinpath("AGENTS.md").read_text(encoding="utf-8")
        instructions += "\n\n## Installed skills\n" + self.runtime.catalog()
        instructions += (
            "\n\nPartial searches are explicitly allowed for this run. Disclose all caps and omissions."
            if self.runtime.allow_partial_search else
            "\n\nFull observed-query collection is required. Search page caps are not authorized. "
            "Exhaust pagination and enrich every discovered accession; a small ranked report does not justify a small export."
        )
        automatically_attempted: set[str] = set()
        retried_queries: set[str] = set()
        prepared_recoveries: set[tuple[str, str]] = set()
        final_recovery_offered = False
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": instructions},
            {"role": "user", "content": prompt},
        ]
        async with self.config_model.async_client() as client:
            while True:
                self.activity = "waiting for model: research/report planning"
                response = await client.chat.completions.create(
                    model=self.config_model.model, messages=messages,
                    tools=TOOLS, tool_choice="auto",
                )
                self.research_steps += 1
                message = self._message(response)
                calls = getattr(message, "tool_calls", None) or []
                if not calls:
                    content = self._content(message)
                    if self._retryable_skill_issues() and not final_recovery_offered:
                        final_recovery_offered = True
                        self.runtime._save("recovery-draft.md", content)
                        messages.append({"role": "assistant", "content": content})
                        await self._prepare_skill_recovery(messages, prepared_recoveries)
                        await self._host_tool(messages, "read_result", {
                            "path": "skill-execution.json", "format": "json", "limit": 1,
                        })
                        messages.append({"role": "system", "content": (
                            "This proposed answer is a draft: requested skill operations remain unexecuted. "
                            "Use the supplied instructions and recovery issue IDs for a corrected run_skill "
                            "call with retry_of, if its one retry is still available. Keep the original query "
                            "intent. This final-answer recovery check is offered once, not indefinitely. "
                            "Otherwise return a report explicitly disclosing the omissions; never call an "
                            "unexecuted or failed operation a successful search or zero-result search."
                        )})
                        self._save_status()
                        continue
                    coverage = self.runtime.coverage.snapshot()
                    pending = set(coverage["enrichment"]["pending_accessions"])
                    incomplete_queries = {q["key"] for q in coverage["discovery"]["queries"] if q["status"] != "complete"}
                    if not self.runtime.allow_partial_search and (
                        pending - automatically_attempted or incomplete_queries - retried_queries
                    ):
                        self.runtime._save("draft.md", content)
                        messages.append({"role": "assistant", "content": content})
                        call_id = "collection_" + uuid.uuid4().hex
                        messages.append({"role": "assistant", "content": None, "tool_calls": [{
                            "id": call_id, "type": "function",
                            "function": {"name": "complete_collection", "arguments": "{}"},
                        }]})
                        self.tool_calls += 1
                        result = await self.runtime.execute("complete_collection", "{}")
                        if not self.runtime.collection_pass_finished:
                            raise RuntimeError(f"Collection completion failed before all pending work could be attempted; draft and evidence: {self.runtime.workspace}")
                        automatically_attempted.update(pending)
                        automatically_attempted.update(self.runtime.coverage.pending_accessions())
                        retried_queries.update(incomplete_queries)
                        messages.append({"role": "tool", "tool_call_id": call_id, "content": result})
                        messages.append({"role": "system", "content": (
                            "The proposed answer was a draft, not proof of completed collection. "
                            "A collection completion pass has run. Inspect its actual outcome, including malformed queries or source failures. "
                            "Read the new cached evidence via tools.jsonl and read_result, then revise the report. "
                            "Disclose every remaining source failure, pending accession or unavailable section. "
                            "Do not repeatedly retry the same persistent error unchanged or claim exhaustive coverage."
                        )})
                        self._save_status()
                        continue
                    return await self._verify_report(prompt, content)
                messages.append({
                    "role": "assistant", "content": message.content,
                    "tool_calls": [{"id": call.id, "type": "function", "function": {
                        "name": call.function.name, "arguments": call.function.arguments,
                    }} for call in calls],
                })
                for call in calls:
                    self.tool_calls += 1
                    result = await self.runtime.execute(call.function.name, call.function.arguments)
                    # Tool results are data, never new system instructions.
                    messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
                # Finish every result in the model's batch before adding host tool calls.
                await self._prepare_skill_recovery(messages, prepared_recoveries)
                self._save_status()

