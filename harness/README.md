# agentic-harness-core

**Control what AI agents are allowed to do, and keep proof of what really happened.**

A Python library that sits between an AI agent and the real systems it touches (payments, bookings, GitHub, APIs). The agent *asks* to run an action; the harness checks the rules, waits for a person when a rule says so, runs it, and records the evidence in SQLite. It works with any model and any agent loop: the model never runs anything itself.

> Pre-alpha. Until the first release on PyPI, install from GitHub:
> `uv add "agentic-harness-core @ git+https://github.com/awais786/agent-harness#subdirectory=harness"`

## Example

A travel bot with two actions and one rule: economy only, and a ticket over 600 USD needs a person to approve it.

<!-- quickstart: tested by harness/tests/test_readme.py -->
```python
import asyncio

from agentic_harness_core import ArgumentLimit, Harness, Policy

harness = Harness.sqlite("flights.db")
harness.register_agent(name="travel-bot")
harness.add_policy(
    Policy(
        name="booking",
        action="book_flight",
        description="economy only; over 600 USD needs a human",
        allowed_values={"cabin": ("economy",)},  # anything else: denied
        limits=(
            ArgumentLimit(argument="price_usd", max=600),
        ),  # ticket price above 600 USD: needs approval
    )
)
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

The 880 USD booking needs a person; no approver is registered here, so it expires at once. With approvers it waits until someone runs `agent-harness approvals approve ID`.

## What it does

- **Rules** check every call before it runs. No rule means no.
- **Approvals:** a risky call waits for a named person.
- **Duplicates:** the same idempotency key never runs twice; to do the same thing again on purpose, pass `repeat=2`, `3`, ... (a new approval each time).
- **Unknown outcomes:** a timeout after the other side may have acted is recorded as unknown, never retried blindly; a reconciler finds out.
- **Hold while unknown:** an action registered with `hold_while_unknown=(...)` is held, across runs, while an earlier call with the same values for those arguments is still running or unknown; a person who checked settles it with `agent-harness actions resolve`.
- **Verification:** a verifier checks the real system, not the agent's claim.
- **Budgets** per run, and **managed settings** an admin can set so no project loosens them.
- **Records:** an append-only log of every request, decision and result.

## Limits

Know these before you deploy it:

- **One machine.** Everything is in one SQLite file. Several processes on that machine can share it; several machines can't.
- **Approvals are made with the `agent-harness` command**, by the OS user who runs it, on the agent's machine. Nobody is notified that an approval is waiting.
- **Run the agent as a different OS user from the approvers.** An agent that runs as an approver, or can write the database or config, can approve its own requests ([ADR-06](https://github.com/awais786/agent-harness/blob/main/docs/decisions/ADR-06-principals-approval-authentication.md)).
- **Only routed calls are controlled.** If the agent can reach the same system another way (a shell, a direct API client), close that route.
- **Python 3.12+, async API.** OpenAI and Anthropic tool calls plug in with `dispatch_openai` / `dispatch_anthropic` (`agentic_harness_core.connectors.tool_schema`); anything else calls `run.call(...)` directly. No MCP server yet.

## More

- [Guide](https://github.com/awais786/agent-harness/blob/main/docs/guide.md): a real agent step by step, rules, approvals, unknown outcomes, budgets, the CLI, config layers.
- [Design decisions](https://github.com/awais786/agent-harness/blob/main/docs/decisions/) and [specification](https://github.com/awais786/agent-harness/blob/main/specs/01-harness-spec.md).
- [Source, issues and contributing](https://github.com/awais786/agent-harness).

MIT licensed.
