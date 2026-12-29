"""Offline skill recovery contracts; subprocesses and artifacts stay mocked/local."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from agents.sucher.tools import TOOLS, RecoverableSkillError, ToolRuntime


SKILL = "pubmed_database"
SCRIPT = "scripts/pubmed_api.py"
QUERY = '"induced pluripotent stem cells" AND cardiomyocytes'
BAD_ARGS = ["search_pubmed", "--query", QUERY, "--max_results", "20",
            "--output", "results/pubmed.json"]
GOOD_ARGS = ["results/pubmed.json", "search_pubmed", QUERY, "--max_results", "20"]
USAGE = ["results/file.json", "search_pubmed", "QUERY", "--max_results", "N"]


class SkillRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = ToolRuntime(workspace=self.root / "workspace")
        self.returncode = 0
        self.stderr = ""
        self.stdout = "offline process\n"
        self.wait_error = None
        self.spawn = self.enterContext(patch(
            "agents.sucher.tools.asyncio.create_subprocess_exec", new_callable=AsyncMock,
            side_effect=self.fake_process,
        ))
        self.enterContext(patch("agents.sucher.tools.os.killpg", side_effect=ProcessLookupError))
        self.enterContext(patch("agents.sucher.tools.record_skill_discoveries"))

    async def fake_process(self, *argv, **kwargs):
        kwargs["stdout"].write(self.stdout.encode())
        kwargs["stderr"].write(self.stderr.encode())
        wait = AsyncMock(return_value=self.returncode)
        if self.wait_error:
            wait.side_effect = [self.wait_error, self.returncode]
        return SimpleNamespace(returncode=self.returncode, pid=424242, wait=wait)

    async def execute(self, name="run_skill", **arguments):
        return json.loads(await self.runtime.execute(name, json.dumps(arguments)))

    async def run_skill(self, args=None, **extra):
        return await self.execute(skill=SKILL, script=SCRIPT,
                                  args=GOOD_ARGS if args is None else args, **extra)

    async def unloaded_issue(self):
        result = await self.run_skill()
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "skill_not_loaded")
        return result["recovery"]["issue_id"]

    def ledger(self):
        return json.loads((self.runtime.workspace / "skill-execution.json").read_text())

    def test_retry_schema_is_optional_and_string_typed(self):
        schema = next(tool["function"]["parameters"] for tool in TOOLS
                      if tool["function"]["name"] == "run_skill")
        self.assertEqual(schema["properties"]["retry_of"]["type"], "string")
        self.assertNotIn("retry_of", schema["required"])
        self.assertFalse(schema["additionalProperties"])

    def test_untracked_summary_has_no_persistence_side_effects(self):
        expected = {"status": "untracked", "issues": [], "unresolved": [],
                    "recovered": 0, "file": "skill-execution.json"}
        self.assertEqual(self.runtime.skill_execution_summary(), expected)
        self.assertFalse(self.runtime.workspace.exists())

    async def test_direct_unloaded_run_still_raises_value_error_matching_skill_md(self):
        with self.assertRaisesRegex(RecoverableSkillError, "SKILL.md") as caught:
            await self.runtime.run_skill(SKILL, SCRIPT, GOOD_ARGS)
        self.assertIsInstance(caught.exception, ValueError)
        self.assertEqual(caught.exception.error_code, "skill_not_loaded")
        issue = self.runtime.skill_execution_summary()["issues"][0]
        self.assertEqual(caught.exception.recovery["issue_id"], issue["id"])
        self.assertEqual(issue["status"], "not_executed")
        self.assertEqual(issue["original_args"], GOOD_ARGS)
        self.assertEqual(issue["retry_attempts"], 0)
        self.assertEqual(issue["error"], "Read this skill's SKILL.md before executing it")
        self.assertNotIn(SKILL, self.runtime.loaded)
        self.assertFalse((self.runtime.workspace / "runs").exists())
        self.spawn.assert_not_awaited()

    async def test_exact_function_first_pubmed_call_returns_usage_without_spawn_or_guessing(self):
        await self.execute("read_skill", skill=SKILL)
        result = await self.run_skill(BAD_ARGS)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"],
                         "PubMed expects [results/file.json, FUNCTION, ...]; read SKILL.md for function names")
        self.assertEqual(result["error_code"], "invalid_skill_arguments")
        recovery = result["recovery"]
        self.assertEqual(recovery["skill"], SKILL)
        self.assertEqual(recovery["script"], SCRIPT)
        self.assertEqual(recovery["usage_hint"], USAGE)
        self.assertEqual(recovery["instruction_call"],
                         {"name": "read_skill", "arguments": {"skill": SKILL}})
        self.assertEqual(recovery["retry_of"], recovery["issue_id"])
        self.assertEqual((recovery["retry_attempts"], recovery["max_retries"]), (0, 1))
        self.assertTrue(recovery["retry_allowed"])
        self.assertEqual(self.ledger()["issues"][0]["original_args"], BAD_ARGS)
        self.assertFalse((self.runtime.workspace / "runs").exists())
        self.spawn.assert_not_awaited()

    async def test_synthetic_real_read_then_corrected_args_recovers_same_issue(self):
        initial = await self.run_skill(BAD_ARGS)
        recovery = initial["recovery"]
        self.assertEqual(initial["error_code"], "skill_not_loaded")
        instructions = await self.execute(recovery["instruction_call"]["name"],
                                          **recovery["instruction_call"]["arguments"])
        self.assertTrue(instructions["ok"])
        self.assertIn("--max_results", instructions["text"])
        self.assertEqual(self.runtime.skill_execution_summary()["status"], "partial")
        result = await self.run_skill(retry_of=recovery["retry_of"])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["effective_args"], GOOD_ARGS)
        self.assertEqual(result["retry_of"], recovery["issue_id"])
        self.assertEqual(list(self.spawn.call_args.args[-len(GOOD_ARGS):]), GOOD_ARGS)
        summary = self.runtime.skill_execution_summary()
        self.assertEqual((summary["status"], summary["recovered"], summary["unresolved"]),
                         ("complete", 1, []))
        self.assertEqual(len(summary["issues"]), 1)
        issue = summary["issues"][0]
        self.assertEqual(issue["id"], recovery["issue_id"])
        self.assertEqual(issue["original_args"], BAD_ARGS)
        self.assertEqual(issue["error_code"], "skill_not_loaded")
        self.assertEqual(issue["status"], "recovered")
        self.assertEqual(issue["retry_attempts"], 1)
        self.assertEqual(issue["retry_history"][0]["args"], GOOD_ARGS)
        self.assertEqual(issue["retry_history"][0]["status"], "recovered")
        self.assertEqual(self.ledger(), summary)
        self.spawn.assert_awaited_once()

    async def test_retry_never_bypasses_read_and_preflight_failure_consumes_retry(self):
        issue_id = await self.unloaded_issue()
        retry = await self.run_skill(retry_of=issue_id)
        self.assertFalse(retry["ok"])
        self.assertEqual(retry["error_code"], "skill_not_loaded")
        self.assertEqual(retry["recovery"]["issue_id"], issue_id)
        self.assertFalse(retry["recovery"]["retry_allowed"])
        self.assertEqual(self.runtime.loaded, set())
        await self.execute("read_skill", skill=SKILL)
        again = await self.run_skill(retry_of=issue_id)
        self.assertIn("one explicit retry", again["error"])
        self.assertNotIn("recovery", again)
        summary = self.runtime.skill_execution_summary()
        self.assertEqual(len(summary["issues"]), 1)
        self.assertEqual(summary["unresolved"][0]["status"], "not_executed")
        self.assertEqual(summary["unresolved"][0]["retry_attempts"], 1)
        self.spawn.assert_not_awaited()

    async def test_invalid_corrected_dispatcher_consumes_one_retry_and_stays_unexecuted(self):
        issue_id = await self.unloaded_issue()
        await self.execute("read_skill", skill=SKILL)
        retry = await self.run_skill(BAD_ARGS, retry_of=issue_id)
        self.assertEqual(retry["error_code"], "invalid_skill_arguments")
        self.assertEqual(retry["recovery"]["issue_id"], issue_id)
        self.assertFalse(retry["recovery"]["retry_allowed"])
        issue = self.runtime.skill_execution_summary()["unresolved"][0]
        self.assertEqual(issue["status"], "not_executed")
        self.assertEqual(issue["retry_attempts"], 1)
        self.assertEqual(issue["retry_history"][0]["error_code"], "invalid_skill_arguments")
        again = await self.run_skill(retry_of=issue_id)
        self.assertFalse(again["ok"])
        self.assertEqual(len(self.runtime.skill_execution_summary()["issues"]), 1)
        self.spawn.assert_not_awaited()

    async def test_malformed_pubmed_search_args_are_recoverable_before_spawn(self):
        await self.execute("read_skill", skill=SKILL)
        invalid = [[], ["results/out.json", "unknown"], ["results/out.json", "search_pubmed"],
                   ["results/out.json", "search_pubmed", " "],
                   ["results/out.json", "search_pubmed", QUERY, "--max_results"],
                   ["results/out.json", "search_pubmed", QUERY, "--max_results", "many"],
                   ["results/out.json", "search_pubmed", QUERY, "--max-results", "20"]]
        for args in invalid:
            with self.subTest(args=args):
                result = await self.run_skill(args)
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], "invalid_skill_arguments")
                self.assertEqual(result["recovery"]["usage_hint"], USAGE)
        self.assertTrue(all(issue["status"] == "not_executed"
                            for issue in self.runtime.skill_execution_summary()["issues"]))
        self.spawn.assert_not_awaited()

    async def test_documented_pubmed_positional_and_keyword_search_forms_still_work(self):
        self.runtime.read_skill(SKILL)
        for args in (GOOD_ARGS, ["results/out.json", "search_pubmed", "--query", QUERY,
                                 "--max_results", "3", "--sort_by", "pub_date"],
                     ["results/out.json", "search_pubmed", QUERY, "3", "pub_date"],
                     ["results/out.json", "fetch_article_abstracts", "35113657"]):
            with self.subTest(args=args):
                result = await self.run_skill(args)
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["effective_args"], args)
                self.assertNotIn("recovery", result)
                self.assertNotIn("retry_of", result)
        self.assertEqual(self.runtime.skill_execution_summary()["status"], "untracked")
        self.assertFalse((self.runtime.workspace / "skill-execution.json").exists())

    async def test_unlinked_success_does_not_resolve_issue(self):
        issue_id = await self.unloaded_issue()
        self.runtime.read_skill(SKILL)
        self.assertTrue((await self.run_skill())["ok"])
        summary = self.runtime.skill_execution_summary()
        self.assertEqual((summary["status"], summary["recovered"]), ("partial", 0))
        self.assertEqual(summary["unresolved"][0]["retry_attempts"], 0)
        self.assertTrue((await self.run_skill(retry_of=issue_id))["ok"])
        self.assertEqual(self.runtime.skill_execution_summary()["status"], "complete")

    async def test_read_and_successful_help_alone_are_not_recovery(self):
        skill, script = "literature_search_arxiv", "scripts/search_arxiv.py"
        original = await self.execute(skill=skill, script=script, args=["--query", QUERY])
        issue_id = original["recovery"]["issue_id"]
        await self.execute("read_skill", skill=skill)
        help_result = await self.execute(skill=skill, script=script, args=["--help"])
        self.assertTrue(help_result["ok"])
        summary = self.runtime.skill_execution_summary()
        self.assertEqual((summary["status"], summary["recovered"]), ("partial", 0))
        self.assertEqual(summary["unresolved"][0]["id"], issue_id)
        self.assertEqual(summary["unresolved"][0]["retry_attempts"], 0)

    async def test_help_only_retry_is_rejected_without_using_substantive_budget(self):
        issue_id = await self.unloaded_issue()
        self.runtime.read_skill(SKILL)
        for args in ([], ["--help"], ["--he"], ["-h"], ["--version"], ["help"],
                     ["results/out.json", "search_pubmed", QUERY, "--help"]):
            with self.subTest(args=args):
                result = await self.run_skill(args, retry_of=issue_id)
                self.assertFalse(result["ok"])
                self.assertIn("not help-only", result["error"])
                self.assertNotIn("recovery", result)
        self.assertEqual(self.runtime.skill_execution_summary()["issues"][0]["retry_attempts"], 0)
        self.spawn.assert_not_awaited()
        self.assertTrue((await self.run_skill(retry_of=issue_id))["ok"])

    async def test_wrong_skill_or_script_cannot_claim_issue(self):
        issue_id = await self.unloaded_issue()
        for skill, script in (("literature_search_arxiv", "scripts/search_arxiv.py"),
                              (SKILL, "scripts/other.py"),
                              ("geo_database", "scripts/search_geo_datasets.py")):
            with self.subTest(skill=skill, script=script):
                result = await self.execute(skill=skill, script=script, args=GOOD_ARGS, retry_of=issue_id)
                self.assertFalse(result["ok"])
                self.assertIn("same skill and script", result["error"])
                self.assertNotIn("recovery", result)
        self.assertEqual(self.runtime.skill_execution_summary()["issues"][0]["retry_attempts"], 0)
        self.spawn.assert_not_awaited()

    async def test_unknown_or_nonstring_retry_id_does_not_create_issue(self):
        for retry_of in ("unknown", "", 42, None):
            with self.subTest(retry_of=retry_of):
                result = await self.run_skill(retry_of=retry_of)
                self.assertFalse(result["ok"])
                self.assertNotIn("recovery", result)
        with self.assertRaisesRegex(ValueError, "string"):
            await self.runtime.run_skill(SKILL, SCRIPT, GOOD_ARGS, retry_of=42)
        self.assertEqual(self.runtime.skill_execution_summary()["status"], "untracked")
        self.assertFalse((self.runtime.workspace / "skill-execution.json").exists())
        self.spawn.assert_not_awaited()

    async def test_successful_retry_cannot_be_reused(self):
        issue_id = await self.unloaded_issue()
        self.runtime.read_skill(SKILL)
        self.assertTrue((await self.run_skill(retry_of=issue_id))["ok"])
        for _ in range(2):
            result = await self.run_skill(retry_of=issue_id)
            self.assertFalse(result["ok"])
            self.assertIn("one explicit retry", result["error"])
            self.assertNotIn("recovery", result)
        self.spawn.assert_awaited_once()
        self.assertEqual(self.runtime.skill_execution_summary()["recovered"], 1)

    async def test_cancelled_started_retry_is_failed_not_unexecuted(self):
        issue_id = await self.unloaded_issue()
        self.runtime.read_skill(SKILL)
        self.wait_error = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.run_skill(retry_of=issue_id)
        issue = self.runtime.skill_execution_summary()["unresolved"][0]
        self.assertEqual(issue["status"], "failed")
        self.assertEqual(issue["error_code"], "skill_cancelled")
        self.assertEqual(issue["retry_attempts"], 1)
        self.assertEqual(self.ledger()["unresolved"][0]["status"], "failed")

    async def test_nonzero_corrected_retry_is_failed_not_recovered_or_preflight(self):
        issue_id = await self.unloaded_issue()
        self.runtime.read_skill(SKILL)
        self.returncode, self.stderr = 2, "offline API failure\n"
        result = await self.run_skill(retry_of=issue_id)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "Skill exited with an error; inspect stderr")
        self.assertEqual(result["error_code"], "skill_execution_failed")
        self.assertEqual(result["exit_code"], 2)
        self.assertIn("offline API failure", result["stderr"])
        self.assertFalse(result["recovery"]["retry_allowed"])
        summary = self.runtime.skill_execution_summary()
        self.assertEqual((summary["status"], summary["recovered"]), ("partial", 0))
        issue = summary["unresolved"][0]
        self.assertEqual(issue["status"], "failed")
        self.assertEqual(issue["error_code"], "skill_execution_failed")
        self.assertEqual(issue["error"], result["error"])
        self.assertEqual(issue["original_error_code"], "skill_not_loaded")
        self.assertIn("SKILL.md", issue["original_error"])
        self.assertEqual(issue["retry_history"][0]["exit_code"], 2)
        self.assertEqual(issue["retry_history"][0]["error_code"], "skill_execution_failed")
        self.assertFalse((await self.run_skill(retry_of=issue_id))["ok"])
        self.spawn.assert_awaited_once()

    async def test_initial_nonzero_process_keeps_normal_result_without_recovery_issue(self):
        self.runtime.read_skill(SKILL)
        self.returncode = 1
        failed = await self.run_skill()
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["exit_code"], 1)
        self.assertEqual(failed["error"], "Skill exited with an error; inspect stderr")
        self.assertEqual(failed["coverage"]["status"], "untracked")
        self.assertTrue((self.runtime.workspace / failed["stderr_file"]).is_file())
        self.assertNotIn("recovery", failed)
        self.assertNotIn("error_code", failed)
        self.assertEqual(self.runtime.skill_execution_summary()["issues"], [])
        self.assertFalse((self.runtime.workspace / "skill-execution.json").exists())
        log = json.loads((self.runtime.workspace / "tools.jsonl").read_text())
        self.assertEqual(json.loads(log["result"]), failed)
        self.returncode = 0
        self.assertTrue((await self.run_skill())["ok"])
        self.assertEqual(self.runtime.skill_execution_summary()["status"], "untracked")
        self.assertFalse((self.runtime.workspace / "skill-execution.json").exists())

    async def test_timed_out_retry_is_failed_even_with_zero_exit(self):
        issue_id = await self.unloaded_issue()
        self.runtime.read_skill(SKILL)
        self.runtime.skill_timeout = 0.1
        self.wait_error = TimeoutError()
        result = await self.run_skill(retry_of=issue_id)
        self.assertFalse(result["ok"])
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["error_code"], "skill_timeout")
        issue = self.runtime.skill_execution_summary()["unresolved"][0]
        self.assertEqual(issue["status"], "failed")
        self.assertEqual(issue["retry_history"][0]["error_code"], "skill_timeout")
        self.assertTrue(issue["retry_history"][0]["timed_out"])

    async def test_spawn_failure_during_retry_is_not_executed_and_budget_stays_used(self):
        issue_id = await self.unloaded_issue()
        self.runtime.read_skill(SKILL)
        self.spawn.side_effect = OSError("offline spawn failure")
        result = await self.run_skill(retry_of=issue_id)
        self.assertEqual(result["error"], "offline spawn failure")
        self.assertNotIn("recovery", result)
        issue = self.runtime.skill_execution_summary()["unresolved"][0]
        self.assertEqual(issue["status"], "not_executed")
        self.assertEqual(issue["retry_attempts"], 1)
        self.assertEqual(issue["retry_history"][0]["error_code"], "skill_preflight_failed")
        self.assertFalse((await self.run_skill(retry_of=issue_id))["ok"])
        self.spawn.assert_awaited_once()

    async def test_invalid_skill_script_and_safety_failures_never_offer_recovery(self):
        invocations = [
            ("missing", SCRIPT, GOOD_ARGS), (SKILL, "scripts/missing.py", GOOD_ARGS),
            (SKILL, "../pubmed_api.py", GOOD_ARGS), (SKILL, SCRIPT, ["--download"]),
            (SKILL, SCRIPT, ["--overwrite=true"]),
            (SKILL, SCRIPT, ["../out.json", "search_pubmed", QUERY]),
            (SKILL, SCRIPT, ["out.json", "search_pubmed", QUERY]),
            (SKILL, SCRIPT, ["--output", "/tmp/out.json"]),
            (SKILL, SCRIPT, ["--output"]), (SKILL, SCRIPT, ["bad\0arg"]),
            (SKILL, SCRIPT, ["x"] * 101),
            ("seqout-database", "scripts/seqout.py", ["--max-pages", "1"]),
            ("ngdc_omix_database", "scripts/omix.py", ["download", "OMIX1"]),
            ("literature_search_europepmc", "scripts/europepmc_api.py", ["download_pdf", "PMC1"]),
        ]
        for loaded in (False, True):
            if loaded:
                for skill in {skill for skill, _, _ in invocations if skill != "missing"}:
                    self.runtime.read_skill(skill)
            for skill, script, args in invocations:
                with self.subTest(loaded=loaded, skill=skill, script=script, args=args):
                    result = await self.execute(skill=skill, script=script, args=args)
                    self.assertFalse(result["ok"])
                    self.assertNotIn("recovery", result)
                    self.assertNotIn("error_code", result)
        self.assertEqual(self.runtime.skill_execution_summary()["status"], "untracked")
        self.assertFalse((self.runtime.workspace / "skill-execution.json").exists())
        self.spawn.assert_not_awaited()

    async def test_script_symlink_escape_is_safety_failure_even_before_read(self):
        self.runtime.skills_root = self.root / "skills"
        script = self.runtime.skills_root / SKILL / SCRIPT
        script.parent.mkdir(parents=True)
        outside = self.root / "outside.py"
        outside.write_text("raise AssertionError('must not execute')")
        script.symlink_to(outside)
        result = await self.run_skill()
        self.assertIn("Script path escapes", result["error"])
        self.assertNotIn("recovery", result)
        self.assertEqual(self.runtime.skill_execution_summary()["status"], "untracked")
        self.spawn.assert_not_awaited()

    async def test_safety_failure_in_matching_retry_stays_unresolved_without_new_recovery(self):
        issue_id = await self.unloaded_issue()
        self.runtime.read_skill(SKILL)
        result = await self.run_skill(["--download"], retry_of=issue_id)
        self.assertEqual(result["error"], "Overwrites and bulk downloads are disabled")
        self.assertNotIn("recovery", result)
        issue = self.runtime.skill_execution_summary()["unresolved"][0]
        self.assertEqual(issue["retry_attempts"], 1)
        self.assertEqual(issue["status"], "not_executed")
        self.assertEqual(issue["retry_history"][0]["error_code"], "skill_preflight_failed")
        self.spawn.assert_not_awaited()

    async def test_bad_argument_types_in_direct_retry_are_not_executed(self):
        issue_id = await self.unloaded_issue()
        self.runtime.read_skill(SKILL)
        with self.assertRaisesRegex(ValueError, "args must be an array of strings"):
            await self.runtime.run_skill(SKILL, SCRIPT, [123], retry_of=issue_id)
        issue = self.runtime.skill_execution_summary()["unresolved"][0]
        self.assertEqual(issue["status"], "not_executed")
        self.assertEqual(issue["retry_attempts"], 1)
        self.assertEqual(issue["retry_history"][0]["error"], "args must be an array of strings")
        self.spawn.assert_not_awaited()

    async def test_schema_invalid_matching_retry_consumes_budget_before_subprocess(self):
        invalid: list[dict] = [{"args": "--query"}, {"args": [123]}, {},
                               {"args": GOOD_ARGS, "unexpected": True}]
        for fields in invalid:
            with self.subTest(fields=fields):
                issue_id = await self.unloaded_issue()
                result = await self.execute(skill=SKILL, script=SCRIPT, retry_of=issue_id, **fields)
                self.assertFalse(result["ok"])
                self.assertNotIn("recovery", result)
                issue = next(issue for issue in self.runtime.skill_execution_summary()["unresolved"]
                             if issue["id"] == issue_id)
                self.assertEqual(issue["status"], "not_executed")
                self.assertEqual(issue["retry_attempts"], 1)
                self.assertEqual(issue["retry_history"][0]["error"], result["error"])
                self.assertEqual(issue["retry_history"][0]["error_code"], "skill_preflight_failed")
                self.assertFalse((await self.run_skill(retry_of=issue_id))["ok"])
        self.spawn.assert_not_awaited()

    async def test_quoted_credentials_are_redacted_before_encoding_ledger(self):
        secret = 'private-"quoted"-credential'
        with patch.dict(os.environ, {"RECOVERY_API_KEY": secret}):
            self.runtime.read_skill(SKILL)
            result = await self.run_skill(["search_pubmed", f'"api_key=quoted-token" {secret}'])
            self.assertEqual(result["error_code"], "invalid_skill_arguments")
        summary = self.runtime.skill_execution_summary()
        self.assertEqual(self.ledger(), summary)
        self.assertEqual(summary["issues"][0]["original_args"][1],
                         '"api_key=[REDACTED]" [REDACTED]')
        self.spawn.assert_not_awaited()

    async def test_ledger_and_summary_redact_original_retry_args_errors_and_logs(self):
        secret = "test-private-recovery-token"
        with patch.dict(os.environ, {"RECOVERY_API_KEY": secret}):
            self.runtime.read_skill(SKILL)
            original = ["search_pubmed", "--query", secret, "api_key=inline-original"]
            failed = await self.run_skill(original)
            issue_id = failed["recovery"]["issue_id"]
            self.returncode = 2
            self.stderr = f"API failed {secret} access_token=inline-stderr\n"
            args = ["results/out.json", "search_pubmed", f"{secret} api_key=inline-retry"]
            await self.run_skill(args, retry_of=issue_id)
        summary = self.runtime.skill_execution_summary()
        self.assertEqual(self.ledger(), summary)
        serialized = json.dumps(summary)
        for value in (secret, "inline-original", "inline-stderr", "inline-retry"):
            self.assertNotIn(value, serialized)
            for path in self.runtime.workspace.rglob("*"):
                if path.is_file():
                    self.assertNotIn(value, path.read_text(), str(path))
        self.assertIn("[REDACTED]", serialized)
        summary["issues"][0]["status"] = "recovered"
        self.assertEqual(self.runtime.skill_execution_summary()["issues"][0]["status"], "failed")

    async def test_history_keeps_resolved_issues_and_counts_only_unresolved(self):
        pubmed_id = await self.unloaded_issue()
        arxiv = await self.execute(skill="literature_search_arxiv", script="scripts/search_arxiv.py",
                                   args=["--query", QUERY])
        arxiv_id = arxiv["recovery"]["issue_id"]
        self.runtime.read_skill(SKILL)
        await self.run_skill(retry_of=pubmed_id)
        summary = self.runtime.skill_execution_summary()
        self.assertEqual((summary["status"], summary["recovered"]), ("partial", 1))
        self.assertEqual(len(summary["issues"]), 2)
        self.assertEqual([issue["id"] for issue in summary["unresolved"]], [arxiv_id])
        self.runtime.read_skill("literature_search_arxiv")
        await self.execute(skill="literature_search_arxiv", script="scripts/search_arxiv.py",
                           args=["--query", QUERY], retry_of=arxiv_id)
        summary = self.runtime.skill_execution_summary()
        self.assertEqual((summary["status"], summary["recovered"], summary["unresolved"]),
                         ("complete", 2, []))
        self.assertEqual(len(summary["issues"]), 2)
        self.assertEqual(self.ledger(), summary)


if __name__ == "__main__":
    unittest.main()
