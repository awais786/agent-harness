# Contributing

Thanks for helping. Agent Harness is a safety layer, so changes are held to a high bar.

## Before you start

- Read the specs in [specs/](specs/) and the accepted decisions in [docs/decisions/](docs/decisions/).
- Accepted ADRs are binding. If your change needs a different decision, open an issue proposing an ADR change first.
- Pick or open a GitHub issue. One issue per change, one pull request per issue.

## Development setup

```bash
cd harness
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv run mypy
```

CI runs the same commands on Python 3.12 and 3.13.

## Rules

- `agentic_harness_core.core` must not import `anthropic`, `openai`, `mcp`, `fastapi` or any agent framework.
- Security-sensitive code (gateway, policy, approvals, idempotency, redaction, auth) needs tests written first and a human review.
- Never log or emit secret values; use redacted fields (ADR-05).
- mypy runs in strict mode. Keep `# type: ignore` rare and specific.

## Pull requests

- Reference the issue (`Closes #NN`) and keep the PR focused on it.
- Include tests; CI must be green.
- Describe any security impact in the PR description.
