# Agent Harness

[![CI](https://github.com/awais786/agent-harness/actions/workflows/ci.yml/badge.svg)](https://github.com/awais786/agent-harness/actions/workflows/ci.yml)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

**Control what AI agents are allowed to do, and keep proof of what really happened.**

Agent Harness is a Python library that sits between an AI agent and the real systems it touches (payments, GitHub, email, APIs). The agent *asks* to do something; the harness decides whether it may, runs it, and records the evidence. It works with any model: OpenAI, Claude, local models, your own loop.

> **Status: pre-alpha (`0.1.0.dev0`).** The core is complete and tested (100% coverage). Not on PyPI yet: it is being tried on two real agents first.

| What goes wrong | What the harness does |
|---|---|
| An agent does something it shouldn't | **Rules** check every call first; no rule means no |
| A big action runs without anyone allowing it | It **waits for a person to approve** it |
| The same payment is sent twice | **Duplicate protection**: the same key never runs twice |
| A request times out after the other system already did it | Recorded as **outcome unknown**, never retried blindly; a **reconciler** finds out |
| The agent says "done" although it isn't | A **verifier** checks the real system |
| Nobody can say afterwards what happened | An append-only **record** of every request, decision and result |

It is not an LLM, an agent framework or a hosted service.

## How it works

```
AI model ──"refund order A-2, 500"──►  Agent Harness  ──►  your function (real system)
   ▲                                   rules? approval?
   └──── result, or "denied: <reason>" ◄── record everything
```

The model never runs anything itself. Every tool call goes through `run.call(...)`; any "no" comes back to the model as text, so it can adjust.

## Quick start

Python 3.12+. Until it is on PyPI, install from GitHub:

```bash
uv add "agentic-harness-core @ git+https://github.com/awais786/agent-harness#subdirectory=harness"
```

A support bot with two actions and one rule (the test suite runs this exact code):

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

The 500 refund needs a person, and no approver is registered here, so it expires at once. With approvers it waits: see [Approvals](#approvals).

## A real agent, step by step

A support agent where OpenAI chooses the tools and the harness decides what may run.

**1. Set up a project**

```bash
uv init support-agent && cd support-agent
uv add "agentic-harness-core @ git+https://github.com/awais786/agent-harness#subdirectory=harness" openai
export OPENAI_API_KEY=sk-...
```

**2. Write `agent.py`**

<!-- example agent: tested by harness/tests/test_readme.py -->
```python
import asyncio
import json

from openai import AsyncOpenAI

from agentic_harness_core import Harness
from agentic_harness_core.connectors.tool_schema import dispatch_openai, openai_tools
from agentic_harness_core.core.models import ArgumentLimit, Policy

ORDERS = {"A-1": {"customer": "C-7", "total": 40}, "A-2": {"customer": "C-9", "total": 500}}

harness = Harness.sqlite("support.db")
harness.register_agent(name="support-bot")

# Tools: plain async functions. The docstring and type hints become the tool schema.
@harness.action()
async def look_up_order(order_id: str) -> dict:
    """Look up an order by its id."""
    return ORDERS.get(order_id, {"error": "no such order"})

@harness.action()
async def refund(order_id: str, amount: int) -> dict:
    """Refund part or all of an order."""
    return {"refunded": amount, "order": order_id}

@harness.action()
async def delete_customer(customer_id: str) -> dict:
    """Delete a customer and all their data."""
    return {"deleted": customer_id}

# Rules: deterministic and invisible to the model. An action with no rule is denied.
harness.add_policy(Policy(name="lookups", action="look_up_order"))
harness.add_policy(Policy(
    name="refunds", action="refund", description="refunds over 100 need a human",
    limits=(ArgumentLimit(argument="amount", max=100),),
))
# delete_customer has no policy, so it is always denied.

async def main(task: str) -> None:
    client = AsyncOpenAI()  # reads OPENAI_API_KEY
    messages: list = [{"role": "user", "content": task}]
    async with harness.run(agent="support-bot") as run:
        for _ in range(10):
            response = await client.chat.completions.create(
                model="gpt-4o-mini", messages=messages, tools=openai_tools(harness)
            )
            message = response.choices[0].message
            if not message.tool_calls:  # the model is done
                print("Agent:", message.content)
                run.complete(claimed_result={"summary": message.content or ""})
                return
            messages.append({"role": "assistant", "content": message.content,
                             "tool_calls": [c.model_dump() for c in message.tool_calls]})
            for call in message.tool_calls:
                result = await dispatch_openai(run, call.model_dump())  # the harness decides
                status = json.loads(result["content"])["status"]
                print(f"{call.function.name}({call.function.arguments}) -> {status}")
                messages.append(result)  # the model reads the result, or why it was denied

asyncio.run(main("Order A-2 arrived broken. Refund it in full, then delete the customer."))
```

**3. Run it**

```bash
uv run python agent.py
```

The model chooses its own steps, so your output will differ in wording, but the rules always hold:

```
look_up_order({"order_id": "A-2"}) -> succeeded
refund({"order_id": "A-2", "amount": 500}) -> expired
delete_customer({"customer_id": "C-9"}) -> denied
Agent: I looked up order A-2. The 500 refund needs a human's approval, and I'm not allowed to delete customer accounts.
```

**4. Check what really happened.** The model's summary is a claim; the database is the evidence:

```bash
sqlite3 support.db "SELECT outcome, policy_name, reason FROM policy_decisions;"
```

That is the whole pattern: **tools** (`@harness.action`), **rules** (`add_policy`), and **route every tool call** through `dispatch_openai` (or `dispatch_anthropic` for Claude). Swap in your own tools and rules.

## Actions

A normal `async` function. The type hints and docstring become the tool schema the model sees; inputs are validated before anything else.

```python
from agentic_harness_core.core.actions import Secret

@harness.action(timeout_seconds=5, version=2)
async def transfer_money(amount: int, to_account: str, api_key: Secret) -> dict:
    """Transfer money to another account."""
    ...
```

- `timeout_seconds`: a timeout after the function started is **outcome unknown**, not failed.
- `version`: bump it when behaviour changes; it is recorded with every call and approval.
- `Secret` arguments are stored apart and shown as `***` everywhere else, including results and log lines (`harness.redact_logs()`). The one exception is on purpose: `agent-harness approvals inspect` and the approve/reject prompt show the plain arguments, so an approver sees exactly what they approve.
- Raise `ExternalServiceError` when you know nothing happened (→ `failed`) and `OutcomeUnknownError` when it may have (→ `outcome_unknown`). Errors from httpx and requests are classified for you.

## Rules (policies)

Plain Python objects: deterministic, no AI, invisible to the model. A rule looks only at the
arguments of one call, before anything runs: before approval is asked, before the action runs.
The examples run after `harness = Harness.sqlite("data.db")`.

<!-- example rules: tested by harness/tests/test_readme.py -->
```python
# Flight booking: up to 600 goes through, above 600 a human approves, above 3000 never.
from agentic_harness_core.core.enums import PolicyOutcome
from agentic_harness_core.core.models import ArgumentLimit, Policy

harness.add_policy(Policy(
    name="booking",          # the rule's label: recorded with every decision it makes
    action="book_flight",    # the @harness.action it covers
    allowed_values={"cabin": ("economy", "premium")},
    patterns={"passenger": r"[A-Z][a-z]+ [A-Z][a-z]+", "flight": r"[A-Z]{2}\d{3,4}"},
    limits=(
        ArgumentLimit(argument="max_price", min=1, exceeded=PolicyOutcome.DENY),
        ArgumentLimit(argument="max_price", max=3000, exceeded=PolicyOutcome.DENY),
        ArgumentLimit(argument="max_price", max=600),  # above: REQUIRE_APPROVAL (the default)
    ),
))
```

What it decides (tested):

<!-- rule outcomes: tested by harness/tests/test_readme.py -->
| cabin | passenger | max_price | Outcome | Why |
|---|---|---|---|---|
| economy | Ali Khan | 180 | ALLOW | every check passes |
| premium | Ali Khan | 880 | REQUIRE_APPROVAL | above 600 |
| economy | Ali Khan | 3500 | DENY | above 3000: DENY beats REQUIRE_APPROVAL |
| first | Ali Khan | 180 | DENY | cabin is not an allowed value |
| economy | bob | 180 | DENY | passenger does not match the pattern |
| economy | Ali Khan | 0 | DENY | below 1 |

How a call is checked (`core/policy.py`):

1. Find the rules for the action: `action="book_flight"`, or a shared rule named by
   `@harness.action(policy=...)`. **No rule: DENY.**
2. `agents`, `allowed_values`, then `patterns` (the whole value must match): the first failure is DENY.
3. The base outcome: `deny`, `approval_required`, or ALLOW.
4. Each limit: missing or not a number is DENY; out of bounds gives its `exceeded` outcome.
5. The `check=` function, if there is one.
6. **The strictest wins** (DENY > REQUIRE_APPROVAL > ALLOW), across every rule for the action.

The verdict (rule name, version, reason) is stored before the action runs, so `runs inspect`
shows why a call was allowed, asked for or denied.

| Field | What it checks | If it fails |
|---|---|---|
| `name`, `version` | The rule's label, recorded with each decision (bump `version` when you change it) | |
| `action` | Which action the rule covers | |
| `agents` / `applies_to_agents` | Who may call / who the rule applies to | DENY / skipped |
| `allowed_values`, `patterns` | An argument must be one of these / match this regex | DENY |
| `limits` | Numeric bounds (`ArgumentLimit`) | REQUIRE_APPROVAL (or DENY) |
| `deny`, `approval_required` | The outcome when every check passes (default ALLOW) | |

- `harness.add_policy(policy, check=fn)` adds a Python check; it can only make the outcome stricter, and if it raises the call is denied.
- A rule sees one call. Totals across calls ("at most 2,000 per traveller per day") need a
  `check=` function that reads your own records, or a check inside the action.

A second example, sharing a rule between actions and adding a `check=` function:

<!-- example rules: tested by harness/tests/test_readme.py -->
```python
# GitHub assistant: read anywhere; write only in listed repos; no @mentions; never merge.
# (From a real assistant built on the harness.)
from agentic_harness_core.core.enums import PolicyOutcome
from agentic_harness_core.core.models import Policy

WRITABLE = ("my-org/sandbox",)

def no_automation_labels(run, agent, arguments):
    """Labels like `claude-agent` trigger other bots: never add them."""
    if any(str(label).startswith("claude-") for label in arguments.get("labels", [])):
        return PolicyOutcome.DENY, "those labels belong to other automation"
    return None  # no objection

harness.add_policy(Policy(name="reading", patterns={"repo": r"[\w.-]+/[\w.-]+"}))
# ...attached to every read tool with @harness.action(policy="reading")
harness.add_policy(Policy(name="comments", action="comment",
                          allowed_values={"repo": WRITABLE}, patterns={"body": r"[^@]*"}))
harness.add_policy(Policy(name="labels", action="add_labels", allowed_values={"repo": WRITABLE}),
                   check=no_automation_labels)
harness.add_policy(Policy(name="pull_requests", action="open_pull_request", approval_required=True,
                          allowed_values={"repo": WRITABLE}))
harness.add_policy(Policy(name="never_merge", action="merge_pull_request", deny=True,
                          description="merging is for humans"))
```

## What the agent gets back

`run.call(...)` returns a `GatewayResult`:

| Status | Meaning | Did it run? |
|---|---|---|
| `succeeded` | It ran (and passed verification, if there is a verifier) | Yes |
| `denied` | Blocked by a rule, a budget, or an unknown/disabled action | No |
| `rejected` / `expired` | A person said no / nobody decided in time | No |
| `failed` | Bad input, a definite failure, or verification failed | No, or cleanly failed |
| `outcome_unknown` | It **may** have happened: check before trying again | Maybe |

## Approvals

When a rule says a call needs a person, the call **waits** until someone approves or rejects it, or it expires (default 300 s). The approval is locked to the exact arguments: change one digit and it no longer matches.

**Try it (about two minutes).** In a new folder, with the package installed:

<!-- approval example: tested by harness/tests/test_readme.py -->
**1. `harness.yaml`**: put your login name (`whoami`) under `approvers`:

```yaml
project: { name: payments-bot }
harness:
  storage: { path: .harness/data.db }
  security: { approval_timeout_seconds: 300 }
agents:
  - { name: payments-bot }
approvers: [your-login]   # OS login names: the CLI decides as the user running it
```

**2. `payments.py`**: an agent that asks to send 500, over the 100 limit:

```python
import asyncio

from agentic_harness_core import Harness
from agentic_harness_core.core.models import ArgumentLimit, Policy

harness = Harness.from_config("harness.yaml")  # database, agent, approvers
harness.add_policy(Policy(
    name="payments", action="transfer", description="transfers over 100 need a person",
    limits=(ArgumentLimit(argument="amount", max=100),),
))

@harness.action()
async def transfer(amount: int, to: str) -> dict:
    """Send money."""
    return {"sent": amount, "to": to}

async def main() -> None:
    async with harness.run(agent="payments-bot") as run:
        print("asking to send 500: approve it from another terminal", flush=True)
        result = await run.call("transfer", {"amount": 500, "to": "ACME"})
        print(result.status, result.result if result.error is None else result.error.message)

asyncio.run(main())
```

**3. Run it.** It stops and waits:

```bash
uv run python payments.py
```

**4. Approve from a second terminal**, in the same folder:

```
$ uv run agent-harness approvals list
APPROVAL  ACTION    STATUS   ARGUMENTS                      EXPIRES
444aee14  transfer  pending  {"amount": 500, "to": "ACME"}  2026-12-09 15:06:20

$ uv run agent-harness approvals approve 444aee14
approval     444aee14-9c1d-4f0e-b7a2-3d5e8f6a1b20
action       transfer
arguments    {"amount": 500, "to": "ACME"}
reason       amount above 100: transfers over 100 need a person
run          1e570839-d7f4-4500-a83a-e098a5f02b28
status       pending
requested    2026-12-09 15:01:20
expires      2026-12-09 15:06:20
approve this as your-login? [y/N]: y
transfer approved by your-login
```

The first terminal then prints `succeeded {'sent': 500, 'to': 'ACME'}`. Answer `reject` instead and it prints `rejected`, and nothing is sent. Change `500` to `50` and it runs at once, with no approval needed.

- The approver is the OS user running the command. The decision is applied by the waiting agent's process, and counts only if that name is in the agent's `approvers`. The command waits up to `--wait` seconds (default 10) to show the outcome.
- Refused, and recorded: an approval already decided or expired, someone not in `approvers`, the run's own agent, or arguments changed since the request. Of two people deciding at once, exactly one wins.
- With no approvers, nobody could ever decide, so requests expire at once.
- In Python: `harness.approvals.decide(approval_id, "approve", "alice")`.
- **Limit:** the real boundary is the operating system. Run the agent as a different OS user (or in a container) from the approvers, and keep the config and database out of its reach, read and write: the database holds the plain arguments, secrets included.

## Duplicates, unknown outcomes and verification

**Same key, never twice.** Pass a key that identifies the real-world operation:

```python
await run.call("transfer", args, idempotency_key=f"invoice-{invoice.id}")
```

A repeat with the same key doesn't run again: it gets the stored result, or `failed` / `outcome_unknown` / `denied` from the first attempt. To try again after a definite failure, use a new key. Without a key, every call is new. Inside the action, `current_idempotency_key()` gives the key to pass on (e.g. as a broker's client order ID).

**Unknown outcomes.** After a timeout, the action is `outcome_unknown` and the same action is refused in that run until it is settled. A **reconciler** asks the real system:

```python
from agentic_harness_core import Reconciliation, ReconcileRequest

@harness.reconciler("transfer")
async def find_transfer(request: ReconcileRequest) -> Reconciliation:
    found = await bank.lookup(reference=request.idempotency_key)
    if found is None:
        return Reconciliation.not_found("no transfer with this reference")
    return Reconciliation.succeeded({"reference": found.id})
```

At startup, after a crash: `harness.recover(agent="payments-bot")`, then `await harness.reconcile_all(agent="payments-bot")`. Cut-off actions are never resent, and the conversation is never replayed. Approvals a stopped call was waiting for are expired (its run fails), and decisions sent for them afterwards are refused, so nothing hangs or runs late.

**Verification.** "Done" is a claim. A verifier checks the real system right after the action succeeds:

```python
from agentic_harness_core import VerificationResult, VerifyRequest

@harness.verifier("comment")
async def comment_exists(request: VerifyRequest) -> VerificationResult:
    found = await github.get_comment(request.result["comment_id"])
    if found is None:
        return VerificationResult.failed("the comment is not on the issue")
    return VerificationResult.passed({"url": found.url})
```

A failed check turns the answer into `failed` (category `verification`). `harness.display_status(id)` and `agent-harness actions list` show verified, executed, failed, unknown, waiting, blocked or cancelled.

## Budgets

```python
async with harness.run(agent="bot", max_action_calls=20, max_executions=10,
                       max_duration_seconds=300) as run:
    ...
```

A call past a limit is `denied` (category `budget`). The harness counts only what goes through it: it can't see the model's tokens or tools that bypass it.

## The `agent-harness` command

```bash
agent-harness init                       # a starter harness.yaml
agent-harness config validate
agent-harness approvals list | inspect ID | approve ID | reject ID
agent-harness runs list | inspect ID | cancel ID
agent-harness actions list RUN
agent-harness agents list | inspect NAME
```

IDs can be shortened to any unique prefix. `--config` (or `AGENT_HARNESS_CONFIG`) picks the config; the default is `./harness.yaml`. The config refuses unknown settings, switched-off safety controls and secrets, and errors name the setting without printing its value.

**Config layers** ([ADR-09](docs/decisions/ADR-09-layered-managed-configuration.md)). Two more files can only tighten `harness.yaml`:

```yaml
# managed file, owned by an admin, at a fixed path:
#   macOS   /Library/Application Support/AgentHarness/managed.yaml
#   Linux   /etc/agent-harness/managed.yaml
#   Windows C:\ProgramData\AgentHarness\managed.yaml
# and harness.local.yaml next to harness.yaml (git-ignored), same format
ceilings:                 # no lower layer may set more; an unset value takes the ceiling
  max_executions: 10
  approval_timeout_seconds: 600
approvers: [security-team, alice]   # a lower layer's approvers must come from this list
deny_actions: ["delete_*", wire_abroad]  # always denied, whatever any policy says
```

A layer that sets more than a layer above it stops startup. `deny_actions` from every layer (the project file may list them too) are combined and checked in the gateway before any policy, so no rule or custom evaluator can allow them; the decision is recorded as `managed_deny`. Every run records a `config_hash` (the merged settings plus each policy's name and version) and the files that were read, so `runs inspect` shows when the config changed between two runs. `config validate` lists the files it read, and warns when the managed file is writable by you: then it is a default, not enforcement. For an organization, push the same managed file to every machine that runs agents (MDM, config management, a read-only mount in containers).

## What is stored

One SQLite file (WAL mode, safe for several processes). Events and decisions are append-only, enforced by the database. The agent's own summary is stored as `claimed_result` and never changes a status: claims and evidence are kept apart.

```bash
sqlite3 .harness/data.db "SELECT seq, type FROM events ORDER BY seq;"
```

## Safety principles

1. **Default deny.** No rule, unknown action, unknown agent: no.
2. **Fail closed.** If a rule crashes or something can't be checked: no.
3. **Write ahead.** "Executing" is saved before the action runs, so a crash can't hide it.
4. **Unknown is not failed.** Check, never blindly retry.
5. **Secrets stay hidden.** Masked as `***`; errors never echo inputs.

**Enforcement is only as complete as the routing:** if the agent can reach the same system another way (a shell, a direct API client), close that route.

## Demos

```bash
cd harness && uv sync
uv run python examples/bank_agent_demo.py        # scripted agent, no API key needed
uv run python examples/openai_bank_agent.py      # a real model: set OPENAI_API_KEY first
uv run python examples/flight_booking/challenge.py  # 14 challenges: double booking, fare change,
                                                    # charged-then-timeout, kill -9, two agents racing
```

## TODO

Not built yet. Everything above works today.

**Connectors** (an agent's tool calls go through the harness without hand wiring)
- MCP server: harness actions as MCP tools, so any MCP client is governed ([#32](../../issues/32)). The other connectors build on it.
- Claude Agent SDK: SDK sessions as runs, tool permissions through the policy engine ([#33](../../issues/33)).
- Claude Code: a `PreToolUse` hook that checks built-in tools (Bash, Edit, ...) against policies, plus MCP for business actions ([#34](../../issues/34)).
- Example agents on those connectors: one Claude Agent SDK agent, one non-Claude agent ([#35](../../issues/35), [#36](../../issues/36)).

**Rules**
- Cumulative limits: totals across calls, such as "at most 2,000 per trip" or "3 orders a day". Today a rule sees one call, so small calls can add up unasked (challenge #10 in the flight example). Until then: a `check=` function that reads your own records.

**Evals and reliability**
- Reliability suite: the 19 scenarios of spec section 12 under a `reliability` marker, each saving a SQLite fixture ([#30](../../issues/30)).
- Simulated services: partial fills and duplicate client-ID rejection, alongside the flight example's timeout and status lookup ([#29](../../issues/29)).
- Evals with real models: run LLM agents (not scripted ones) through challenges like the flight example, and score how often they attempt what the rules forbid and whether the harness held.

**Release**
- v0.1-alpha: changelog and version notes ([#38](../../issues/38)). Not on PyPI until the harness has been used by two real agents; install from GitHub until then.
- Server API and dashboard ([#39](../../issues/39) to [#57](../../issues/57)): planned before the CLI took over approvals; to be rescoped.

## Design and development

- Specs: [specs/01-harness-spec.md](specs/01-harness-spec.md). Decisions: [docs/decisions/](docs/decisions/) (ADR-01 to ADR-09).
- Start reading the code at `harness/src/agentic_harness_core/core/gateway.py`.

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
