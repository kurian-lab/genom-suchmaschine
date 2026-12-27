# Genom Suchmaschine

## OpenCode configuration

Install dependencies and create your local configuration:

```sh
uv sync
cp .env.example .env
```

Set `OPENCODE_API_KEY` in `.env` to your own key. Use `OPENCODE_PLAN=console`
(the default) or `OPENCODE_PLAN=go` for a Go subscription. Model and endpoint
defaults match the selected plan; override them with `OPENCODE_MODEL` and
`OPENCODE_BASE_URL` if needed. `OPENCODE_SESSION_ID` is optional.

The command searches for `.env` in the current directory and its parents.
Existing environment variables take precedence. Keep `.env` private; it is
ignored by Git.

`get_config_llm()` in `src/config.py` returns an `OpenCodeConfig` with model
settings and a `client()` method that creates an OpenAI SDK client for OpenCode.
Loading configuration does not make an API request. The CLI currently loads
these settings and prints the prompt; it does not yet send it to the model.

## Usage

Run the command from the project directory using uv:

```sh
uv run gsm --prompt "Hello world"
```


You can also pass an existing file path to print its UTF-8 contents:

```sh
uv run gsm --prompt ./input.txt
```

Arguments that do not point to an existing file are printed as literal text.

To make `gsm` available outside the project, install it as a uv tool:

```sh
uv tool install .
gsm --prompt "Hello world"
```

If your shell cannot find `gsm`, run `uv tool update-shell` and restart your shell.

For usage information:

```sh
uv run gsm --help
```
