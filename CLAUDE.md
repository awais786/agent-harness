# Agent Harness

Python execution-control layer for AI agents (package `agentic-harness-core`, in `harness/`). A dashboard (Part 2) was specified but is parked.

## Sources of truth
- Spec: specs/01-harness-spec.md (specs/02-dashboard-spec.md is parked)
- Decisions: docs/decisions/ADR-01..ADR-09 (all Accepted and built)
- Work items: GitHub issues. The original ticket list and the scripts that created issues #2-#57 are in docs/archive/ (history only).
- Accepted ADRs are binding. If work requires changing one, stop and propose the change; never deviate silently.
- The design is settled: do not brainstorm alternatives to the specs unless asked.

## Rules
- One GitHub issue per plan, one PR per issue.
- harness/src/agentic_harness_core/core must not import anthropic, openai, mcp, fastapi or any agent framework.
- Security-sensitive code (gateway, policy, approvals, idempotency, redaction, auth) needs tests written first and human review.
- Never log secret values; use redacted fields.
  - Python 3.12+, uv, pytest, ruff, mypy strict for core.