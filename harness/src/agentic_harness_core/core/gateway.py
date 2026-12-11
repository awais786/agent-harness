"""Action Gateway (H-08, spec 6.3): the only execution path for registered actions.

Every connector ends in `ActionGateway.call()`. For one call it:

1. Checks the run is RUNNING (stored state, so changes by other processes count).
2. Denies unregistered actions.
3. Validates the arguments; invalid ones never reach the policy or the function.
4. Records the execution (PENDING), plain arguments (ADR-05) and `action.requested`.
5. Denies disabled actions (stored flag, so a CLI disable from another process counts).
6. Evaluates the policy; an evaluator error is a DENY (fail closed). REQUIRE_APPROVAL creates
   an approval (H-13) and waits for it (H-14, ADR-07 block mode): the run is WAITING_APPROVAL
   until the approval is decided or expires. Approved: the decision is verified, the run
   resumes and the call goes on to step 7. Rejected or expired: the agent gets a `rejected` /
   `expired` result and nothing runs. With no approvers registered nobody could decide, so
   the request expires at once instead of waiting out its timeout.
7. Commits EXECUTING durably *before* calling the function (write-ahead, ADR-08).
8. Runs the function under the action's timeout and records the outcome. A timeout or
   cancellation after the function started is OUTCOME_UNKNOWN, never FAILED (FR-08).

Results returned to the agent never contain the submitted values of invalid arguments or the
text of an exception: both can contain secrets.
"""

import asyncio
import fnmatch
import hashlib
import re
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass, replace
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter, ValidationError

from agentic_harness_core.core.action_states import transition_action
from agentic_harness_core.core.actions import ActionRegistry, RegisteredAction
from agentic_harness_core.core.approvals import ApprovalManager, binding_hash
from agentic_harness_core.core.budgets import (
    charge_call,
    charge_execution,
    record_breach,
)
from agentic_harness_core.core.commands import Commands
from agentic_harness_core.core.enums import (
    ActionState,
    ApprovalStatus,
    EventType,
    FailureCategory,
    PolicyOutcome,
    RunState,
    VerificationStatus,
)
from agentic_harness_core.core.errors import ActionInputError, ActionNotFoundError
from agentic_harness_core.core.events import record_event
from agentic_harness_core.core.failures import classify_exception
from agentic_harness_core.core.models import (
    HARNESS_ACTOR,
    ActionExecution,
    Agent,
    Approval,
    JsonObject,
    PolicyDecision,
    Principal,
    Run,
    SensitiveArguments,
    Verification,
)
from agentic_harness_core.core.policy import PolicyEvaluator, PolicyVerdict
from agentic_harness_core.core.reconciliation import UNKNOWN_STATES, Reconciliations
from agentic_harness_core.core.redaction import REDACTED, SecretValues, scrub_object, scrub_text
from agentic_harness_core.core.runs import transition_run
from agentic_harness_core.core.storage import Store, Transaction
from agentic_harness_core.core.verification import Verifiers

__all__ = [
    "ActionGateway",
    "GatewayError",
    "GatewayResult",
    "GatewayStatus",
    "current_idempotency_key",
    "idempotency_key",
]

_VALID_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_JSON_OBJECT: TypeAdapter[JsonObject] = TypeAdapter(JsonObject)


class GatewayStatus(StrEnum):
    """What happened to a call, as reported to the agent."""

    SUCCEEDED = "succeeded"
    DENIED = "denied"
    FAILED = "failed"
    OUTCOME_UNKNOWN = "outcome_unknown"
    REJECTED = "rejected"
    """A human rejected the call (ADR-07). Nothing ran."""
    EXPIRED = "expired"
    """Nobody decided in time (ADR-07). Nothing ran."""
    APPROVAL_REQUIRED = "approval_required"
    """Only when `ActionGateway.wait_for_approval` is off: the request is left pending."""


class GatewayError(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    category: FailureCategory
    message: str


class GatewayResult(BaseModel):
    """The structured result of a gateway call: what connectors return to the agent."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: GatewayStatus
    action: str
    action_execution_id: str | None = None
    result: JsonObject | None = None
    error: GatewayError | None = None
    approval_id: str | None = None
    """Set when the call needs a human decision: the approval to decide (H-13)."""
    idempotency_key: str | None = None
    """The call's key (ADR-08): pass it back as `idempotency_key` to repeat the call safely."""
    duplicate: bool = False
    """True if an earlier call with the same key answered this one: nothing ran again."""
    repeat: int = 1
    """The call's `repeat` (H-36). To do it again on purpose after a duplicate, call again with
    `repeat=` this plus one."""
    verification: VerificationStatus | None = None
    """The latest check of the system of record (H-17); None if the action has no verifier."""


_CURRENT_KEY: ContextVar[str | None] = ContextVar("idempotency_key", default=None)
_IN_PROGRESS = (
    ActionState.PENDING,
    ActionState.WAITING_APPROVAL,
    ActionState.AUTHORIZED,
    ActionState.EXECUTING,
)
_INTERRUPTED = "interrupted while executing (the process stopped); the action may have taken effect"
_ORPHANED_APPROVAL = "the agent stopped while waiting for this approval"
_ORPHANED_RUN = "the agent stopped while waiting for an approval"


def current_idempotency_key() -> str | None:
    """Inside a running action: its idempotency key, to pass to the external service (for
    example as a broker's client order ID) so it can drop duplicates too. None elsewhere."""
    return _CURRENT_KEY.get()


def idempotency_key(run_id: str, action_name: str, step_seq: int) -> str:
    """Gateway-derived key (ADR-08): never supplied or influenced by the agent."""
    material = f"{run_id}\x1f{action_name}\x1f{step_seq}".encode()
    return hashlib.sha256(material).hexdigest()


def _safe_name(name: str) -> str:
    """The requested action name, only if it is a plausible name (it comes from the agent)."""
    return name if _VALID_NAME.match(name) else "<invalid name>"


@dataclass(frozen=True)
class _Waiting:
    """A call that needs approval, waiting for the decision (H-14)."""

    run_id: str
    execution_id: str
    approval_id: str
    registered: RegisteredAction
    arguments: dict[str, object]


class ActionGateway:
    wait_for_approval: bool = True
    """ADR-07 block mode. Off only in tests (the request is left pending, and the call
    returns `approval_required`); a `defer` mode is reserved for later (ADR-07)."""
    approval_poll_seconds: float = 0.5
    """How often a waiting call looks for the decision."""
    deny_actions: tuple[str, ...] = ()
    """Globs of action names that are always DENIED, checked before the policy evaluator so
    no evaluator can allow them (ADR-09). Set by `Harness.from_config`."""

    def __init__(
        self,
        store: Store,
        registry: ActionRegistry,
        policy: PolicyEvaluator,
        secrets: SecretValues | None = None,
        approvals: ApprovalManager | None = None,
        commands: Commands | None = None,
        reconciliations: Reconciliations | None = None,
        verifiers: Verifiers | None = None,
    ) -> None:
        self._store = store
        self._registry = registry
        self._policy = policy
        self._secrets = secrets if secrets is not None else SecretValues()
        self._approvals = approvals if approvals is not None else ApprovalManager(store)
        self._commands = commands if commands is not None else Commands(store, self._approvals)
        self._in_flight: set[str] = set()  # executions this process is running right now
        self._waiting_on: set[str] = set()  # approvals a call in this process waits for
        self._verifiers = (
            verifiers if verifiers is not None else Verifiers(store, registry, self._secrets)
        )
        self._reconciliations = (
            reconciliations
            if reconciliations is not None
            else Reconciliations(store, registry, self._secrets)
        )

    async def call(
        self,
        run_id: str,
        action: str,
        arguments: Mapping[str, object],
        *,
        agent: Principal,
        idempotency_key: str | None = None,
        repeat: int = 1,
    ) -> GatewayResult:
        """Request `action` with `arguments` on behalf of the agent running `run_id`.
        `idempotency_key` comes from the application, never the agent (ADR-08). `repeat=N`
        (N >= 2) does the same call again on purpose, as key `<idempotency_key>#N` (H-36): a new
        execution, with the full rules and a new approval. Misuse raises `ValueError`."""
        if isinstance(repeat, bool) or not isinstance(repeat, int) or repeat < 1:
            raise ValueError(f"repeat must be an int of at least 1, got {repeat!r}")
        if repeat > 1 and idempotency_key is None:
            raise ValueError("repeat needs an idempotency_key: without one, every call is new")
        key = idempotency_key if repeat == 1 else f"{idempotency_key}#{repeat}"
        self._apply_commands(run_id)  # ADR-01: e.g. a cancel from the CLI counts from now
        result = await self._call(run_id, action, arguments, agent, key, repeat)
        if result.action_execution_id is not None and result.idempotency_key is None:
            with self._store.read() as tx:
                execution = tx.action_executions.get(id=result.action_execution_id)
            assert execution is not None  # noqa: S101
            result = result.model_copy(update={"idempotency_key": execution.idempotency_key})
        return result.model_copy(update={"repeat": repeat})

    async def _call(
        self,
        run_id: str,
        action: str,
        arguments: Mapping[str, object],
        agent: Principal,
        key: str | None,
        repeat: int = 1,
    ) -> GatewayResult:
        outcome = self._authorize(run_id, action, arguments, agent=agent, key=key, repeat=repeat)
        if isinstance(outcome, GatewayResult):
            return outcome
        if isinstance(outcome, _Waiting):
            result = await self._wait(outcome)
            result = result.model_copy(update={"approval_id": outcome.approval_id})
        else:
            run, execution, registered, validated = outcome
            result = await self._execute(run, execution, registered, dict(validated))
        self._apply_commands(run_id)
        return result

    def _apply_commands(self, run_id: str) -> None:
        """Apply this run's pending command records (H-18), e.g. a cancel from the CLI."""
        self._commands.apply_pending(run_id)

    # --- steps 1-6: everything before the external call, in one short transaction -------------

    def _authorize(
        self,
        run_id: str,
        action: str,
        arguments: Mapping[str, object],
        *,
        agent: Principal,
        key: str | None = None,
        repeat: int = 1,
    ) -> GatewayResult | _Waiting | tuple[Run, ActionExecution, RegisteredAction, BaseModel]:
        with self._store.transaction() as tx:
            run = tx.runs.get(id=run_id)
            if run is None:
                return _denied(action, "unknown run")
            if run.state is not RunState.RUNNING:
                return self._refuse(tx, run, action, f"run is {run.state}", FailureCategory.POLICY)

            breach = charge_call(tx, run)
            if breach is not None:
                record_breach(tx, run, breach, actor=HARNESS_ACTOR)
                if breach.limit == "max_duration_seconds":  # cooperative deadline: end the run
                    run = transition_run(
                        tx, run, RunState.TIMED_OUT, actor=HARNESS_ACTOR,
                        failure_reason=breach.reason,
                    )  # fmt: skip
                return self._refuse(tx, run, action, breach.reason, FailureCategory.BUDGET)

            try:
                registered = self._registry.get(action)
            except ActionNotFoundError:
                return self._refuse(tx, run, action, "unregistered action", FailureCategory.POLICY)

            try:
                validated = registered.validate(arguments)
            except ActionInputError as exc:
                errors: list[JsonValue] = []
                for error in exc.errors:  # field, type, message: never the submitted values
                    item: dict[str, JsonValue] = dict(error)
                    errors.append(item)
                return self._refuse(
                    tx,
                    run,
                    action,
                    str(exc),
                    FailureCategory.INPUT_VALIDATION,
                    status=GatewayStatus.FAILED,
                    extra={"errors": errors},
                )

            definition = registered.definition
            if key is not None and not 1 <= len(key) <= 256:
                return self._refuse(tx, run, action, "idempotency key must be 1 to 256 characters",
                                    FailureCategory.POLICY)  # fmt: skip
            if key is not None:
                existing = tx.action_executions.find(
                    where={"action_name": definition.name, "idempotency_key": key}
                )
                if existing:
                    return self._duplicate(tx, run, existing[0], registered, validated)
            unsettled = [
                e for state in UNKNOWN_STATES
                for e in tx.action_executions.find(
                    where={"run_id": run.id, "action_name": definition.name, "state": state}
                )
            ]  # fmt: skip
            if unsettled:  # FR-09: no blind retry, e.g. the model trying again after a timeout
                return self._refuse(
                    tx, run, action,
                    f"an earlier {definition.name} in this run has an unknown outcome; it must "
                    f"be reconciled before {definition.name} can run again in this run",
                    FailureCategory.UNKNOWN_EXTERNAL_OUTCOME, status=GatewayStatus.OUTCOME_UNKNOWN,
                )  # fmt: skip
            held_by = _held_by(tx, registered, validated.model_dump(mode="json"))
            if held_by is not None:  # the same guard across runs, when the action asks for it
                return self._refuse(
                    tx, run, action, _held_message(registered, held_by),
                    FailureCategory.UNKNOWN_EXTERNAL_OUTCOME, status=GatewayStatus.OUTCOME_UNKNOWN,
                    extra={"held_by": held_by},
                )  # fmt: skip
            step_seq = len(
                tx.action_executions.find(where={"run_id": run.id, "action_name": action})
            )
            execution = ActionExecution(
                run_id=run.id,
                action_name=definition.name,
                action_version=definition.version,
                step_seq=step_seq + 1,
                idempotency_key=key or idempotency_key(run.id, definition.name, step_seq + 1),
                repeat=repeat,
                redacted_arguments=registered.redact(validated),
            )
            tx.action_executions.insert(execution)
            requested: JsonObject = {
                "action": definition.name, "arguments": execution.redacted_arguments,
            }  # fmt: skip
            if repeat > 1:
                requested["repeat"] = repeat  # an intentional repeat (H-36)
            record_event(
                tx,
                type=EventType.ACTION_REQUESTED,
                run=run,
                actor=agent,
                action_execution_id=execution.id,
                payload=requested,
            )
            plain = validated.model_dump(mode="json")
            for name in definition.secret_fields:  # known from now on, so it can be scrubbed
                self._secrets.add(plain[name])
            tx.sensitive_arguments.insert(
                SensitiveArguments(action_execution_id=execution.id, arguments=plain)
            )

            stored = tx.action_definitions.get(name=definition.name, version=definition.version)
            if stored is None or not stored.enabled:
                execution = transition_action(
                    tx, execution, ActionState.DENIED, run=run, actor=HARNESS_ACTOR,
                    failure_category=FailureCategory.POLICY, payload={"reason": "action disabled"},
                )  # fmt: skip
                return _denied(action, "action disabled", execution.id)

            verdict = self._evaluate(run, tx.agents.get(id=run.agent_id), registered, plain)
            verdict = replace(verdict, reason=scrub_text(verdict.reason, self._secrets))
            decision = PolicyDecision(
                action_execution_id=execution.id,
                policy_name=verdict.policy_name,
                policy_version=verdict.policy_version,
                outcome=verdict.outcome,
                reason=verdict.reason,
            )
            tx.policy_decisions.insert(decision)
            decision_payload: JsonObject = {
                "outcome": verdict.outcome.value,
                "reason": verdict.reason,
                "policy": verdict.policy_name,
                "policy_version": verdict.policy_version,
            }

            if verdict.outcome is PolicyOutcome.DENY:
                execution = transition_action(
                    tx, execution, ActionState.DENIED, run=run, actor=HARNESS_ACTOR,
                    failure_category=FailureCategory.POLICY, payload=decision_payload,
                )  # fmt: skip
                return _denied(action, verdict.reason, execution.id)
            if verdict.outcome is PolicyOutcome.REQUIRE_APPROVAL:
                approval = self._approvals.request(
                    tx,
                    execution,
                    binding=binding_hash(
                        plain,
                        action=definition.name,
                        action_version=definition.version,
                        policy=verdict.policy_name,
                        policy_version=verdict.policy_version,
                    ),
                    context={"reason": verdict.reason, "policy": verdict.policy_name,
                             "policy_version": verdict.policy_version},
                )  # fmt: skip
                execution = transition_action(
                    tx, execution, ActionState.WAITING_APPROVAL, run=run, actor=HARNESS_ACTOR,
                    payload={**decision_payload, "approval_id": approval.id},
                )  # fmt: skip
                if self.wait_for_approval and not self._approvals.has_approvers:
                    message = (
                        f"{verdict.reason}; no approvers are registered, so nobody can approve"
                    )
                    self._approvals.expire_now(tx, approval, run, message)
                    return GatewayResult(
                        status=GatewayStatus.EXPIRED, action=action,
                        action_execution_id=execution.id, approval_id=approval.id,
                        error=GatewayError(category=FailureCategory.APPROVAL_EXPIRED,
                                           message=message),
                    )  # fmt: skip
                if self.wait_for_approval:
                    transition_run(tx, run, RunState.WAITING_APPROVAL, actor=HARNESS_ACTOR,
                                   payload={"approval_id": approval.id})  # fmt: skip
                    return _Waiting(run.id, execution.id, approval.id, registered,
                                    dict(validated))  # fmt: skip
                return GatewayResult(
                    status=GatewayStatus.APPROVAL_REQUIRED,
                    action=action,
                    action_execution_id=execution.id,
                    approval_id=approval.id,
                    error=GatewayError(
                        category=FailureCategory.AUTHORIZATION, message=verdict.reason
                    ),
                )
            breach = charge_execution(tx, run)
            if breach is not None:
                record_breach(
                    tx, run, breach, actor=HARNESS_ACTOR, action_execution_id=execution.id
                )
                execution = transition_action(
                    tx, execution, ActionState.DENIED, run=run, actor=HARNESS_ACTOR,
                    failure_category=FailureCategory.BUDGET, payload={"reason": breach.reason},
                )  # fmt: skip
                return GatewayResult(
                    status=GatewayStatus.DENIED,
                    action=execution.action_name,
                    action_execution_id=execution.id,
                    error=GatewayError(category=FailureCategory.BUDGET, message=breach.reason),
                )
            execution = transition_action(
                tx, execution, ActionState.AUTHORIZED, run=run, actor=HARNESS_ACTOR,
                payload=decision_payload,
            )  # fmt: skip
            return run, execution, registered, validated

    # --- waiting for an approval (H-14, ADR-07) ----------------------------------------------

    async def _wait(self, waiting: _Waiting) -> GatewayResult:
        """Poll until the approval is decided or expires, then finish the call."""
        self._waiting_on.add(waiting.approval_id)
        try:
            while True:
                self._apply_commands(waiting.run_id)
                approval = self._approvals.get(waiting.approval_id)
                assert approval is not None  # approvals are never deleted  # noqa: S101
                if approval.status is not ApprovalStatus.PENDING:
                    break
                ended = self._run_ended(waiting)
                if ended is not None:
                    return ended
                if not self._approvals.expire(waiting.approval_id):
                    await asyncio.sleep(self.approval_poll_seconds)
        except asyncio.CancelledError:
            self._withdraw(waiting)
            raise
        finally:
            self._waiting_on.discard(waiting.approval_id)
        verified = approval.status is ApprovalStatus.APPROVED and self._approvals.verify(approval)
        resumed = self._resume(waiting, approval, verified=verified)
        if isinstance(resumed, GatewayResult):
            return resumed
        run, execution = resumed
        return await self._execute(run, execution, waiting.registered, waiting.arguments)

    def _resume(
        self, waiting: _Waiting, approval: Approval, *, verified: bool
    ) -> GatewayResult | tuple[Run, ActionExecution]:
        """After the decision: resume the run, and either refuse or hand back the execution."""
        with self._store.transaction() as tx:
            run = tx.runs.get(id=waiting.run_id)
            execution = tx.action_executions.get(id=waiting.execution_id)
            assert run is not None and execution is not None  # noqa: S101
            name = execution.action_name

            def cancel(run: Run, category: FailureCategory | None, message: str) -> GatewayResult:
                if execution.state in (ActionState.WAITING_APPROVAL, ActionState.AUTHORIZED):
                    transition_action(
                        tx, execution, ActionState.CANCELLED, run=run, actor=HARNESS_ACTOR,
                        failure_category=category, failure_message=message,
                        payload={"approval_id": approval.id, "reason": message},
                    )  # fmt: skip
                return GatewayResult(
                    status=GatewayStatus.DENIED, action=name, action_execution_id=execution.id,
                    error=GatewayError(category=category or FailureCategory.POLICY,
                                       message=message),
                )  # fmt: skip

            if run.state is not RunState.WAITING_APPROVAL:  # ended elsewhere while waiting
                return cancel(run, None, f"run is {run.state}")
            run = transition_run(tx, run, RunState.RUNNING, actor=HARNESS_ACTOR,
                                 payload={"approval_id": approval.id})  # fmt: skip
            if approval.status is not ApprovalStatus.APPROVED:
                rejected = approval.status is ApprovalStatus.REJECTED
                return GatewayResult(
                    status=GatewayStatus.REJECTED if rejected else GatewayStatus.EXPIRED,
                    action=name,
                    action_execution_id=execution.id,
                    error=GatewayError(
                        category=FailureCategory.APPROVAL_REJECTED
                        if rejected
                        else FailureCategory.APPROVAL_EXPIRED,
                        message=execution.failure_message or str(approval.status).lower(),
                    ),
                )
            if not verified:
                return cancel(
                    run, FailureCategory.AUTHORIZATION, "approval failed verification: not executed"
                )
            held_by = _held_by(tx, waiting.registered, waiting.arguments, exclude=execution.id)
            if held_by is not None:  # a matching call went unknown while this one waited
                message = _held_message(waiting.registered, held_by)
                refused = cancel(run, FailureCategory.UNKNOWN_EXTERNAL_OUTCOME, message)
                return refused.model_copy(update={"status": GatewayStatus.OUTCOME_UNKNOWN})
            breach = charge_execution(tx, run)
            if breach is not None:
                record_breach(tx, run, breach, actor=HARNESS_ACTOR,
                              action_execution_id=execution.id)  # fmt: skip
                return cancel(run, FailureCategory.BUDGET, breach.reason)
            return run, execution

    def _run_ended(self, waiting: _Waiting) -> GatewayResult | None:
        """If the run was ended elsewhere (e.g. cancelled from the CLI) while the call
        waited, withdraw the request and refuse the call."""
        with self._store.read() as tx:
            run = tx.runs.get(id=waiting.run_id)
        assert run is not None  # noqa: S101
        if run.state is RunState.WAITING_APPROVAL:
            return None
        self._withdraw(waiting)
        return GatewayResult(
            status=GatewayStatus.DENIED,
            action=waiting.registered.name,
            action_execution_id=waiting.execution_id,
            error=GatewayError(category=FailureCategory.POLICY, message=f"run is {run.state}"),
        )

    def _withdraw(self, waiting: _Waiting) -> None:
        """The waiting call was cancelled: withdraw the request and resume the run, so the
        caller's cancellation handling (e.g. `harness.run`) can end it normally."""
        with self._store.transaction() as tx:
            approval = tx.approvals.get(id=waiting.approval_id)
            run = tx.runs.get(id=waiting.run_id)
            assert approval is not None and run is not None  # noqa: S101
            self._approvals.withdraw(tx, approval, run)
            if run.state is RunState.WAITING_APPROVAL:
                transition_run(tx, run, RunState.RUNNING, actor=HARNESS_ACTOR,
                               payload={"approval_id": approval.id})  # fmt: skip

    def _evaluate(
        self, run: Run, agent: Agent | None, registered: RegisteredAction, plain: JsonObject
    ) -> PolicyVerdict:
        """Evaluate the policy; any error, or an unusable verdict, becomes a DENY. An action
        matching `deny_actions` is denied without asking the evaluator (ADR-09)."""
        name = registered.definition.name
        for pattern in self.deny_actions:
            if fnmatch.fnmatchcase(name, pattern):
                return PolicyVerdict(
                    outcome=PolicyOutcome.DENY,
                    reason=f"action {name} matches deny_actions {pattern!r}",
                    policy_name="managed_deny",
                )
        try:
            if agent is None:
                raise LookupError("run's agent not found")
            verdict = self._policy.evaluate(
                run=run, agent=agent, action=registered.definition, arguments=plain
            )
            PolicyDecision(  # validates name, version and reason before we rely on them
                action_execution_id="check",
                policy_name=verdict.policy_name,
                policy_version=verdict.policy_version,
                outcome=verdict.outcome,
                reason=verdict.reason,
            )
        except Exception as exc:
            return PolicyVerdict(
                outcome=PolicyOutcome.DENY,
                reason=f"policy evaluation error ({type(exc).__name__}): fail closed",
                policy_name="fail_closed",
            )
        return verdict

    def _refuse(
        self,
        tx: Transaction,
        run: Run,
        action: str,
        reason: str,
        category: FailureCategory,
        *,
        status: GatewayStatus = GatewayStatus.DENIED,
        extra: JsonObject | None = None,
    ) -> GatewayResult:
        """Record a refusal that happens before any execution record exists."""
        payload: JsonObject = {
            "action": _safe_name(action),
            "reason": reason,
            "failure_category": category.value,
        }
        payload.update(extra or {})
        record_event(tx, type=EventType.ACTION_DENIED, run=run, actor=HARNESS_ACTOR,
                     payload=payload)  # fmt: skip
        return GatewayResult(
            status=status, action=_safe_name(action),
            error=GatewayError(category=category, message=reason),
        )  # fmt: skip

    # --- duplicates and recovery (ADR-08) ----------------------------------------------------

    def _duplicate(
        self,
        tx: Transaction,
        run: Run,
        existing: ActionExecution,
        registered: RegisteredAction,
        validated: BaseModel,
    ) -> GatewayResult:
        """A call whose key was used before: never runs again. Answered from the earlier
        attempt's state, and recorded on it as a duplicate request. After a definite failure
        the application retries with a new key."""
        key = existing.idempotency_key
        name = existing.action_name
        first_run = tx.runs.get(id=existing.run_id)
        assert first_run is not None  # noqa: S101
        if first_run.agent_id != run.agent_id:
            return self._refuse(tx, run, name, f"idempotency key {key} belongs to another agent",
                                FailureCategory.POLICY)  # fmt: skip
        stored = tx.sensitive_arguments.get(action_execution_id=existing.id)
        same = (
            stored.arguments == validated.model_dump(mode="json")
            if stored is not None
            else existing.redacted_arguments == registered.redact(validated)
        )
        if not same:
            return self._refuse(
                tx, run, name, f"idempotency key {key} was already used with different arguments",
                FailureCategory.POLICY,
            )  # fmt: skip
        result: JsonObject | None = None
        error: GatewayError | None = None
        state = existing.state
        if state is ActionState.SUCCEEDED:
            status, outcome, result = (
                GatewayStatus.SUCCEEDED,
                "returned the stored result",
                existing.result,
            )
            checks = tx.verifications.find(
                where={"action_execution_id": existing.id}, order_by="checked_at"
            )
        else:
            if state is ActionState.FAILED:
                status, category = GatewayStatus.FAILED, existing.failure_category
                outcome = (f"an earlier attempt with this key failed: {existing.failure_message}; "
                           f"use a new key, or repeat={existing.repeat + 1} to try again on "
                           "purpose")  # fmt: skip
            elif state in UNKNOWN_STATES:
                status, category = (
                    GatewayStatus.OUTCOME_UNKNOWN,
                    FailureCategory.UNKNOWN_EXTERNAL_OUTCOME,
                )
                outcome = ("the outcome of an earlier attempt with this key is unknown; it must be "
                           "reconciled before the key can be used again")  # fmt: skip
            elif state in _IN_PROGRESS:
                status, category = GatewayStatus.DENIED, FailureCategory.POLICY
                outcome = ("an earlier attempt with this key is still in progress, or was "
                           "interrupted (call harness.recover() after a crash)")  # fmt: skip
            else:
                status, category = GatewayStatus.DENIED, FailureCategory.POLICY
                outcome = (
                    f"an earlier attempt with this key ended {state}; use a new key, or "
                    f"repeat={existing.repeat + 1} to do it again on purpose"
                )
            error = GatewayError(
                category=category or FailureCategory.ACTION_FAILURE, message=outcome
            )
        same_run = existing.run_id == run.id
        payload: JsonObject = {"action": name, "arguments": registered.redact(validated),
                               "duplicate": True, "outcome": outcome}  # fmt: skip
        if not same_run:
            payload["duplicate_of"] = existing.id
        record_event(tx, type=EventType.ACTION_REQUESTED, run=run, actor=HARNESS_ACTOR,
                     action_execution_id=existing.id if same_run else None,
                     payload=payload)  # fmt: skip
        answer = GatewayResult(
            status=status, action=name, action_execution_id=existing.id, result=result,
            error=error, idempotency_key=existing.idempotency_key, duplicate=True,
        )  # fmt: skip
        if state is ActionState.SUCCEEDED and checks:
            return _with_verification(answer, checks[-1])
        return answer

    def recover(self, *, agent: str | None = None) -> list[ActionExecution]:
        """See `Harness.recover`."""
        recovered = []
        orphaned: list[str] = []
        with self._store.transaction() as tx:
            runs: set[str] | None = None
            if agent is not None:
                found = tx.agents.find(where={"name": agent})
                agent_ids = {a.id for a in found}
                runs = {r.id for r in tx.runs.find() if r.agent_id in agent_ids}
            for execution in tx.action_executions.find(where={"state": ActionState.EXECUTING}):
                if execution.id in self._in_flight or (
                    runs is not None and execution.run_id not in runs
                ):
                    continue
                run = tx.runs.get(id=execution.run_id)
                assert run is not None  # noqa: S101
                recovered.append(transition_action(
                    tx, execution, ActionState.REQUIRES_RECONCILIATION, run=run,
                    actor=HARNESS_ACTOR, failure_category=FailureCategory.UNKNOWN_EXTERNAL_OUTCOME,
                    failure_message=_INTERRUPTED,
                ))  # fmt: skip
                if run.state is RunState.RUNNING:
                    transition_run(tx, run, RunState.RECOVERY_REQUIRED, actor=HARNESS_ACTOR,
                                   failure_reason=_INTERRUPTED)  # fmt: skip
            for approval in tx.approvals.find(where={"status": ApprovalStatus.PENDING}):
                if approval.id in self._waiting_on or (
                    runs is not None and approval.run_id not in runs
                ):
                    continue
                run = tx.runs.get(id=approval.run_id)
                assert run is not None  # noqa: S101
                if run.state is not RunState.WAITING_APPROVAL:
                    continue  # nobody was blocked on it (no waiting call): leave it
                self._approvals.expire_now(tx, approval, run, _ORPHANED_APPROVAL)
                transition_run(tx, run, RunState.FAILED, actor=HARNESS_ACTOR,
                               failure_reason=_ORPHANED_RUN)  # fmt: skip
                orphaned.append(approval.id)
        for command in self._commands.pending():
            if command.target_id in orphaned:
                self._commands.apply(command.id)  # refused: the approval has expired
        return recovered

    # --- steps 7-8: write-ahead, call, record the outcome ------------------------------------

    async def _execute(
        self,
        run: Run,
        execution: ActionExecution,
        registered: RegisteredAction,
        arguments: dict[str, object],
    ) -> GatewayResult:
        with self._store.transaction(durable=True) as tx:
            execution = transition_action(
                tx, execution, ActionState.EXECUTING, run=run, actor=HARNESS_ACTOR
            )

        self._in_flight.add(execution.id)
        token = _CURRENT_KEY.set(execution.idempotency_key)
        try:
            return await self._call_out(run, execution, registered, arguments)
        finally:
            _CURRENT_KEY.reset(token)
            self._in_flight.discard(execution.id)

    async def _call_out(
        self,
        run: Run,
        execution: ActionExecution,
        registered: RegisteredAction,
        arguments: dict[str, object],
    ) -> GatewayResult:
        """Call the function (EXECUTING is already committed) and record its outcome."""
        timeout = registered.definition.timeout_seconds
        try:
            async with asyncio.timeout(timeout):
                raw = await registered.function(**arguments)
        except TimeoutError:
            return self._finish(
                run, execution, ActionState.OUTCOME_UNKNOWN, FailureCategory.TIMEOUT,
                f"timed out after {timeout}s; the action may have taken effect",
            )  # fmt: skip
        except asyncio.CancelledError:
            self._finish(
                run, execution, ActionState.OUTCOME_UNKNOWN, FailureCategory.RUNTIME,
                "cancelled while executing; the action may have taken effect",
            )  # fmt: skip
            raise
        except Exception as exc:
            classified = classify_exception(exc)
            return self._finish(
                run, execution, classified.state, classified.category,
                scrub_text(classified.message, self._secrets),
            )  # fmt: skip

        try:
            result = scrub_object(_JSON_OBJECT.validate_python(raw), self._secrets)
        except ValidationError:
            return self._finish(
                run, execution, ActionState.FAILED, FailureCategory.ACTION_FAILURE,
                f"action must return a JSON object, got {type(raw).__name__}",
            )  # fmt: skip
        with self._store.transaction() as tx:
            execution = transition_action(
                tx, execution, ActionState.SUCCEEDED, run=run, actor=HARNESS_ACTOR,
                result=result,
            )  # fmt: skip
        answer = GatewayResult(
            status=GatewayStatus.SUCCEEDED,
            action=execution.action_name,
            action_execution_id=execution.id,
            result=result,
        )
        if not self._verifiers.has(execution.action_name):
            return answer
        record = await self._verifiers.verify(execution.id)  # FR-10: before answering
        assert record is not None  # it has a verifier  # noqa: S101
        return _with_verification(answer, record)

    def _finish(
        self,
        run: Run,
        execution: ActionExecution,
        target: ActionState,
        category: FailureCategory,
        message: str,
    ) -> GatewayResult:
        with self._store.transaction() as tx:
            execution = transition_action(
                tx, execution, target, run=run, actor=HARNESS_ACTOR,
                failure_category=category, failure_message=message,
            )  # fmt: skip
        status = (
            GatewayStatus.OUTCOME_UNKNOWN
            if target is ActionState.OUTCOME_UNKNOWN
            else GatewayStatus.FAILED
        )
        return GatewayResult(
            status=status,
            action=execution.action_name,
            action_execution_id=execution.id,
            error=GatewayError(category=category, message=message),
        )


def _with_verification(answer: GatewayResult, record: Verification) -> GatewayResult:
    """A succeeded call's answer, given its latest verification: a failed check makes the
    call failed (category verification); the action's result stays, as a claim."""
    if record.status is VerificationStatus.FAILED:
        message = f"it ran, but verification failed: {record.reason}"
        error = GatewayError(category=FailureCategory.VERIFICATION, message=message)
        return answer.model_copy(
            update={"status": GatewayStatus.FAILED, "error": error, "verification": record.status}
        )
    return answer.model_copy(update={"verification": record.status})


_HOLDING = (ActionState.AUTHORIZED, ActionState.EXECUTING, *UNKNOWN_STATES)
"""States of a call that may have reached, or may still reach, the external system: it is
about to be sent, still running (or cut off before `recover()`), or its outcome is unknown."""


def _held_message(registered: RegisteredAction, held_by: str) -> str:
    return (
        f"held: an earlier {registered.name} ({held_by}) with the same "
        f"{', '.join(registered.hold_while_unknown)} is still running or has an unknown "
        "outcome. Check what happened, then record it with `agent-harness actions resolve "
        f"{held_by}`"
    )


def _held_by(
    tx: Transaction, registered: RegisteredAction, plain: Mapping[str, object],
    *, exclude: str | None = None,
) -> str | None:  # fmt: skip
    """The earlier call of this action, in any run, that holds this one: it may still be
    sending or its outcome is unknown (`_HOLDING`), and it had the same values for every
    `hold_while_unknown` argument. If its plain arguments were purged, a secret argument
    counts as the same (fail closed)."""
    hold = registered.hold_while_unknown
    if not hold:
        return None
    secret = registered.definition.secret_fields
    for state in _HOLDING:
        for earlier in tx.action_executions.find(
            where={"action_name": registered.name, "state": state}, order_by="created_at"
        ):
            if earlier.id == exclude:
                continue
            stored = tx.sensitive_arguments.get(action_execution_id=earlier.id)
            values = stored.arguments if stored is not None else earlier.redacted_arguments
            if all(
                values.get(name) == plain.get(name)
                or (stored is None and name in secret and values.get(name) == REDACTED)
                for name in hold
            ):
                return earlier.id
    return None


def _denied(action: str, reason: str, execution_id: str | None = None) -> GatewayResult:
    return GatewayResult(
        status=GatewayStatus.DENIED,
        action=_safe_name(action),
        action_execution_id=execution_id,
        error=GatewayError(category=FailureCategory.POLICY, message=reason),
    )
