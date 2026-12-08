# Agent Harness --- Product Specification

**Version:** 0.1\
**Status:** Initial implementation specification\
**License:** MIT\
**Language:** Python\
**Initial storage:** SQLite\
**Package manager:** uv

## 1. Product definition

Agent Harness is an open-source, Python-first reliability and
execution-control layer for AI agents.

It provides deterministic controls around agent-initiated actions:
policy enforcement, human approval, execution limits, duplicate
protection, failure classification, recovery evidence, and verification
of business outcomes.

**Core promise:** Control what an agent can execute, enforce
deterministic rules, and establish evidence of what actually happened.

The harness does not make decisions on behalf of the agent. The agent
remains responsible for reasoning and deciding what it wants to do. The
harness governs whether and how registered actions may execute.

## 2. Problem statement

Agent applications can invoke tools, execute functions, call APIs, and
perform business operations. Application developers frequently have to
implement reliability and security concerns repeatedly.

Examples include:

-   An agent submits the same operation more than once.
-   An API request times out after the external system has completed the
    operation.
-   An agent performs an action without sufficient authorization.
-   A sensitive action bypasses a required human approval.
-   An agent reports success even though the underlying operation
    failed.
-   There is insufficient execution history to determine what happened.
-   A failed agent run leaves a business operation in an uncertain
    state.

Agent Harness provides reusable infrastructure for these concerns.

## 3. Goals

1.  Provide a common execution-control layer for Python-based AI agents.
2.  Enforce policies independently of model decisions.
3.  Provide controlled execution of registered actions.
4.  Support human approval for sensitive operations.
5.  Prevent accidental duplicate execution where possible.
6.  Track execution budgets and limits.
7.  Record structured execution evidence.
8.  Support recovery and reconciliation of uncertain operations.
9.  Provide repeatable reliability tests.

## 4. Non-goals

The initial product will not:

-   Build an LLM or agent reasoning loop.
-   Replace LangChain, LangGraph, Claude Agent SDK, or other agent
    runtimes.
-   Provide multi-agent orchestration.
-   Provide a model-provider abstraction.
-   Host agents as a managed SaaS service.
-   Implement vector databases or agent memory.
-   Build a web dashboard.
-   Provide a visual workflow designer.
-   Guarantee exactly-once execution against arbitrary external systems.
-   Automatically govern operations that bypass the Action Gateway.

## 5. Target users

  -----------------------------------------------------------------------
  User                                Need
  ----------------------------------- -----------------------------------
  AI application developers           Reliable tool execution

  Python developers                   Reusable execution-control
                                      infrastructure

  Agent platform engineers            Standardized security and execution
                                      policies

  Engineering teams                   Auditability and operational
                                      visibility

  Open-source maintainers             Reusable reliability components
  -----------------------------------------------------------------------

## 6. Architecture

### 6.1 Logical components

1.  **Run Manager** --- creates and manages agent runs.
2.  **Action Gateway** --- provides the controlled execution boundary
    for registered actions.
3.  **Policy Engine** --- evaluates deterministic execution rules.
4.  **Approval Manager** --- manages human approval requests and
    decisions.
5.  **Budget Manager** --- enforces execution limits.
6.  **Event Manager** --- records structured execution history.
7.  **Storage** --- persists runs, actions, approvals, and events.
8.  **Verification** --- checks whether an external business operation
    actually completed.

### 6.2 Execution flow

1.  An application starts an agent run.
2.  The agent requests an action through the Action Gateway.
3.  The gateway validates the action name and arguments.
4.  The Policy Engine evaluates the request.
5.  If denied, execution stops and the decision is recorded.
6.  If approval is required, an approval request is created and
    execution pauses.
7.  After valid approval, the gateway executes the action.
8.  The gateway records the result or classifies the failure.
9.  If configured, a verifier checks the authoritative external outcome.
10. The run and action histories remain queryable.

### 6.3 Trust boundary

The Action Gateway is the enforcement boundary. Sensitive operations
must be implemented so that they cannot be invoked by the agent through
an uncontrolled alternate path.

A decorator or registration helper alone is not a security boundary.
Application architecture must ensure that agents receive only
gateway-controlled callable interfaces. The agent must not be able to
modify policies, forge approvals, or approve its own sensitive actions.

## 7. Functional requirements

### FR-01: Agent registration

The system must support registering agents with a unique identifier and
metadata.

Requirements:

-   Unique agent names.
-   Agent description and metadata.
-   Enabled/disabled state.
-   Runtime metadata reserved for future adapters.

Illustrative API:

``` python
harness.register_agent(
    name="demo-agent",
    description="Demonstration Python agent",
)
```

### FR-02: Run management

A run represents one execution of an agent task.

Requirements:

-   Create a run with a unique ID.
-   Associate it with an agent.
-   Record creation and completion timestamps.
-   Track run status.
-   Associate actions and events with the run.
-   Support cancellation and timeout.
-   Preserve run history after process restart.

Initial run states:

``` text
CREATED
RUNNING
WAITING_APPROVAL
RECOVERY_REQUIRED
COMPLETED
FAILED
REJECTED
CANCELLED
TIMED_OUT
```

Run status and action status must be tracked separately. For example, a
run can fail while an external action remains `OUTCOME_UNKNOWN`.

### FR-03: Action registration and execution

Actions are the functions an agent is permitted to invoke.

Requirements:

-   Unique action names.
-   Input validation.
-   Typed arguments where possible.
-   Controlled invocation through the Action Gateway.
-   Structured results.
-   Execution timeout.
-   Exception handling.
-   Execution records.
-   Action enable/disable controls.

Illustrative API:

``` python
@harness.action(name="get_weather")
async def get_weather(city: str):
    return {"city": city, "temperature": 25}
```

The agent must invoke actions through the gateway rather than calling
protected business functions directly.

### FR-04: Policy engine

The Policy Engine evaluates every action before execution.

Supported decisions:

  Decision             Meaning
  -------------------- -----------------------------
  `ALLOW`              Execute the action
  `DENY`               Reject the action
  `REQUIRE_APPROVAL`   Request human authorization

Initial policy capabilities:

-   Action allowlist and denylist.
-   Required approval.
-   Argument validation.
-   Numeric limits.
-   Context-based restrictions.
-   Default-deny behavior for protected actions.
-   Fail-closed behavior if a required policy cannot be evaluated.

Illustrative policy:

``` python
Policy(
    name="money_transfer",
    action="transfer_money",
    approval="required",
    rules={"max_amount": 1000},
)
```

Policy evaluation must be deterministic and must not depend on an LLM.
Policy configuration must be validated; unknown or invalid security
settings must not be silently ignored.

### FR-05: Human approval

The Approval Manager handles actions that require explicit
authorization.

An approval request must include:

-   Approval ID.
-   Run ID and action execution ID.
-   Action name.
-   Exact validated arguments or a secure reference to them.
-   Relevant execution context.
-   Request timestamp and expiration.
-   Approval status.
-   Approver identity and decision timestamp.

Requirements:

-   Approve or reject.
-   Expire requests after a configured period.
-   Enforce single-use approval.
-   Bind approval to the exact action arguments and relevant context.
-   Invalidate approval if arguments or relevant context change.
-   Prevent the agent from approving its own request.
-   Record all decisions.

The first implementation may use a local interactive approval callback
or CLI. Approval interfaces must be replaceable later.

### FR-06: Idempotency and duplicate protection

The system must support idempotency keys for actions that must not
execute repeatedly for the same logical request.

Requirements:

-   Accept or derive an idempotency key.
-   Persist the key and associated execution state.
-   Reject or safely return the existing result for duplicate
    submissions.
-   Distinguish completed, failed, and uncertain executions.
-   Pass idempotency keys to external services when supported.

The harness must not claim exactly-once execution when the external
service does not provide idempotency or a reliable status-reconciliation
mechanism.

### FR-07: Execution budgets

The Budget Manager must support configurable limits such as:

-   Maximum run duration.
-   Maximum action/tool calls.
-   Maximum action executions.
-   Maximum retries.
-   Optional cost/token limits when reliable usage data is available.

Budget exhaustion must be recorded and must prevent further governed
execution according to policy.

### FR-08: Failure classification

Failures must be classified rather than reduced to a generic exception.

Initial categories:

-   Policy failure.
-   Authorization failure.
-   Approval rejected or expired.
-   Input validation failure.
-   Tool/action failure.
-   Network failure.
-   External service failure.
-   Timeout.
-   Budget exceeded.
-   Runtime failure.
-   Unknown external outcome.
-   Verification failure.

The system must preserve enough evidence to support diagnosis and safe
recovery.

### FR-09: Recovery and reconciliation

The harness must support identifying actions that need reconciliation.

Requirements:

-   Do not blindly retry an action with an uncertain external outcome.
-   Preserve the original request and execution evidence.
-   Support querying an external system for operation status through an
    action-specific reconciliation function.
-   Record the reconciliation result.
-   Permit retry only when the action's safety rules allow it.

Recovery should reconcile the prior action state; it should not
automatically replay the entire agent conversation.

### FR-10: Outcome verification

Actions may define a verification function that checks the authoritative
system of record.

Requirements:

-   Support synchronous verification initially.
-   Record verification status and evidence.
-   Distinguish action execution success from verified business success.
-   Never treat the agent's final natural-language response as proof of
    business completion.

### FR-11: Event history and observability

The Event Manager records structured events.

Initial event types:

``` text
run.created
run.started
run.completed
run.failed
run.cancelled
action.requested
action.policy_evaluated
action.approval_requested
action.approved
action.rejected
action.started
action.completed
action.failed
action.outcome_unknown
action.verified
budget.exceeded
recovery.required
recovery.completed
```

Each event should include, where applicable:

-   Event ID.
-   Event type.
-   Timestamp.
-   Run ID.
-   Agent ID.
-   Action execution ID.
-   Correlation ID.
-   Structured payload.

Requirements:

-   Append-only execution history.
-   Redaction of secrets and sensitive values.
-   Avoid unrestricted logging of model prompts and conversation
    contents.
-   Query events by run and action.
-   OpenTelemetry export can be added without making it a core
    dependency.

### FR-12: Configuration

The system must support validated project configuration.

Illustrative configuration:

``` yaml
project:
  name: demo-agent
  environment: development

harness:
  storage:
    backend: sqlite
    path: .harness/data.db

  execution:
    max_duration_seconds: 300
    max_action_calls: 30
    max_retries: 2

  security:
    default_action: deny
    require_policy: true
    approval_timeout_seconds: 300

  observability:
    enabled: true
    redact_secrets: true

agents:
  - name: demo-agent
    runtime: python
    enabled: true
```

Configuration requirements:

-   Validate types and values at startup.
-   Reject unknown security-sensitive configuration keys.
-   Never silently disable required security controls.
-   Keep secrets out of configuration files and logs.

### FR-13: CLI

The initial CLI should provide:

``` bash
agent-harness init
agent-harness config validate
agent-harness agents list
agent-harness runs list
agent-harness runs inspect <run-id>
agent-harness actions list <run-id>
agent-harness approvals list
agent-harness approvals approve <approval-id>
agent-harness approvals reject <approval-id>
agent-harness eval run
```

The CLI is for local development and inspection. It is not a substitute
for a secure multi-user approval service.

## 8. Data model

Initial entities:

  Entity             Purpose
  ------------------ ------------------------------------------
  Agent              Registered agent metadata
  Run                One agent execution
  ActionDefinition   Registered action metadata
  ActionExecution    One requested/executed action
  Policy             Policy definition
  PolicyDecision     Result of policy evaluation
  Approval           Human authorization request and decision
  ExecutionEvent     Append-only event record
  Budget             Run-level execution limits
  Verification       Evidence of business outcome

All records should use stable identifiers and UTC timestamps. SQLite is
the initial persistence backend. Storage interfaces should allow a
future PostgreSQL implementation.

### Action states

``` text
PENDING
AUTHORIZED
WAITING_APPROVAL
EXECUTING
SUCCEEDED
FAILED
OUTCOME_UNKNOWN
REQUIRES_RECONCILIATION
REJECTED
```

## 9. Public developer API

The public API should remain small and Pythonic.

Illustrative target API:

``` python
from agent_harness import Harness, Policy

harness = Harness()

harness.register_agent(
    name="demo-agent",
)

harness.add_policy(
    Policy(
        name="sensitive_action",
        approval="required",
    )
)

@harness.action(name="get_portfolio")
async def get_portfolio():
    return {"balance": 10000}


@harness.action(
    name="transfer_money",
    policy="sensitive_action",
)
async def transfer_money(amount: int):
    return {"transferred": amount}


async def main():
    async with harness.run(agent="demo-agent") as run:
        result = await run.call("get_portfolio")
        print(result)
```

This is a target API, not a requirement to implement every feature at
once. The final API must make the controlled execution path explicit and
difficult to bypass.

## 10. Technology choices

  Area              Initial choice
  ----------------- ------------------------------------
  Language          Python 3.12+
  Package manager   uv
  Validation        Pydantic
  Async support     asyncio
  Storage           SQLite
  CLI               Typer
  Testing           pytest
  Logging           Python logging / structured events
  Telemetry         OpenTelemetry integration later

Avoid Django, FastAPI, Redis, Celery, distributed workers, Kubernetes,
vector databases, and dashboard infrastructure in the first milestone.

## 11. Repository structure

``` text
agent-harness/
├── pyproject.toml
├── README.md
├── LICENSE
├── src/
│   └── agent_harness/
│       ├── __init__.py
│       ├── models.py
│       ├── registry.py
│       ├── runner.py
│       ├── actions.py
│       ├── policies.py
│       ├── approvals.py
│       ├── budgets.py
│       ├── events.py
│       ├── storage.py
│       ├── recovery.py
│       └── cli/
├── examples/
│   ├── basic_agent.py
│   ├── approval_workflow.py
│   └── simulated_failure.py
├── tests/
│   ├── unit/
│   ├── integration/
│   └── reliability/
└── docs/
    ├── architecture.md
    ├── security.md
    └── decisions/
```

The structure is a starting point. Modules should be split when there is
a clear responsibility, not merely to create many files.

## 12. Delivery plan

### Milestone 1 --- Core contracts and run lifecycle

-   Define Agent, Run, Action, Event, and result models.
-   Implement agent registration.
-   Implement run creation and lifecycle.
-   Add unit tests.
-   No policy engine or external integrations yet.

### Milestone 2 --- Action Gateway

-   Register callable actions.
-   Validate action inputs.
-   Execute actions only through the gateway.
-   Capture structured results and exceptions.
-   Test unregistered action rejection.

### Milestone 3 --- Policy Engine

-   Implement ALLOW, DENY, and REQUIRE_APPROVAL.
-   Add action allowlists and argument constraints.
-   Enforce default-deny for protected actions.
-   Test fail-closed behavior.

### Milestone 4 --- Approval Manager

-   Create approval requests.
-   Support approve, reject, expiration, and single-use semantics.
-   Bind approvals to exact action arguments.
-   Add a simple local approval interface.

### Milestone 5 --- Persistence and budgets

-   Persist runs, actions, approvals, and events in SQLite.
-   Enforce run duration and action-call limits.
-   Ensure history survives restart.

### Milestone 6 --- Reliability controls

-   Add idempotency.
-   Add failure classification.
-   Add unknown-outcome handling.
-   Add reconciliation and verification contracts.
-   Test timeout and duplicate scenarios.

### Milestone 7 --- CLI, documentation, and release

-   Implement initial inspection CLI.
-   Add examples and security documentation.
-   Add reliability test suite.
-   Prepare v0.1-alpha release.

## 13. Acceptance criteria

The initial release is acceptable when:

-   A developer can install and import the package.
-   An agent can start and finish a run.
-   Registered functions execute through the Action Gateway.
-   Unregistered actions cannot execute through the gateway.
-   Denied actions never execute.
-   Approval-required actions cannot execute before valid approval.
-   Approval cannot be reused or applied to modified arguments.
-   Duplicate submissions are handled safely.
-   Uncertain external outcomes are preserved for reconciliation rather
    than blindly retried.
-   Budgets are enforced.
-   Execution history survives process restart.
-   Events can be queried by run.
-   Sensitive values are redacted from logs.
-   Automated tests cover the security and reliability boundaries.

## 14. Reliability test scenarios

The test suite must include at least:

1.  Successful action execution.
2.  Unregistered action invocation.
3.  Policy denial.
4.  Approval required.
5.  Approval rejection.
6.  Approval expiration.
7.  Approval reuse attempt.
8.  Action arguments modified after approval.
9.  Duplicate request with the same idempotency key.
10. Action raises an exception.
11. Action exceeds its timeout.
12. Run exceeds its budget.
13. Process restarts after an action is recorded.
14. External operation succeeds but response times out.
15. Reconciliation discovers that the external operation already
    succeeded.
16. Verification reports that the expected business outcome did not
    occur.

The critical uncertain-outcome test must prove that the harness does not
submit the same external operation again without safe reconciliation.

## 15. Security principles

-   Enforce security outside the model.
-   Treat agent-provided arguments as untrusted input.
-   Keep policies and approval authority outside agent control.
-   Fail closed when a required policy cannot be evaluated.
-   Do not expose credentials to the model.
-   Redact secrets from logs and events.
-   Make approval single-use and action-specific.
-   Do not blindly retry uncertain external operations.
-   Ensure sensitive business functions cannot bypass the gateway.
-   Document the limits of each runtime integration.

## 16. Future integrations --- explicitly out of initial scope

The architecture should allow future adapters without importing
runtime-specific dependencies into the core.

Potential future integrations:

1.  Claude Agent SDK adapter.
2.  Claude Code hooks adapter.
3.  MCP tool adapter.
4.  Shell command adapter.
5.  OpenTelemetry exporter.
6.  PostgreSQL storage backend.
7.  Optional management API and dashboard.

Runtime hooks can intercept supported tool invocations, but they cannot
guarantee control over arbitrary operations inside scripts or
subprocesses. Sensitive business operations must still pass through the
Action Gateway.

## 17. First implementation ticket

**Title:** Implement core models and agent run lifecycle

**Scope:**

-   Create the Python package and project configuration.
-   Define Agent and Run models.
-   Implement agent registration.
-   Implement run creation and lifecycle transitions.
-   Generate stable run IDs.
-   Add UTC timestamps.
-   Add unit tests for valid and invalid transitions.
-   Add one basic example.

**Out of scope:**

-   Action Gateway.
-   Policies.
-   Human approval.
-   Idempotency.
-   External APIs.
-   Claude integration.
-   AKD integration.
-   Dashboard.

**Definition of done:**

-   Tests pass.
-   Public imports are documented.
-   Basic example runs.
-   Invalid state transitions are rejected.
-   The implementation does not introduce runtime-specific dependencies.

------------------------------------------------------------------------

**Product direction:** Build a small, reliable Python execution-control
library first. Use a simple demonstration agent to validate it. Add AKD
later as a reference integration, without making AKD-specific concepts
part of the generic core.
