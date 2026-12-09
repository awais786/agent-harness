"""Reconciliation of unknown outcomes (H-16, spec FR-09, ADR-08).

An action whose outcome is unknown (OUTCOME_UNKNOWN, or REQUIRES_RECONCILIATION after a
crash) is never resent blindly. The application registers a reconciler per action that asks
the external system what happened:

    @harness.reconciler("transfer")
    async def find_transfer(request: ReconcileRequest) -> Reconciliation:
        found = await bank.lookup(reference=request.idempotency_key)
        if found is None:
            return Reconciliation.not_found("no transfer with this reference")
        return Reconciliation.succeeded({"reference": found.id})

| The reconciler answers | The action becomes                         |
|------------------------|--------------------------------------------|
| succeeded(result)      | SUCCEEDED, with that result                |
| not_found(reason)      | FAILED (definite: retry rules may apply)   |
| unknown(reason)        | REQUIRES_RECONCILIATION (it stays blocked) |

A reconciler that raises, or returns anything else, counts as unknown. Ways to run it:
`await harness.reconcile(id)`, `await harness.reconcile_all()` at startup, or a `reconcile`
command record from the CLI, applied by the agent's process (it holds the reconcilers) at its
next governed call or at `reconcile_all` / `reconcile_pending`.

Events: `reconciliation.started` when a reconciler is asked, then `recovery.completed`
(settled) or `recovery.required` (still unknown). A run left RECOVERY_REQUIRED by a crash
becomes FAILED once none of its actions is unknown: its conversation is never replayed.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

from pydantic import TypeAdapter, ValidationError

from agentic_harness_core.core.action_states import transition_action
from agentic_harness_core.core.actions import ActionRegistry
from agentic_harness_core.core.commands import Commands
from agentic_harness_core.core.enums import ActionState, CommandType, EventType, RunState
from agentic_harness_core.core.errors import ActionNotFoundError, HarnessError
from agentic_harness_core.core.events import record_event
from agentic_harness_core.core.models import HARNESS_ACTOR, JsonObject, Principal
from agentic_harness_core.core.redaction import SecretValues, scrub_object, scrub_text
from agentic_harness_core.core.runs import transition_run
from agentic_harness_core.core.storage import Store

__all__ = [
    "UNKNOWN_STATES",
    "ReconcileRequest",
    "Reconciled",
    "Reconciler",
    "Reconciliation",
    "Reconciliations",
]

UNKNOWN_STATES = (ActionState.OUTCOME_UNKNOWN, ActionState.REQUIRES_RECONCILIATION)
_SETTLED = (ActionState.SUCCEEDED, ActionState.FAILED)
_INTERRUPTED_RUN = "the run was interrupted; its actions were reconciled"
_JSON_OBJECT: TypeAdapter[JsonObject] = TypeAdapter(JsonObject)


@dataclass(frozen=True)
class Reconciliation:
    """A reconciler's answer: what the external system says happened."""

    outcome: Literal["succeeded", "not_found", "unknown"]
    result: JsonObject = field(default_factory=dict)
    reason: str = ""

    @classmethod
    def succeeded(cls, result: JsonObject | None = None, reason: str = "found") -> "Reconciliation":
        return cls("succeeded", result or {}, reason)

    @classmethod
    def not_found(cls, reason: str) -> "Reconciliation":
        return cls("not_found", {}, reason)

    @classmethod
    def unknown(cls, reason: str) -> "Reconciliation":
        return cls("unknown", {}, reason)


@dataclass(frozen=True)
class ReconcileRequest:
    """What a reconciler gets: enough to look the action up in the external system."""

    execution_id: str
    action: str
    arguments: JsonObject
    """The plain arguments (the redacted ones if the plain ones were purged, ADR-05)."""
    idempotency_key: str
    """The key the action was sent with (`current_idempotency_key()` at the time)."""
    failure_message: str | None


@dataclass(frozen=True)
class Reconciled:
    """What a reconciliation attempt did."""

    execution_id: str
    state: ActionState
    reason: str


Reconciler = Callable[[ReconcileRequest], Awaitable[Reconciliation]]


class Reconciliations:
    """Reconcilers by action, and the reconciliation process. One per harness."""

    def __init__(
        self, store: Store, actions: ActionRegistry, secrets: SecretValues, commands: Commands
    ) -> None:
        self._store = store
        self._actions = actions
        self._secrets = secrets
        self._commands = commands
        self._reconcilers: dict[str, Reconciler] = {}

    def register(self, action: str, reconciler: Reconciler) -> None:
        try:
            self._actions.get(action)
        except ActionNotFoundError:
            raise HarnessError(f"unknown action {action!r}: register the action first") from None
        if action in self._reconcilers:
            raise HarnessError(f"a reconciler for {action!r} is already registered")
        self._reconcilers[action] = reconciler

    def has(self, action: str) -> bool:
        return action in self._reconcilers

    async def reconcile(self, execution_id: str, *, by: Principal | None = None) -> Reconciled:
        """Ask the action's reconciler what happened, and record the answer."""
        actor = by or HARNESS_ACTOR
        with self._store.transaction() as tx:
            execution = tx.action_executions.get(id=execution_id)
            if execution is None:
                raise HarnessError(f"unknown action execution {execution_id!r}")
            if execution.state not in UNKNOWN_STATES:
                return Reconciled(
                    execution.id,
                    execution.state,
                    f"nothing to reconcile: the action is {execution.state}",
                )
            reconciler = self._reconcilers.get(execution.action_name)
            if reconciler is None:
                return Reconciled(
                    execution.id,
                    execution.state,
                    f"no reconciler is registered for {execution.action_name}",
                )
            run = tx.runs.get(id=execution.run_id)
            assert run is not None  # noqa: S101
            record_event(tx, type=EventType.RECONCILIATION_STARTED, run=run, actor=actor,
                         action_execution_id=execution.id,
                         payload={"action": execution.action_name})  # fmt: skip
            stored = tx.sensitive_arguments.get(action_execution_id=execution.id)
            request = ReconcileRequest(
                execution_id=execution.id,
                action=execution.action_name,
                arguments=stored.arguments if stored is not None else execution.redacted_arguments,
                idempotency_key=execution.idempotency_key,
                failure_message=execution.failure_message,
            )

        answer = await self._ask(reconciler, request)
        reason = scrub_text(answer.reason, self._secrets)

        with self._store.transaction() as tx:
            execution = tx.action_executions.get(id=execution_id)
            assert execution is not None  # noqa: S101
            run = tx.runs.get(id=execution.run_id)
            assert run is not None  # noqa: S101
            if execution.state not in UNKNOWN_STATES:
                return Reconciled(
                    execution.id,
                    execution.state,
                    f"settled elsewhere meanwhile: the action is {execution.state}",
                )
            payload: JsonObject = {"reason": reason, "by": actor.id}
            if answer.outcome == "succeeded":
                execution = transition_action(
                    tx, execution, ActionState.SUCCEEDED, run=run, actor=actor,
                    result=scrub_object(answer.result, self._secrets), payload=payload,
                )  # fmt: skip
            elif answer.outcome == "not_found":
                execution = transition_action(
                    tx, execution, ActionState.FAILED, run=run, actor=actor,
                    failure_message=f"reconciled: {reason}", payload=payload,
                )  # fmt: skip
            elif execution.state is ActionState.OUTCOME_UNKNOWN:
                execution = transition_action(
                    tx, execution, ActionState.REQUIRES_RECONCILIATION, run=run, actor=actor,
                    payload=payload,
                )  # fmt: skip
            else:  # still unknown: no state change, but the attempt is on record
                record_event(tx, type=EventType.RECOVERY_REQUIRED, run=run, actor=actor,
                             action_execution_id=execution.id, payload=payload)  # fmt: skip
            if execution.state in _SETTLED and run.state is RunState.RECOVERY_REQUIRED:
                still_open = [
                    e for state in UNKNOWN_STATES
                    for e in tx.action_executions.find(where={"run_id": run.id, "state": state})
                ]  # fmt: skip
                if not still_open:
                    transition_run(tx, run, RunState.FAILED, actor=actor,
                                   failure_reason=_INTERRUPTED_RUN)  # fmt: skip
        return Reconciled(execution.id, execution.state, reason)

    async def _ask(self, reconciler: Reconciler, request: ReconcileRequest) -> Reconciliation:
        try:
            answer = await reconciler(request)
        except Exception as exc:  # the lookup itself failed: still unknown
            return Reconciliation.unknown(f"the reconciler failed: {type(exc).__name__}: {exc}")
        if not isinstance(answer, Reconciliation):
            return Reconciliation.unknown(
                f"the reconciler must return a Reconciliation, got {type(answer).__name__}"
            )
        try:
            _JSON_OBJECT.validate_python(answer.result)
        except ValidationError:
            return Reconciliation.unknown("the reconciler's result must be a JSON object")
        return answer

    async def reconcile_pending(self) -> list[Reconciled]:
        """Apply pending `reconcile` command records for actions with a reconciler here."""
        done = []
        for command in self._commands.pending():
            if command.type is not CommandType.RECONCILE:
                continue
            with self._store.read() as tx:
                execution = tx.action_executions.get(id=command.target_id)
            assert execution is not None  # checked when the command was written  # noqa: S101
            if not self.has(execution.action_name):
                continue  # another process holds this action's reconciler
            outcome = await self.reconcile(execution.id, by=command.principal)
            settled = outcome.state in _SETTLED and not outcome.reason.startswith("nothing")
            self._commands.finish(command.id, applied=settled,
                                  reason=None if settled else outcome.reason)  # fmt: skip
            done.append(outcome)
        return done

    async def reconcile_all(self, *, agent: str | None = None) -> list[Reconciled]:
        """Apply pending reconcile commands, then reconcile every open unknown action (of
        `agent`'s runs, if given) that has a reconciler. Call it at startup, after
        `harness.recover()`."""
        done = {outcome.execution_id: outcome for outcome in await self.reconcile_pending()}
        with self._store.read() as tx:
            runs: set[str] | None = None
            if agent is not None:
                agent_ids = {a.id for a in tx.agents.find(where={"name": agent})}
                runs = {r.id for r in tx.runs.find() if r.agent_id in agent_ids}
            open_ = [
                e for state in UNKNOWN_STATES
                for e in tx.action_executions.find(where={"state": state}, order_by="created_at")
                if (runs is None or e.run_id in runs) and self.has(e.action_name)
                and e.id not in done
            ]  # fmt: skip
        for execution in open_:
            done[execution.id] = await self.reconcile(execution.id)
        return list(done.values())
