# Agent Harness — Part 1: Python Harness Specification

**Version:** 0.1 (revised 2026-12-10: built status marked; simplified approvals and retries)
**Status:** Implementation specification
**License:** MIT · **Language:** Python 3.12+ · **Package manager:** uv · **Storage:** SQLite

Related: `specs/02-dashboard-spec.md` (Part 2), `docs/decisions/` (ADR-01 to ADR-09).

---

## 1. Product definition

Agent Harness is an open-source, Python-first execution-control layer for AI agents. It works with any agent runtime (Claude Agent SDK, Claude Code, OpenAI-style tool loops, other frameworks) through connectors.

It provides deterministic controls around agent-initiated actions: policy enforcement, human approval, budgets, duplicate protection, failure classification, reconciliation of uncertain outcomes, and verification of business results.

**Core promise:** Control what an agent can execute, enforce deterministic rules, and establish evidence of what actually happened.

The agent decides *what* it wants to do. The harness decides *whether and how* registered actions may execute.

### 1.1 The two parts

| Part | Contents | Talks to |
|---|---|---|
| **Part 1: Python harness** (this spec) | Core library, connectors, CLI, optional Management API (`agentic-harness-core[server]`) | Agents, SQLite, dashboard |
| **Part 2: Dashboard** | React + TypeScript client | Management API only (HTTP + SSE) |

The Management API belongs to Part 1. The dashboard never reads SQLite or imports Python.

## 2. Problem statement

Agents call tools, APIs and business operations. Teams repeatedly hand-build the same safeguards, and commonly get these wrong:

- The same operation is submitted twice.
- A request times out after the external system already completed it.
- A sensitive action runs without authorization or bypasses approval.
- The agent reports success although the operation failed.
- There is not enough history to determine what happened.
- A failed run leaves a business operation in an unknown state.

## 3. Goals

1. A common execution-control layer for Python agents, independent of runtime and model.
2. Deterministic policy enforcement outside the model.
3. Controlled execution of registered actions only.
4. Human approval bound to exact arguments.
5. Duplicate protection where the external system allows it.
6. Budgets on governed execution.
7. Structured, append-only execution evidence.
8. Reconciliation of uncertain outcomes; no blind retries.
9. Connectors that let any agent reach the gateway, proven with one Claude and one non-Claude runtime.
10. A repeatable reliability test suite.

## 4. Non-goals (v0.1)

- An LLM, reasoning loop, or model-provider abstraction.
- Replacing LangGraph, Claude Agent SDK or other runtimes.
- Multi-agent orchestration, workflow designer, vector DB or agent memory.
- Hosted SaaS.
- Exactly-once execution against systems without idempotency or status lookup.
- Governing operations that bypass the Action Gateway.
- Launching agents from the dashboard (requires a runner design; later).

## 5. Target users

| User | Need |
|---|---|
| AI application developers | Reliable, safe tool execution |
| Agent platform engineers | Standard policies across agents and runtimes |
| Engineering teams | Auditability and operational visibility |
| Open-source maintainers | Reusable reliability components |

## 6. Architecture

### 6.1 Package layout

```text
agentic_harness_core/
├── core/         # gateway, policies, approvals, idempotency, budgets,        built
│                 # verification, recovery, events, storage, config
│                 # MUST NOT import LLM, framework or web packages
├── connectors/
│   ├── tool_schema.py # export actions as Anthropic/OpenAI tools + dispatcher  built
│   ├── mcp_server.py  # MCP server exposing registered actions (stdio)        built; HTTP planned
│   ├── claude_sdk/    # Claude Agent SDK connector       [extra: claude]       planned
│   └── claude_code/   # hook configs + MCP for business actions                planned
├── server/       # FastAPI Management API + SSE         [extra: server]       planned (v0.2)
└── cli/          # Typer CLI                                                   built
```

### 6.2 Processes

| Process | Role | Writes to SQLite |
|---|---|---|
| Agent application + core | Executes actions, records evidence | Runs, actions, events |
| CLI | Inspect, approve, reject, cancel | Commands (the agent applies decisions) |
| Management API | Serves dashboard, accepts commands | Commands, approval decisions |

Rule (ADR-01): the CLI and API never call into the agent process. They write **command records**; the gateway consumes them at its boundaries.

### 6.3 Execution flow

1. The application starts a run.
2. The agent requests an action through a connector; every connector ends in `gateway.call(action, args)`.
3. The gateway validates the action name and arguments.
4. The Policy Engine evaluates: `ALLOW`, `DENY` or `REQUIRE_APPROVAL`.
5. Denied → recorded, result returned to agent, nothing executes.
6. Approval required → approval request created; wait behaviour per ADR-07.
7. Before calling the external system, `EXECUTING` is committed to disk (write-ahead, ADR-08).
8. The gateway executes, then records the result or classifies the failure.
9. A verifier checks the system of record if configured.
10. All state changes and events are queryable and survive restart.

### 6.4 Trust boundary

The Action Gateway is the enforcement boundary. A decorator is not a security boundary: the agent must receive only gateway-controlled interfaces (MCP tools or dispatched tool calls), never the underlying functions.

The agent must not be able to modify policies, forge approvals, or approve its own actions. In v0.1 this assumes the agent runs as a different OS user (or in a container) from the approvers, with no read or write access to the harness config or data directory: the database holds plain sensitive arguments (ADR-05, ADR-06). This limit is documented, not hidden.

## 7. Functional requirements

### FR-01 Agent registration
Unique name, description, metadata, enabled flag, runtime metadata.

```python
harness.register_agent(name="demo-agent", description="Demo agent")
```

### FR-02 Run management
Unique run ID, agent link, UTC timestamps, status, cancellation (cooperative), timeout, history survives restart.

Run states: `CREATED, RUNNING, WAITING_APPROVAL, RECOVERY_REQUIRED, COMPLETED, FAILED, REJECTED, CANCELLED, TIMED_OUT`

Run status and action status are tracked separately: a run can fail while an action is `OUTCOME_UNKNOWN`.

`run.completed` records a redacted `claimed_result` summary: what the agent said happened. It is stored as a claim, never as evidence.

### FR-03 Action registration and execution
Unique names, input schema from type hints, secret field marking, action version, per-action timeout, structured results, enable/disable.

```python
@harness.action(name="get_weather")
async def get_weather(city: str) -> dict:
    return {"city": city, "temperature": 25}
```

Action states: `PENDING, WAITING_APPROVAL, AUTHORIZED, DENIED, REJECTED, EXPIRED, CANCELLED, EXECUTING, SUCCEEDED, FAILED, OUTCOME_UNKNOWN, REQUIRES_RECONCILIATION`

- `DENIED`: blocked by policy.
- `REJECTED`: refused by a human approver.
- `EXPIRED`: approval not given in time.

### FR-04 Policy engine
Deterministic, no LLM. Decisions: `ALLOW`, `DENY`, `REQUIRE_APPROVAL`.

- Allow/deny lists, argument constraints, numeric limits, context restrictions.
- Default-deny for protected and unregistered actions.
- Fail closed if evaluation errors.
- Each decision records a reason and the policy version.
- v0.1: policies defined in Python. Declarative YAML policies are deferred.

```python
harness.add_policy(Policy(
    name="money_transfer", action="transfer_money",
    limits=(ArgumentLimit(argument="amount", max=1000),),  # above: REQUIRE_APPROVAL
))
harness.add_policy(Policy(name="no_closing", action="close_account", deny=True))
```

### FR-05 Human approval
An approval request includes approval ID, run ID, action execution ID, action name, exact validated arguments (stored per ADR-05), context, request time, expiry, status, approver principal and decision time.

- Approve or reject; expire after a configured period.
- **Binding:** hash of canonical arguments + action version + policy version. Any change invalidates the approval.
- **Single use:** decision applied by atomic compare-and-set; safe when the CLI and API race.
- The agent principal can never decide.
- Approvers are listed by name in config (`approvers: [alice]`); the CLI decides as the OS user, and the agent's process applies the decision (ADR-01, ADR-06).
- Channels: CLI (v0.1), Management API (v0.3).

### FR-06 Idempotency and duplicate protection
- Keys are owned by the application or derived by the gateway (run ID + step sequence), **never supplied by the agent** (ADR-08).
- Write-ahead: `EXECUTING` committed before the external call.
- Duplicates: return the stored result, reject, or require reconciliation, depending on the existing state. A same-key repeat never runs again; to retry after a definite failure the application uses a new key, or `repeat=N` to do the same call again on purpose (key `<key>#N`, full rules and a new approval, recorded as a repeat; ADR-08, H-36).
- Pass keys to external services when supported (for example broker client order IDs).
- Never claim exactly-once execution without external idempotency or status lookup.

### FR-07 Budgets
Max run duration, governed action calls and executions; cost/token limits only when the connector supplies reliable usage.

Enforcement happens at gateway calls. The harness cannot see tool calls or tokens that don't pass through it; the docs say so.

### FR-08 Failure classification
Policy, authorization, approval rejected/expired, input validation, action failure, network, external service, timeout, budget, runtime, unknown external outcome, verification failure.

A timeout after the request was sent is `OUTCOME_UNKNOWN`, never `FAILED`.

### FR-09 Recovery and reconciliation
- No blind retry of uncertain actions.
- Action-specific reconciliation functions query the external system.
- Reconciliation results recorded; after a definite failure the application may retry with a new key.
- Reconcile action state, never replay the agent conversation.
- Run at startup (`harness.recover()`, then `harness.reconcile_all()`) or per action (`harness.reconcile(id)`). Requests by command record come with the Management API (v0.3).

### FR-10 Outcome verification
Synchronous verifiers check the system of record. Records distinguish executed from verified. The agent's text is never proof of business completion.

### FR-11 Events and observability
Append-only, written in the same transaction as the state change they describe.

Fields (ADR-03): `event_id, seq (monotonic per run), schema_version, type, timestamp (UTC), run_id, agent_id, action_execution_id, correlation_id, actor {kind: human|agent|system, id, channel: cli|api|null}, payload`.

Event types:

```text
run.created  run.started  run.completed  run.failed  run.cancel_requested
run.cancelled  run.timed_out  run.waiting_approval  run.recovery_required
run.rejected  run.resumed
action.requested  action.policy_evaluated  action.denied
action.approval_requested  action.approved  action.rejected  approval.expired
action.started  action.completed  action.failed  action.outcome_unknown  action.cancelled
verification.passed  verification.failed
budget.exceeded
recovery.required  reconciliation.requested  reconciliation.started  recovery.completed
                    # reconciliation.requested: reserved for v0.3 reconcile commands
command.received  command.applied
```

Redaction of secret fields; no unrestricted prompt or conversation logging; query by run, action, type and `after_seq`. OpenTelemetry export is optional, later.

### FR-12 Configuration
Validated YAML at startup. Unknown security keys are rejected; required controls are never silently disabled; no secrets in config.

```yaml
project:
  name: demo-agent
  environment: development
harness:
  storage: { backend: sqlite, path: .harness/data.db }
  execution: { max_duration_seconds: 300, max_action_calls: 30 }
  security: { default_action: deny, require_policy: true, approval_timeout_seconds: 300 }
  observability: { enabled: true, redact_secrets: true }
agents:
  - { name: demo-agent, runtime: python, enabled: true }
approvers: [alice]               # who may approve, by name (ADR-06)
```

Layers (ADR-09), each able only to tighten the ones above: the built-in floor, a managed file owned by an admin at a fixed path (`/Library/Application Support/AgentHarness/managed.yaml`, `/etc/agent-harness/managed.yaml`, `C:\ProgramData\AgentHarness\managed.yaml`), the project file, and a git-ignored `<name>.local.yaml`. The managed and local files hold `ceilings` (no lower layer may set more), `approvers` (the most a lower layer may allow) and `deny_actions` (globs over action names, combined across every layer, project included; the gateway denies a match before asking the policy evaluator, recorded as `managed_deny`). A loosening layer stops startup; a managed file writable by the running user is reported. Every run stores `config_hash` (SHA-256 of the merged settings and each policy's name and version), and `run.started` carries it with `config_layers` and `config_warnings`.

### FR-13 CLI

```bash
agent-harness init
agent-harness config validate
agent-harness agents list | inspect <name>
agent-harness runs list | inspect <run-id>
agent-harness runs cancel <run-id>            # writes a command record
agent-harness actions list <run-id>
agent-harness approvals list | inspect <id>
agent-harness approvals approve <id> | reject <id>   # decides as the OS user
agent-harness eval run                        # planned
agent-harness serve                           # planned; requires [server] extra
```

The CLI is for local use. Approvers per ADR-06.

### FR-14 Connectors

Every connector ends in `gateway.call()`.

| Connector | Works with | Enforcement | Release |
|---|---|---|---|
| Tool-schema export + dispatcher | Raw API loops (Anthropic, OpenAI, others) | Full, if tool calls go through the dispatcher | v0.1 (built) |
| MCP server | Claude Code, Agent SDK, any MCP client | Full: the agent never holds the functions | v0.1 |
| Claude Agent SDK | Agent SDK apps | Full for registered actions | v0.1 |
| Claude Code hooks | Claude Code built-in tools | Partial: block or observe; can't govern subprocess internals | v0.1 |

Rules:
- Business actions always go through the gateway (MCP or dispatcher). Hooks are an extra guard, never the enforcement path for sensitive actions.
- v0.1 ships two working examples: one Claude runtime and one non-Claude runtime.

### FR-15 Management API (`agentic-harness-core[server]`)

FastAPI, optional extra; the core works without it.

- **v0.2 (read-only):** agents, runs (cursor pagination), run detail, actions, action detail, approvals list, unknown outcomes; SSE event stream with `Last-Event-ID` resume; server-computed display status (ADR-04); localhost binding.
- **v0.3 (control):** authentication and roles (viewer, approver, operator); approve/reject, cancel request, reconcile request, all as command records; every command audited; plain arguments visible only to approvers.
- The OpenAPI schema and event schema are generated from Pydantic models; TypeScript types are generated from them in CI.

## 8. Data model

| Entity | Purpose |
|---|---|
| Agent | Registered agent |
| Run | One agent execution |
| ActionDefinition | Registered action, schema, version |
| ActionExecution | One requested/executed action |
| SensitiveArguments | Plain arguments, access-controlled (ADR-05) |
| Policy / PolicyDecision | Rules and recorded decisions, versioned |
| Approval | Request, binding hash, decision, principal |
| Command | Cancel / approval decision (reconcile request in v0.3) |
| ExecutionEvent | Append-only history |
| Budget | Run limits and consumption |
| Verification | Evidence of business outcome |

Stable IDs and UTC timestamps on every record. SQLite in WAL mode with a busy timeout (ADR-02); storage interface allows PostgreSQL later.

## 9. Public API

Built today:

```python
from agentic_harness_core import Harness
from agentic_harness_core.connectors.tool_schema import anthropic_tools, dispatch_anthropic
from agentic_harness_core.core.models import Policy

harness = Harness.from_config("harness.yaml")      # agents, approvers, storage, run limits
harness.add_policy(Policy(name="sensitive", approval_required=True))

@harness.action(name="get_portfolio")
async def get_portfolio() -> dict: ...

@harness.action(name="transfer_money", policy="sensitive")
async def transfer_money(amount: int) -> dict: ...

async with harness.run(agent="demo-agent") as run:
    tools = anthropic_tools(harness)               # or openai_tools / dispatch_openai
    result = await dispatch_anthropic(run, tool_use_block)   # -> gateway.call()
    direct = await run.call("transfer_money", {"amount": 5}, idempotency_key="inv-1")
```

MCP connector (H-23): `harness.mcp_server(agent=...).run()` serves the enabled actions as MCP tools over stdio. One MCP session is one run (started on connect, ended on disconnect); the agent is fixed by the server, never by the client; the client sends no idempotency key. Results use the tool-schema connector's JSON; anything but `succeeded` is an error result. HTTP is planned.

## 10. Technology

Python 3.12+, uv, Pydantic, asyncio, SQLite (in-house SQL migrations, ADR-02), Typer, pytest, ruff, mypy. Extras: `server` (FastAPI, uvicorn), `claude` (Claude Agent SDK), `mcp` (MCP SDK).

Not in v0.1: Django, Redis, Celery, distributed workers, Kubernetes, vector databases.

## 11. Security principles

- Enforce outside the model; treat agent arguments as untrusted.
- Default deny; fail closed.
- Approvals single-use, argument-bound, never decidable by the agent.
- No credentials in model context, config or logs; secret fields redacted everywhere except the approver's view.
- No blind retry of uncertain operations.
- Document per connector what is enforceable and what is only observable.
- Document the v0.1 threat-model limits (agent with shell access in the same environment).

## 12. Reliability scenarios (minimum)

1. Successful execution
2. Unregistered action
3. Policy denial
4. Approval required
5. Approval rejected
6. Approval expired
7. Approval reuse
8. Arguments changed after approval
9. Duplicate idempotency key
10. Action raises
11. Action timeout before dispatch
12. Budget exceeded
13. Restart after `EXECUTING` committed, before the external call
14. External success, response timed out
15. Reconciliation finds it already succeeded
16. Verification fails
17. Two approvers race (CLI and API)
18. Agent principal attempts to approve
19. Cancel from another process stops the next governed action

Scenario 14 must prove the operation is never resubmitted without reconciliation. Every scenario writes a SQLite fixture used by the dashboard tests.

## 13. Releases

| Release | Contents |
|---|---|
| v0.1-alpha | Core, CLI, tool-schema + MCP + Claude Agent SDK + Claude Code connectors, Claude and non-Claude examples, reliability suite, docs |
| v0.2 | Read-only Management API + Dashboard v0.1 |
| v0.3 | Authentication, approvals/cancel/reconcile from API and dashboard, security review |
| Later | Runner design and launching runs, deferred approval mode (ADR-07), PostgreSQL, OpenTelemetry exporter, YAML policies, more connectors |

## 14. Acceptance criteria (v0.1)

- [x] Package installs and imports; core imports no runtime, model or web packages.
- [x] Runs start and finish; history survives restart.
- [x] Only registered, enabled actions execute, and only through the gateway.
- [x] Denied actions never execute; approval-required actions never execute before a valid approval.
- [x] Approvals can't be reused, applied to modified arguments, or decided by the agent, given the OS-user separation in §6.4.
- [x] Duplicates handled safely; write-ahead rule holds across a crash.
- [x] Uncertain outcomes preserved for reconciliation, never blindly retried.
- [x] Budgets enforced on governed actions.
- [x] Events queryable by run with per-run sequence numbers and actors.
- [x] Secret values never appear in events, logs or CLI output, except the approval inspect view and approve/reject prompt, which show the plain arguments on purpose (ADR-05).
- [ ] One Claude and one non-Claude agent run end-to-end through the gateway.
- [ ] All reliability scenarios pass in CI.

Ticked items are covered by the test suite (2026-12-10). Open: the connector examples beyond the tool-schema dispatcher, and the reliability suite as its own CI job (scenario 17 also needs the API).

## 15. Success metrics

- Time to integrate an existing agent (target: under 30 minutes for the examples).
- Reliability scenario pass rate.
- Share of governed actions with complete evidence.
- Share of uncertain outcomes correctly identified and reconciled.
