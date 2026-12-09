"""Action Gateway (H-08, spec 6.3): the only execution path for registered actions.

Every connector ends in `ActionGateway.call()`. For one call it:

1. Checks the run is RUNNING (stored state, so changes by other processes count).
2. Denies unregistered actions.
3. Validates the arguments; invalid ones never reach the policy or the function.
4. Records the execution (PENDING), plain arguments (ADR-05) and `action.requested`.
5. Denies disabled actions (stored flag, so a CLI disable from another process counts).
6. Evaluates the policy; an evaluator error is a DENY (fail closed). REQUIRE_APPROVAL stops
   here until the approval manager lands (H-13/H-14).
7. Commits EXECUTING durably *before* calling the function (write-ahead, ADR-08).
8. Runs the function under the action's timeout and records the outcome. A timeout or
   cancellation after the function started is OUTCOME_UNKNOWN, never FAILED (FR-08).

Results returned to the agent never contain the submitted values of invalid arguments or the
text of an exception: both can contain secrets.
"""

import asyncio
import hashlib
import re
from collections.abc import Mapping
from dataclasses import replace
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter, ValidationError

from agentic_harness_core.core.action_states import transition_action
from agentic_harness_core.core.actions import ActionRegistry, RegisteredAction
from agentic_harness_core.core.approvals import ApprovalManager, binding_hash
from agentic_harness_core.core.budgets import charge_call, charge_execution, record_breach
from agentic_harness_core.core.enums import (
    ActionState,
    EventType,
    FailureCategory,
    PolicyOutcome,
    RunState,
)
from agentic_harness_core.core.errors import ActionInputError, ActionNotFoundError
from agentic_harness_core.core.events import record_event
from agentic_harness_core.core.failures import classify_exception
from agentic_harness_core.core.models import (
    HARNESS_ACTOR,
    ActionExecution,
    Agent,
    JsonObject,
    PolicyDecision,
    Principal,
    Run,
    SensitiveArguments,
)
from agentic_harness_core.core.policy import PolicyEvaluator, PolicyVerdict
from agentic_harness_core.core.redaction import SecretValues, scrub_object, scrub_text
from agentic_harness_core.core.runs import transition_run
from agentic_harness_core.core.storage import Store, Transaction

__all__ = ["ActionGateway", "GatewayError", "GatewayResult", "GatewayStatus", "idempotency_key"]

_VALID_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_JSON_OBJECT: TypeAdapter[JsonObject] = TypeAdapter(JsonObject)


class GatewayStatus(StrEnum):
    """What happened to a call, as reported to the agent."""

    SUCCEEDED = "succeeded"
    DENIED = "denied"
    FAILED = "failed"
    OUTCOME_UNKNOWN = "outcome_unknown"
    APPROVAL_REQUIRED = "approval_required"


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


def idempotency_key(run_id: str, action_name: str, step_seq: int) -> str:
    """Gateway-derived key (ADR-08): never supplied or influenced by the agent."""
    material = f"{run_id}\x1f{action_name}\x1f{step_seq}".encode()
    return hashlib.sha256(material).hexdigest()


def _safe_name(name: str) -> str:
    """The requested action name, only if it is a plausible name (it comes from the agent)."""
    return name if _VALID_NAME.match(name) else "<invalid name>"


class ActionGateway:
    def __init__(
        self,
        store: Store,
        registry: ActionRegistry,
        policy: PolicyEvaluator,
        secrets: SecretValues | None = None,
        approvals: ApprovalManager | None = None,
    ) -> None:
        self._store = store
        self._registry = registry
        self._policy = policy
        self._secrets = secrets if secrets is not None else SecretValues()
        self._approvals = approvals if approvals is not None else ApprovalManager(store)

    async def call(
        self, run_id: str, action: str, arguments: Mapping[str, object], *, agent: Principal
    ) -> GatewayResult:
        """Request `action` with `arguments` on behalf of the agent running `run_id`."""
        outcome = self._authorize(run_id, action, arguments, agent=agent)
        if isinstance(outcome, GatewayResult):
            return outcome
        run, execution, registered, validated = outcome
        return await self._execute(run, execution, registered, dict(validated))

    # --- steps 1-6: everything before the external call, in one short transaction -------------

    def _authorize(
        self, run_id: str, action: str, arguments: Mapping[str, object], *, agent: Principal
    ) -> GatewayResult | tuple[Run, ActionExecution, RegisteredAction, BaseModel]:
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
            step_seq = len(
                tx.action_executions.find(where={"run_id": run.id, "action_name": action})
            )
            execution = ActionExecution(
                run_id=run.id,
                action_name=definition.name,
                action_version=definition.version,
                step_seq=step_seq + 1,
                idempotency_key=idempotency_key(run.id, definition.name, step_seq + 1),
                redacted_arguments=registered.redact(validated),
            )
            tx.action_executions.insert(execution)
            record_event(
                tx,
                type=EventType.ACTION_REQUESTED,
                run=run,
                actor=agent,
                action_execution_id=execution.id,
                payload={"action": definition.name, "arguments": execution.redacted_arguments},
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

    def _evaluate(
        self, run: Run, agent: Agent | None, registered: RegisteredAction, plain: JsonObject
    ) -> PolicyVerdict:
        """Evaluate the policy; any error, or an unusable verdict, becomes a DENY."""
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
        return GatewayResult(
            status=GatewayStatus.SUCCEEDED,
            action=execution.action_name,
            action_execution_id=execution.id,
            result=result,
        )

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


def _denied(action: str, reason: str, execution_id: str | None = None) -> GatewayResult:
    return GatewayResult(
        status=GatewayStatus.DENIED,
        action=_safe_name(action),
        action_execution_id=execution_id,
        error=GatewayError(category=FailureCategory.POLICY, message=reason),
    )
