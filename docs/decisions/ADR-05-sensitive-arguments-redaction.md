# ADR-05: Sensitive arguments and redaction

**Status:** Accepted, amended 2026-12-10 (who can see plain arguments in v0.1; retention not built)
**Date:** 2026-12-09

**Context.** Events and logs must not contain secrets, but approvers must see the exact arguments they approve.

**Decision.**
- Action schemas mark sensitive fields (`Secret[str]` or field metadata).
- Plain validated arguments are stored once, in a `sensitive_arguments` table keyed by action execution ID.
- Events, logs, CLI listings and normal API responses hold only redacted copies.
- Plain arguments are shown only on the approval inspect view and the approve/reject prompt. In v0.1 (CLI) that means anyone who can open the database; roles come with the Management API (v0.3). This is a v0.1 limit: keep the database readable only by the approvers' account, and out of the agent's reach (ADR-06).
- The approval binding hash is calculated from the plain canonical arguments, so redaction never weakens the binding.
- Retention (not built yet): plain arguments can be purged after a configured period; the hash and redacted copy remain. Reconcilers and verifiers already fall back to the redacted copy.
