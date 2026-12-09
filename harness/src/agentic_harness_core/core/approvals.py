"""Approval manager (H-13, spec FR-05, ADR-05, ADR-06 as amended).

When a policy says REQUIRE_APPROVAL, the gateway asks the manager for an `Approval`: a
request bound to the exact call by `binding_hash` (the plain canonical arguments, action
name and version, policy name and version). It is decided once, before it expires, by a
named human approver:

    harness.add_approver("alice")                        # or `approvers: [alice]` in config
    harness.approvals.decide(approval.id, "approve", "alice")
    # from a terminal: agent-harness approvals approve <id>

Every check in `decide`, in order: the approval exists, is still PENDING, its action is
still waiting, it has not expired, the principal is a registered approver and is not the
run's agent, and the stored arguments still produce the approval's binding hash. The
decision is then applied by compare-and-set, so of two racing approvers exactly one wins.
Refused attempts are recorded as `command.received` with the reason. `verify` re-checks an
approved decision against the stored records just before execution.

v0.1 limit (ADR-06): OS-user or container separation is the real boundary. An agent running
as an approver's OS user, or able to write the database or config, can approve itself.
"""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal

from agentic_harness_core.core.action_states import transition_action
from agentic_harness_core.core.enums import (
    ActionState,
    ActorKind,
    ApprovalStatus,
    Channel,
    EventType,
    FailureCategory,
)
from agentic_harness_core.core.events import record_event
from agentic_harness_core.core.models import (
    HARNESS_ACTOR,
    ActionExecution,
    Approval,
    JsonObject,
    Principal,
    Run,
    utc_now,
)
from agentic_harness_core.core.storage import Store, Transaction

__all__ = ["ApprovalManager", "Decision", "DecisionResult", "binding_hash"]

Decision = Literal["approve", "reject"]
_DECIDED: Mapping[Decision, ApprovalStatus] = {
    "approve": ApprovalStatus.APPROVED,
    "reject": ApprovalStatus.REJECTED,
}


# --- binding --------------------------------------------------------------


def _canonical(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


def binding_hash(
    arguments: JsonObject, *, action: str, action_version: int, policy: str, policy_version: int
) -> str:
    """SHA-256 (hex) binding an approval to the exact call: any change gives another hash."""
    return hashlib.sha256(
        _canonical(
            {
                "arguments": arguments,
                "action": action,
                "action_version": action_version,
                "policy": policy,
                "policy_version": policy_version,
            }
        )
    ).hexdigest()


@dataclass(frozen=True)
class DecisionResult:
    applied: bool
    reason: str


# --- the manager ----------------------------------------------------------------------------


class ApprovalManager:
    """Creates, decides, expires and verifies approvals. One per harness."""

    def __init__(self, store: Store, *, timeout_seconds: float = 300) -> None:
        self._store = store
        self.timeout_seconds = timeout_seconds
        self._approvers: set[str] = set()

    def add_approver(self, principal_id: str) -> None:
        """Allow `principal_id` (a person, by name) to decide approvals."""
        self._approvers.add(principal_id)

    @property
    def has_approvers(self) -> bool:
        """False if nobody could ever decide: the gateway then expires requests at once."""
        return bool(self._approvers)

    # --- reading -------------------------------------------------------------------------

    def get(self, approval_id: str) -> Approval | None:
        with self._store.read() as tx:
            return tx.approvals.get(id=approval_id)

    def pending(self, run_id: str | None = None) -> list[Approval]:
        where: dict[str, object] = {"status": ApprovalStatus.PENDING}
        if run_id is not None:
            where["run_id"] = run_id
        with self._store.read() as tx:
            return tx.approvals.find(where=where)

    def arguments(self, approval_id: str) -> JsonObject | None:
        """The plain arguments being approved: the approver's view (ADR-05)."""
        with self._store.read() as tx:
            approval = tx.approvals.get(id=approval_id)
            if approval is None:
                return None
            stored = tx.sensitive_arguments.get(action_execution_id=approval.action_execution_id)
        return None if stored is None else stored.arguments

    # --- the gateway's side --------------------------------------------------------------

    def request(
        self,
        tx: Transaction,
        execution: ActionExecution,
        *,
        binding: str,
        context: JsonObject,
    ) -> Approval:
        """Create the approval for `execution`, in the gateway's transaction."""
        now = utc_now()
        approval = Approval(
            run_id=execution.run_id,
            action_execution_id=execution.id,
            action_name=execution.action_name,
            binding_hash=binding,
            context=context,
            requested_at=now,
            expires_at=now + timedelta(seconds=self.timeout_seconds),
        )
        tx.approvals.insert(approval)
        return approval

    # --- deciding ------------------------------------------------------------------------

    def decide(
        self,
        approval_id: str,
        decision: Decision,
        principal_id: str,
        *,
        channel: Channel = Channel.CLI,
    ) -> DecisionResult:
        """Check and apply a decision (see module docstring). Never raises for a bad
        decision: it is refused, and recorded if the approval exists."""
        with self._store.transaction() as tx:
            approval = tx.approvals.get(id=approval_id)
            if approval is None:
                return DecisionResult(applied=False, reason="unknown approval")
            return self.decide_in(tx, approval, decision, principal_id, channel=channel)

    def is_approver(self, principal_id: str) -> bool:
        return principal_id in self._approvers

    def decide_in(
        self,
        tx: Transaction,
        approval: Approval,
        decision: Decision,
        principal_id: str,
        *,
        channel: Channel,
        command_id: str | None = None,
    ) -> DecisionResult:
        """`decide`, inside the caller's transaction (used to apply command records)."""
        run = tx.runs.get(id=approval.run_id)
        assert run is not None  # an approval always belongs to a stored run  # noqa: S101
        reason = self._refusal(tx, approval, run, principal_id)
        if reason is None:
            reason = self._apply(tx, approval, run, decision, principal_id, channel, command_id)
        if reason is not None:
            self._record(tx, run, approval, decision, principal_id, applied=False,
                         reason=reason, command_id=command_id)  # fmt: skip
            return DecisionResult(applied=False, reason=reason)
        verb = "approved" if decision == "approve" else "rejected"
        return DecisionResult(applied=True, reason=f"{verb} by {principal_id}")

    def _refusal(
        self, tx: Transaction, approval: Approval, run: Run, principal_id: str
    ) -> str | None:
        if approval.status is not ApprovalStatus.PENDING:
            return f"approval is already {approval.status}"
        execution = tx.action_executions.get(id=approval.action_execution_id)
        if execution is None or execution.state is not ActionState.WAITING_APPROVAL:
            return "the request is no longer waiting"
        if utc_now() >= approval.expires_at:
            self._expire(tx, approval, run)
            return "approval expired"
        if principal_id not in self._approvers:
            return f"{principal_id} is not a registered approver"
        agent = tx.agents.get(id=run.agent_id)
        if agent is not None and principal_id in (agent.name, agent.id):
            return "the run's agent cannot decide its own approval"
        if self._current_binding(tx, approval) != approval.binding_hash:
            return "arguments changed since the approval was requested"
        return None

    def _apply(
        self,
        tx: Transaction,
        approval: Approval,
        run: Run,
        decision: Decision,
        principal_id: str,
        channel: Channel,
        command_id: str | None,
    ) -> str | None:
        decider = Principal(kind=ActorKind.HUMAN, id=principal_id, channel=channel)
        decided = approval.model_copy(
            update={"status": _DECIDED[decision], "decided_by": decider, "decided_at": utc_now()}
        )
        if not tx.approvals.update(decided, expect={"status": ApprovalStatus.PENDING}):
            return "decided by someone else first"
        self._record(tx, run, approval, decision, principal_id, applied=True, reason=None,
                     command_id=command_id)  # fmt: skip
        execution = tx.action_executions.get(id=approval.action_execution_id)
        assert execution is not None  # noqa: S101
        payload: JsonObject = {"approval_id": approval.id, "decided_by": principal_id}
        if decision == "approve":
            transition_action(
                tx, execution, ActionState.AUTHORIZED, run=run, actor=decider, payload=payload
            )
        else:
            transition_action(
                tx, execution, ActionState.REJECTED, run=run, actor=decider,
                failure_category=FailureCategory.APPROVAL_REJECTED,
                failure_message=f"rejected by {principal_id}", payload=payload,
            )  # fmt: skip
        return None

    def _record(
        self,
        tx: Transaction,
        run: Run,
        approval: Approval,
        decision: Decision,
        principal_id: str,
        *,
        applied: bool,
        reason: str | None,
        command_id: str | None = None,
    ) -> None:
        payload: JsonObject = {
            "approval_id": approval.id,
            "decision": decision,
            "principal": principal_id,
            "applied": applied,
        }
        if reason is not None:
            payload["reason"] = reason
        if command_id is not None:
            payload["command_id"] = command_id
        record_event(
            tx,
            type=EventType.COMMAND_APPLIED if applied else EventType.COMMAND_RECEIVED,
            run=run,
            actor=Principal(kind=ActorKind.HUMAN, id=principal_id[:128] or "?"),
            action_execution_id=approval.action_execution_id,
            payload=payload,
        )

    # --- expiry --------------------------------------------------------------------------

    def expire(self, approval_id: str) -> bool:
        """Expire the approval if it is pending and past its expiry. True if it expired."""
        with self._store.transaction() as tx:
            approval = tx.approvals.get(id=approval_id)
            if approval is None or approval.status is not ApprovalStatus.PENDING:
                return False
            if utc_now() < approval.expires_at:
                return False
            run = tx.runs.get(id=approval.run_id)
            assert run is not None  # noqa: S101
            return self._expire(tx, approval, run)

    def _expire(
        self, tx: Transaction, approval: Approval, run: Run, message: str = "approval expired"
    ) -> bool:
        expired = approval.model_copy(update={"status": ApprovalStatus.EXPIRED})
        if not tx.approvals.update(expired, expect={"status": ApprovalStatus.PENDING}):
            return False  # decided by someone else first
        execution = tx.action_executions.get(id=approval.action_execution_id)
        assert execution is not None  # noqa: S101
        transition_action(
            tx, execution, ActionState.EXPIRED, run=run, actor=HARNESS_ACTOR,
            failure_category=FailureCategory.APPROVAL_EXPIRED,
            failure_message=message, payload={"approval_id": approval.id},
        )  # fmt: skip
        return True

    def expire_now(self, tx: Transaction, approval: Approval, run: Run, message: str) -> None:
        """Expire a pending approval at once, in the gateway's transaction."""
        self._expire(tx, approval, run, message)

    def withdraw(self, tx: Transaction, approval: Approval, run: Run) -> None:
        """The waiting call was cancelled: the request can no longer be decided. A pending
        approval becomes EXPIRED (off every pending list) and its action CANCELLED."""
        withdrawn = approval.model_copy(update={"status": ApprovalStatus.EXPIRED})
        if approval.status is ApprovalStatus.PENDING:
            tx.approvals.update(withdrawn, expect={"status": ApprovalStatus.PENDING})
        execution = tx.action_executions.get(id=approval.action_execution_id)
        assert execution is not None  # noqa: S101
        if execution.state in (ActionState.WAITING_APPROVAL, ActionState.AUTHORIZED):
            transition_action(
                tx, execution, ActionState.CANCELLED, run=run, actor=HARNESS_ACTOR,
                payload={"approval_id": approval.id, "reason": "the waiting call was cancelled"},
            )  # fmt: skip

    # --- verification --------------------------------------------------------------------

    def verify(self, approval: Approval) -> bool:
        """True only if `approval` was approved by a registered approver for the arguments
        stored now. Used just before executing (H-14)."""
        if approval.status is not ApprovalStatus.APPROVED or approval.decided_by is None:
            return False
        if approval.decided_by.id not in self._approvers:
            return False
        with self._store.read() as tx:
            return self._current_binding(tx, approval) == approval.binding_hash

    def _current_binding(self, tx: Transaction, approval: Approval) -> str | None:
        """The binding hash recomputed from the stored records, never from the approval."""
        execution = tx.action_executions.get(id=approval.action_execution_id)
        stored = tx.sensitive_arguments.get(action_execution_id=approval.action_execution_id)
        decisions = tx.policy_decisions.find(
            where={"action_execution_id": approval.action_execution_id}
        )
        if execution is None or stored is None or not decisions:
            return None  # a record was removed: the binding can't be trusted
        decision = decisions[-1]
        return binding_hash(
            stored.arguments,
            action=execution.action_name,
            action_version=execution.action_version,
            policy=decision.policy_name,
            policy_version=decision.policy_version,
        )
