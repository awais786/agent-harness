# Agent Harness

[![CI](https://github.com/awais786/agent-harness/actions/workflows/ci.yml/badge.svg)](https://github.com/awais786/agent-harness/actions/workflows/ci.yml)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

**Control what AI agents are allowed to do, and keep proof of what really happened.**

Agent Harness is an open-source Python library that sits between an AI agent and the real systems it touches: payments, files, email, APIs. The agent decides *what* it wants to do; the harness decides *whether and how* it may happen, runs it, and records the evidence.

It works with any model or agent runtime: OpenAI, Claude, local models, your own loop.

> **Status: pre-alpha (`0.1.0.dev0`), shared for review.** The core works and is tested (500+ tests, 100% coverage). Approvals, the MCP connector and the CLI are not built yet. Not on PyPI yet. See [Status](#status-and-roadmap) and [Feedback we are looking for](#feedback-we-are-looking-for).

---

## Contents

- [Why](#why)
- [How it works](#how-it-works)
- [Quick start](#quick-start)
- [Build your own agent, step by step](#build-your-own-agent-step-by-step)
- [Example rule sets](#example-rule-sets)
- [Core concepts](#core-concepts)
- [Actions](#actions)
- [Policies](#policies)
- [What the agent gets back](#what-the-agent-gets-back)
- [Approvals](#approvals)
- [Budgets](#budgets)
- [Duplicate protection](#duplicate-protection)
- [Unknown outcomes and reconciliation](#unknown-outcomes-and-reconciliation)
- [Verification](#verification)
- [Config file](#config-file)
- [Connecting an AI model](#connecting-an-ai-model)
- [Evidence: what is stored](#evidence-what-is-stored)
- [Safety principles](#safety-principles)
- [Status and roadmap](#status-and-roadmap)
- [Demos](#demos)
- [Repository layout](#repository-layout)
- [Design decisions](#design-decisions)
- [Feedback we are looking for](#feedback-we-are-looking-for)
- [Development](#development)

---

## Why

Agents now call tools that change real things. Every team ends up hand-building the same safeguards, and usually gets some of them wrong:

| What goes wrong | What the harness does |
|---|---|
| A sensitive action runs without anyone allowing it | Every call is checked against deterministic rules first |
| The same payment is submitted twice | Each action gets a key derived by the harness (duplicate protection is on the roadmap) |
| A request times out after the other system already did it | Recorded as **outcome unknown**, never "failed", so nobody retries blindly |
| The agent says "done" although it failed | The agent's claim is stored apart from the evidence |
| Nobody can say afterwards what happened | An append-only log of every request, decision and result |

**What it is not:** not an LLM, not an agent framework (it doesn't replace LangGraph, the Claude Agent SDK, etc.), not a hosted service. It is the safety and record-keeping layer *between* an agent and the world.

## How it works

```
┌──────────────────────── your Python program ────────────────────────┐
│                                                                     │
│   AI model ──"refund order A-2, 500"──►  Agent Harness              │
│   (any)                                  1. run still active?       │
│     ▲                                    2. action registered?      │
│     │                                    3. inputs valid?           │
│     │                                    4. record the request      │
│     │                                    5. action switched on?     │
│     │                                    6. ask the policy          │
│     │                                    7. save "executing" first  │
│     │                                    8. run with timeout,       │
│     │                                       record the result       │
│     │                                          │                    │
│     └──── result, or "denied: <reason>" ◄──────┘──► your function   │
│                                                     (real system)   │
└─────────────────────────────────────────────────────────────────────┘
```

The model never runs anything itself. It only asks. Any "no" stops the call and the model gets the reason back as text, so it can adjust or tell the user. There is no other path to run a registered action.

## Quick start

Install (Python 3.12+). The package is **`agentic-harness-core`**, imported as `agentic_harness_core`. Until it is on PyPI, install from GitHub:

```bash
uv add "agentic-harness-core @ git+https://github.com/awais786/agent-harness#subdirectory=harness"
# or: pip install "agentic-harness-core @ git+https://github.com/awais786/agent-harness#subdirectory=harness"
```

A support bot with two actions and one rule (this exact code is run by the test suite):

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

The 500 refund needs a human. No approver is registered in this example, so it expires at once instead of waiting. With an approver, the call waits for their signed decision: see [Approvals](#approvals).

In a real agent, `run.call(...)` is what each of the model's tool calls turns into. See [Connecting an AI model](#connecting-an-ai-model).

## Build your own agent, step by step

A complete support agent: the model (OpenAI) reads a customer's request and decides which tools to call; the harness decides what may run. About 60 lines, in your own project. The harness repo itself never changes.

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

## Example rule sets

Rules for agents people commonly build. Each block runs as-is after `harness = Harness.sqlite("data.db")` (they are tested too).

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

<!-- example rules: tested by harness/tests/test_readme.py -->
```python
# Deployments: staging is fine, production needs a human, nothing else exists.
from agentic_harness_core.core.enums import PolicyOutcome
from agentic_harness_core.core.models import Policy

def production_needs_a_human(run, agent, arguments):
    if arguments.get("environment") == "production":
        return PolicyOutcome.REQUIRE_APPROVAL, "production deploys need a human"
    return None

harness.add_policy(Policy(name="deploys", action="deploy",
                          allowed_values={"environment": ("staging", "production")}),
                   check=production_needs_a_human)
```

<!-- example rules: tested by harness/tests/test_readme.py -->
```python
# Different limits per agent on the same action.
from agentic_harness_core.core.models import ArgumentLimit, Policy

harness.add_policy(Policy(name="payroll", action="transfer_money",
                          applies_to_agents=frozenset({"payroll-bot"}),
                          limits=(ArgumentLimit(argument="amount", max=100_000),)))
harness.add_policy(Policy(name="invoices", action="transfer_money",
                          applies_to_agents=frozenset({"invoice-bot"}),
                          limits=(ArgumentLimit(argument="amount", max=5_000),)))
# Any other agent calling transfer_money is denied: no policy applies to it.
```

<!-- example rules: tested by harness/tests/test_readme.py -->
```python
# Email: only to your own company, and every send needs a human.
from agentic_harness_core.core.models import Policy

harness.add_policy(Policy(name="emails", action="send_email",
                          patterns={"to": r"[\w.+-]+@example\.com"},
                          approval_required=True,
                          description="emails need a human"))
harness.add_policy(Policy(name="drafts", action="create_draft"))  # drafting is always fine
```

## Core concepts

| Term | What it is | Example |
|---|---|---|
| **Agent** | A registered AI worker, with a name | `support-bot` |
| **Run** | One job by one agent, from start to finish | "Handle today's refund requests" |
| **Action** | A Python function the agent may ask to run | `refund(order_id, amount)` |
| **Policy** | A fixed rule that answers ALLOW, DENY or REQUIRE_APPROVAL | Refunds over 100 need a human |
| **Gateway** | The one door every action request goes through | The 8 steps above |
| **Event** | One line in a run's append-only log | `action.policy_evaluated` |

## Actions

An action is a normal `async` Python function. The decorator registers it; the harness generates the tool schema the model sees from the type hints and docstring.

```python
from agentic_harness_core.core.actions import Secret

@harness.action(timeout_seconds=5, version=2)
async def transfer_money(amount: int, to_account: str, api_key: Secret) -> dict:
    """Transfer money to another account."""
    ...
```

| Option | Meaning |
|---|---|
| `name` | Tool name (default: the function name) |
| `description` | Shown to the model (default: the docstring) |
| `timeout_seconds` | Hard time limit. A timeout after the function started is **outcome unknown** |
| `version` | Bump when behaviour changes; recorded with every call, and part of every approval's binding |
| `policy` | Attach a named policy shared by several actions |
| `enabled` | On/off switch, stored, so it works across processes |

- **Inputs are validated** (Pydantic) before the policy or the function sees them. Error messages name the field and the problem, never the submitted value.
- **`Secret` fields** are stored separately and appear as `***` in every record. Once the harness has seen a secret value, it is also removed from action results, policy reasons, the agent's claimed result and run failure reasons, even when an action or check echoes it by mistake.
- **Logs:** the harness doesn't configure logging. Add its filter after you set logging up, and secret values become `***` in messages and tracebacks too:

  ```python
  logging.basicConfig(level=logging.INFO)
  harness.redact_logs()          # every root handler; or harness.redact_logs(my_handler)
  ```

  Only values passed as `Secret` arguments are known to the harness. A key an action reads from its own environment is the action's to keep out of its result.
- Keep credentials **out of the model entirely** where you can: read them from config inside the function instead of making them arguments.

## Policies

Policies are plain Python objects: deterministic, no AI, invisible to the model. A policy is attached to an **action**, not to an agent: one rule covers every agent that calls it.

```python
from agentic_harness_core.core.enums import PolicyOutcome
from agentic_harness_core.core.models import ArgumentLimit, Policy

harness.add_policy(Policy(
    name="transfers", version=1, action="transfer_money",
    description="payments over 10,000 need a human",
    patterns={"to_account": r"PK-[A-Z0-9]+"},                    # domestic accounts only
    limits=(
        ArgumentLimit(argument="amount", min=1, exceeded=PolicyOutcome.DENY),
        ArgumentLimit(argument="amount", max=10_000),             # above: needs approval
    ),
))
harness.add_policy(Policy(name="no_closing", action="close_account", deny=True,
                          description="agents may never close accounts"))
```

| Field | What it checks | If it fails |
|---|---|---|
| `action` | Which action the policy applies to (or attach with `@harness.action(policy=...)`) | |
| `agents` | Only these agents may call | DENY |
| `applies_to_agents` | The policy only applies to these agents; others skip it (per-agent rules) | |
| `allowed_values` | An argument must be one of these values | DENY |
| `patterns` | An argument must fully match this regular expression | DENY |
| `limits` | Numeric bounds on an argument; missing, non-numeric or boolean values are denied | REQUIRE_APPROVAL (or DENY) |
| `deny` / `approval_required` | The outcome when every check passes (default ALLOW) | |
| `description` | The reason recorded and shown to the agent | |
| `version` | Recorded with every decision; changing a policy without bumping it is refused | |

How decisions are made:

- **No policy for an action → DENY.** New actions are blocked until someone writes a rule.
- **Several policies apply → the strictest wins** (DENY > REQUIRE_APPROVAL > ALLOW), and the record names that policy and version.
- **Python checks** for rules the fields can't express (e.g. business hours): `harness.add_policy(policy, check=fn)`. A check can only make the outcome stricter. If it raises, the call is denied.
- **Policies are stored**, so every decision stays traceable to the exact rule that made it.

## What the agent gets back

`run.call(...)` returns a `GatewayResult` with a `status`, plus `result` or `error`:

| Status | Meaning | Did the function run? |
|---|---|---|
| `succeeded` | It ran and returned | Yes |
| `denied` | Blocked: unknown action, disabled, or policy said no | No |
| `rejected` | A human said no (see [Approvals](#approvals)) | No |
| `expired` | Nobody decided in time, or no approver is registered | No |
| `failed` | Invalid input, or the function raised an error that means nothing happened | No / yes, cleanly failed |
| `outcome_unknown` | Timed out, lost the connection, got a 5xx, or was cancelled after starting: it **may** have happened | Maybe: check before retrying |

Every failure also carries a `category` (`input_validation`, `network`, `external_service`, `timeout`, `action_failure`…). Errors from HTTP libraries such as httpx and requests are recognised automatically: a 4xx or a refused connection is `failed`, while a timeout, a lost connection or a 5xx is `outcome_unknown`. In your own actions you can say exactly what happened:

```python
from agentic_harness_core import ExternalServiceError, OutcomeUnknownError

@harness.action()
async def transfer_money(amount: int, to_account: str) -> dict:
    """Send money."""
    reply = await bank.send(amount, to_account)
    if reply.rejected:
        raise ExternalServiceError(reply.reason)          # nothing happened -> failed
    if reply.pending_too_long:
        raise OutcomeUnknownError("bank did not confirm")  # may have happened -> outcome_unknown
    return {"transfer_id": reply.id}
```

## Approvals

When a rule says a call needs a human, the harness creates an **approval request** locked to that exact call: a hash of the arguments, the action version and the policy version. Change one digit of the amount and the approval no longer matches.

Approvers sign their decision with their own key. The harness stores only public keys, so nothing the agent can reach is able to make a valid "approved":

```python
from agentic_harness_core.core.approvals import new_private_key, public_key_text, sign_decision

key = new_private_key()                              # the approver keeps this, never the agent
harness.add_approver("alice", public_key_text(key))  # the harness holds only the public half

approval = harness.approvals.pending()[0]
print(harness.approvals.arguments(approval.id))      # the exact arguments being approved
harness.approvals.decide(sign_decision(key, approval, "approve", "alice"))
```

A decision is refused, and the attempt recorded, if:
- the approval was already decided or has expired (default 300 s: `Harness.sqlite(path, approval_timeout_seconds=...)`);
- the signer isn't a registered approver;
- the signer is the run's own agent;
- the signature is invalid or was made for another approval;
- the stored arguments changed since the request.

Two approvers deciding at the same moment: exactly one wins. Before an approved action runs, `harness.approvals.verify(approval)` re-checks the signature against the records, so editing the database to say "approved" doesn't work.

**While a call needs approval, it waits** (ADR-07, block mode). The run is `WAITING_APPROVAL`, and the harness checks for the decision every `harness.gateway.approval_poll_seconds` (0.5 s):

| Decision | The agent gets | What runs |
|---|---|---|
| approved, and the signature still checks out | the action's normal result | the action, once |
| rejected | `rejected`, with who rejected it | nothing |
| nobody decided before the timeout | `expired` | nothing |
| approved, but the records were edited since | `denied` (authorization) | nothing |

If no approver is registered, nobody could ever decide, so the request expires at once instead of waiting. If the waiting agent is cancelled, its request is withdrawn and can no longer be approved.

### From another process: command records

The CLI (and later the dashboard) never calls into the agent's process. It writes a **command** to the shared database:

```python
other = Harness.sqlite("data.db")                      # a separate process, same database
other.commands.cancel(run_id, principal)               # the agent's next call is refused
other.commands.decide(sign_decision(key, approval, "approve", "alice"))
```

- A **cancel** applies at once: the run becomes `CANCELLED`, the agent's next governed call is refused, and a call waiting for approval stops. The agent isn't interrupted mid-step.
- An **approve/reject** goes through the same checks as `harness.approvals.decide`. It is applied by the writer if that process knows the approver's public key; otherwise the agent's gateway verifies and applies it at its next check.
- Each command is applied at most once, and writing and applying it are both recorded as events.

### From a terminal: the `agent-harness` command

```bash
agent-harness init                      # a starter harness.yaml
agent-harness keys init                 # your approver key pair; prints the line for approvers:
agent-harness config validate

agent-harness approvals list            # what is waiting (arguments redacted)
agent-harness approvals inspect 444aee14
agent-harness approvals approve 444aee14   # shows the full request, asks, signs with your key
agent-harness approvals reject 444aee14

agent-harness runs list [--state running] [--agent payer]
agent-harness runs inspect 3513cd9f     # state, budget, every event
agent-harness runs cancel 3513cd9f
agent-harness actions list 3513cd9f
agent-harness agents list
```

What happens while an agent waits:

```
$ agent-harness approvals list
APPROVAL  ACTION    STATUS   ARGUMENTS                      EXPIRES
444aee14  transfer  pending  {"amount": 500, "to": "ACME"}  2026-12-09 15:06:20

$ agent-harness approvals approve 444aee14
action       transfer
arguments    {"amount": 500, "to": "ACME"}
reason       amount above 100
approve this as alice? [y/N]: y
transfer approved by alice
```

The agent's waiting call then runs and returns `succeeded`.

- IDs can be shortened to any unique prefix.
- `keys init` writes the private key to `~/.config/agent-harness/keys/<you>.key`, readable only by you. Set `AGENT_HARNESS_KEY_DIR` to keep it elsewhere, but never inside the harness data folder.
- The approver is `$AGENT_HARNESS_PRINCIPAL`, your OS user name, or `--as`. They must be listed in `approvers`. A key file other users can read is refused.
- Approve and reject go through command records and the same checks as everywhere else (signature, exact arguments, single use).
- `--config` (or `AGENT_HARNESS_CONFIG`) picks the config file; the default is `./harness.yaml`.
- Plain arguments are shown only by `inspect` and the approve/reject prompt. Lists show them redacted.
- Not yet: `reconcile` (H-16), `eval run`, `serve` (the dashboard API).

**Limits (ADR-06):** if the agent can read an approver's private key, or change the list of approvers, approvals can't be guaranteed. Run the agent as a different OS user (or in a container) from the approvers.

## Budgets

Cap what one run may do. Every limit is optional:

```python
async with harness.run(agent="bot", max_action_calls=20, max_executions=10,
                       max_duration_seconds=300) as run:
    ...
```

| Limit | Counts | When it is reached |
|---|---|---|
| `max_action_calls` | Every tool call the agent makes, even denied or invalid ones | That call is refused; the run goes on |
| `max_executions` | Calls that passed the rules and would really run | That call is refused before it runs |
| `max_duration_seconds` | Time since the run started | The run becomes `TIMED_OUT`; every later call is refused |

A refused call comes back as `denied` with category `budget`, and a `budget.exceeded` event records which limit was hit. Use-so-far is counted for every run, limited or not, in the `budgets` table.

**What budgets can't see:** the harness only counts what passes through it. It can't stop a model that is thinking, count its tokens, or see tools the agent calls without the harness. The deadline is enforced at the next governed call.

## Duplicate protection

Every call gets an **idempotency key**: one per action, used once. The agent never supplies it. Your code can:

```python
result = await run.call("transfer", args, idempotency_key=f"invoice-{invoice.id}")
```

Without one, the gateway derives a fresh key for every call, so two deliberate identical orders stay two orders. If you send the **same key** again, nothing runs a second time:

| The first call with that key… | The repeat gets |
|---|---|
| succeeded | the stored result (`duplicate=True`); the function isn't called |
| failed | `failed`, not retried |
| has an unknown outcome | `outcome_unknown`, until it is reconciled |
| is still running, or was cut off by a crash | `denied` |
| was denied, rejected, expired or cancelled | `denied`: use a new key |

The same key with **different arguments**, or from **another agent**, is refused. Keys are matched across runs and restarts.

```python
@harness.action(idempotency="required")          # refuse calls without an application key
async def place_order(symbol: str, qty: int) -> dict:
    key = current_idempotency_key()               # pass it on, e.g. as the broker's client order ID
    ...
```

**After a crash.** The harness commits `EXECUTING` before calling your function (write-ahead). If the process dies in between, the action stays `EXECUTING`. At startup, call:

```python
harness.recover(agent="payments-bot")   # -> the actions that were cut off
```

Those actions become `requires_reconciliation`, and their runs `recovery_required`. They are never resent. Call it only when no other process is running that agent: an action running elsewhere looks the same as one that was cut off.

**Limit:** this guarantees the harness doesn't send a call twice. Whether the outside system did the work once is a separate question. Pass the key on with `current_idempotency_key()` where the service supports it, and settle unknown outcomes by checking that system ([below](#unknown-outcomes-and-reconciliation)).

## Unknown outcomes and reconciliation

A timeout after the request was sent means **nobody knows** whether it happened. The action becomes `outcome_unknown`, and the harness never sends it again blindly. **In that run, the same action is refused until the outcome is settled.** So a model that sees a timeout and simply tries again can't pay twice.

You settle it with a **reconciler**: a function that asks the real system what happened.

```python
from agentic_harness_core import Reconciliation, ReconcileRequest

@harness.reconciler("transfer")
async def find_transfer(request: ReconcileRequest) -> Reconciliation:
    found = await bank.lookup(reference=request.idempotency_key)
    if found is None:
        return Reconciliation.not_found("no transfer with this reference")
    return Reconciliation.succeeded({"reference": found.id})
```

| The reconciler says | The action becomes |
|---|---|
| `succeeded(result)` | `succeeded`; later duplicates get this result |
| `not_found(reason)` | `failed` (definite) |
| `unknown(reason)`, raises, or returns something else | `requires_reconciliation`: still blocked; try again later |

Ways to run it:

```python
await harness.reconcile(execution_id)        # one action
harness.recover(agent="payments-bot")        # at startup: actions cut off by a crash...
await harness.reconcile_all(agent="payments-bot")   # ...then settle everything open
```

```bash
agent-harness actions list 3513cd9f          # shows each action's ID and state
agent-harness reconcile 9f2c41d0             # the agent applies it at its next action, or at startup
```

A run cut off by a crash becomes `failed` once all its actions are settled. Its conversation is never replayed.

**Retries** happen only after a **definite** failure, never after an unknown outcome:

```python
@harness.action(max_retries=2)
async def transfer(amount: int, to: str) -> dict: ...
```

A repeat with the same application key may then run again, up to 2 more times. Each retry is a new attempt with its own key (`invoice-42#2`, `invoice-42#3`), so the external system sees a fresh request. Retries also count against the run's `max_retries` budget (config `execution.max_retries`).

## Verification

An action returning "done" is a **claim**. A verifier checks the system of record right after the action succeeds, before the agent gets the answer:

```python
from agentic_harness_core import VerificationResult, VerifyRequest

@harness.verifier("comment")
async def comment_exists(request: VerifyRequest) -> VerificationResult:
    found = await github.get_comment(request.result["comment_id"])
    if found is None:
        return VerificationResult.failed("the comment is not on the issue")
    return VerificationResult.passed({"url": found.url})
```

| The verifier says | The agent gets | Shown as |
|---|---|---|
| `passed(evidence)` | `succeeded`, `verification="passed"` | **verified** |
| `failed(reason)` | `failed`, category `verification`: "it ran, but verification failed: …" | **failed** |
| raises, or returns something else | `succeeded`, `verification="pending"` | executed |
| *(no verifier)* | `succeeded`, `verification=None` | executed |

- The action itself stays `succeeded`, because it ran. The verification is a separate record with its evidence: `harness.verifications(id)`, where the latest one counts.
- Check again later with `await harness.verify(id)`.
- `harness.display_status(id)` and `agent-harness actions list` show the combined status: verified, executed, failed, unknown, waiting, blocked or cancelled.
- Evidence and reasons are scrubbed of secret values.

## Config file

Instead of setting things up in Python, put them in a `harness.yaml`:

```yaml
project:
  name: payments-bot
harness:
  storage: { path: .harness/data.db }        # relative to this file
  execution: { max_action_calls: 30, max_duration_seconds: 300 }
  security: { approval_timeout_seconds: 300 }
agents:
  - { name: payments-bot }
approvers:                                   # public keys only
  - { principal_id: alice, public_key: "ed25519:<base64 public key>" }
```

```python
harness = Harness.from_config("harness.yaml")   # database, agents, approvers, run limits
```

Only `project.name` is required. The file is checked when the harness starts, and it refuses to start if:

- a key is unknown, even a typo (`aproval_timeout`): a mistyped setting can't silently do nothing;
- a required control is switched off (`default_action: allow`, `require_policy: false`, `redact_secrets: false`);
- it holds a secret: an approver's key must be a public `ed25519:` key, and a private key is refused.

Errors name the setting, for example `harness.security.default_action: required control, must be 'deny'`, and never print its value. The `execution` limits become every run's defaults, and `harness.run(...)` can still set its own. Policies and actions stay in Python.

## Connecting an AI model

The tool-schema connector turns registered actions into tool definitions and routes the model's tool calls through the gateway. It works on plain dicts in each provider's wire format, so no SDK is required.

```python
from agentic_harness_core.connectors.tool_schema import dispatch_openai, openai_tools

tools = openai_tools(harness)                       # send these with your chat request
async with harness.run(agent="support-bot") as run:
    reply = ...                                     # the model's message, with tool_calls
    for call in reply["tool_calls"]:
        messages.append(await dispatch_openai(run, call))   # a "tool" message to send back
```

For Anthropic's Messages API use `anthropic_tools(harness)` and `dispatch_anthropic(run, tool_use_block)`. Denials and errors come back as tool results, so the model reads the reason. The full loop is in [`harness/examples/openai_bank_agent.py`](harness/examples/openai_bank_agent.py).

**Enforcement is only as complete as the routing:** the harness governs calls that go through it. If the agent can also reach the same system another way (a shell, a direct API client), close that route.

## Evidence: what is stored

Everything is in one SQLite file (WAL mode, safe for several processes):

| Table | What |
|---|---|
| `runs`, `agents` | Each run and agent, with state |
| `action_executions` | One row per requested action: state, redacted arguments, result, failure category |
| `policy_decisions` | Every decision: outcome, reason, policy name and version |
| `events` | The append-only log, numbered per run |
| `sensitive_arguments` | Original argument values, kept apart from everything else |
| `policies`, `action_definitions` | The rules and actions as they were registered |
| `budgets` | Each run's limits and what it has used |

Evidence tables are **append-only, enforced by the database**: even raw SQL can't edit or delete an event.

```bash
sqlite3 data.db "SELECT seq, type FROM events ORDER BY seq;"
```

The agent's own summary is stored as the run's `claimed_result` and never changes any status: claims and evidence are kept apart.

## Safety principles

1. **Default deny.** No rule, unknown action, unknown agent: the answer is no.
2. **Fail closed.** If a rule crashes or something can't be checked, the answer is no.
3. **Write ahead.** "Executing" is saved before the real action runs, so a crash can't hide it.
4. **Unknown is not failed.** A timeout after starting means "maybe it happened": check, never blindly retry.
5. **Secrets stay hidden.** Secret values are masked as `***`; error messages never echo inputs back.

Security-sensitive code (gateway, policy, approvals, idempotency, redaction) is written tests-first, and we deliberately break it to confirm the tests catch it.

## Status and roadmap

| Done | Next |
|---|---|
| Data models, SQLite storage, append-only event log | Human approvals, signed from the command line ([#22](../../issues/22), [#23](../../issues/23), [#28](../../issues/28)) |
| Agents, runs and their life cycle | Duplicate protection ([#24](../../issues/24)) |
| Actions from Python functions, input checks, secrets kept out of results and logs | Reconciling unknown outcomes ([#25](../../issues/25)) |
| The Action Gateway, failure categories, budgets | Outcome verification ([#26](../../issues/26)) |
| The policy engine, including per-agent rules | MCP server, so Claude Code and other MCP clients can call actions ([#32](../../issues/32)) |
| OpenAI and Anthropic tool-call connector | CLI, docs, first release ([#28](../../issues/28), [#37](../../issues/37), [#38](../../issues/38)) |

**Before the first PyPI release** the harness will be tried on two real agents: a trading assistant (real money, approvals, unknown outcomes) and a GitHub repository assistant (many low-risk actions, budgets, MCP).

| Release | Contents |
|---|---|
| v0.1-alpha | Core, CLI, tool-schema / MCP / Claude Agent SDK / Claude Code connectors, examples, reliability suite |
| v0.2 | Read-only Management API + dashboard |
| v0.3 | Authentication; approve, cancel and reconcile from the API and dashboard |

## Demos

```bash
cd harness
uv sync
uv run python examples/bank_agent_demo.py        # scripted agent, no key needed
```

A scripted agent tries seven things against a pretend bank: normal transfers, one over the approval limit, a forbidden action, bad input, an unknown action, and a wire that times out after the money left. The output compares what the agent claims with what the bank and the harness recorded.

**With a real AI model:**

```bash
cd harness
cp .env.example .env    # put your key in .env (git-ignored, never committed)
uv run python examples/openai_bank_agent.py
```

Or without a file: `OPENAI_API_KEY=sk-... uv run python examples/openai_bank_agent.py`. Set `OPENAI_MODEL` to choose a model (default `gpt-4o-mini`), or `OPENAI_BASE_URL` for any OpenAI-compatible server such as Ollama. A run costs a fraction of a cent.

## Repository layout

```
agent-harness/
├── harness/                         the Python package (agentic-harness-core)
│   ├── src/agentic_harness_core/
│   │   ├── core/                    no LLM, framework or web imports (enforced by a test)
│   │   │   ├── gateway.py           the 8 steps: start reading here
│   │   │   ├── policy.py            the policy engine
│   │   │   ├── actions.py           @harness.action, schemas, validation, Secret
│   │   │   ├── redaction.py         hiding secret values in results, reasons and logs
│   │   │   ├── failures.py          failure categories; OutcomeUnknownError, ExternalServiceError
│   │   │   ├── budgets.py           per-run limits and the run deadline
│   │   │   ├── approvals.py         argument-bound, signed, single-use approvals
│   │   │   ├── commands.py          cancel / approve / reject from other processes
│   │   │   ├── config.py            harness.yaml: loading and validation
│   │   │   ├── reconciliation.py    settling unknown outcomes
│   │   │   ├── verification.py      checking the system of record
│   │   │   ├── harness.py           Harness, RunContext
│   │   │   ├── models.py, enums.py  the data model
│   │   │   ├── runs.py, action_states.py, events.py
│   │   │   └── storage/             SQLite store and migrations
│   │   ├── connectors/tool_schema.py   OpenAI / Anthropic tool calls
│   │   └── cli/main.py              the agent-harness command
│   ├── examples/                    the demos
│   └── tests/
├── specs/                           what we are building (harness, dashboard)
└── docs/decisions/                  ADR-01 to ADR-08
```

## Design decisions

Key choices are recorded as accepted architecture decision records in [docs/decisions/](docs/decisions/):

| ADR | Decision |
|---|---|
| [01](docs/decisions/ADR-01-process-model-command-records.md) | Process model and command records: other processes (CLI, API) act on a run through stored commands |
| [02](docs/decisions/ADR-02-sqlite-multiple-writers.md) | SQLite with multiple writer processes: WAL, short transactions, in-house migrations |
| [03](docs/decisions/ADR-03-event-schema-v1.md) | Event schema v1: versioned, numbered per run, append-only |
| [04](docs/decisions/ADR-04-state-machines-display-status.md) | State machines for runs and actions; DENIED, REJECTED and EXPIRED are distinct |
| [05](docs/decisions/ADR-05-sensitive-arguments-redaction.md) | Sensitive arguments kept in their own table; redacted copies everywhere else |
| [06](docs/decisions/ADR-06-principals-approval-authentication.md) | Who may approve, and how: Ed25519-signed approvals from the CLI |
| [07](docs/decisions/ADR-07-approval-wait-semantics.md) | Approval wait: block until decided, in v0.1 |
| [08](docs/decisions/ADR-08-idempotency-write-ahead.md) | Idempotency keys owned by the harness; "executing" is written before the call |

The full specifications are [specs/01-harness-spec.md](specs/01-harness-spec.md) (harness) and [specs/02-dashboard-spec.md](specs/02-dashboard-spec.md) (dashboard).

## Feedback we are looking for

If you are reviewing this, these questions help most:

1. **Would you use it?** Think of an agent you have built or want to build. What would you put behind the harness, and what is missing?
2. **The API.** Are `@harness.action`, `Policy` and `run.call` clear? Anything awkward in the [quick start](#quick-start)?
3. **Policies.** Can you express your real rules with the fields above? Which rule couldn't you write?
4. **Safety.** Can you find a way for an agent to get past the gateway, or a case where "outcome unknown" should have been used and wasn't?
5. **Scope.** Is anything here that shouldn't be, or missing that should come before v0.1?

Open an [issue](../../issues) or comment on the review PR.

## Development

```bash
cd harness
uv sync
uv run pytest                # tests + coverage (kept at 100%)
uv run ruff check . && uv run ruff format --check .
uv run mypy                  # strict
```

One GitHub issue per change, one PR per issue; see [CONTRIBUTING.md](CONTRIBUTING.md), [CLAUDE.md](CLAUDE.md) (rules for contributors and AI assistants) and [SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE)
