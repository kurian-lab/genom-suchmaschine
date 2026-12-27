import asyncio
from pathlib import Path


import click
from openai import OpenAIError

from agents.sucher.sucher import Sucher
from config import get_config_llm


@click.command()
@click.option(
    "--prompt",
    required=True,
    help="Literal text or a path to a UTF-8 text file.",
)
def main(prompt: str) -> None:
    try:
        path = Path(prompt)
        if path.is_file():
            prompt = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise click.ClickException(f"Cannot read file: {exc}") from exc

    try:
        config_model = get_config_llm()
        
        click.echo(f"Using: {config_model.model}", err=True)
        
        agent = Sucher(config_model)
        task = asyncio.run(agent.run(prompt))
        if agent.partial_reason:
            click.echo(f"Warning: Partial report — {agent.partial_reason}", err=True)
        click.echo(f"Research evidence: {agent.runtime.workspace}", err=True)
        
    except (RuntimeError, OpenAIError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(task)


if __name__ == "__main__":
    main()
