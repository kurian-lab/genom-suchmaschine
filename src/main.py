import asyncio
import errno
from pathlib import Path


import click
from click.core import ParameterSource
from openai import OpenAIError

from agents.sucher.inputs import TabularInputs, discover_input_paths
from agents.sucher.sucher import Sucher
from agents.sucher.tools import ToolRuntime
from config import get_config_llm


@click.command()
@click.option(
    "--prompt",
    required=True,
    help="Literal text or a path to a UTF-8 text file.",
)
@click.option("--input", "input_files", multiple=True,
              type=click.Path(exists=True, dir_okay=False, readable=True, path_type=Path),
              help="Attach a CSV, TSV, XLSX or XLS file; repeat for multiple files.")
@click.option("--input-batch-size", type=click.IntRange(min=1), default=25, show_default=True,
              help="Rows per automatic input batch; all rows are retained.")
@click.option(
    "--allow-partial-search", is_flag=True,
    help="Explicitly allow capped searches and a partial shortlist instead of full collection.",
)
@click.option("--skill-timeout", type=click.FloatRange(min=0, min_open=True), default=None,
              help="Optional per-skill deadline in seconds; no deadline by default.")
@click.option("--timeout", type=click.FloatRange(min=0, min_open=True), default=None,
              help="Optional whole-run deadline in seconds; no deadline by default.")
@click.option("--progress-interval", type=click.FloatRange(min=0, min_open=True), default=30.0,
              show_default=True, help="Seconds between terminal progress updates; cannot be combined with --quiet-progress.")
@click.option("--quiet-progress", is_flag=True,
              help="Hide periodic progress messages; cannot be combined with --progress-interval.")
def main(prompt: str, allow_partial_search: bool, skill_timeout: float | None,
         timeout: float | None, progress_interval: float, quiet_progress: bool,
         input_files: tuple[Path, ...], input_batch_size: int) -> None:
    interval_source = click.get_current_context().get_parameter_source("progress_interval")
    if quiet_progress and interval_source is not ParameterSource.DEFAULT:
        raise click.UsageError("--quiet-progress cannot be combined with --progress-interval.")

    sources = list(input_files)
    prompt_base = Path.cwd()
    try:
        path = Path(prompt)
        try:
            prompt_is_file = path.is_file()
        except OSError as exc:
            if exc.errno != errno.ENAMETOOLONG:
                raise
            prompt_is_file = False
        if prompt_is_file:
            if path.suffix.lower() in {".csv", ".tsv", ".xlsx", ".xls"}:
                sources.append(path)
                prompt = (
                    "Inspect the attached table, describe its structure, and identify data-quality "
                    "issues. Retain a task outcome for every row; no specific transformation was requested."
                )
            else:
                prompt_base = path.resolve().parent
                prompt = path.read_text(encoding="utf-8")
        if not sources:
            sources = discover_input_paths(prompt, prompt_base)
    except (OSError, UnicodeError, ValueError) as exc:
        raise click.ClickException(f"Cannot read input: {exc}") from exc

    prepared_runtime = None
    if sources:
        # Only user-selected or explicitly named local tables cross this boundary.
        unique_sources = list(dict.fromkeys(source.absolute() for source in sources))
        prepared_runtime = ToolRuntime(allow_partial_search=allow_partial_search,
                                       skill_timeout=skill_timeout)
        manager = TabularInputs(prepared_runtime.workspace, batch_size=input_batch_size)
        try:
            manifest = manager.stage(unique_sources)
        except Exception as exc:
            raise click.ClickException(f"Cannot prepare attached table: {exc}") from exc
        prepared_runtime.inputs = manager
        click.echo(
            f"Staged {manifest['total_rows']} input rows from {len(manifest['inputs'])} file(s) "
            f"in {len(manifest['batches'])} batch(es). Originals are preserved.", err=True,
        )

    try:
        config_model = get_config_llm()
        
        click.echo(f"Using: {config_model.model}", err=True)
        
        options = {"progress": not quiet_progress, "progress_interval": progress_interval}
        if prepared_runtime is not None:
            options["runtime"] = prepared_runtime
        elif allow_partial_search or skill_timeout is not None:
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
