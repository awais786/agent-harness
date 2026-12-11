# Agent Harness — Part 2: Dashboard Specification

**Version:** 0.1 (revised)
**Status:** Parked. Not built; the server API and dashboard (#39 to #57) are to be rescoped before any work starts.
**Frontend:** React + TypeScript · **Backend:** Agent Harness Management API (Part 1, `agentic-harness-core[server]`)
**Communication:** REST + Server-Sent Events (SSE)

Related: `specs/01-harness-spec.md`, `docs/decisions/` (ADR-01 to ADR-09).

---

## 1. Purpose

The dashboard is the human operational interface for Agent Harness: observe agent runs, inspect actions and evidence, and, from v0.2 of the dashboard, approve, cancel and request reconciliation.

It is **not** an agent builder, LLM playground, chat interface, prompt manager or workflow designer, and it does not replace LangSmith or general LLM observability tools.

**Product promise:** Observe what your agents do. Control what they can execute. Verify what actually happened.

## 2. Principles

1. **Backend-enforced security.** The frontend is never a security boundary. Every check happens in the Management API.
2. **Evidence-based status.** Always distinguish:
   - *Agent-reported*: what the agent claimed (`claimed_result`).
   - *Executed*: the action ran without error.
   - *Verified*: a verifier confirmed it in the system of record.
   - *Unknown*: the external outcome is uncertain and needs reconciliation.

   The display status is computed by the backend (ADR-04). React never works it out from raw states.
3. **Real-time.** Events appear without refreshing; reconnects resume without gaps or duplicates.
4. **Optional.** The harness works fully without the dashboard; dashboard downtime never affects execution safety.
5. **Commands, not calls.** Every control (approve, cancel, reconcile) creates a command record through the API. Cancellation is cooperative and takes effect at the agent's next governed action; the UI says so.

## 3. Releases

| Dashboard | Harness | Scope |
|---|---|---|
| v0.1 | v0.2 | Read-only: overview, runs, live timeline, actions, unknown outcomes |
| v0.2 | v0.3 | Login, approval inbox, cancel and reconcile controls |
| Later | Later | Starting runs (needs a runner design), policy editing (needs DB-stored, versioned policies) |

## 4. Technology

| Area | Choice |
|---|---|
| Framework / language | React, TypeScript |
| Build | Vite |
| Styling / components | Tailwind CSS, shadcn/ui |
| Server state | TanStack Query |
| Local state | React state (add Zustand only if needed) |
| Routing | React Router |
| Forms / validation | React Hook Form, Zod |
| API types | Generated from Part 1's OpenAPI and event schemas (CI fails on drift) |
| Icons | Lucide |
| Tests | Vitest + React Testing Library, Playwright |

Built static files are served by the Management API, so one `agent-harness serve` runs both.

## 5. Pages

### 5.1 Overview (v0.1)
Active runs, runs waiting for approval, unknown outcomes, recent failures, backend connection state. Every number links to a filtered list.

### 5.2 Agents (v0.1)
Registered agents: name, description, runtime, enabled, recent runs. Read-only.

### 5.3 Runs list (v0.1)
Cursor-paginated, filterable by agent, status and time. Columns: run ID, agent, status, started, duration, governed actions, flags (waiting approval / unknown outcome / failed).

### 5.4 Run detail (v0.1)
- Header: run status, agent, times, budget usage, the agent's claimed result (labelled as a claim).
- Live event timeline (5.5).
- Actions table with display status.

### 5.5 Live event timeline (v0.1)
- SSE stream per run and global.
- Resume with `Last-Event-ID` (per-run `seq`); replay any missed events from history on reconnect.
- Batched rendering for high-frequency events; virtualised list for long runs.
- Shows the actor (human / agent / system) on every event.

### 5.6 Action detail (v0.1)
Request (redacted arguments), policy decision and reason, approval record, execution result or failure category, idempotency key and state, verification evidence, reconciliation history.

### 5.7 Unknown outcomes (v0.1 read-only, v0.2 controls)
Actions in `OUTCOME_UNKNOWN` or `REQUIRES_RECONCILIATION`, with evidence. v0.2 adds "Request reconciliation", shown as pending until the agent application applies the command.

### 5.8 Approval inbox (v0.2)
- Pending approvals with countdown to expiry.
- Approvers see the exact plain arguments; other roles see redacted values.
- Approve or reject with an explicit confirmation showing the action and arguments.
- Expired or already-decided approvals can't be submitted; backend rejection is shown clearly.

### 5.9 Run controls (v0.2)
"Request cancellation", with text saying it takes effect at the next governed action.

### 5.10 Policies (later, read-only first)
Policy list and recent decisions. Editing is out of scope until policies are stored in the database with versions.

## 6. API dependencies

| Dashboard need | Management API (Part 1) |
|---|---|
| Lists and details | Read endpoints with cursor pagination |
| Live updates | SSE with `Last-Event-ID` resume |
| Status labels | Server-computed display status |
| Approver view | Plain-argument endpoint, approver role only |
| Controls | Approve/reject (compare-and-set), cancel request, reconcile request → command records |
| Identity | Authenticated principal with role: viewer, approver, operator |

## 7. Security requirements

- Never execute business actions from the browser; controls only create command records.
- No secrets or tokens in localStorage; use HTTP-only session cookies or in-memory tokens.
- Roles enforced by the backend; the UI only hides what the backend already forbids.
- Approval endpoints authenticated before they exist (no unauthenticated approve, even on localhost).
- Explicit confirmation for every state-changing control.
- Sensitive arguments redacted except in the approver's approval view.
- No raw prompts or conversation history.
- TLS for any non-localhost deployment.
- Local mode is single-operator and must not be presented as a secure multi-user deployment.

## 8. Non-functional requirements

- Historical data viewable without a running agent or LLM.
- Graceful backend disconnection with a visible connection state.
- Pagination for long histories; virtualisation for long timelines.
- Visible, actionable API errors.
- Accessible status labels (text and icon, never color alone).
- Automated unit and end-to-end tests.

## 9. Testing

- Unit and component tests with Vitest + React Testing Library.
- **Fixture-backed end-to-end tests:** Part 1's reliability scenarios write SQLite fixtures; Playwright runs the dashboard against a Management API loaded with them. Screens for unknown outcomes, expired approvals, races and denials are tested against real recorded states.
- Contract check: regenerated TypeScript types must match the committed ones.

## 10. Milestones

| Milestone | Deliverables |
|---|---|
| D-M1 Foundation | Scaffold, generated API client, layout, connection state |
| D-M2 Observe | Overview, agents, runs list, run detail, action detail |
| D-M3 Live | SSE timeline, reconnect and resync |
| D-M4 Evidence | Display status badges, unknown outcomes view, fixture-backed e2e |
| D-M5 Control (needs harness auth) | Login, approval inbox, cancel and reconcile requests |

## 11. Acceptance criteria

**Dashboard v0.1**
- [ ] Connects to the Management API and shows connection state.
- [ ] Agents, runs and actions visible with pagination.
- [ ] Live events appear without refresh; no gaps or duplicates after reconnect.
- [ ] Agent-reported, executed, verified and unknown are visually and textually distinct.
- [ ] Unknown outcomes listed with evidence.
- [ ] E2E tests pass against reliability fixtures.

**Dashboard v0.2**
- [ ] Users log in; roles limit what they see and can do.
- [ ] Approvers see exact arguments and can approve or reject; reuse and expiry are rejected by the backend.
- [ ] Cancel and reconcile requests create command records and show their status.
- [ ] Unauthorized management operations are rejected by the backend.
- [ ] The harness keeps working with the dashboard stopped.

## 12. Out of scope

Agent building, chat interfaces, prompt management, workflow design, multi-agent orchestration, vector databases or memory, arbitrary code or shell execution, starting runs (until a runner exists), policy editing (until policies are stored with versions).
