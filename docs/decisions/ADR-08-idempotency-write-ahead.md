# ADR-08: Idempotency key ownership and the write-ahead rule

**Status:** Accepted, amended 2026-12-10 (per-action retry policy removed) 2026-12-11 (intentional repeats, H-36) and 2026-12-11 (hold while unknown, #117)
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

**Amendment (2026-12-11): hold while unknown, and a person's resolution (#117).** The guard above ("an unknown outcome for the action in the run blocks it") only sees its own run. An application that starts one run per command (a CLI that places one order per invocation) gets no protection from it. So an action can opt in: `@harness.action(hold_while_unknown=("symbol", "side", "account"))`. A new call of that action, from any run and any agent, is refused (`OUTCOME_UNKNOWN`, recorded as `action.denied` with `held_by`) while an earlier call with the same values for those arguments may still be sending or has an unknown outcome: `AUTHORIZED`, `EXECUTING` (also a call cut off before `recover()` ran), `OUTCOME_UNKNOWN` or `REQUIRES_RECONCILIATION`. The hold is checked when the call is made and again when an approval it waited for arrives. Other arguments don't count. Values are compared on the plain arguments; if those were purged, a secret argument counts as the same (fail closed). Nothing runs, nothing is retried. To settle it without a reconciler, a person who checked the external system records the answer: `harness.resolve(id, happened=..., by=..., reason=...)`, or `agent-harness actions resolve ID --happened|--did-not-happen --reason ...`. It is a manual reconciliation: the action becomes SUCCEEDED or FAILED, `recovery.completed` names the person and the reason, and a run left RECOVERY_REQUIRED ends as for a reconciler. Only an approver may, only for an unknown outcome or a call left `EXECUTING` (the person says its process is gone), only once; the reason is required and is stored with the action's secret argument values redacted. A resolved-as-happened action keeps no error fields; resolved-as-not-happened is FAILED with `action_failure`. An action without `hold_while_unknown` behaves as before.
