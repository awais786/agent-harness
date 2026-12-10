# Intentional repeats: `repeat=` on `run.call` (short design)

**Intent.** Sometimes the same call really should happen twice: the same order twice in a day, the same flight for a second trip. Today the application has to change its idempotency key itself (akd-app's test does `key + "-2"`). Chosen 2026-12-10: the harness supports this directly, so applications don't patch keys, and the record shows that a person repeated something on purpose.

## Goals
- `run.call(action, args, idempotency_key=key, repeat=2)` runs the call again as a new execution, with the full rules and a new approval.
- `repeat=2` called again is a duplicate, like any used key: it never runs twice.
- The record shows the repeat: the run's history and `approvals list` / `approvals inspect` say "repeat 2".
- A duplicate's answer says how to repeat on purpose.

## Non-goals
- Limits on how many repeats (that is cumulative limits, #103).
- Automatic retries. ADR-08's amendment removed them, and they stay removed: a repeat is always an explicit choice by application code.
- Letting the agent repeat. Like the key, `repeat` comes from application code, never from the model's tool call.

## Anti-goals
- Any way for a repeat to skip a rule, an approval, or the unknown-outcome guard.
- Changing the key of a call without `repeat` (existing keys and stored records keep working).

## Approaches (chosen in conversation)
- A. Document the pattern: each app adds a counter to its own key. No core change, but every app patches keys, and the record can't tell a repeat from any new key.
- **B. Built-in `repeat=` (chosen):** the harness derives the key and records the repeat. Needs an ADR-08 amendment, tests first, human review.
- C. A per-action `allow_repeat` setting: a second rule system beside policies. Dropped.

## Decisions
- **API.** `RunContext.call(..., idempotency_key=None, repeat=1)` and `ActionGateway.call(..., repeat=1)`.
- **Key.** `repeat=1` uses the key unchanged. `repeat=N` (N ≥ 2) uses `f"{key}#{N}"`. That is the key stored, used for duplicates, and given to the action by `current_idempotency_key()`, so an external API that takes it (a broker's client order id) sees a new id too. The 256-character limit applies to the derived key.
- **Misuse is a programming error, raised at once** (`ValueError`, nothing recorded): `repeat` below 1, not an int, or `repeat > 1` without an `idempotency_key` (calls without a key already get a fresh key each time, so a repeat means nothing there).
- **Recorded.** `ActionExecution.repeat` (a new optional field, default 1, in the JSON data: no migration). `action.requested` carries `repeat` when it is above 1 (a new optional field, allowed by ADR-03). `GatewayResult.repeat`.
- **Shown.** `approvals list` and `approvals inspect` show `repeat N` for N ≥ 2, so the approver knows it is a deliberate second (third, ...) one. `actions list` too.
- **Duplicate hint.** A duplicate's refusal message (failed, rejected, denied, expired) ends with "or call again with repeat=N+1 to do it again on purpose". A succeeded duplicate still returns the stored result (`duplicate=True`); its `repeat` tells the application which number to use next.
- **Unchanged.** Rules and approvals run in full for each repeat. An unknown outcome for the action in the run still blocks any new call, repeats included. The connectors (`dispatch_openai`) never pass `repeat`.
- **ADR-08** gets an amendment: why an explicit repeat differs from the removed retry policy.
- **Docs.** The guide's duplicates section gets "Doing it again on purpose", with the flight example. akd-app's `harness_test/run.py` then switches from its own suffix to `repeat=` (local, uncommitted).

## Tests first (security-sensitive: gateway, idempotency)
- `repeat=2` after a succeeded call runs again, asks for approval again, and uses key `k#2`; the action sees `k#2` from `current_idempotency_key()`.
- `repeat=2` twice: the second is a duplicate and never runs.
- After a rejected call, the same call returns the rejection, with the repeat hint; `repeat=2` can then be approved.
- A rule that denies the arguments denies every repeat; an unknown outcome blocks `repeat=2`.
- Misuse raises `ValueError`: `repeat=0`, `repeat=2` without a key.
- `repeat=1` gives exactly today's key and records.
- `repeat` is in `action.requested`, on the execution, on `GatewayResult`, and in the CLI's approval output.
- Mutation checks on the key derivation and the misuse checks.

## Left to the builder
- Exact wording of the hint and the CLI line.
- One issue and one PR, closing the issue.
