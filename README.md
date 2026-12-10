# Agent Harness

[![CI](https://github.com/awais786/agent-harness/actions/workflows/ci.yml/badge.svg)](https://github.com/awais786/agent-harness/actions/workflows/ci.yml)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

**Control what AI agents are allowed to do, and keep proof of what really happened.**

Agent Harness is a Python library that sits between an AI agent and the real systems it touches (payments, GitHub, email, APIs). The agent *asks* to do something; the harness decides whether it may, runs it, and records the evidence. It works with any model: OpenAI, Claude, local models, your own loop.

> **Status: pre-alpha (`0.1.0.dev0`).** The core is complete and tested (100% coverage). Not on PyPI yet.

## How it works

```
AI model ──"refund order A-2, 500"──►  Agent Harness  ──►  your function (real system)
   ▲                                   rules? approval?
   └──── result, or "denied: <reason>" ◄── record everything
```

The model never runs anything itself. Every tool call goes through `run.call(...)`; any "no" comes back to the model as text, so it can adjust.

## A simple example

Python 3.12+. Until it is on PyPI, install from GitHub:

```bash
uv add "agentic-harness-core @ git+https://github.com/awais786/agent-harness#subdirectory=harness"
```

A support bot with two actions and one rule. The test suite runs this exact code.

<!-- quickstart: tested by harness/tests/test_readme.py -->
```python
import asyncio

from agentic_harness_core import Harness
from agentic_harness_core.core.models import ArgumentLimit, Policy

harness = Harness.sqlite("quickstart.db")
harness.register_agent(name="support-bot")
harness.add_policy(Policy(
    name="refunds", action="refund",
    description="refunds over 100 need a human",
    limits=(ArgumentLimit(argument="amount", max=100),),   # above 100: needs approval
))
# No policy for delete_customer, so it is denied (default deny).

@harness.action()
async def refund(order_id: str, amount: int) -> dict:
    """Refund a customer's order."""
    return {"refunded": amount, "order": order_id}

@harness.action()
async def delete_customer(customer_id: str) -> dict:
    """Delete a customer record."""
    return {"deleted": customer_id}

async def main() -> None:
    async with harness.run(agent="support-bot") as run:
        for action, args in [
            ("refund", {"order_id": "A-1", "amount": 40}),
            ("refund", {"order_id": "A-2", "amount": 500}),
            ("delete_customer", {"customer_id": "C-9"}),
            ("refund", {"order_id": "A-3", "amount": "lots"}),
        ]:
            result = await run.call(action, args)
            detail = result.result if result.error is None else result.error.message
            print(f"{action:<16} {result.status:<18} {detail}")

asyncio.run(main())
```

Output:

```
refund           succeeded          {'refunded': 40, 'order': 'A-1'}
refund           expired            amount above 100: refunds over 100 need a human; no approvers are registered, so nobody can approve
delete_customer  denied             no policy for action 'delete_customer': default deny
refund           failed             invalid arguments for refund: amount: Input should be a valid integer, unable to parse string as an integer
```

The 500 refund needs a person, and no approver is registered here, so it expires at once. With approvers it waits: see [Approvals](docs/guide.md#approvals).

## What it does

- **Rules** check every call before it runs. No rule means no.
- **Approvals:** a risky call waits for a named person to approve it.
- **Duplicates:** the same idempotency key never runs twice.
- **Unknown outcomes:** a timeout after the other side may have acted is recorded as unknown, never retried blindly; a **reconciler** finds out what happened.
- **Verification:** a verifier checks the real system, not the agent's claim.
- **Budgets** per run, and **managed settings** an admin can set so no project can loosen them.
- **Records:** an append-only SQLite log of every request, decision and result.

It is not an LLM, an agent framework or a hosted service. It works with any model.

## What's in this repo

```
harness/                          the Python package: agentic-harness-core
  src/agentic_harness_core/
    core/                         gateway, policies, approvals, idempotency, storage
    cli/                          the agent-harness command
  examples/                       runnable demos (below)
  tests/                          100% coverage, including every README and guide example
docs/guide.md                     the full guide: rules, approvals, unknown outcomes, CLI, config
docs/decisions/                   ADR-01 to ADR-09, the design decisions
specs/01-harness-spec.md          the specification
```

Where to read next:

- [The guide](docs/guide.md): a real OpenAI agent step by step, [rules](docs/guide.md#rules-policies), [approvals](docs/guide.md#approvals), [duplicates and unknown outcomes](docs/guide.md#duplicates-unknown-outcomes-and-verification), [budgets](docs/guide.md#budgets), [the `agent-harness` command and config layers](docs/guide.md#the-agent-harness-command).
- The code: start at `harness/src/agentic_harness_core/core/gateway.py`, the one place every call goes through.

## Demos

```bash
cd harness && uv sync
uv run python examples/bank_agent_demo.py        # scripted agent, no API key needed
uv run python examples/openai_bank_agent.py      # a real model: set OPENAI_API_KEY first
uv run python examples/flight_booking/challenge.py  # 14 challenges: double booking, fare change,
                                                    # charged-then-timeout, kill -9, two agents racing
```

## Not built yet

- **Connectors:** MCP server ([#32](../../issues/32)), Claude Agent SDK ([#33](../../issues/33)), Claude Code hook ([#34](../../issues/34)), and example agents on them ([#35](../../issues/35), [#36](../../issues/36)).
- **Cumulative limits:** totals across calls ("at most 2,000 per trip"). Today a rule sees one call ([#103](../../issues/103)).
- **Reliability suite** ([#30](../../issues/30)), richer simulated services ([#29](../../issues/29)), and evals with real models ([#104](../../issues/104)).
- **Release:** v0.1-alpha notes ([#38](../../issues/38)); PyPI after two real agents use it. The server API and dashboard ([#39](../../issues/39) to [#57](../../issues/57)) are to be rescoped.

## Development

```bash
cd harness
uv sync
uv run pytest                # tests + coverage (kept at 100%)
uv run ruff check . && uv run ruff format --check .
uv run mypy                  # strict
```

One issue per change, one PR per issue: see [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md). Feedback welcome in [issues](../../issues).

## License

[MIT](LICENSE)
