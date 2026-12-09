# agentic-harness-core (Python package)

Part 1 of [Agent Harness](../README.md): core library, connectors, CLI and the optional Management API.

## Development

```bash
cd harness
uv sync                      # create .venv with dev tools
uv run pytest                # tests + coverage
uv run ruff check .          # lint
uv run ruff format --check . # formatting
uv run mypy                  # types (strict for agentic_harness_core.core)
```

See [specs/01-harness-spec.md](../specs/01-harness-spec.md) and [docs/decisions/](../docs/decisions/).
