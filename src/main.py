import asyncio
from pathlib import Path
from profile import run

import click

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
        print(f"Using OpenCode model: {config_model.model}")

        task = asyncio
        
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(prompt)


if __name__ == "__main__":
    main()
