import asyncio
import json
from importlib.resources import files

from agents.sucher.tools import TOOLS, ToolRuntime
from config import OpenCodeConfig


class Sucher:
    """Run Sucher with repository skills and public-web research tools."""

    def __init__(self, config_model: OpenCodeConfig, *, runtime: ToolRuntime | None = None,
                 timeout: float = 900) -> None:
        if timeout <= 0:
            raise ValueError("Agent timeout must be positive")
        self.config_model = config_model
        self.runtime = runtime or ToolRuntime()

        self.timeout = timeout
        self.partial_reason: str | None = None
        self.tool_calls = 0
        self.research_steps = 0

    async def run(self, prompt: str) -> str:
        self.partial_reason = None
        self.tool_calls = 0
        self.research_steps = 0
        try:
            async with asyncio.timeout(self.timeout):
                return await self._run(prompt)
        except TimeoutError as exc:
            self.partial_reason = f"Agent time limit reached ({self.timeout:g}s)"
            self._save_status()
            raise RuntimeError(f"Sucher exceeded its {self.timeout:g}s time limit; partial evidence: {self.runtime.workspace}") from exc

    def _save_status(self, response_written: bool = False) -> None:
        self.runtime._save("status.json", json.dumps({
            "status": "partial" if self.partial_reason else "finished",
            "reason": self.partial_reason,
            "tool_calls": self.tool_calls,
            "research_steps": self.research_steps,
            "response_file": "response.md" if response_written else None,
        }, indent=2))

    def _save_response(self, content: str) -> str:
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


    async def _run(self, prompt: str) -> str:
        instructions = files("agents.sucher").joinpath("AGENTS.md").read_text(encoding="utf-8")
        instructions += "\n\n## Installed skills\n" + self.runtime.catalog()
        messages = [
            {"role": "system", "content": instructions},
            {"role": "user", "content": prompt},
        ]
        async with self.config_model.async_client() as client:
            while True:
                response = await client.chat.completions.create(
                    model=self.config_model.model, messages=messages,
                    tools=TOOLS, tool_choice="auto",
                )
                self.research_steps += 1
                message = self._message(response)
                calls = getattr(message, "tool_calls", None) or []
                if not calls:
                    return self._save_response(self._content(message))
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

