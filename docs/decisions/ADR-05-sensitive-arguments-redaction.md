# ADR-05: Sensitive arguments and redaction

**Status:** Accepted
**Date:** 2026-12-09

**Context.** Events and logs must not contain secrets, but approvers must see the exact arguments they approve.

**Decision.**
- Action schemas mark sensitive fields (`Secret[str]` or field metadata).
- Plain validated arguments are stored once, in a `sensitive_arguments` table keyed by action execution ID.
- Events, logs, CLI listings and normal API responses hold only redacted copies.
- Plain arguments are returned only to principals with the approver role, on the approval inspect endpoint and command.
- The approval binding hash is calculated from the plain canonical arguments, so redaction never weakens the binding.
- Retention: plain arguments can be purged after a configured period; the hash and redacted copy remain.
