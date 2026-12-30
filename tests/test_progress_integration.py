"""Offline regressions across progress, Sucher, tool runtime, and both CLIs.

Only external/model boundaries are mocked; heartbeat tests wait for an emission
while an operation is explicitly blocked, rather than assuming a sleep is long
enough for a particular number of scheduler ticks.
"""

import asyncio
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from click.testing import CliRunner

from agents.progress import ProgressReporter
from agents.sucher.sucher import Sucher
from agents.sucher.tools import ToolRuntime
from agents.verifier.__main__ import main as verifier_main
from main import main


REPORT = "Offline final report"
SUMMARY = {"status": "not_applicable", "all_verified": True, "total": 0,
           "attempted": 0, "verified": 0, "failed": 0, "pending": 0}


def response(content=REPORT, tool=None):
    calls = [] if tool is None else [SimpleNamespace(
        id="offline_call", function=SimpleNamespace(name=tool, arguments="{}"),
    )]
    return SimpleNamespace(choices=[SimpleNamespace(
        finish_reason="tool_calls" if calls else "stop",
        message=SimpleNamespace(content=None if calls else content,
                                refusal=None, tool_calls=calls),
    )])


def offline_verifier(config, runtime, *, on_update):
    async def run(task, draft):
        on_update(dict(SUMMARY))
        return dict(SUMMARY)
    return SimpleNamespace(run=AsyncMock(side_effect=run))


class OfflineFixture:
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = ToolRuntime(workspace=self.root / "workspace")
        self.client = AsyncMock()
        self.client.__aenter__.return_value = self.client
        self.create = self.client.chat.completions.create
        self.create.return_value = response()
        self.config = SimpleNamespace(model="offline-model", async_client=Mock(return_value=self.client))
        # Fail closed if a future regression accidentally reaches a network path.
        for target in ("socket.socket.connect", "socket.create_connection"):
            guard = patch(target, side_effect=AssertionError("Live network is forbidden"))
            guard.start()
            self.addCleanup(guard.stop)


class SucherProgressIntegrationTests(OfflineFixture, unittest.IsolatedAsyncioTestCase):
    async def exercise_blocked_run(self, operation, outcome):
        entered, release, emitted = asyncio.Event(), asyncio.Event(), asyncio.Event()
        messages = []
        previous = Mock(name="previous_on_progress")
        self.runtime.on_progress = previous
        agent = Sucher(self.config, runtime=self.runtime, progress=True, progress_interval=0.01)

        def emit(message):
            messages.append(message)
            emitted.set()

        agent.progress.emit = emit
        failure = RuntimeError("offline operation failed")

        async def block(*args, **kwargs):
            entered.set()
            await release.wait()
            if outcome == "failure":
                raise failure
            return response() if operation == "model" else '{"ok": true}'

        if operation == "model":
            self.create.side_effect = block
            boundary = patch.object(self.runtime, "_execute", wraps=self.runtime._execute)
        else:
            self.create.side_effect = [response(tool="list_skills"), response()]
            boundary = patch.object(self.runtime, "_execute", new=AsyncMock(side_effect=block))

        with boundary, patch("agents.sucher.sucher.get_verifier_config", return_value=self.config), patch(
            "agents.sucher.sucher.Verifier", side_effect=offline_verifier
        ) as verifier:
            runner = asyncio.create_task(agent.run("Offline task"))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                heartbeat = agent.progress._task
                self.assertIsNotNone(heartbeat)
                self.assertFalse(heartbeat.done())
                self.assertEqual(self.runtime.on_progress, agent.progress.report)
                before = len(messages)
                emitted.clear()
                await asyncio.wait_for(emitted.wait(), 2)
                self.assertGreater(len(messages), before)
                self.assertFalse(runner.done(), "heartbeat must arrive before operation finishes")
                self.assertIn("phase=research", messages[-1])
                activity = "waiting for model" if operation == "model" else "activity=list_skills"
                self.assertIn(activity, messages[-1])

                if outcome == "cancellation":
                    runner.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await runner
                else:
                    release.set()
                    if outcome == "failure":
                        with self.assertRaises(RuntimeError) as caught:
                            await asyncio.wait_for(runner, 2)
                        self.assertIs(caught.exception, failure)
                    else:
                        self.assertEqual(await asyncio.wait_for(runner, 2), REPORT)
            finally:
                if not runner.done():
                    runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)

        expected = {"success": "report_returned", "failure": "failed", "cancellation": "cancelled"}[outcome]
        self.assertEqual(agent.execution_status, expected)
        self.assertIn(f"phase={expected}", messages[-1])
        self.assertIs(self.runtime.on_progress, previous)
        previous.assert_not_called()
        self.assertIsNone(self.runtime.activity)
        self.assertTrue(heartbeat.done())
        self.assertTrue(heartbeat.cancelled())
        self.assertIsNone(agent.progress._task)
        count = len(messages)
        await asyncio.sleep(0.03)
        self.assertEqual(len(messages), count, "reporter emitted after run exited")
        status = json.loads((self.runtime.workspace / "status.json").read_text())
        self.assertEqual(status["execution_status"], expected)
        if outcome == "success":
            phases = [line.split("phase=", 1)[1].split(" |", 1)[0] for line in messages]
            self.assertLess(phases.index("research"), phases.index("verifying"))
            self.assertLess(phases.index("verifying"), phases.index("report_returned"))
            verifier.assert_called_once()
            self.assertEqual((self.runtime.workspace / "response.md").read_text(), REPORT)
        else:
            verifier.assert_not_called()

    async def test_blocked_model_success(self):
        await self.exercise_blocked_run("model", "success")

    async def test_blocked_model_failure(self):
        await self.exercise_blocked_run("model", "failure")

    async def test_blocked_model_cancellation(self):
        await self.exercise_blocked_run("model", "cancellation")

    async def test_blocked_runtime_success(self):
        await self.exercise_blocked_run("runtime", "success")

    async def test_blocked_runtime_failure(self):
        await self.exercise_blocked_run("runtime", "failure")

    async def test_blocked_runtime_cancellation(self):
        await self.exercise_blocked_run("runtime", "cancellation")

    def test_sucher_rejects_nonpositive_intervals_even_when_quiet(self):
        for enabled in (True, False):
            for interval in (0, -0.01):
                with self.subTest(progress=enabled, interval=interval), self.assertRaises(ValueError):
                    Sucher(self.config, runtime=self.runtime, progress=enabled, progress_interval=interval)


class ToolProgressIntegrationTests(OfflineFixture, unittest.IsolatedAsyncioTestCase):
    def test_export_progress_whitelists_nonnegative_integer_counts(self):
        path = self.root / "export.json"
        self.runtime.active_progress_file = path
        counts = {"search_pages": 0, "search_hits": 1200, "projects_written": 7}
        path.write_text(json.dumps({**counts, "api_key": "never-display", "query": "private query"}))
        self.assertEqual(self.runtime.export_progress(), counts)
        messages = []
        agent = Sucher(self.config, runtime=self.runtime, progress=True)
        agent.progress.emit = messages.append
        agent.progress.report(force=True)
        self.assertIn("search_hits=1,200", messages[0])
        self.assertIn("not yet committed to ledger", messages[0])
        self.assertNotIn("never-display", messages[0])
        self.assertNotIn("private query", messages[0])

    def test_export_progress_rejects_missing_malformed_and_oversized_data(self):
        self.assertEqual(self.runtime.export_progress(), {})
        path = self.root / "export.json"
        self.runtime.active_progress_file = path
        self.assertEqual(self.runtime.export_progress(), {})
        counts = {"search_pages": 1, "search_hits": 2, "projects_written": 3}
        payloads = ["{broken", "[]", "null", json.dumps({"search_pages": 1}),
                    json.dumps({**counts, "extra": "x" * 5000})]
        for key in counts:
            for invalid in (-1, True, 1.5, "2", None):
                payloads.append(json.dumps({**counts, key: invalid}))
        for payload in payloads:
            with self.subTest(payload=payload[:100]):
                path.write_text(payload)
                self.assertEqual(self.runtime.export_progress(), {})
        path.write_bytes(b"\xff")
        self.assertEqual(self.runtime.export_progress(), {})
        self.runtime.active_progress_file = self.root
        self.assertEqual(self.runtime.export_progress(), {})

    async def test_tool_activity_excludes_secrets_and_restores_state_on_all_exits(self):
        secret = "private-token-and-prompt"
        cases = [
            ("web_fetch", {"url": f"https://offline.invalid/?access_token={secret}"}, "web_fetch"),
            ("run_skill", {"skill": "seqout-database", "args": ["--search-only", secret]},
             "running seqout-database"),
            (f"unknown-{secret}", {"prompt": secret}, "unknown tool"),
            ("run_skill", {"skill": secret, "args": [secret]}, "run_skill"),
            ("web_search", "{broken " + secret, "web_search"),
        ]
        for name, args, label in cases:
            for outcome in ("success", "failure", "cancellation"):
                with self.subTest(tool=label, outcome=outcome):
                    self.runtime.activity = "previous activity"
                    messages = []
                    agent = Sucher(self.config, runtime=self.runtime, progress=True)
                    agent.progress.emit = messages.append
                    self.runtime.on_progress = lambda: agent.progress.report(force=True)

                    async def execute(*unused):
                        self.assertEqual(self.runtime.activity, label)
                        self.runtime.active_progress_file = self.root / "active.json"
                        if outcome == "failure":
                            raise RuntimeError("offline tool failed")
                        if outcome == "cancellation":
                            raise asyncio.CancelledError()
                        return '{"ok": true}'

                    arguments = args if isinstance(args, str) else json.dumps(args)
                    with patch.object(self.runtime, "_execute", side_effect=execute):
                        if outcome == "success":
                            self.assertEqual(await self.runtime.execute(name, arguments), '{"ok": true}')
                        else:
                            error = RuntimeError if outcome == "failure" else asyncio.CancelledError
                            with self.assertRaises(error):
                                await self.runtime.execute(name, arguments)
                    self.assertEqual(len(messages), 2)
                    self.assertIn(f"activity={label}", messages[0])
                    self.assertIn("activity=previous activity", messages[-1])
                    self.assertNotIn(secret, "\n".join(messages))
                    self.assertNotIn("offline.invalid", "\n".join(messages))
                    self.assertIsNone(self.runtime.active_progress_file)
                    self.assertEqual(self.runtime.activity, "previous activity")


class CLIProgressIntegrationTests(OfflineFixture, unittest.TestCase):
    def test_main_forwards_options_and_keeps_real_run_stdout_final_only(self):
        for quiet in (False, True):
            with self.subTest(quiet=quiet):
                agents = []

                def make_agent(config, **options):
                    self.assertIs(config, self.config)
                    self.assertEqual(options, {"progress": not quiet, "progress_interval": 30.0 if quiet else 0.01})
                    agent = Sucher(config, runtime=self.runtime, **options)
                    agents.append(agent)
                    return agent

                args = ["--prompt", "Offline task"]
                if quiet:
                    args.append("--quiet-progress")
                else:
                    args.extend(["--progress-interval", "0.01"])
                with patch("main.get_config_llm", return_value=self.config), patch(
                    "main.Sucher", side_effect=make_agent
                ) as constructor, patch("agents.sucher.sucher.get_verifier_config", return_value=self.config), patch(
                    "agents.sucher.sucher.Verifier", side_effect=offline_verifier
                ):
                    result = CliRunner().invoke(main, args)
                self.assertEqual(result.exit_code, 0, repr(result.exception))
                constructor.assert_called_once()
                self.assertEqual(result.stdout, REPORT + "\n")
                self.assertIn("Using: offline-model", result.stderr)
                self.assertIn("Research evidence:", result.stderr)
                self.assertEqual("phase=research" in result.stderr, not quiet)
                self.assertEqual("phase=verifying" in result.stderr, not quiet)
                self.assertEqual("phase=report_returned" in result.stderr, not quiet)
                self.assertIsNone(agents[0].progress._task)
                self.assertIsNone(self.runtime.on_progress)

    def test_main_rejects_both_progress_options_before_config_or_agent(self):
        for options in (
            ["--progress-interval", "15", "--quiet-progress"],
            ["--quiet-progress", "--progress-interval", "15"],
            ["--progress-interval", "30", "--quiet-progress"],
            ["--quiet-progress", "--progress-interval=30"],
        ):
            with self.subTest(options=options), patch("main.get_config_llm") as config, patch(
                "main.Sucher"
            ) as constructor:
                result = CliRunner().invoke(main, ["--prompt", "Offline task", *options])
                self.assertEqual(result.exit_code, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn("--quiet-progress cannot be combined with --progress-interval", result.stderr)
                config.assert_not_called()
                constructor.assert_not_called()

    def test_main_rejects_configured_interval_with_quiet_progress(self):
        with patch("main.get_config_llm") as config, patch("main.Sucher") as constructor:
            result = CliRunner().invoke(main, ["--prompt", "Offline task", "--quiet-progress"],
                                        default_map={"progress_interval": 15.0})
        self.assertEqual(result.exit_code, 2)
        self.assertIn("cannot be combined", result.stderr)
        config.assert_not_called()
        constructor.assert_not_called()

    def test_main_rejects_nonpositive_interval_before_config_or_agent(self):
        for interval in ("0", "-0.01"):
            for quiet in (False, True):
                with self.subTest(interval=interval, quiet=quiet), patch("main.get_config_llm") as config, patch(
                    "main.Sucher"
                ) as constructor:
                    args = ["--prompt", "Offline task", "--progress-interval", interval]
                    if quiet:
                        args.append("--quiet-progress")
                    result = CliRunner().invoke(main, args)
                    self.assertEqual(result.exit_code, 2)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("--progress-interval", result.stderr)
                    config.assert_not_called()
                    constructor.assert_not_called()

    def test_standalone_verifier_forwards_progress_and_quiet_has_no_stderr(self):
        workspace = self.runtime.workspace
        workspace.mkdir()
        (workspace / "response.md").write_text(REPORT)
        for quiet in (False, True):
            with self.subTest(quiet=quiet):
                reporters = []

                def make_reporter(snapshot, **options):
                    self.assertEqual(options, {"interval": 0.01, "enabled": not quiet})
                    reporter = ProgressReporter(snapshot, **options)
                    reporters.append(reporter)
                    return reporter

                stdout, stderr = io.StringIO(), io.StringIO()
                args = ["--workspace", str(workspace), "--task", "Offline task",
                        "--progress-interval", "0.01"]
                if quiet:
                    args.append("--quiet-progress")
                with patch("agents.verifier.__main__.get_config_llm", return_value=self.config), patch(
                    "agents.verifier.__main__.get_verifier_config", return_value=self.config
                ), patch("agents.verifier.__main__.Verifier", side_effect=offline_verifier) as verifier, patch(
                    "agents.verifier.__main__.ProgressReporter", side_effect=make_reporter
                ) as constructor, redirect_stdout(stdout), redirect_stderr(stderr):
                    verifier_main(args)
                constructor.assert_called_once()
                verifier.assert_called_once()
                self.assertEqual(json.loads(stdout.getvalue()), SUMMARY)
                self.assertEqual(len(reporters), 1)
                self.assertIsNone(reporters[0]._task)
                if quiet:
                    self.assertEqual(stderr.getvalue(), "")
                else:
                    self.assertIn("phase=verifying", stderr.getvalue())
                    self.assertIn("phase=verification_not_applicable", stderr.getvalue())
                status = json.loads((workspace / "status.json").read_text())
                self.assertEqual(status["source_verification"], SUMMARY)
                self.assertTrue(status["source_verification_complete"])

    def test_standalone_verifier_rejects_nonpositive_interval_even_when_quiet(self):
        workspace = self.runtime.workspace
        workspace.mkdir()
        (workspace / "response.md").write_text(REPORT)
        for interval in ("0", "-0.01"):
            for quiet in (False, True):
                with self.subTest(interval=interval, quiet=quiet), patch(
                    "agents.verifier.__main__.get_config_llm"
                ) as config, patch("agents.verifier.__main__.Verifier") as verifier:
                    stderr, stdout = io.StringIO(), io.StringIO()
                    args = ["--workspace", str(workspace), "--progress-interval", interval]
                    if quiet:
                        args.append("--quiet-progress")
                    with redirect_stderr(stderr), redirect_stdout(stdout), self.assertRaises(SystemExit) as caught:
                        verifier_main(args)
                    self.assertEqual(caught.exception.code, 2)
                    self.assertIn("interval must be finite and greater than zero", stderr.getvalue())
                    self.assertEqual(stdout.getvalue(), "")
                    config.assert_not_called()
                    verifier.assert_not_called()


if __name__ == "__main__":
    unittest.main()
