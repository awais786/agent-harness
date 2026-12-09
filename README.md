# Agent Harness

An open-source, Python-first execution-control layer for AI agents.

The agent decides *what* it wants to do; the harness decides *whether and how* registered actions may execute. It adds deterministic controls around agent-initiated actions: policy enforcement, human approval bound to exact arguments, budgets, duplicate protection, failure classification, reconciliation of uncertain outcomes, and verification of business results. It works with any agent runtime (Claude Agent SDK, Claude Code, OpenAI-style tool loops, others) through connectors.

**Status:** pre-alpha (`0.1.0.dev0`). Working today: actions, the policy engine, the Action Gateway, the append-only evidence log, and OpenAI/Anthropic tool-call connectors. Not yet: approvals, the MCP connector, the CLI. Not on PyPI yet.

## Install

The package is **`agentic-harness-core`**; you import it as `agentic_harness_core`. Until it is on PyPI, install it from GitHub (Python 3.12+):

```bash
uv add "agentic-harness-core @ git+https://github.com/awais786/agent-harness#subdirectory=harness"
# or: pip install "agentic-harness-core @ git+https://github.com/awais786/agent-harness#subdirectory=harness"
```

```python
from agentic_harness_core import Harness
from agentic_harness_core.core.models import Policy

harness = Harness.sqlite("data.db")
harness.register_agent(name="helper")
harness.add_policy(Policy(name="greetings", action="say_hello"))  # no policy = denied

@harness.action()
async def say_hello(name: str) -> dict:
    """Greet someone."""
    return {"message": f"Hello {name}"}

async with harness.run(agent="helper") as run:
    result = await run.call("say_hello", {"name": "team"})   # an agent's tool call lands here
```

## Two parts

| Part | What | Spec |
|---|---|---|
| 1. Python harness | Core library, connectors, CLI, optional Management API | [specs/01-harness-spec.md](specs/01-harness-spec.md) |
| 2. Dashboard | React + TypeScript UI over the Management API | [specs/02-dashboard-spec.md](specs/02-dashboard-spec.md) |

## Documents

- **Architecture decisions:** [docs/decisions/](docs/decisions/) (ADR-01 to ADR-08, accepted)
- **Tickets:** [docs/agent-harness-tickets.md](docs/agent-harness-tickets.md), tracked as [GitHub issues](../../issues) across milestones M0–M8
- **Contributor and agent rules:** [CLAUDE.md](CLAUDE.md)
- **Contributing:** [CONTRIBUTING.md](CONTRIBUTING.md) · **Security:** [SECURITY.md](SECURITY.md)

## See it work

```bash
cd harness
uv sync
uv run python examples/bank_agent_demo.py
```

A scripted agent tries seven things against a pretend bank: normal transfers, one over the approval limit, a forbidden action, bad input, an unknown action, and a wire that times out after the money left. The output shows what the harness allowed, blocked or flagged, compared with what the agent claims.

### With a real AI model

```bash
cd harness
cp .env.example .env    # then put your key in .env (git-ignored, never committed)
uv run python examples/openai_bank_agent.py
```

Or without a file: `OPENAI_API_KEY=sk-... uv run python examples/openai_bank_agent.py`.

The model decides which tools to call; every call goes through the harness. Set `OPENAI_MODEL` to choose a model (default `gpt-4o-mini`), or `OPENAI_BASE_URL` for any OpenAI-compatible server such as Ollama.

## Development

```bash
cd harness
uv sync
uv run pytest
```

See [harness/README.md](harness/README.md) for lint and type checks.

## Planned releases

| Release | Contents |
|---|---|
| v0.1-alpha | Core, CLI, tool-schema / MCP / Claude Agent SDK / Claude Code connectors, Claude and non-Claude examples, reliability suite |
| v0.2 | Read-only Management API + Dashboard v0.1 |
| v0.3 | Authentication; approve, cancel and reconcile from API and dashboard |

## Technology

Python 3.12+, uv, Pydantic, asyncio, SQLite, Typer, pytest. Dashboard: React, TypeScript, Vite, Tailwind, shadcn/ui, TanStack Query.

## License

MIT
