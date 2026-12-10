# ADR-08: Idempotency key ownership and the write-ahead rule

**Status:** Accepted, amended 2026-12-10 (per-action retry policy removed) and 2026-12-11 (intentional repeats, H-36)
**Date:** 2026-12-09

**Decision.**
- Keys are supplied by application code, or derived by the gateway as `hash(run_id, action_name, step_seq)`, where `step_seq` is the per-run count of governed calls to that action. The agent never supplies or influences a key.
- Two deliberate identical orders in one run get different keys (different `step_seq`). A retried tool call carries the same key only if the connector marks it as a retry.
- **Write-ahead:** before any external call, the gateway commits `EXECUTING` with the key and request. Only then does it call out.

Duplicates by existing state:

| Existing state | Result |
|---|---|
| SUCCEEDED | Return the stored result |
| FAILED (definite) | Return the failure; to try again, the application uses a new key |
| EXECUTING found after restart | Mark REQUIRES_RECONCILIATION |
| OUTCOME_UNKNOWN | Refuse until reconciled |

- When the external API supports it (for example a broker client order ID), the key is passed through.

**Why the amendment.** A per-action retry policy (`max_retries`, attempt keys `<key>#n`, a retry budget) added rules nobody needed yet. A same-key repeat now never runs again; the application decides to retry by choosing a new key, which keeps "one key, at most one execution" simple.

**Crash cases.
- Crash before the `EXECUTING` commit: nothing was sent, so it is safe to retry.
- Crash after the commit but before or during the call: on restart the action becomes REQUIRES_RECONCILIATION and is never resent blindly.

**Amendment (2026-12-11): intentional repeats (H-36).** `run.call(..., idempotency_key=key, repeat=N)` with N ≥ 2 uses the key `<key>#N`. This is not the removed retry policy: nothing repeats automatically, there is no retry budget, and the agent can't ask for it. Application code decides that a call is the same operation done again on purpose (a second order, a second booking), and the harness records that decision (`repeat` on the execution, in `action.requested`, on the result, and in the CLI's approval and action lists). Each repeat is a new execution: every rule applies, it needs its own approval, and an unknown outcome for the action in the run still blocks it. "One key, at most one execution" is unchanged: `<key>#2` run twice is a duplicate. `repeat` below 1, or above 1 without an application key, raises `ValueError`.
