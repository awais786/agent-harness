# Agent Harness - GitHub tickets

56 issues across 9 milestones. Part 1 = Python harness, Part 2 = React dashboard.

> **Note (2026-12-10):** PR #84 simplified the design after these tickets were written: approvals are unsigned (approvers listed by name, applied by the agent's process; ADR-06), there is no per-action retry policy (ADR-08), and no `reconcile` command in v0.1 (ADR-01). Where a ticket below says otherwise, the ADRs and spec win.

## M0 - Architecture decisions
_ADRs that fix schemas and contracts before core code lands._

### [ADR-01] Process model and command records
Labels: `part:harness`, `type:adr`, `priority:p0`, `area:core`

Define how the agent process, CLI and Management API share state. Commands from CLI/API (approve, reject, cancel, reconcile) are written as command records and consumed by the agent process at gateway boundaries. The API and CLI never call into the agent process.

### Scope
- Diagram of processes and who writes what
- Command record shape and lifecycle
- Where and when the gateway polls for commands

### Acceptance criteria
- [ ] ADR merged in docs/decisions/
- [ ] Covers cancel, approval decision and reconciliation request flows


### [ADR-02] SQLite with multiple writer processes
Labels: `part:harness`, `type:adr`, `priority:p0`, `area:core`

Agent process, CLI and API all write to one SQLite file. Decide WAL mode, busy timeout, transaction length and migration strategy; define when PostgreSQL becomes necessary.

### Scope
- WAL + busy_timeout settings
- Transaction rules (short, single-statement where possible)
- Migration tool choice
- Storage interface boundary for a later PostgreSQL backend

### Acceptance criteria
- [ ] ADR merged
- [ ] Includes a concurrency test plan used by H-03


### [ADR-03] Event schema v1
Labels: `part:harness`, `type:adr`, `priority:p0`, `area:core`

Fix the event contract consumed by CLI, API and dashboard.

### Scope
- Fields: event_id, seq (monotonic per run), schema_version, type, timestamp (UTC), run_id, agent_id, action_execution_id, correlation_id, actor {kind: human|agent|system, id, channel: cli|api|null}, payload
- Complete event type list incl. run.timed_out, run.cancel_requested, approval.expired, verification.failed, reconciliation.started, and one event per management command
- run.completed carries a redacted claimed_result summary (agent-reported outcome)

### Acceptance criteria
- [ ] ADR merged with JSON examples for every event type
- [ ] Versioning rule for schema changes


### [ADR-04] Run and action state machines and display status
Labels: `part:harness`, `type:adr`, `priority:p0`, `area:core`

Complete the state lists and define the combined status the dashboard shows.

### Scope
- Run states incl. TIMED_OUT, CANCELLED
- Action states: add DENIED (policy), REJECTED (approver), EXPIRED, CANCELLED; keep OUTCOME_UNKNOWN, REQUIRES_RECONCILIATION
- Allowed transitions table
- Display status = f(action state, verification state): agent-reported / executed / verified / unknown - computed in backend

### Acceptance criteria
- [ ] ADR merged with transition tables
- [ ] Every transition maps to an event type from ADR-03


### [ADR-05] Sensitive argument storage and redaction
Labels: `part:harness`, `type:adr`, `priority:p0`, `area:core`, `area:security`

Resolve the conflict between redaction and approvals bound to exact arguments.

### Scope
- Secret field marking in action schemas
- Plain arguments stored in a separate access-controlled table
- Events/logs/timeline only ever hold redacted values
- Who may read plain arguments (approvers on the approval screen)

### Acceptance criteria
- [ ] ADR merged
- [ ] Defines what the approval hash covers


### [ADR-06] Principal model and approval authentication path
Labels: `part:harness`, `type:adr`, `priority:p0`, `area:core`, `area:security`

Define identities and make sure the agent cannot reach the approval channel.

### Scope
- Principal = principal_id, channel: cli|api
- How CLI approvals are authenticated (key/token the agent cannot read)
- Threat model: agent with shell access in the same environment
- Documented v0.1 limits

### Acceptance criteria
- [ ] ADR merged with a threat model section
- [ ] Lists tests that H-21 and A-08 must implement


### [ADR-07] Approval wait semantics
Labels: `part:harness`, `type:adr`, `priority:p0`, `area:core`

Decide what an agent's tool call does while waiting for approval: block (with timeout) or return PENDING and resume later.

### Scope
- Behaviour for each connector (MCP, dispatcher, Agent SDK)
- Timeout and expiry interaction
- What the agent sees on rejection/expiry

### Acceptance criteria
- [ ] ADR merged with a sequence diagram for both outcomes


### [ADR-08] Idempotency key ownership and write-ahead rule
Labels: `part:harness`, `type:adr`, `priority:p0`, `area:core`

Keys are owned by the application or derived by the gateway (run_id + step sequence), never by the agent. EXECUTING must be durably committed before any external call.

### Scope
- Key derivation rules
- Duplicate behaviour per state (return result / reject / require reconciliation)
- Write-ahead requirement and crash scenarios

### Acceptance criteria
- [ ] ADR merged
- [ ] Crash-between-commit-and-call scenario documented


## M1 - Core foundation
_Repo, models, run lifecycle, SQLite storage, events, config._

### [H-01] Repository scaffolding
Labels: `part:harness`, `type:chore`, `priority:p0`

Monorepo with harness/ (Python) and dashboard/ (TypeScript, created later).

### Scope
- uv project, Python 3.12+, src layout, package agentic_harness_core
- ruff, mypy (strict for core), pytest, coverage
- GitHub Actions CI
- LICENSE (MIT), README, CONTRIBUTING, SECURITY, CODE_OF_CONDUCT, docs/decisions/

### Acceptance criteria
- [ ] CI green on an empty test
- [ ] `uv run pytest` works from a clean clone


### [H-02] Core Pydantic models
Labels: `part:harness`, `type:feature`, `area:core`, `priority:p0`

Agent, Run, ActionDefinition, ActionExecution, Policy, PolicyDecision, Approval, Command, ExecutionEvent, Budget, Verification.

### Scope
- Models follow ADR-03/04/05
- Stable IDs, UTC timestamps
- No imports of LLM, framework or web packages in core

### Acceptance criteria
- [ ] Models documented
- [ ] Import-boundary test fails if core imports anthropic/openai/fastapi

**Depends on:** H-01, ADR-03, ADR-04

### [H-03] SQLite storage layer
Labels: `part:harness`, `type:feature`, `area:core`, `priority:p0`

Storage interface + SQLite implementation per ADR-02.

### Scope
- Schema + migrations
- WAL and busy timeout
- Repository methods for every entity
- Concurrency test: 3 processes writing

### Acceptance criteria
- [ ] Data survives process restart
- [ ] Concurrent writer test passes

**Depends on:** H-02, ADR-02

### [H-04] Event recorder
Labels: `part:harness`, `type:feature`, `area:core`, `priority:p0`

Append-only events written in the same transaction as state changes.

### Scope
- Per-run monotonic seq
- Actor on every event
- Query by run, action, type, after-seq

### Acceptance criteria
- [ ] No state change without its event (test)
- [ ] Events cannot be updated or deleted via the API

**Depends on:** H-03

### [H-05] Agent registration and run lifecycle
Labels: `part:harness`, `type:feature`, `area:core`, `priority:p0`

Spec's first ticket, now persisted. Register agents; create runs; enforce transitions.

### Scope
- register_agent (unique names, enabled flag, metadata)
- `async with harness.run(agent=...)`
- Transition validation per ADR-04

### Acceptance criteria
- [ ] Invalid transitions raise and are tested
- [ ] Basic example runs
- [ ] Run history survives restart

**Depends on:** H-04

### [H-06] Configuration loading and validation
Labels: `part:harness`, `type:feature`, `area:core`, `area:security`, `priority:p1`

Project YAML config validated at startup.

### Scope
- Pydantic settings model
- Reject unknown security keys
- Never silently disable required controls
- No secrets in config

### Acceptance criteria
- [ ] Invalid/unknown security config fails startup with a clear error

**Depends on:** H-02

## M2 - Action gateway and policy
_Controlled execution path, policy engine, failures, budgets, redaction._

### [H-07] Action registration and input validation
Labels: `part:harness`, `type:feature`, `area:core`, `priority:p0`

`@harness.action` registers callables with schemas derived from type hints.

### Scope
- Unique names, enable/disable
- Input schema from signature (Pydantic)
- Secret field marking (ADR-05)
- Action version for approval binding

### Acceptance criteria
- [ ] Invalid args rejected before policy evaluation
- [ ] Schema export available for connectors

**Depends on:** H-05, ADR-05

### [H-08] Action Gateway execution path
Labels: `part:harness`, `type:feature`, `area:core`, `area:security`, `priority:p0`

The only execution path for registered actions.

### Scope
- Unregistered actions denied
- Per-action timeout
- Structured results and exceptions
- Execution records + events

### Acceptance criteria
- [ ] Unregistered and disabled actions never execute (tests)
- [ ] Agent-facing interface exposes gateway calls only

**Depends on:** H-07

### [H-09] Policy engine
Labels: `part:harness`, `type:feature`, `area:core`, `area:security`, `priority:p0`

Deterministic ALLOW / DENY / REQUIRE_APPROVAL.

### Scope
- Python-defined policies (YAML deferred, documented)
- Allow/deny lists, numeric limits, context restrictions
- Default-deny for protected actions
- Fail closed on evaluation error
- Policy version recorded on each decision

### Acceptance criteria
- [ ] Every decision recorded with reason
- [ ] Fail-closed test passes

**Depends on:** H-08

### [H-10] Failure classification
Labels: `part:harness`, `type:feature`, `area:core`, `priority:p1`

Classify failures into the spec's categories instead of generic exceptions.

### Scope
- Category enum
- Mapping from exceptions/timeouts
- Timeout after dispatch => OUTCOME_UNKNOWN, never FAILED

### Acceptance criteria
- [ ] Each category covered by a test

**Depends on:** H-08

### [H-11] Budgets and cooperative run deadline
Labels: `part:harness`, `type:feature`, `area:core`, `priority:p1`

Limits enforced at the gateway; documented as covering governed actions only.

### Scope
- Max duration, action calls, executions, retries
- Deadline checked at each gateway call
- budget.exceeded event

### Acceptance criteria
- [ ] Exceeded budget blocks further governed actions
- [ ] Docs state the harness cannot see non-gateway tool calls or tokens

**Depends on:** H-08

### [H-12] Redaction and sensitive argument store
Labels: `part:harness`, `type:feature`, `area:core`, `area:security`, `priority:p0`

Implement ADR-05.

### Scope
- Plain args in separate table
- Redacted copies in events/logs
- Logging filter for secrets

### Acceptance criteria
- [ ] Test: secret values never appear in events, logs or CLI output

**Depends on:** H-07, ADR-05

## M3 - Approvals and reliability
_Approvals, idempotency, unknown outcomes, reconciliation, verification, CLI, reliability suite._

### [H-13] Approval manager
Labels: `part:harness`, `type:feature`, `area:core`, `area:security`, `priority:p0`

Approval requests bound to exact arguments.

### Scope
- Binding hash = canonical args + action version + policy version
- Expiry
- Single use via atomic compare-and-set
- Agent principal can never decide
- Principal recorded per ADR-06

### Acceptance criteria
- [ ] Reuse, modified args, expiry, self-approval and two-approver race all tested

**Depends on:** H-09, H-12, ADR-06

### [H-14] Approval wait behaviour
Labels: `part:harness`, `type:feature`, `area:core`, `priority:p0`

Implement ADR-07 in the gateway.

### Scope
- Wait/resume or PENDING return as decided
- Rejection/expiry result returned to agent

### Acceptance criteria
- [ ] Behaviour matches ADR sequence diagrams (tests)

**Depends on:** H-13, ADR-07

### [H-15] Idempotency and write-ahead execution
Labels: `part:harness`, `type:feature`, `area:core`, `priority:p0`

Implement ADR-08.

### Scope
- Key derivation
- EXECUTING committed before external call
- Duplicate handling per state
- Pass keys to external services when supported

### Acceptance criteria
- [ ] Duplicate submission does not execute twice
- [ ] Crash after commit, before call => REQUIRES_RECONCILIATION on restart

**Depends on:** H-08, ADR-08

### [H-16] Unknown outcomes and reconciliation
Labels: `part:harness`, `type:feature`, `area:core`, `priority:p0`

Action-specific reconciliation functions; no blind retries.

### Scope
- Reconciler contract per action
- recovery.required / reconciliation.started / recovery.completed events
- Retry only when safety rules allow

### Acceptance criteria
- [ ] Critical test: timeout after external success is never resubmitted without reconciliation

**Depends on:** H-15, H-10

### [H-17] Outcome verification
Labels: `part:harness`, `type:feature`, `area:core`, `priority:p1`

Synchronous verifiers against the system of record.

### Scope
- Verifier contract
- Verification records + evidence
- verification.failed event

### Acceptance criteria
- [ ] Executed-but-unverified is distinguishable from verified (test)

**Depends on:** H-08

### [H-18] Command record consumer
Labels: `part:harness`, `type:feature`, `area:core`, `priority:p1`

Implement ADR-01: gateway picks up cancel and approval-decision commands.

### Scope
- Cancellation is cooperative: effective at next gateway call
- Commands are idempotent and audited

### Acceptance criteria
- [ ] Cancel issued from another process stops further governed actions

**Depends on:** H-05, ADR-01

### [H-19] CLI
Labels: `part:harness`, `type:feature`, `priority:p1`

Typer CLI: init, config validate, agents list/inspect, runs list/inspect, actions list, approvals list/approve/reject, eval run.

### Scope
- Approvals authenticated per ADR-06
- Plain args shown only on approval inspect

### Acceptance criteria
- [ ] Every command has a test
- [ ] Approval via CLI goes through the same CAS path as the API

**Depends on:** H-13, H-18

### [H-20] Simulated external services for tests
Labels: `part:harness`, `type:test`, `priority:p0`

Fake broker/payment service used by tests and examples.

### Scope
- Accepted-then-timeout
- Partial fill
- Duplicate client order ID rejection
- Status lookup for reconciliation

### Acceptance criteria
- [ ] Deterministic, no network

**Depends on:** H-08

### [H-21] Reliability test suite and fixtures
Labels: `part:harness`, `type:test`, `area:security`, `priority:p0`

All 19 reliability scenarios from spec section 12 (incl. two-approver race, restart after EXECUTING, and agent principal attempting to approve).

### Scope
- Pytest marker `reliability`
- Each scenario writes a SQLite fixture for dashboard tests

### Acceptance criteria
- [ ] Suite runs in CI
- [ ] Fixtures published under tests/fixtures/

**Depends on:** H-13, H-15, H-16, H-17, H-20

## M4 - Connectors
_MCP server, tool-schema dispatcher, Claude Agent SDK, Claude Code, non-Claude proof._

### [H-22] Tool-schema export and dispatcher
Labels: `part:harness`, `type:feature`, `area:connectors`, `priority:p0`

Export registered actions as Anthropic and OpenAI tool definitions; dispatch model tool calls through the gateway.

### Scope
- Schema export for both formats
- Dispatcher: tool_use block -> gateway.call -> tool_result
- Errors/denials returned as tool results

### Acceptance criteria
- [ ] Round-trip tests for both formats

**Depends on:** H-08

### [H-23] MCP server connector
Labels: `part:harness`, `type:feature`, `area:connectors`, `priority:p0`

Expose gateway actions as an MCP server (stdio + HTTP).

### Scope
- Tools generated from action schemas
- Run/session correlation
- Approval wait behaviour per ADR-07

### Acceptance criteria
- [ ] Works from an MCP client test harness
- [ ] Agent process never holds the real functions

**Depends on:** H-14, H-22

### [H-24] Claude Agent SDK connector
Labels: `part:harness`, `type:feature`, `area:connectors`, `priority:p1`

Run Agent SDK agents with business actions via the harness MCP server and the SDK permission callback routed to the policy engine.

### Scope
- Session -> run mapping
- Interruption/termination
- Optional extra: agentic-harness-core[claude]

### Acceptance criteria
- [ ] End-to-end test with a mocked model
- [ ] Core still imports no Claude packages

**Depends on:** H-23

### [H-25] Claude Code integration
Labels: `part:harness`, `type:feature`, `area:connectors`, `area:security`, `priority:p1`

Hook configuration for built-in tools plus MCP for business actions.

### Scope
- Reusable hook config (PreToolUse/PostToolUse -> events, block on policy)
- Table of enforceable vs observable operations

### Acceptance criteria
- [ ] Documented limits (subprocesses/scripts not governed)
- [ ] Example project config

**Depends on:** H-23

### [H-26] Example: non-Claude agent (OpenAI tool loop)
Labels: `part:harness`, `type:docs`, `area:connectors`, `priority:p0`

Proves runtime independence.

### Scope
- Simple loop using the dispatcher
- Uses the simulated broker

### Acceptance criteria
- [ ] Runs in CI with a recorded/mocked model

**Depends on:** H-22, H-20

### [H-27] Example: Claude Agent SDK agent end-to-end
Labels: `part:harness`, `type:docs`, `area:connectors`, `priority:p1`

Approval + unknown outcome + reconciliation demonstrated with Claude.

### Scope
- Uses the simulated broker
- README walkthrough

### Acceptance criteria
- [ ] Runs in CI with a mocked model

**Depends on:** H-24, H-16

## M5 - Harness v0.1 release
_Docs and v0.1-alpha release of the Python harness._

### [H-28] Harness documentation
Labels: `part:harness`, `type:docs`, `priority:p0`

Getting started, architecture, security model and limits, connectors, ADR index.

### Scope
- Explicit 'what the harness does not protect' section

### Acceptance criteria
- [ ] A new developer integrates the example agent in under 30 minutes (dry run with a teammate)

**Depends on:** H-26, H-27

### [H-29] Release v0.1-alpha
Labels: `part:harness`, `type:chore`, `priority:p0`

Package and publish.

### Scope
- PyPI publishing workflow
- CHANGELOG
- Version compatibility notes

### Acceptance criteria
- [ ] `pip install agentic-harness-core` works in a clean env
- [ ] Release notes published

**Depends on:** H-21, H-28

## M6 - Management API (read-only)
_FastAPI server extra: read endpoints, live events, contract generation._

### [A-01] Server package and app factory
Labels: `part:harness`, `type:feature`, `area:api`, `priority:p0`

FastAPI server as optional extra agentic-harness-core[server].

### Scope
- App factory reading harness config
- `agent-harness serve` command
- Binds to localhost by default

### Acceptance criteria
- [ ] Core installs and runs without FastAPI

**Depends on:** H-29

### [A-02] Read-only endpoints
Labels: `part:harness`, `type:feature`, `area:api`, `priority:p0`

Agents, runs (paginated, filterable), run detail, actions, action detail, approvals list, unknown outcomes.

### Scope
- Redacted data only
- Cursor pagination

### Acceptance criteria
- [ ] No mutating endpoints exist in this milestone
- [ ] API tests against reliability fixtures

**Depends on:** A-01

### [A-03] Live event stream
Labels: `part:harness`, `type:feature`, `area:api`, `priority:p0`

SSE fed by polling the event table; resume via Last-Event-ID (per-run seq).

### Scope
- Global and per-run streams
- Heartbeats

### Acceptance criteria
- [ ] Reconnect resumes without gaps or duplicates (test)

**Depends on:** A-01, H-04

### [A-04] Server-side display status
Labels: `part:harness`, `type:feature`, `area:api`, `priority:p1`

Return the ADR-04 combined status on run and action resources.

### Acceptance criteria
- [ ] React never computes status from raw states

**Depends on:** A-02, ADR-04

### [A-05] OpenAPI and TypeScript contract pipeline
Labels: `part:harness`, `part:dashboard`, `type:chore`, `area:api`, `priority:p0`

Generate OpenAPI from Pydantic and TS types for the dashboard; CI fails on drift.

### Scope
- openapi-typescript (or similar)
- Event schema types included

### Acceptance criteria
- [ ] Changing a model without regenerating types fails CI

**Depends on:** A-02

## M7 - Dashboard (read-only)
_React dashboard: runs, timeline, actions, unknown outcomes._

### [D-01] Dashboard scaffolding
Labels: `part:dashboard`, `type:chore`, `priority:p0`

Vite, React, TypeScript, Tailwind, shadcn/ui, React Router, TanStack Query, Vitest, Playwright.

### Scope
- Plain React state (add Zustand only if needed)

### Acceptance criteria
- [ ] CI builds and tests dashboard/

**Depends on:** H-01

### [D-02] API client and connection state
Labels: `part:dashboard`, `type:feature`, `area:ui`, `priority:p0`

Client built on generated types; visible backend connection state and actionable errors.

### Acceptance criteria
- [ ] Backend down shows a clear state, no blank screens

**Depends on:** D-01, A-05

### [D-03] Layout, navigation and overview
Labels: `part:dashboard`, `type:feature`, `area:ui`, `priority:p1`

App shell and overview page (active runs, pending approvals count, unknown outcomes count).

### Acceptance criteria
- [ ] Overview loads from fixtures

**Depends on:** D-02

### [D-04] Runs list and run detail
Labels: `part:dashboard`, `type:feature`, `area:ui`, `priority:p0`

Paginated, filterable runs; run detail with actions and status.

### Acceptance criteria
- [ ] Works on long histories (pagination tested)

**Depends on:** D-02

### [D-05] Live event timeline
Labels: `part:dashboard`, `type:feature`, `area:ui`, `priority:p0`

SSE timeline with reconnect and resync from last seq; handles high-frequency events.

### Acceptance criteria
- [ ] No refresh needed; no duplicates after reconnect (test)

**Depends on:** D-04, A-03

### [D-06] Action explorer and status badges
Labels: `part:dashboard`, `type:feature`, `area:ui`, `priority:p1`

Action detail with policy decision, approval, execution, verification evidence; accessible badges (text, not color only).

### Acceptance criteria
- [ ] Agent-reported / executed / verified / unknown are visually distinct and labelled

**Depends on:** D-04, A-04

### [D-07] Unknown outcomes view (read-only)
Labels: `part:dashboard`, `type:feature`, `area:ui`, `priority:p1`

List actions needing reconciliation with their evidence.

### Acceptance criteria
- [ ] Matches reliability fixtures for timeout-after-success

**Depends on:** D-06

### [D-08] Fixture-backed tests
Labels: `part:dashboard`, `type:test`, `priority:p0`

Load H-21 SQLite fixtures into a test API; Playwright e2e over key screens.

### Acceptance criteria
- [ ] E2E suite runs in CI

**Depends on:** H-21, D-05, D-07

## M8 - Auth, approvals and control
_Authentication, approval/cancel/reconcile from API and dashboard._

### [A-06] Authentication and principals
Labels: `part:harness`, `type:feature`, `area:api`, `area:security`, `priority:p0`

Implement ADR-06 for the API; audit every management command.

### Scope
- Token/session auth
- Roles: viewer, approver, operator
- Secrets never in browser localStorage

### Acceptance criteria
- [ ] Unauthenticated mutating requests rejected (test)

**Depends on:** A-02, ADR-06

### [A-07] Mutating endpoints via command records
Labels: `part:harness`, `type:feature`, `area:api`, `priority:p0`

Approve/reject (CAS), cancel request, reconcile request - all written as command records.

### Scope
- Plain args endpoint for approvers only

### Acceptance criteria
- [ ] CLI and API approvals race safely (test)
- [ ] API never calls into the agent process

**Depends on:** A-06, H-18, ADR-01

### [A-08] Security review of the approval path
Labels: `part:harness`, `type:test`, `area:security`, `priority:p0`

Verify an agent in the same environment cannot approve via CLI, API, or database.

### Scope
- Threat-model tests from ADR-06
- Written review

### Acceptance criteria
- [ ] Review merged; findings fixed or documented as limits

**Depends on:** A-07

### [D-09] Login and session handling
Labels: `part:dashboard`, `type:feature`, `area:ui`, `area:security`, `priority:p0`

Login flow and role-aware UI.

### Acceptance criteria
- [ ] Viewer cannot see approval or control actions

**Depends on:** A-06, D-02

### [D-10] Approval inbox
Labels: `part:dashboard`, `type:feature`, `area:ui`, `area:security`, `priority:p0`

Pending approvals with exact arguments for approvers, expiry countdown, explicit confirmation.

### Acceptance criteria
- [ ] Expired approvals cannot be submitted
- [ ] Backend rejection shown clearly

**Depends on:** A-07, D-09

### [D-11] Cancel and reconcile controls
Labels: `part:dashboard`, `type:feature`, `area:ui`, `priority:p1`

Request cancellation and reconciliation; show command status until consumed.

### Acceptance criteria
- [ ] UI states cancellation is cooperative

**Depends on:** A-07, D-07
