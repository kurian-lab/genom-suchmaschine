import os
import uuid
from dataclasses import dataclass, field, replace
from typing import ClassVar

from dotenv import find_dotenv, load_dotenv
from openai import AsyncOpenAI, OpenAI


@dataclass(frozen=True)
class OpenCodeConfig:
    """OpenCode API settings loaded from the environment or a .env file."""

    provider: ClassVar[str] = "opencode"

    api_key: str = field(repr=False)
    model: str
    base_url: str
    plan: str
    session_id: str

    @classmethod
    def from_env(cls) -> "OpenCodeConfig":
        load_dotenv(find_dotenv(usecwd=True))

        api_key = os.getenv("OPENCODE_API_KEY", "").strip()
        if api_key.lower().startswith("bearer "):
            api_key = api_key[7:].strip()
        if not api_key:
            raise RuntimeError(
                "OPENCODE_API_KEY is not set. Add it to your .env file or environment."
            )

        plan = os.getenv("OPENCODE_PLAN", "console").strip().lower()
        if plan not in {"console", "go"}:
            raise RuntimeError("OPENCODE_PLAN must be 'console' or 'go'.")

        default_model = "kimi-k3" if plan == "go" else "big-pickle"
        default_base_url = (
            "https://opencode.ai/inference/go/openai/v1"
            if plan == "go"
            else "https://opencode.ai/inference/openai/v1"
        )
        model_prefix = "opencode-go/" if plan == "go" else "opencode/"
        model = os.getenv("OPENCODE_MODEL", default_model).strip()
        model = model.removeprefix(model_prefix)
        if not model:
            raise RuntimeError("OPENCODE_MODEL must not be empty.")

        base_url = os.getenv("OPENCODE_BASE_URL", default_base_url).strip().rstrip("/")
        base_url = base_url.removesuffix("/chat/completions")
        if not base_url:
            raise RuntimeError("OPENCODE_BASE_URL must not be empty.")
        if plan == "go" and "/inference/go/" not in f"{base_url}/":
            raise RuntimeError(
                "OPENCODE_PLAN=go requires an OpenCode Go base URL, such as "
                "https://opencode.ai/inference/go/openai/v1."
            )

        return cls(
            api_key=api_key,
            model=model,
            base_url=base_url,
            plan=plan,
            session_id=os.getenv("OPENCODE_SESSION_ID") or str(uuid.uuid4()),
        )

    def client(self) -> OpenAI:
        """Create an OpenAI SDK client configured for OpenCode."""
        return OpenAI(
            api_key=self.api_key,
            base_url=self.base_url,
            default_headers={"x-opencode-session": self.session_id},
        )

    def async_client(self) -> AsyncOpenAI:
        """Create an async OpenAI SDK client configured for OpenCode."""
        return AsyncOpenAI(
            api_key=self.api_key,
            base_url=self.base_url,
            default_headers={"x-opencode-session": self.session_id},
        )


@dataclass(frozen=True)
class CodexConfig:
    """Application settings for Codex using the existing ChatGPT sign-in."""

    provider: ClassVar[str] = "openai"

    # The adapter omits the model argument for this sentinel, using Codex's default.
    model: str = "codex-default"
    session_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    codex_bin: str | None = None
    codex_home: str | None = None

    @classmethod
    def from_env(cls) -> "CodexConfig":
        load_dotenv(find_dotenv(usecwd=True))

        model = os.getenv("OPENAI_MODEL", "codex-default").strip().removeprefix("openai/")
        if not model.strip():
            raise RuntimeError("OPENAI_MODEL must not be empty.")

        def optional_setting(name: str) -> str | None:
            value = os.getenv(name)
            if value is None:
                return None
            value = value.strip()
            if not value:
                raise RuntimeError(f"{name} must not be empty when configured.")
            return value

        return cls(
            model=model,
            codex_bin=optional_setting("OPENAI_CODEX_BIN"),
            codex_home=optional_setting("OPENAI_CODEX_HOME"),
        )

    def async_client(self):
        """Create the adapter lazily; it validates the SDK and ChatGPT sign-in."""
        from agents.codex import CodexChatClient

        return CodexChatClient(self)


LLMConfig = OpenCodeConfig | CodexConfig


def get_verifier_config(config: LLMConfig) -> LLMConfig:
    """Reuse provider settings, with an independent verifier model and session."""
    model = os.getenv("VERIFIER_MODEL", config.model).strip()
    if isinstance(config, OpenCodeConfig):
        model = model.removeprefix("opencode-go/" if config.plan == "go" else "opencode/")
    else:
        model = model.removeprefix("openai/")
    if not model.strip():
        raise RuntimeError("VERIFIER_MODEL must not be empty when configured.")
    return replace(config, model=model, session_id=str(uuid.uuid4()))


def get_config_llm() -> LLMConfig:
    """Select and load provider settings without importing adapters or connecting."""
    load_dotenv(find_dotenv(usecwd=True))

    provider = os.getenv("LLM_PROVIDER")
    if provider is not None:
        provider = provider.strip().lower()
        if provider not in {"opencode", "openai", "codex"}:
            raise RuntimeError("LLM_PROVIDER must be 'opencode' or 'openai' (alias 'codex').")
    else:
        opencode_configured = bool(os.getenv("OPENCODE_API_KEY", "").strip())
        codex_configured = any(
            os.getenv(name, "").strip()
            for name in ("OPENAI_MODEL", "OPENAI_CODEX_BIN", "OPENAI_CODEX_HOME")
        )
        if opencode_configured and codex_configured:
            raise RuntimeError(
                "Both OpenCode and Codex settings are configured. "
                "Set LLM_PROVIDER explicitly to 'opencode' or 'openai'."
            )
        provider = "openai" if codex_configured else "opencode"

    if provider == "opencode":
        return OpenCodeConfig.from_env()
    return CodexConfig.from_env()
