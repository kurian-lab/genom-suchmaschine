import asyncio
from pathlib import Path


import click
from openai import OpenAIError

from agents.sucher.sucher import Sucher
from agents.sucher.tools import ToolRuntime
from config import get_config_llm


@click.command()
@click.option(
    "--prompt",
    required=True,
    help="Literal text or a path to a UTF-8 text file.",
)
@click.option(
    "--allow-partial-search", is_flag=True,
    help="Explicitly allow capped searches and a partial shortlist instead of full collection.",
)
@click.option("--skill-timeout", type=click.FloatRange(min=0, min_open=True), default=None,
              help="Optional per-skill deadline in seconds; no deadline by default.")
@click.option("--timeout", type=click.FloatRange(min=0, min_open=True), default=None,
              help="Optional whole-run deadline in seconds; no deadline by default.")
@click.option("--progress-interval", type=click.FloatRange(min=0, min_open=True), default=30.0,
              show_default=True, help="Seconds between terminal progress updates (stderr).")
@click.option("--quiet-progress", is_flag=True, help="Hide periodic progress messages.")
def main(prompt: str, allow_partial_search: bool, skill_timeout: float | None,
         timeout: float | None, progress_interval: float, quiet_progress: bool) -> None:
    try:
        path = Path(prompt)
        if path.is_file():
            prompt = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise click.ClickException(f"Cannot read file: {exc}") from exc

    try:
        config_model = get_config_llm()
        
        click.echo(f"Using: {config_model.model}", err=True)
        
        options = {"progress": not quiet_progress, "progress_interval": progress_interval}
        if allow_partial_search or skill_timeout is not None:
            options["runtime"] = ToolRuntime(allow_partial_search=allow_partial_search,
                                             skill_timeout=skill_timeout)
        if timeout is not None:
            options["timeout"] = timeout
        agent = Sucher(config_model, **options)
        task = asyncio.run(agent.run(prompt))
        if agent.partial_reason:
            click.echo(f"Warning: Partial report — {agent.partial_reason}", err=True)
        click.echo(f"Research evidence: {agent.runtime.workspace}", err=True)
        
    except (RuntimeError, OpenAIError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(task)


if __name__ == "__main__":
    main()
