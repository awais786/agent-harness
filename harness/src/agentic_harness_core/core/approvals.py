"""Approval manager (H-13, spec FR-05, ADR-05, ADR-06).

When a policy says REQUIRE_APPROVAL, the gateway asks the manager for an `Approval`: a
request bound to the exact call by `binding_hash` (the plain canonical arguments, action
name and version, policy name and version). It is decided once, before it expires, by a
registered human approver:

    key = new_private_key()                              # the approver keeps this secret
    harness.add_approver("alice", public_key_text(key))  # the harness holds only this
    signed = sign_decision(key, approval, "approve", "alice")
    harness.approvals.decide(signed)

Why signatures (ADR-06): the harness keeps only public keys, so nothing in the agent's
environment can produce a valid decision, and a decision can't be moved to another approval
or to changed arguments. `verify` re-checks a stored decision against the current records,
so a database edit that marks an approval APPROVED is detected and not executed (H-14).

Every check in `decide`, in order: the approval exists, is still PENDING, has not expired,
the principal is a registered approver, is not the run's agent, the signature matches this
approval and is valid, and the stored arguments still produce the approval's binding hash.
The decision is then applied by compare-and-set, so of two racing approvers exactly one
wins. Refused attempts are recorded as `command.received` with the reason.

Documented v0.1 limits (ADR-06): if the agent can read an approver's private key, or write
the list of approvers, approvals can't be guaranteed. OS-user or container separation is
the real boundary; signatures make a direct database edit detectable, not impossible.
"""

import base64
import binascii
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from pydantic import BaseModel, ConfigDict

from agentic_harness_core.core.action_states import transition_action
from agentic_harness_core.core.enums import (
    ActionState,
    ActorKind,
    ApprovalStatus,
    Channel,
    EventType,
    FailureCategory,
)
from agentic_harness_core.core.errors import HarnessError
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

__all__ = [
    "ApprovalManager",
    "Decision",
    "DecisionResult",
    "SignedDecision",
    "binding_hash",
    "load_private_key",
    "new_private_key",
    "private_key_text",
    "public_key_text",
    "sign_decision",
]

Decision = Literal["approve", "reject"]
_DECIDED: Mapping[Decision, ApprovalStatus] = {
    "approve": ApprovalStatus.APPROVED,
    "reject": ApprovalStatus.REJECTED,
}


# --- binding and canonical bytes --------------------------------------------------------------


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


def _timestamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def _decision_bytes(
    approval_id: str, binding: str, decision: Decision, principal_id: str, decided_at: datetime
) -> bytes:
    return _canonical(
        {
            "approval_id": approval_id,
            "binding_hash": binding,
            "decision": decision,
            "principal_id": principal_id,
            "decided_at": _timestamp(decided_at),
        }
    )


# --- keys -----------------------------------------------------------------------------------


def new_private_key() -> Ed25519PrivateKey:
    """A new approver key. Keep it outside the harness data directory (ADR-06)."""
    return Ed25519PrivateKey.generate()


def private_key_text(key: Ed25519PrivateKey) -> str:
    return base64.b64encode(key.private_bytes_raw()).decode()


def public_key_text(key: Ed25519PrivateKey) -> str:
    """The text to register with `harness.add_approver`."""
    return base64.b64encode(key.public_key().public_bytes_raw()).decode()


def _decode(text: str) -> bytes:
    return base64.b64decode(text.encode(), validate=True)


def load_private_key(text: str) -> Ed25519PrivateKey:
    try:
        return Ed25519PrivateKey.from_private_bytes(_decode(text))
    except (ValueError, binascii.Error):
        raise HarnessError("not a valid Ed25519 private key") from None


def load_public_key(text: str) -> Ed25519PublicKey:
    try:
        return Ed25519PublicKey.from_public_bytes(_decode(text))
    except (ValueError, binascii.Error):
        raise HarnessError("not a valid Ed25519 public key") from None


# --- signed decisions -----------------------------------------------------------------------


class SignedDecision(BaseModel):
    """An approver's decision on one approval, with their Ed25519 signature (base64)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    approval_id: str
    binding_hash: str
    decision: Decision
    principal_id: str
    decided_at: datetime
    signature: str


def sign_decision(
    key: Ed25519PrivateKey,
    approval: Approval,
    decision: Decision,
    principal_id: str,
    *,
    decided_at: datetime | None = None,
) -> SignedDecision:
    """Sign `decision` on `approval` as `principal_id`. Runs where the approver's key is."""
    moment = decided_at or utc_now()
    message = _decision_bytes(approval.id, approval.binding_hash, decision, principal_id, moment)
    return SignedDecision(
        approval_id=approval.id,
        binding_hash=approval.binding_hash,
        decision=decision,
        principal_id=principal_id,
        decided_at=moment,
        signature=base64.b64encode(key.sign(message)).decode(),
    )


def _signature_valid(public_key: Ed25519PublicKey, signature: str, message: bytes) -> bool:
    try:
        public_key.verify(_decode(signature), message)
    except (InvalidSignature, ValueError, binascii.Error):
        return False
    return True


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
        self._approvers: dict[str, Ed25519PublicKey] = {}

    def add_approver(self, principal_id: str, public_key: str) -> None:
        """Register a human approver by their public key (from `public_key_text`)."""
        self._approvers[principal_id] = load_public_key(public_key)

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

    def decide(self, signed: SignedDecision, *, channel: Channel = Channel.CLI) -> DecisionResult:
        """Check and apply a signed decision (see module docstring). Never raises for a bad
        decision: it is refused, and recorded if the approval exists."""
        with self._store.transaction() as tx:
            approval = tx.approvals.get(id=signed.approval_id)
            if approval is None:
                return DecisionResult(applied=False, reason="unknown approval")
            return self.decide_in(tx, approval, signed, channel=channel)

    def knows(self, principal_id: str) -> bool:
        """True if `principal_id` is a registered approver here, so this process can verify
        their decisions (commands from other approvers are left for the gateway, H-18)."""
        return principal_id in self._approvers

    def decide_in(
        self,
        tx: Transaction,
        approval: Approval,
        signed: SignedDecision,
        *,
        channel: Channel,
        command_id: str | None = None,
    ) -> DecisionResult:
        """`decide`, inside the caller's transaction (used to apply command records)."""
        run = tx.runs.get(id=approval.run_id)
        assert run is not None  # an approval always belongs to a stored run  # noqa: S101
        reason = self._refusal(tx, approval, run, signed)
        if reason is None:
            reason = self._apply(tx, approval, run, signed, channel, command_id)
        if reason is not None:
            self._record(tx, run, approval, signed, applied=False, reason=reason,
                         command_id=command_id)  # fmt: skip
            return DecisionResult(applied=False, reason=reason)
        verb = "approved" if signed.decision == "approve" else "rejected"
        return DecisionResult(applied=True, reason=f"{verb} by {signed.principal_id}")

    def _refusal(
        self, tx: Transaction, approval: Approval, run: Run, signed: SignedDecision
    ) -> str | None:
        if approval.status is not ApprovalStatus.PENDING:
            return f"approval is already {approval.status}"
        execution = tx.action_executions.get(id=approval.action_execution_id)
        if execution is None or execution.state is not ActionState.WAITING_APPROVAL:
            return "the request is no longer waiting"
        if utc_now() >= approval.expires_at:
            self._expire(tx, approval, run)
            return "approval expired"
        public_key = self._approvers.get(signed.principal_id)
        if public_key is None:
            return f"{signed.principal_id} is not a registered approver"
        agent = tx.agents.get(id=run.agent_id)
        if agent is not None and signed.principal_id in (agent.name, agent.id):
            return "the run's agent cannot decide its own approval"
        if signed.binding_hash != approval.binding_hash:
            return "signature does not match this approval"
        message = _decision_bytes(
            approval.id, approval.binding_hash, signed.decision, signed.principal_id,
            signed.decided_at,
        )  # fmt: skip
        if not _signature_valid(public_key, signed.signature, message):
            return "invalid signature"
        if self._current_binding(tx, approval) != approval.binding_hash:
            return "arguments changed since the approval was requested"
        return None

    def _apply(
        self,
        tx: Transaction,
        approval: Approval,
        run: Run,
        signed: SignedDecision,
        channel: Channel,
        command_id: str | None,
    ) -> str | None:
        decider = Principal(kind=ActorKind.HUMAN, id=signed.principal_id, channel=channel)
        decided = approval.model_copy(
            update={
                "status": _DECIDED[signed.decision],
                "decided_by": decider,
                "decided_at": signed.decided_at,
                "signature": signed.signature,
            }
        )
        if not tx.approvals.update(decided, expect={"status": ApprovalStatus.PENDING}):
            return "decided by someone else first"
        self._record(tx, run, approval, signed, applied=True, reason=None, command_id=command_id)
        execution = tx.action_executions.get(id=approval.action_execution_id)
        assert execution is not None  # noqa: S101
        payload: JsonObject = {"approval_id": approval.id, "decided_by": signed.principal_id}
        if signed.decision == "approve":
            transition_action(
                tx, execution, ActionState.AUTHORIZED, run=run, actor=decider, payload=payload
            )
        else:
            transition_action(
                tx, execution, ActionState.REJECTED, run=run, actor=decider,
                failure_category=FailureCategory.APPROVAL_REJECTED,
                failure_message=f"rejected by {signed.principal_id}", payload=payload,
            )  # fmt: skip
        return None

    def _record(
        self,
        tx: Transaction,
        run: Run,
        approval: Approval,
        signed: SignedDecision,
        *,
        applied: bool,
        reason: str | None,
        command_id: str | None = None,
    ) -> None:
        payload: JsonObject = {
            "approval_id": approval.id,
            "decision": signed.decision,
            "principal": signed.principal_id,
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
            actor=Principal(kind=ActorKind.HUMAN, id=signed.principal_id[:128] or "?"),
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
        """True only if `approval` carries a decision that a registered approver really
        signed, for the arguments stored now. Used before executing (H-14)."""
        decision: Decision
        if approval.status is ApprovalStatus.APPROVED:
            decision = "approve"
        elif approval.status is ApprovalStatus.REJECTED:
            decision = "reject"
        else:
            return False
        decided_by, decided_at = approval.decided_by, approval.decided_at
        assert decided_by is not None and decided_at is not None  # model invariant  # noqa: S101
        public_key = self._approvers.get(decided_by.id)
        if public_key is None or approval.signature is None:
            return False
        message = _decision_bytes(
            approval.id, approval.binding_hash, decision, decided_by.id, decided_at
        )
        if not _signature_valid(public_key, approval.signature, message):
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
