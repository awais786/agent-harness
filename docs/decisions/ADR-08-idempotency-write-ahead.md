# ADR-08: Idempotency key ownership and the write-ahead rule

**Status:** Accepted
**Date:** 2026-12-09

**Decision.**
- Keys are supplied by application code, or derived by the gateway as `hash(run_id, action_name, step_seq)`, where `step_seq` is the per-run count of governed calls to that action. The agent never supplies or influences a key.
- Two deliberate identical orders in one run get different keys (different `step_seq`). A retried tool call carries the same key only if the connector marks it as a retry.
- **Write-ahead:** before any external call, the gateway commits `EXECUTING` with the key and request. Only then does it call out.

Duplicates by existing state:

| Existing state | Result |
|---|---|
| SUCCEEDED | Return the stored result |
| FAILED (definite) | Retry only if the action's retry policy allows |
| EXECUTING found after restart | Mark REQUIRES_RECONCILIATION |
| OUTCOME_UNKNOWN | Refuse until reconciled |

- When the external API supports it (for example a broker client order ID), the key is passed through.

**Crash cases.**
- Crash before the `EXECUTING` commit: nothing was sent, so it is safe to retry.
- Crash after the commit but before or during the call: on restart the action becomes REQUIRES_RECONCILIATION and is never resent blindly.
