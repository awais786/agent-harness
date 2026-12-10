# Agent Harness

Python execution-control layer for AI agents (Part 1) + React dashboard (Part 2).

## Sources of truth
- Specs: specs/01-harness-spec.md, specs/02-dashboard-spec.md
- Decisions: docs/decisions/ADR-01..ADR-08 (Accepted), ADR-09 (Proposed: not binding until accepted)
- Tickets: docs/agent-harness-tickets.md (GitHub issues #2-#57; ID map in tools/created-issues.json)
- Accepted ADRs are binding. If work requires changing one, stop and propose the change; never deviate silently.
- The design is settled: do not brainstorm alternatives to the specs unless asked.

## Rules
- One GitHub issue per plan, one PR per issue.
- harness/src/agentic_harness_core/core must not import anthropic, openai, mcp, fastapi or any agent framework.
- Security-sensitive code (gateway, policy, approvals, idempotency, redaction, auth) needs tests written first and human review.
- Never log secret values; use redacted fields.
  - Python 3.12+, uv, pytest, ruff, mypy strict for core.