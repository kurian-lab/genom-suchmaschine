import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from click.testing import CliRunner
from openai import OpenAIError

from agents.sucher.sucher import Sucher
from agents.sucher.tools import ToolRuntime
from config import OpenCodeConfig
from main import main


class SucherTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.config = OpenCodeConfig(
            api_key="test-key",
            model="test-model",
            base_url="https://opencode.ai/inference/openai/v1",
            plan="console",
            session_id="test-session",
        )
        self.client = AsyncMock()
        self.client.__aenter__.return_value = self.client
        self.create = self.client.chat.completions.create
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.runtime = ToolRuntime(workspace=Path(temporary.name) / "results")

    def response(
        self, content: str | None, refusal: str | None = None, finish_reason: str = "stop"
    ) -> SimpleNamespace:
        return SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content=content, refusal=refusal),
                finish_reason=finish_reason,
            )]
        )

    async def test_runs_default_workflow_with_configured_model(self) -> None:
        self.create.return_value = self.response("Sucher response")
        with patch.object(OpenCodeConfig, "async_client", return_value=self.client):
            result = await Sucher(self.config, runtime=self.runtime).run("Look up supplied dataset metadata")
        self.assertEqual(result, "Sucher response")
        self.create.assert_awaited_once()
        request = self.create.call_args.kwargs
        self.assertEqual(request["model"], "test-model")
        self.assertEqual(request["messages"][0]["role"], "system")
        instructions = request["messages"][0]["content"]
        self.assertIn("You are Sucher", instructions)
        self.assertIn("Default biological dataset discovery report", instructions)
        header = next(line for line in instructions.splitlines() if line.startswith("| Data quality rank |"))
        self.assertEqual([column.strip() for column in header.strip("|").split("|")], [
            "Data quality rank", "Database ID (URL)", "Publication DOI",
            "Publication description (one sentence)", "Organism", "Dataset description",
            "Tissue", "Cell line", "Sample condition", "Condition category", "Development stage",
        ])
        self.assertNotIn("Cellular context", header)
        separator = instructions.splitlines()[instructions.splitlines().index(header) + 1]
        self.assertEqual(len(separator.strip("|").split("|")), 11)
        self.assertIn("Available research tools", instructions)
        self.assertIn("seqout-database", instructions)
        self.assertEqual(request["messages"][1], {
            "role": "user", "content": "Look up supplied dataset metadata"
        })
        self.assertIn("tools", request)
        self.assertEqual(request["tool_choice"], "auto")
        self.client.__aexit__.assert_awaited_once()

    async def test_rejects_empty_response(self) -> None:
        responses = [SimpleNamespace(choices=[]), self.response(None), self.response(" ")]
        for response in responses:
            with self.subTest(response=response):
                self.create.return_value = response
                with patch.object(OpenCodeConfig, "async_client", return_value=self.client):
                    with self.assertRaisesRegex(RuntimeError, "empty response"):
                        await Sucher(self.config, runtime=self.runtime).run("test")

    async def test_reports_refusal(self) -> None:
        self.create.return_value = self.response(None, refusal="Request declined")
        with patch.object(OpenCodeConfig, "async_client", return_value=self.client):
            with self.assertRaisesRegex(RuntimeError, "request refused: Request declined"):
                await Sucher(self.config, runtime=self.runtime).run("test")

    async def test_rejects_truncated_response(self) -> None:
        self.create.return_value = self.response("Partial result", finish_reason="length")
        with patch.object(OpenCodeConfig, "async_client", return_value=self.client):
            with self.assertRaisesRegex(RuntimeError, "truncated"):
                await Sucher(self.config, runtime=self.runtime).run("test")

    async def test_closes_client_on_api_error(self) -> None:
        self.create.side_effect = OpenAIError("API unavailable")
        with patch.object(OpenCodeConfig, "async_client", return_value=self.client):
            with self.assertRaises(OpenAIError):
                await Sucher(self.config, runtime=self.runtime).run("test")
        self.client.__aexit__.assert_awaited_once()

    def tool_response(self, name: str, args: dict, call_id: str = "call_1") -> SimpleNamespace:
        return SimpleNamespace(choices=[SimpleNamespace(
            finish_reason="tool_calls",
            message=SimpleNamespace(content=None, refusal=None, tool_calls=[SimpleNamespace(
                id=call_id, function=SimpleNamespace(name=name, arguments=json.dumps(args)),
            )]),
        )])

    async def test_tool_results_are_sent_back_before_final_response(self) -> None:
        self.create.side_effect = [
            self.tool_response("read_skill", {"skill": "seqout-database"}),
            self.response("Evidence-based final response"),
        ]
        with patch.object(OpenCodeConfig, "async_client", return_value=self.client):
            result = await Sucher(self.config, runtime=self.runtime).run("Find datasets")
        self.assertEqual(result, "Evidence-based final response")
        self.assertEqual(self.create.await_count, 2)
        messages = self.create.call_args.kwargs["messages"]
        self.assertEqual(messages[2]["tool_calls"][0]["id"], "call_1")
        self.assertEqual(messages[3]["role"], "tool")
        self.assertEqual(messages[3]["tool_call_id"], "call_1")
        self.assertTrue(json.loads(messages[3]["content"])["ok"])
        self.assertIn("seqout-database", self.runtime.loaded)
        self.assertEqual((self.runtime.workspace / "response.md").read_text(), result)

    async def test_tool_errors_allow_the_model_to_recover(self) -> None:
        self.create.side_effect = [self.tool_response("unknown", {}), self.response("Recovered")]
        with patch.object(OpenCodeConfig, "async_client", return_value=self.client):
            self.assertEqual(await Sucher(self.config, runtime=self.runtime).run("test"), "Recovered")
        messages = self.create.call_args.kwargs["messages"]
        self.assertFalse(json.loads(messages[3]["content"])["ok"])

    async def test_more_than_thirty_model_steps_do_not_stop_research(self) -> None:
        self.create.side_effect = [
            *[self.tool_response("list_skills", {}, call_id=f"call_{step}") for step in range(40)],
            self.response("Finished report"),
        ]
        agent = Sucher(self.config, runtime=self.runtime)
        with patch.object(OpenCodeConfig, "async_client", return_value=self.client), patch.object(
            self.runtime, "execute", new_callable=AsyncMock, return_value='{"ok": true}'
        ) as execute:
            self.assertEqual(await agent.run("test"), "Finished report")
        self.assertEqual(self.create.await_count, 41)
        self.assertEqual(execute.await_count, 40)
        self.assertEqual(agent.research_steps, 41)
        self.assertEqual(agent.tool_calls, 40)
        self.assertIsNone(agent.partial_reason)
        self.assertTrue(all(call.kwargs["tool_choice"] == "auto" for call in self.create.call_args_list))
        status = json.loads((self.runtime.workspace / "status.json").read_text())
        self.assertEqual(status["status"], "report_returned")
        self.assertEqual(status["execution_status"], "report_returned")
        self.assertEqual(status["coverage_status"], "untracked")
        self.assertFalse(status["collection_complete"])
        self.assertEqual(status["research_steps"], 41)
        self.client.__aexit__.assert_awaited_once()

    async def test_more_than_eighty_total_calls_do_not_stop_research(self) -> None:
        responses = []
        for step in range(3):
            response = self.tool_response("list_skills", {})
            response.choices[0].message.tool_calls = [
                self.tool_response("list_skills", {}, call_id=f"call_{step}_{i}").choices[0].message.tool_calls[0]
                for i in range(30)
            ]
            responses.append(response)
        self.create.side_effect = [*responses, self.response("Finished report")]
        agent = Sucher(self.config, runtime=self.runtime)
        with patch.object(OpenCodeConfig, "async_client", return_value=self.client), patch.object(
            self.runtime, "execute", new_callable=AsyncMock, return_value='{"ok": true}'
        ) as execute:
            self.assertEqual(await agent.run("test"), "Finished report")
        self.assertEqual(execute.await_count, 90)
        self.assertEqual(self.create.await_count, 4)
        self.assertTrue(all(call.kwargs["tool_choice"] == "auto" for call in self.create.call_args_list))
        self.assertIsNone(agent.partial_reason)
        status = json.loads((self.runtime.workspace / "status.json").read_text())
        self.assertEqual(status["status"], "report_returned")
        self.assertEqual(status["execution_status"], "report_returned")
        self.assertEqual(status["coverage_status"], "untracked")
        self.assertFalse(status["collection_complete"])
        self.assertEqual(status["tool_calls"], 90)
        self.assertEqual(status["response_file"], "response.md")

    async def test_batch_of_more_than_eight_calls_is_allowed(self) -> None:
        response = self.tool_response("list_skills", {})
        response.choices[0].message.tool_calls = [
            self.tool_response("list_skills", {}, call_id=f"call_{i}").choices[0].message.tool_calls[0]
            for i in range(12)
        ]
        self.create.side_effect = [response, self.response("Finished report")]
        agent = Sucher(self.config, runtime=self.runtime)
        with patch.object(OpenCodeConfig, "async_client", return_value=self.client):
            self.assertEqual(await agent.run("test"), "Finished report")
        self.assertEqual(agent.tool_calls, 12)
        self.assertIsNone(agent.partial_reason)
        self.assertEqual(len((self.runtime.workspace / "tools.jsonl").read_text().splitlines()), 12)

    async def test_large_batch_executes_every_call_and_completes_protocol(self) -> None:
        response = self.tool_response("list_skills", {})
        response.choices[0].message.tool_calls = [
            self.tool_response("list_skills", {}, call_id=f"call_{i}").choices[0].message.tool_calls[0]
            for i in range(100)
        ]
        self.create.side_effect = [response, self.response("Finished report")]
        agent = Sucher(self.config, runtime=self.runtime)
        with patch.object(OpenCodeConfig, "async_client", return_value=self.client), patch.object(
            self.runtime, "execute", new_callable=AsyncMock, return_value='{"ok": true}'
        ) as execute:
            await agent.run("test")
        self.assertEqual(agent.tool_calls, 100)
        self.assertEqual(execute.await_count, 100)
        messages = self.create.call_args.kwargs["messages"]
        replies = [m for m in messages if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in replies], [f"call_{i}" for i in range(100)])
        self.assertTrue(all(json.loads(m["content"])["ok"] for m in replies))
        self.assertIsNone(agent.partial_reason)

    async def test_time_limit_still_cancels_running_tools(self) -> None:
        import asyncio

        async def slow_tool(*args):
            await asyncio.sleep(1)

        self.create.return_value = self.tool_response("list_skills", {})
        agent = Sucher(self.config, runtime=self.runtime, timeout=0.01)
        with patch.object(OpenCodeConfig, "async_client", return_value=self.client), patch.object(
            self.runtime, "execute", new_callable=AsyncMock, side_effect=slow_tool
        ):
            with self.assertRaisesRegex(RuntimeError, "time limit"):
                await agent.run("test")
        self.assertEqual(self.create.await_count, 1)
        self.assertEqual(agent.tool_calls, 1)
        self.client.__aexit__.assert_awaited_once()
        status = json.loads((self.runtime.workspace / "status.json").read_text())
        self.assertEqual(status["status"], "partial")
        self.assertIn("time limit", status["reason"])
        self.assertIsNone(status["response_file"]) 

    async def test_agent_time_limit_closes_client(self) -> None:
        import asyncio

        async def slow_model(**kwargs):
            await asyncio.sleep(1)

        self.create.side_effect = slow_model
        with patch.object(OpenCodeConfig, "async_client", return_value=self.client):
            with self.assertRaisesRegex(RuntimeError, "time limit"):
                await Sucher(self.config, runtime=self.runtime, timeout=0.01).run("test")
        self.client.__aexit__.assert_awaited_once()


class SucherCliTests(unittest.TestCase):
    @patch("main.get_config_llm")
    @patch("main.Sucher")
    def test_passes_config_and_prompt_to_sucher(self, sucher: Mock, config: Mock) -> None:
        config.return_value.model = "custom-model"
        sucher.return_value.run = AsyncMock(return_value="Completed response")
        sucher.return_value.partial_reason = None
        result = CliRunner().invoke(main, ["--prompt", "User request"])
        self.assertEqual(result.exit_code, 0, result.output)
        sucher.assert_called_once_with(config.return_value, progress=True, progress_interval=30.0)
        sucher.return_value.run.assert_awaited_once_with("User request")
        self.assertEqual(result.stdout, "Completed response\n")

    @patch("main.get_config_llm")
    @patch("main.Sucher")
    def test_partial_report_warns_on_stderr(self, sucher: Mock, config: Mock) -> None:
        config.return_value.model = "custom-model"
        sucher.return_value.run = AsyncMock(return_value="Partial table")
        sucher.return_value.partial_reason = "Source verification incomplete"
        result = CliRunner().invoke(main, ["--prompt", "User request"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.stdout, "Partial table\n")
        self.assertIn("Warning: Partial report", result.stderr)
        self.assertIn("Source verification incomplete", result.stderr)

    @patch("main.get_config_llm")
    @patch("main.Sucher.run", new_callable=AsyncMock)
    def test_api_failure_is_a_click_error(self, run: AsyncMock, config: Mock) -> None:
        run.side_effect = OpenAIError("API unavailable")
        result = CliRunner().invoke(main, ["--prompt", "User request"])
        self.assertEqual(result.exit_code, 1)
        self.assertIn("Error: API unavailable", result.output)
        self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
