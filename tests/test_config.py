import builtins
import os
import sys
import unittest
import uuid
from contextlib import chdir
from dataclasses import FrozenInstanceError, fields
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
from typing import get_args
from unittest.mock import AsyncMock, Mock, patch

from click.testing import CliRunner
from dotenv import load_dotenv

from config import CodexConfig, LLMConfig, OpenCodeConfig, get_config_llm, get_verifier_config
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
        self.assertEqual(config.provider, "opencode")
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


class CodexConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.dotenv = patch("config.load_dotenv")
        self.dotenv.start()
        self.addCleanup(self.dotenv.stop)

    def test_application_defaults(self) -> None:
        config = CodexConfig()
        self.assertEqual(config.provider, "openai")
        self.assertEqual(config.model, "codex-default")
        self.assertIsNone(config.codex_bin)
        self.assertIsNone(config.codex_home)
        uuid.UUID(config.session_id)
        self.assertNotEqual(config.session_id, CodexConfig().session_id)
        self.assertNotIn("provider", {item.name for item in fields(config)})
        with self.assertRaises(FrozenInstanceError):
            config.model = "changed"

    def test_from_env_defaults_without_api_key(self) -> None:
        config = CodexConfig.from_env()
        self.assertEqual(config.model, "codex-default")
        self.assertIsNone(config.codex_bin)
        self.assertIsNone(config.codex_home)
        uuid.UUID(config.session_id)

    def test_normalizes_overrides(self) -> None:
        os.environ.update(
            OPENAI_MODEL=" openai/custom-model ",
            OPENAI_CODEX_BIN=" /custom/bin/codex ",
            OPENAI_CODEX_HOME=" /custom/codex-home ",
            OPENCODE_SESSION_ID="not-a-codex-session",
        )
        config = CodexConfig.from_env()
        self.assertEqual(config.model, "custom-model")
        self.assertEqual(config.codex_bin, "/custom/bin/codex")
        self.assertEqual(config.codex_home, "/custom/codex-home")
        uuid.UUID(config.session_id)

    def test_model_only_strips_openai_prefix(self) -> None:
        for model in ("custom-model", "opencode/model", "opencode-go/model"):
            with self.subTest(model=model), patch.dict(os.environ, {"OPENAI_MODEL": model}):
                self.assertEqual(CodexConfig.from_env().model, model)

    def test_empty_model_is_rejected(self) -> None:
        for model in ("", " ", "openai/", " openai/ "):
            with self.subTest(model=model), patch.dict(os.environ, {"OPENAI_MODEL": model}):
                with self.assertRaisesRegex(RuntimeError, "OPENAI_MODEL must not be empty"):
                    CodexConfig.from_env()

    def test_optional_settings_must_be_nonempty_when_present(self) -> None:
        for name in ("OPENAI_CODEX_BIN", "OPENAI_CODEX_HOME"):
            for value in ("", " \t "):
                with self.subTest(name=name, value=value), patch.dict(os.environ, {name: value}):
                    with self.assertRaisesRegex(RuntimeError, f"{name} must not be empty"):
                        CodexConfig.from_env()

    def test_api_keys_and_base_urls_are_not_used_or_accepted(self) -> None:
        os.environ.update(
            OPENAI_API_KEY="unused-paid-api-key",
            OPENAI_BASE_URL="https://unused.invalid/v1",
            OPENCODE_API_KEY="unused-opencode-key",
            OPENCODE_BASE_URL="https://unused-opencode.invalid/v1",
        )
        config = CodexConfig.from_env()
        self.assertFalse(hasattr(config, "api_key"))
        self.assertFalse(hasattr(config, "base_url"))
        self.assertNotIn("unused", repr(config))
        for name in ("api_key", "base_url"):
            with self.subTest(name=name), self.assertRaises(TypeError):
                CodexConfig(**{name: "not-accepted"})

    def test_dotenv_loading_preserves_environment_precedence(self) -> None:
        with TemporaryDirectory() as directory, chdir(directory):
            Path(".env").write_text(
                "OPENAI_MODEL=openai/file-model\n"
                "OPENAI_CODEX_BIN=/file/bin/codex\n"
                "OPENAI_CODEX_HOME=/file/home\n",
                encoding="utf-8",
            )
            os.environ.update(OPENAI_MODEL="openai/env-model", OPENAI_CODEX_HOME="/env/home")
            with patch("config.load_dotenv", wraps=load_dotenv):
                config = CodexConfig.from_env()
                self.assertEqual(config.model, "env-model")
                self.assertEqual(config.codex_bin, "/file/bin/codex")
                self.assertEqual(config.codex_home, "/env/home")

    def test_verifier_reuses_settings_with_separate_session(self) -> None:
        config = CodexConfig(codex_bin="/bin/codex", codex_home="/codex-home")
        verifier = get_verifier_config(config)
        self.assertIsInstance(verifier, CodexConfig)
        self.assertEqual(verifier.provider, "openai")
        self.assertEqual(verifier.model, "codex-default")
        self.assertEqual(verifier.codex_bin, config.codex_bin)
        self.assertEqual(verifier.codex_home, config.codex_home)
        self.assertNotEqual(verifier.session_id, config.session_id)
        uuid.UUID(verifier.session_id)

    def test_verifier_model_override(self) -> None:
        os.environ["VERIFIER_MODEL"] = " openai/custom-verifier "
        config = CodexConfig(model="original-model")
        verifier = get_verifier_config(config)
        self.assertEqual(verifier.model, "custom-verifier")
        self.assertEqual(config.model, "original-model")

    def test_verifier_only_strips_provider_prefix(self) -> None:
        configs = (
            (CodexConfig(), "opencode/verifier"),
            (CodexConfig(), "opencode-go/verifier"),
            (OpenCodeConfig("key", "model", "https://unused.invalid", "console", "session"),
             "openai/verifier"),
            (OpenCodeConfig("key", "model", "https://unused.invalid", "go", "session"),
             "openai/verifier"),
        )
        for config, model in configs:
            with self.subTest(provider=config.provider, model=model):
                os.environ["VERIFIER_MODEL"] = model
                self.assertEqual(get_verifier_config(config).model, model)

    def test_verifier_strips_console_prefix(self) -> None:
        os.environ["VERIFIER_MODEL"] = "opencode/custom-verifier"
        config = OpenCodeConfig("key", "model", "https://unused.invalid", "console", "session")
        self.assertEqual(get_verifier_config(config).model, "custom-verifier")

    def test_empty_verifier_model_is_rejected(self) -> None:
        for model in ("", " ", "openai/", " openai/ "):
            with self.subTest(model=model), patch.dict(os.environ, {"VERIFIER_MODEL": model}):
                with self.assertRaisesRegex(RuntimeError, "VERIFIER_MODEL"):
                    get_verifier_config(CodexConfig())

    def test_adapter_is_imported_only_when_creating_client(self) -> None:
        original_import = builtins.__import__

        def without_adapter(name, *args, **kwargs):
            if name == "agents.codex":
                raise ImportError("Codex adapter intentionally unavailable")
            return original_import(name, *args, **kwargs)

        os.environ["LLM_PROVIDER"] = "openai"
        with patch("builtins.__import__", side_effect=without_adapter), \
             patch("config.OpenAI") as sync_client, \
             patch("config.AsyncOpenAI") as async_client:
            config = get_config_llm()
            verifier = get_verifier_config(config)
            self.assertIsInstance(verifier, CodexConfig)
            sync_client.assert_not_called()
            async_client.assert_not_called()
            with self.assertRaisesRegex(ImportError, "intentionally unavailable"):
                config.async_client()

    def test_async_client_passes_application_config_to_adapter(self) -> None:
        adapter = ModuleType("agents.codex")
        client = Mock()
        setattr(adapter, "CodexChatClient", client)
        config = CodexConfig(codex_bin="/bin/codex", codex_home="/codex-home")
        with patch.dict(sys.modules, {"agents.codex": adapter}):
            client.assert_not_called()
            self.assertIs(config.async_client(), client.return_value)
        client.assert_called_once_with(config)
        self.assertIs(client.call_args.args[0], config)

    def test_union_alias_contains_both_application_configs(self) -> None:
        self.assertEqual(set(get_args(LLMConfig)), {OpenCodeConfig, CodexConfig})


class ProviderSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.dotenv = patch("config.load_dotenv")
        self.dotenv.start()
        self.addCleanup(self.dotenv.stop)

    def test_no_settings_defaults_to_opencode(self) -> None:
        with patch("config.OpenCodeConfig.from_env") as from_env:
            self.assertIs(get_config_llm(), from_env.return_value)
        from_env.assert_called_once_with()

    def test_opencode_key_infers_opencode(self) -> None:
        os.environ["OPENCODE_API_KEY"] = "test-key"
        self.assertIsInstance(get_config_llm(), OpenCodeConfig)

    def test_each_codex_setting_infers_openai(self) -> None:
        for name, value in (
            ("OPENAI_MODEL", "openai/custom-model"),
            ("OPENAI_CODEX_BIN", "/bin/codex"),
            ("OPENAI_CODEX_HOME", "/codex-home"),
        ):
            with self.subTest(name=name), patch.dict(os.environ, {name: value}):
                self.assertIsInstance(get_config_llm(), CodexConfig)

    def test_blank_settings_do_not_infer_a_provider(self) -> None:
        for name in ("OPENCODE_API_KEY", "OPENAI_MODEL", "OPENAI_CODEX_BIN", "OPENAI_CODEX_HOME"):
            for value in ("", " \t "):
                with self.subTest(name=name, value=value), patch.dict(os.environ, {name: value}):
                    with self.assertRaisesRegex(RuntimeError, "OPENCODE_API_KEY is not set"):
                        get_config_llm()

    def test_blank_opencode_key_does_not_conflict_with_codex(self) -> None:
        os.environ.update(OPENCODE_API_KEY=" ", OPENAI_MODEL="custom-model")
        self.assertIsInstance(get_config_llm(), CodexConfig)

    def test_api_key_or_base_url_alone_does_not_enable_paid_api(self) -> None:
        for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL"):
            with self.subTest(name=name), patch.dict(os.environ, {name: "unused"}):
                with self.assertRaisesRegex(RuntimeError, "OPENCODE_API_KEY is not set"):
                    get_config_llm()

    def test_openai_api_settings_do_not_conflict_with_opencode(self) -> None:
        os.environ.update(
            OPENCODE_API_KEY="test-key", OPENAI_API_KEY="unused", OPENAI_BASE_URL="unused"
        )
        self.assertIsInstance(get_config_llm(), OpenCodeConfig)

    def test_ambiguous_settings_require_explicit_provider(self) -> None:
        for name in ("OPENAI_MODEL", "OPENAI_CODEX_BIN", "OPENAI_CODEX_HOME"):
            with self.subTest(name=name), patch.dict(
                os.environ, {"OPENCODE_API_KEY": "test-key", name: "configured"}
            ):
                with self.assertRaisesRegex(RuntimeError, "Set LLM_PROVIDER explicitly"):
                    get_config_llm()

    def test_explicit_provider_resolves_ambiguity(self) -> None:
        os.environ.update(OPENCODE_API_KEY="test-key", OPENAI_MODEL="openai/custom-model")
        for provider, expected in (
            ("opencode", OpenCodeConfig), ("openai", CodexConfig), ("codex", CodexConfig),
            (" OpenAI ", CodexConfig), (" OPENCODE ", OpenCodeConfig),
        ):
            with self.subTest(provider=provider), patch.dict(os.environ, {"LLM_PROVIDER": provider}):
                self.assertIsInstance(get_config_llm(), expected)

    def test_explicit_openai_uses_chatgpt_without_an_api_key(self) -> None:
        os.environ["LLM_PROVIDER"] = "openai"
        config = get_config_llm()
        self.assertIsInstance(config, CodexConfig)
        self.assertEqual(config.model, "codex-default")
        self.assertFalse(hasattr(config, "api_key"))

    def test_explicit_opencode_still_requires_its_api_key(self) -> None:
        os.environ.update(LLM_PROVIDER="opencode", OPENAI_MODEL="custom-model")
        with self.assertRaisesRegex(RuntimeError, "OPENCODE_API_KEY is not set"):
            get_config_llm()

    def test_invalid_or_blank_provider_does_not_fall_back(self) -> None:
        os.environ["OPENCODE_API_KEY"] = "test-key"
        for provider in ("", " ", "invalid", "anthropic"):
            with self.subTest(provider=provider), patch.dict(os.environ, {"LLM_PROVIDER": provider}):
                with self.assertRaisesRegex(RuntimeError, "LLM_PROVIDER must be"):
                    get_config_llm()

    def test_explicit_provider_ignores_other_provider_validation(self) -> None:
        os.environ.update(
            LLM_PROVIDER="opencode", OPENCODE_API_KEY="test-key", OPENAI_CODEX_BIN=" "
        )
        self.assertIsInstance(get_config_llm(), OpenCodeConfig)
        os.environ.update(LLM_PROVIDER="openai", OPENCODE_PLAN="invalid", OPENAI_CODEX_BIN="/bin/codex")
        self.assertIsInstance(get_config_llm(), CodexConfig)

    def test_explicit_openai_validates_blank_codex_settings(self) -> None:
        os.environ["LLM_PROVIDER"] = "openai"
        for name in ("OPENAI_MODEL", "OPENAI_CODEX_BIN", "OPENAI_CODEX_HOME"):
            with self.subTest(name=name), patch.dict(os.environ, {name: " "}):
                with self.assertRaisesRegex(RuntimeError, name):
                    get_config_llm()

    def test_dotenv_is_loaded_before_provider_selection(self) -> None:
        with TemporaryDirectory() as directory, chdir(directory):
            Path(".env").write_text("OPENAI_MODEL=openai/file-model\n", encoding="utf-8")
            with patch("config.load_dotenv", wraps=load_dotenv):
                config = get_config_llm()
                self.assertIsInstance(config, CodexConfig)
                self.assertEqual(config.model, "file-model")

    def test_dotenv_explicit_provider_resolves_ambiguous_settings(self) -> None:
        with TemporaryDirectory() as directory, chdir(directory):
            Path(".env").write_text(
                "LLM_PROVIDER=openai\nOPENCODE_API_KEY=file-key\nOPENAI_MODEL=file-model\n",
                encoding="utf-8",
            )
            with patch("config.load_dotenv", wraps=load_dotenv):
                self.assertIsInstance(get_config_llm(), CodexConfig)
                os.environ["LLM_PROVIDER"] = "opencode"
                self.assertIsInstance(get_config_llm(), OpenCodeConfig)

    def test_dotenv_provider_does_not_override_explicit_environment(self) -> None:
        with TemporaryDirectory() as directory, chdir(directory):
            Path(".env").write_text("LLM_PROVIDER=openai\n", encoding="utf-8")
            os.environ.update(LLM_PROVIDER="opencode", OPENCODE_API_KEY="test-key")
            with patch("config.load_dotenv", wraps=load_dotenv):
                self.assertIsInstance(get_config_llm(), OpenCodeConfig)

    def test_dotenv_can_make_provider_selection_ambiguous(self) -> None:
        with TemporaryDirectory() as directory, chdir(directory):
            Path(".env").write_text("OPENAI_CODEX_HOME=/file/home\n", encoding="utf-8")
            os.environ["OPENCODE_API_KEY"] = "test-key"
            with patch("config.load_dotenv", wraps=load_dotenv):
                with self.assertRaisesRegex(RuntimeError, "Set LLM_PROVIDER explicitly"):
                    get_config_llm()


if __name__ == "__main__":
    unittest.main()
