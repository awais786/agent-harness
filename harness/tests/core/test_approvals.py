"""Approval manager (H-13, spec FR-05, ADR-05, ADR-06).

An approval is bound to the exact request (arguments, action version, policy version),
decided once, by a registered human approver whose Ed25519 signature the harness checks,
before it expires. The run's agent can never decide, and a database edit can't forge one.
"""

import asyncio
import sqlite3
import threading
from datetime import timedelta
from pathlib import Path

import pytest

from agentic_harness_core import Harness
from agentic_harness_core.core.approvals import (
    DecisionResult,
    SignedDecision,
    binding_hash,
    load_private_key,
    new_private_key,
    private_key_text,
    public_key_text,
    sign_decision,
)
from agentic_harness_core.core.enums import (
    ActionState,
    ApprovalStatus,
    Channel,
    EventType,
    FailureCategory,
)
from agentic_harness_core.core.errors import HarnessError
from agentic_harness_core.core.gateway import GatewayStatus
from agentic_harness_core.core.models import (
    ActionExecution,
    Approval,
    ArgumentLimit,
    Policy,
    utc_now,
)

ALICE = new_private_key()
BOB = new_private_key()
MALLORY = new_private_key()  # never registered


def build(db: Path, *, timeout: float = 300) -> Harness:
    harness = Harness.sqlite(db, approval_timeout_seconds=timeout)
    harness.gateway.wait_for_approval = False  # these tests decide outside a waiting call
    harness.register_agent(name="payer")
    harness.add_approver("alice", public_key_text(ALICE))
    harness.add_approver("bob", public_key_text(BOB))

    @harness.action()
    async def transfer(amount: int, to: str) -> dict[str, object]:
        """Send money."""
        return {"sent": amount, "to": to}

    harness.add_policy(
        Policy(
            name="payments", action="transfer", limits=(ArgumentLimit(argument="amount", max=100),)
        )
    )
    return harness


def request(harness: Harness, amount: int = 500) -> Approval:
    """Make the agent ask for a transfer that needs approval; return the approval."""

    async def main() -> str | None:
        async with harness.run(agent="payer") as run:
            reply = await run.call("transfer", {"amount": amount, "to": "ACME"})
            assert reply.status is GatewayStatus.APPROVAL_REQUIRED
            return reply.approval_id

    approval_id = asyncio.run(main())
    assert approval_id is not None
    approval = harness.approvals.get(approval_id)
    assert approval is not None
    return approval


def execution_state(
    harness: Harness, approval: Approval
) -> tuple[ActionState, FailureCategory | None]:
    with harness.store.read() as tx:
        execution = tx.action_executions.get(id=approval.action_execution_id)
    assert execution is not None
    return execution.state, execution.failure_category


def event_types(harness: Harness, approval: Approval) -> list[EventType]:
    with harness.store.read() as tx:
        return [e.type for e in tx.events.list_for_run(approval.run_id)]


# --- the request ----------------------------------------------------------------------------


def test_approval_required_creates_a_bound_request(tmp_path: Path) -> None:
    harness = build(tmp_path / "h.db", timeout=120)
    approval = request(harness)

    assert approval.status is ApprovalStatus.PENDING
    assert approval.action_name == "transfer"
    assert 119 <= (approval.expires_at - approval.requested_at).total_seconds() <= 120
    assert approval.binding_hash == binding_hash(
        {"amount": 500, "to": "ACME"}, action="transfer", action_version=1,
        policy="payments", policy_version=1,
    )  # fmt: skip
    assert str(approval.context["reason"]).startswith("amount above 100")
    assert harness.approvals.arguments(approval.id) == {"amount": 500, "to": "ACME"}
    assert [a.id for a in harness.approvals.pending()] == [approval.id]
    assert [a.id for a in harness.approvals.pending(approval.run_id)] == [approval.id]
    assert harness.approvals.pending("another-run") == []
    assert execution_state(harness, approval) == (ActionState.WAITING_APPROVAL, None)
    harness.close()


def test_binding_changes_with_any_bound_part() -> None:
    base = dict(action="t", action_version=1, policy="p", policy_version=1)
    h = binding_hash({"amount": 500}, **base)  # type: ignore[arg-type]
    assert binding_hash({"amount": 500}, **base) == h  # type: ignore[arg-type]
    assert binding_hash({"amount": 501}, **base) != h  # type: ignore[arg-type]
    assert binding_hash({"amount": 500}, **{**base, "action_version": 2}) != h  # type: ignore[arg-type]
    assert binding_hash({"amount": 500}, **{**base, "policy_version": 2}) != h  # type: ignore[arg-type]
    assert binding_hash({"b": 1, "a": 2}, **base) == binding_hash({"a": 2, "b": 1}, **base)  # type: ignore[arg-type]


# --- deciding -------------------------------------------------------------------------------


def test_approve_with_a_valid_signature(tmp_path: Path) -> None:
    harness = build(tmp_path / "h.db")
    approval = request(harness)

    result = harness.approvals.decide(sign_decision(ALICE, approval, "approve", "alice"))

    assert result == DecisionResult(applied=True, reason="approved by alice")
    stored = harness.approvals.get(approval.id)
    assert stored is not None and stored.status is ApprovalStatus.APPROVED
    assert stored.decided_by is not None
    assert (stored.decided_by.id, stored.decided_by.channel) == ("alice", Channel.CLI)
    assert stored.signature is not None
    assert harness.approvals.verify(stored)
    assert execution_state(harness, approval) == (ActionState.AUTHORIZED, None)
    types = event_types(harness, approval)
    assert EventType.COMMAND_APPLIED in types and EventType.ACTION_APPROVED in types
    assert harness.approvals.pending() == []
    harness.close()


def test_reject(tmp_path: Path) -> None:
    harness = build(tmp_path / "h.db")
    approval = request(harness)

    result = harness.approvals.decide(sign_decision(BOB, approval, "reject", "bob"))

    assert result == DecisionResult(applied=True, reason="rejected by bob")
    stored = harness.approvals.get(approval.id)
    assert stored is not None and stored.status is ApprovalStatus.REJECTED
    assert harness.approvals.verify(stored)
    assert execution_state(harness, approval) == (
        ActionState.REJECTED, FailureCategory.APPROVAL_REJECTED,
    )  # fmt: skip
    harness.close()


def refused(harness: Harness, signed: SignedDecision, reason: str) -> None:
    result = harness.approvals.decide(signed)
    assert result == DecisionResult(applied=False, reason=reason)


def test_reuse_is_refused(tmp_path: Path) -> None:
    harness = build(tmp_path / "h.db")
    approval = request(harness)
    signed = sign_decision(ALICE, approval, "approve", "alice")
    assert harness.approvals.decide(signed).applied

    refused(harness, signed, "approval is already APPROVED")
    refused(harness, sign_decision(BOB, approval, "reject", "bob"), "approval is already APPROVED")
    harness.close()


def test_a_signature_cannot_be_moved_to_another_approval(tmp_path: Path) -> None:
    harness = build(tmp_path / "h.db")
    first, second = request(harness, 500), request(harness, 900)
    signed_first = sign_decision(ALICE, first, "approve", "alice")

    moved = signed_first.model_copy(update={"approval_id": second.id})
    refused(harness, moved, "signature does not match this approval")
    retargeted = moved.model_copy(update={"binding_hash": second.binding_hash})
    refused(harness, retargeted, "invalid signature")
    assert harness.approvals.get(second.id).status is ApprovalStatus.PENDING  # type: ignore[union-attr]
    harness.close()


def test_a_decision_signed_for_other_arguments_is_refused(tmp_path: Path) -> None:
    harness = build(tmp_path / "h.db")
    approval = request(harness, 500)
    other = binding_hash({"amount": 5, "to": "ACME"}, action="transfer", action_version=1,
                         policy="payments", policy_version=1)  # fmt: skip
    signed = sign_decision(ALICE, approval.model_copy(update={"binding_hash": other}),
                           "approve", "alice")  # fmt: skip
    refused(harness, signed, "signature does not match this approval")
    harness.close()


def test_arguments_changed_in_the_database_are_detected(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    harness = build(db)
    approval = request(harness, 500)
    conn = sqlite3.connect(db)
    with conn:
        conn.execute("UPDATE sensitive_arguments SET data = replace(data, '500', '50000')")
    conn.close()

    refused(harness, sign_decision(ALICE, approval, "approve", "alice"),
            "arguments changed since the approval was requested")  # fmt: skip
    harness.close()


def test_expired_approvals_cannot_be_decided(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = build(tmp_path / "h.db", timeout=60)
    approval = request(harness)
    later = utc_now() + timedelta(seconds=61)
    monkeypatch.setattr("agentic_harness_core.core.approvals.utc_now", lambda: later)

    refused(harness, sign_decision(ALICE, approval, "approve", "alice"), "approval expired")
    stored = harness.approvals.get(approval.id)
    assert stored is not None and stored.status is ApprovalStatus.EXPIRED
    assert execution_state(harness, approval) == (
        ActionState.EXPIRED, FailureCategory.APPROVAL_EXPIRED,
    )  # fmt: skip
    assert EventType.APPROVAL_EXPIRED in event_types(harness, approval)
    refused(harness, sign_decision(ALICE, approval, "approve", "alice"),
            "approval is already EXPIRED")  # fmt: skip
    harness.close()


def test_expire_marks_only_due_approvals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = build(tmp_path / "h.db", timeout=60)
    approval = request(harness)
    assert harness.approvals.expire(approval.id) is False  # not due yet
    later = utc_now() + timedelta(seconds=61)
    monkeypatch.setattr("agentic_harness_core.core.approvals.utc_now", lambda: later)
    assert harness.approvals.expire(approval.id) is True
    assert harness.approvals.expire(approval.id) is False  # already expired
    assert harness.approvals.expire("no-such-approval") is False
    harness.close()


def test_the_runs_agent_can_never_decide(tmp_path: Path) -> None:
    harness = build(tmp_path / "h.db")
    agent_key = new_private_key()
    harness.add_approver("payer", public_key_text(agent_key))  # misconfigured on purpose
    approval = request(harness)

    refused(harness, sign_decision(agent_key, approval, "approve", "payer"),
            "the run's agent cannot decide its own approval")  # fmt: skip
    harness.close()


def test_unregistered_and_wrong_keys_are_refused(tmp_path: Path) -> None:
    harness = build(tmp_path / "h.db")
    approval = request(harness)

    refused(harness, sign_decision(MALLORY, approval, "approve", "mallory"),
            "mallory is not a registered approver")  # fmt: skip
    refused(harness, sign_decision(MALLORY, approval, "approve", "alice"), "invalid signature")
    garbage = sign_decision(ALICE, approval, "approve", "alice").model_copy(
        update={"signature": "not base64!"}
    )
    refused(harness, garbage, "invalid signature")
    harness.close()


def test_refused_attempts_are_recorded(tmp_path: Path) -> None:
    harness = build(tmp_path / "h.db")
    approval = request(harness)
    harness.approvals.decide(sign_decision(MALLORY, approval, "approve", "mallory"))
    with harness.store.read() as tx:
        received = [
            e for e in tx.events.list_for_run(approval.run_id)
            if e.type is EventType.COMMAND_RECEIVED
        ]  # fmt: skip
    assert [e.payload for e in received] == [{
        "approval_id": approval.id, "decision": "approve", "principal": "mallory",
        "applied": False, "reason": "mallory is not a registered approver",
    }]  # fmt: skip
    harness.close()


def test_unknown_approval(tmp_path: Path) -> None:
    harness = build(tmp_path / "h.db")
    approval = request(harness)
    ghost = sign_decision(ALICE, approval, "approve", "alice").model_copy(
        update={"approval_id": "nope"}
    )
    refused(harness, ghost, "unknown approval")
    assert harness.approvals.arguments("nope") is None
    harness.close()


def test_two_approvers_racing_exactly_one_wins(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    setup = build(db)
    approval = request(setup)
    setup.close()
    results: list[DecisionResult] = []
    barrier = threading.Barrier(2)

    def decide(key: object, who: str, decision: str) -> None:
        harness = build(db)  # each approver is a separate process in real life
        barrier.wait()
        results.append(harness.approvals.decide(sign_decision(key, approval, decision, who)))  # type: ignore[arg-type]
        harness.close()

    threads = [
        threading.Thread(target=decide, args=(ALICE, "alice", "approve")),
        threading.Thread(target=decide, args=(BOB, "bob", "reject")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(r.applied for r in results) == [False, True]
    assert next(r.reason for r in results if not r.applied).startswith("approval is already")


def test_lost_compare_and_set_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """If another process decides between our read and our write, our write must not win."""
    harness = build(tmp_path / "h.db")
    approval = request(harness)
    assert harness.approvals.decide(sign_decision(BOB, approval, "reject", "bob")).applied

    from agentic_harness_core.core.storage import sqlite as sqlite_store

    real_get = sqlite_store._Repository.get

    def stale_get(self: object, **key: object) -> object:
        found = real_get(self, **key)  # type: ignore[arg-type]
        if isinstance(found, Approval):  # pretend we read it before bob decided
            return Approval.model_validate(
                {**found.model_dump(), "status": "PENDING", "decided_by": None,
                 "decided_at": None, "signature": None}
            )  # fmt: skip
        if isinstance(found, ActionExecution):
            return found.model_copy(update={"state": ActionState.WAITING_APPROVAL})
        return found

    monkeypatch.setattr(sqlite_store._Repository, "get", stale_get)
    refused(harness, sign_decision(ALICE, approval, "approve", "alice"),
            "decided by someone else first")  # fmt: skip
    monkeypatch.undo()
    assert harness.approvals.get(approval.id).status is ApprovalStatus.REJECTED  # type: ignore[union-attr]
    harness.close()


# --- forged decisions -----------------------------------------------------------------------


def test_a_database_edit_cannot_forge_an_approval(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    harness = build(db)
    approval = request(harness)
    conn = sqlite3.connect(db)
    with conn:
        conn.execute(
            """UPDATE approvals SET status = 'APPROVED', data = json_set(data,
                 '$.status', 'APPROVED',
                 '$.decided_by', json('{"kind": "human", "id": "alice", "channel": "cli"}'),
                 '$.decided_at', '2026-12-09T10:00:00Z',
                 '$.signature', 'AAAA')
               WHERE id = ?""",
            (approval.id,),
        )
    conn.close()
    forged = harness.approvals.get(approval.id)
    assert forged is not None and forged.status is ApprovalStatus.APPROVED
    assert harness.approvals.verify(forged) is False
    harness.close()


def test_verify_detects_a_signature_copied_from_another_approval(tmp_path: Path) -> None:
    harness = build(tmp_path / "h.db")
    first, second = request(harness, 500), request(harness, 900)
    harness.approvals.decide(sign_decision(ALICE, first, "approve", "alice"))
    real = harness.approvals.get(first.id)
    assert real is not None
    copied = second.model_copy(update={
        "status": ApprovalStatus.APPROVED, "decided_by": real.decided_by,
        "decided_at": real.decided_at, "signature": real.signature,
    })  # fmt: skip
    assert harness.approvals.verify(copied) is False
    assert harness.approvals.verify(second) is False  # still pending: nothing to verify
    harness.close()


def test_verify_fails_if_the_approver_was_removed(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    harness = build(db)
    approval = request(harness)
    harness.approvals.decide(sign_decision(ALICE, approval, "approve", "alice"))
    harness.close()

    without_alice = Harness.sqlite(db)
    stored = without_alice.approvals.get(approval.id)
    assert stored is not None and without_alice.approvals.verify(stored) is False
    without_alice.close()


# --- keys -----------------------------------------------------------------------------------


def test_keys_round_trip_as_text() -> None:
    key = new_private_key()
    again = load_private_key(private_key_text(key))
    assert public_key_text(again) == public_key_text(key)
    assert len(public_key_text(key)) == 44  # 32 bytes, base64


def test_add_approver_checks_the_public_key(tmp_path: Path) -> None:
    harness = Harness.sqlite(tmp_path / "h.db")
    with pytest.raises(HarnessError, match="not a valid Ed25519 public key"):
        harness.add_approver("alice", "nonsense")
    with pytest.raises(HarnessError, match="not a valid Ed25519 public key"):
        harness.add_approver("alice", "AAAA")  # base64, but not 32 bytes
    harness.close()


def test_load_private_key_rejects_garbage() -> None:
    with pytest.raises(HarnessError, match="not a valid Ed25519 private key"):
        load_private_key("nonsense")


def test_deleted_arguments_are_detected(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    harness = build(db)
    approval = request(harness)
    conn = sqlite3.connect(db)
    with conn:
        conn.execute("DELETE FROM sensitive_arguments")
    conn.close()
    refused(harness, sign_decision(ALICE, approval, "approve", "alice"),
            "arguments changed since the approval was requested")  # fmt: skip
    harness.close()


def test_expiry_loses_to_a_decision_made_at_the_same_moment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = build(tmp_path / "h.db", timeout=60)
    approval = request(harness)
    assert harness.approvals.decide(sign_decision(BOB, approval, "reject", "bob")).applied

    from agentic_harness_core.core.storage import sqlite as sqlite_store

    real_get = sqlite_store._Repository.get

    def stale_get(self: object, **key: object) -> object:
        found = real_get(self, **key)  # type: ignore[arg-type]
        if isinstance(found, Approval):
            return Approval.model_validate(
                {**found.model_dump(), "status": "PENDING", "decided_by": None,
                 "decided_at": None, "signature": None}
            )  # fmt: skip
        return found

    later = utc_now() + timedelta(seconds=61)
    monkeypatch.setattr("agentic_harness_core.core.approvals.utc_now", lambda: later)
    monkeypatch.setattr(sqlite_store._Repository, "get", stale_get)
    assert harness.approvals.expire(approval.id) is False
    monkeypatch.undo()
    assert harness.approvals.get(approval.id).status is ApprovalStatus.REJECTED  # type: ignore[union-attr]
    harness.close()


def test_arguments_changed_after_approval_fail_verification(tmp_path: Path) -> None:
    """Approve 500, then edit the stored arguments to 50000: the approval must not cover it."""
    db = tmp_path / "h.db"
    harness = build(db)
    approval = request(harness, 500)
    assert harness.approvals.decide(sign_decision(ALICE, approval, "approve", "alice")).applied
    approved = harness.approvals.get(approval.id)
    assert approved is not None and harness.approvals.verify(approved)

    conn = sqlite3.connect(db)
    with conn:
        conn.execute("UPDATE sensitive_arguments SET data = replace(data, '500', '50000')")
    conn.close()
    assert harness.approvals.verify(approved) is False
    harness.close()
