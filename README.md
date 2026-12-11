# Agent Harness

[![CI](https://github.com/awais786/agent-harness/actions/workflows/ci.yml/badge.svg)](https://github.com/awais786/agent-harness/actions/workflows/ci.yml)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

**Control what AI agents are allowed to do, and keep proof of what really happened.**

Agent Harness is a Python library that sits between an AI agent and the real systems it touches (payments, GitHub, email, APIs). The agent *asks* to do something; the harness decides whether it may, runs it, and records the evidence. It works with any model: OpenAI, Claude, local models, your own loop.

> **Status: pre-alpha (`0.1.0.dev0`).** The core is complete and tested (100% coverage). Not on PyPI yet.

## How it works

```
AI model ──"book EK601, $880"──►  Agent Harness  ──►  your function (real airline)
   ▲                              rules? approval?
   └──── result, or "denied: <reason>" ◄── record everything
```

The model never runs anything itself. Every tool call goes through `run.call(...)`; any "no" comes back to the model as text, so it can adjust.

## A simple example

Python 3.12+. Until it is on PyPI, install from GitHub:

```bash
uv add "agentic-harness-core @ git+https://github.com/awais786/agent-harness#subdirectory=harness"
```

A travel bot with two actions and one rule: economy only, and a ticket over 600 USD needs a person to approve it. The test suite runs this exact code.

<!-- quickstart: tested by harness/tests/test_readme.py -->
```python
import asyncio

from agentic_harness_core import ArgumentLimit, Harness, Policy

harness = Harness.sqlite("flights.db")
harness.register_agent(name="travel-bot")
harness.add_policy(Policy(
    name="booking", action="book_flight",
    description="economy only; over 600 USD needs a human",
    allowed_values={"cabin": ("economy",)},                  # anything else: denied
    limits=(ArgumentLimit(argument="price_usd", max=600),),  # ticket price above 600 USD: needs approval
))
# No policy for cancel_booking, so it is denied (default deny).

@harness.action()
async def book_flight(flight: str, cabin: str, price_usd: int) -> dict:
    """Book a seat on a flight."""
    return {"booked": flight, "price_usd": price_usd}

@harness.action()
async def cancel_booking(booking_id: str) -> dict:
    """Cancel a booking."""
    return {"cancelled": booking_id}

async def main() -> None:
    async with harness.run(agent="travel-bot") as run:
        for action, args in [
            ("book_flight", {"flight": "PK301", "cabin": "economy", "price_usd": 180}),
            ("book_flight", {"flight": "EK601", "cabin": "economy", "price_usd": 880}),
            ("book_flight", {"flight": "QR605", "cabin": "first", "price_usd": 400}),
            ("cancel_booking", {"booking_id": "B-7"}),
        ]:
            result = await run.call(action, args)
            detail = result.result if result.error is None else result.error.message
            print(f"{action:<15} {result.status:<10} {detail}")

asyncio.run(main())
```

Output:

```
book_flight     succeeded  {'booked': 'PK301', 'price_usd': 180}
book_flight     expired    price_usd above 600: economy only; over 600 USD needs a human; no approvers are registered, so nobody can approve
book_flight     denied     cabin is not an allowed value
cancel_booking  denied     no policy for action 'cancel_booking': default deny
```

- **PK301** is economy at 180 USD, so the rule allows it.
- **EK601** costs 880 USD, over the 600 limit, so it needs a person. No approver is registered here, so it expires at once. With approvers it waits: see [Approvals](docs/guide.md#approvals).
- **QR605** asks for first class, which the rule doesn't allow, so it is denied.
- **cancel_booking** has no rule at all, so it is denied.

The harness only compares numbers: `max=600` on `price_usd` means 600 in whatever unit that argument is. Naming the argument with its unit keeps the rule readable.

## What it does

- **Rules** check every call before it runs. No rule means no.
- **Approvals:** a risky call waits for a named person to approve it.
- **Duplicates:** the same idempotency key never runs twice; to do the same thing again on purpose, pass `repeat=2`, `3`, ... (a new approval each time).
- **Unknown outcomes:** a timeout after the other side may have acted is recorded as unknown, never retried blindly; a **reconciler** finds out what happened.
- **Hold while unknown:** an action registered with `hold_while_unknown=(...)` is held, across runs, while an earlier call with the same values for those arguments is still running or unknown; a person who checked settles it with `agent-harness actions resolve`.
- **Verification:** a verifier checks the real system, not the agent's claim.
- **Budgets** per run, and **managed settings** an admin can set so no project can loosen them.
- **Records:** an append-only SQLite log of every request, decision and result.

It is not an LLM, an agent framework or a hosted service. It works with any model.

## Limits

- **One machine.** Everything is in one SQLite file; several machines can't share it.
- **Approvals are made with the `agent-harness` command** by the OS user on the agent's machine, and nobody is notified.
- **Approvals are only as safe as the OS user boundary.** The approver is the OS account running `agent-harness` (from the operating system, not `USER`). Run the agent as a different OS user from the approvers, or it can approve its own requests ([ADR-06](docs/decisions/ADR-06-principals-approval-authentication.md)). If the agent must run as your own user (a coding assistant on your laptop, for example), harness approvals protect nothing: ask in a channel the agent can't answer (such as its host's own permission prompt), and block it from running the decision commands (`agent-harness approvals approve` / `reject`, `agent-harness actions resolve`).
- **Only routed calls are controlled:** close any other route the agent has to the same system.
- **Python 3.12+, async API.** OpenAI and Anthropic tool calls plug in with `dispatch_openai` / `dispatch_anthropic` ([the guide](docs/guide.md#a-real-agent-step-by-step)); anything else calls `run.call(...)` directly.

## What's in this repo

```
harness/                          the Python package: agentic-harness-core
  src/agentic_harness_core/
    core/                         gateway, policies, approvals, idempotency, storage
    connectors/                   OpenAI and Anthropic tool-call helpers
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
uv run python examples/flight_booking/challenge.py  # 15 challenges: double booking, fare change,
                                                    # charged-then-timeout, kill -9, two agents racing,
                                                    # repeat=2 after a rejection
```

## Not built yet

- **Connectors:** MCP server ([#32](../../issues/32); built in [#114](../../pull/114), on hold until there is a use case), Claude Agent SDK ([#33](../../issues/33)), Claude Code hook ([#34](../../issues/34)), and example agents on them ([#35](../../issues/35), [#36](../../issues/36)).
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
