import os
import uuid
from dataclasses import dataclass, field, replace

from dotenv import find_dotenv, load_dotenv
from openai import AsyncOpenAI, OpenAI


@dataclass(frozen=True)
class OpenCodeConfig:
    """OpenCode API settings loaded from the environment or a .env file."""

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


def get_verifier_config(config: OpenCodeConfig) -> OpenCodeConfig:
    """Reuse the provider credentials, with an optional independent verifier model."""
    model = os.getenv("VERIFIER_MODEL", config.model).strip()
    model = model.removeprefix("opencode-go/" if config.plan == "go" else "opencode/")
    if not model:
        raise RuntimeError("VERIFIER_MODEL must not be empty when configured.")
    return replace(config, model=model, session_id=str(uuid.uuid4()))


def get_config_llm() -> OpenCodeConfig:
    """Load OpenCode settings without making an API request."""
    return OpenCodeConfig.from_env()
