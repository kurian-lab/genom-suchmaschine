import os
import unittest
import uuid
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from click.testing import CliRunner
from dotenv import load_dotenv

from config import get_config_llm, get_verifier_config
from main import main


class OpenCodeConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = patch.dict(os.environ, {"OPENCODE_API_KEY": "test-key"}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.dotenv = patch("config.load_dotenv")
        self.dotenv.start()
        self.addCleanup(self.dotenv.stop)

    def test_verifier_reuses_provider_with_separate_session(self) -> None:
        config = get_config_llm()
        verifier = get_verifier_config(config)
        self.assertEqual(verifier.model, config.model)
        self.assertEqual(verifier.api_key, config.api_key)
        self.assertEqual(verifier.base_url, config.base_url)
        self.assertNotEqual(verifier.session_id, config.session_id)
        uuid.UUID(verifier.session_id)

    def test_verifier_model_override(self) -> None:
        os.environ.update(OPENCODE_PLAN='go', VERIFIER_MODEL='opencode-go/custom-verifier')
        config = get_config_llm()
        verifier = get_verifier_config(config)
        self.assertEqual(verifier.model, 'custom-verifier')
        self.assertEqual(config.model, 'kimi-k3')

    def test_empty_verifier_model(self) -> None:
        os.environ['VERIFIER_MODEL'] = ' '
        with self.assertRaisesRegex(RuntimeError, 'VERIFIER_MODEL'):
            get_verifier_config(get_config_llm())

    def test_console_defaults(self) -> None:
        config = get_config_llm()
        self.assertEqual(config.api_key, "test-key")
        self.assertEqual(config.plan, "console")
        self.assertEqual(config.model, "big-pickle")
        self.assertEqual(config.base_url, "https://opencode.ai/inference/openai/v1")
        uuid.UUID(config.session_id)
        self.assertNotIn("test-key", repr(config))

    def test_go_defaults(self) -> None:
        os.environ["OPENCODE_PLAN"] = "go"
        config = get_config_llm()
        self.assertEqual(config.model, "kimi-k3")
        self.assertEqual(config.base_url, "https://opencode.ai/inference/go/openai/v1")

    def test_normalizes_overrides(self) -> None:
        os.environ.update(
            OPENCODE_API_KEY=" Bearer test-key ",
            OPENCODE_PLAN=" GO ",
            OPENCODE_MODEL="opencode-go/custom-model",
            OPENCODE_BASE_URL="https://opencode.ai/inference/go/openai/v1/chat/completions/",
            OPENCODE_SESSION_ID="test-session",
        )
        config = get_config_llm()
        self.assertEqual(config.api_key, "test-key")
        self.assertEqual(config.model, "custom-model")
        self.assertEqual(config.base_url, "https://opencode.ai/inference/go/openai/v1")
        self.assertEqual(config.session_id, "test-session")

    def test_missing_api_key(self) -> None:
        del os.environ["OPENCODE_API_KEY"]
        with self.assertRaisesRegex(RuntimeError, "OPENCODE_API_KEY is not set"):
            get_config_llm()

    def test_invalid_plan(self) -> None:
        os.environ["OPENCODE_PLAN"] = "invalid"
        with self.assertRaisesRegex(RuntimeError, "OPENCODE_PLAN must be"):
            get_config_llm()

    def test_go_rejects_console_endpoint(self) -> None:
        os.environ.update(
            OPENCODE_PLAN="go",
            OPENCODE_BASE_URL="https://opencode.ai/inference/openai/v1",
        )
        with self.assertRaisesRegex(RuntimeError, "requires an OpenCode Go base URL"):
            get_config_llm()

    def test_empty_model_and_base_url(self) -> None:
        for name in ("OPENCODE_MODEL", "OPENCODE_BASE_URL"):
            with self.subTest(name=name), patch.dict(os.environ, {name: " "}):
                with self.assertRaisesRegex(RuntimeError, f"{name} must not be empty"):
                    get_config_llm()

    def test_dotenv_loading_preserves_environment_precedence(self) -> None:
        with TemporaryDirectory() as directory, chdir(directory):
            Path(".env").write_text(
                "OPENCODE_API_KEY=file-key\nOPENCODE_MODEL=opencode/file-model\n",
                encoding="utf-8",
            )
            with patch("config.load_dotenv", wraps=load_dotenv):
                config = get_config_llm()
                self.assertEqual(config.api_key, "test-key")
                self.assertEqual(config.model, "file-model")
                del os.environ["OPENCODE_API_KEY"]
                self.assertEqual(get_config_llm().api_key, "file-key")

    def test_client_configuration_without_network(self) -> None:
        config = get_config_llm()
        with patch("config.OpenAI") as client:
            self.assertIs(config.client(), client.return_value)
            client.assert_called_once_with(
                api_key="test-key",
                base_url=config.base_url,
                default_headers={"x-opencode-session": config.session_id},
            )

    def test_cli_reports_configuration_error(self) -> None:
        del os.environ["OPENCODE_API_KEY"]
        result = CliRunner().invoke(main, ["--prompt", "Hello world"])
        self.assertEqual(result.exit_code, 1)
        self.assertIn("Error: OPENCODE_API_KEY is not set", result.output)

    def test_async_client_configuration_without_network(self) -> None:
        config = get_config_llm()
        with patch("config.AsyncOpenAI") as client:
            self.assertIs(config.async_client(), client.return_value)
            client.assert_called_once_with(
                api_key="test-key",
                base_url=config.base_url,
                default_headers={"x-opencode-session": config.session_id},
            )

    @patch("main.Sucher.run", new_callable=AsyncMock, return_value="Agent response")
    def test_cli_still_accepts_text_and_files(self, run: AsyncMock) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["--prompt", "Hello world"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.stdout, "Agent response\n")
        self.assertIn("Using: big-pickle", result.stderr)
        run.assert_awaited_once_with("Hello world")
        run.reset_mock()
        with TemporaryDirectory() as directory, chdir(directory):
            Path("input.txt").write_text("File contents", encoding="utf-8")
            result = runner.invoke(main, ["--prompt", "input.txt"])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertEqual(result.stdout, "Agent response\n")
            run.assert_awaited_once_with("File contents")


if __name__ == "__main__":
    unittest.main()
