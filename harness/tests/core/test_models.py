"""Core models: IDs, UTC timestamps, ADR-03 event shape, ADR-05 secrecy, approval invariants."""

import uuid
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from pydantic import JsonValue, ValidationError

from agentic_harness_core.core.enums import (
    ActionState,
    ActorKind,
    ApprovalStatus,
    Channel,
    CommandStatus,
    CommandType,
    EventType,
    PolicyOutcome,
    RunState,
    VerificationStatus,
)
from agentic_harness_core.core.models import (
    ActionDefinition,
    ActionExecution,
    Agent,
    Approval,
    ArgumentLimit,
    Budget,
    Command,
    ExecutionEvent,
    Policy,
    PolicyDecision,
    Principal,
    Run,
    SensitiveArguments,
    Verification,
)

HUMAN = Principal(kind=ActorKind.HUMAN, id="alice", channel=Channel.CLI)
AGENT = Principal(kind=ActorKind.AGENT, id="demo-agent")
SYSTEM = Principal(kind=ActorKind.SYSTEM, id="gateway")
T0 = datetime(2026, 12, 9, tzinfo=UTC)
HASH = "a" * 64


def new_id() -> str:
    return str(uuid.uuid4())


# --- IDs and timestamps ----------------------------------------------------


def test_ids_are_unique_uuid_strings() -> None:
    a, b = Agent(name="a"), Agent(name="b")
    assert a.id != b.id
    assert str(uuid.UUID(a.id)) == a.id


def test_default_timestamps_are_utc() -> None:
    created = Agent(name="a").created_at
    assert created.utcoffset() == timedelta(0)


def test_naive_datetime_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Agent(name="a", created_at=datetime(2026, 12, 9))


def test_aware_non_utc_datetime_is_normalised_to_utc() -> None:
    karachi = timezone(timedelta(hours=5))
    agent = Agent(name="a", created_at=datetime(2026, 12, 9, 5, tzinfo=karachi))
    assert agent.created_at == T0
    assert agent.created_at.tzinfo == UTC


# --- general model behaviour -------------------------------------------------


def test_models_are_immutable() -> None:
    agent = Agent(name="a")
    with pytest.raises(ValidationError):
        agent.name = "b"  # type: ignore[misc]


def test_unknown_fields_are_rejected() -> None:
    with pytest.raises(ValidationError):
        Agent(name="a", colour="red")  # type: ignore[call-arg]


@pytest.mark.parametrize("name", ["", "has space", "x" * 65, "semi;colon"])
def test_invalid_names_are_rejected(name: str) -> None:
    with pytest.raises(ValidationError):
        Agent(name=name)
    with pytest.raises(ValidationError):
        ActionDefinition(name=name, input_schema={})


# --- state lists match the spec (FR-02, FR-03, FR-11) -----------------------


def test_run_states_match_spec() -> None:
    assert {s.value for s in RunState} == {
        "CREATED", "RUNNING", "WAITING_APPROVAL", "RECOVERY_REQUIRED", "COMPLETED",
        "FAILED", "REJECTED", "CANCELLED", "TIMED_OUT",
    }  # fmt: skip


def test_action_states_match_spec() -> None:
    assert {s.value for s in ActionState} == {
        "PENDING", "WAITING_APPROVAL", "AUTHORIZED", "DENIED", "REJECTED", "EXPIRED",
        "CANCELLED", "EXECUTING", "SUCCEEDED", "FAILED", "OUTCOME_UNKNOWN",
        "REQUIRES_RECONCILIATION",
    }  # fmt: skip


def test_event_types_match_spec() -> None:
    assert {t.value for t in EventType} == {
        "run.created", "run.started", "run.completed", "run.failed", "run.cancel_requested",
        "run.cancelled", "run.timed_out",
        "run.waiting_approval", "run.recovery_required", "run.rejected", "run.resumed",
        "action.requested", "action.policy_evaluated", "action.denied",
        "action.approval_requested", "action.approved", "action.rejected", "approval.expired",
        "action.started", "action.completed", "action.failed", "action.outcome_unknown",
        "action.cancelled",
        "verification.passed", "verification.failed",
        "budget.exceeded",
        "recovery.required", "reconciliation.requested", "reconciliation.started",
        "recovery.completed",
        "command.received", "command.applied",
    }  # fmt: skip


# --- ExecutionEvent (ADR-03) -------------------------------------------------


def make_event(**overrides: Any) -> ExecutionEvent:
    fields: dict[str, Any] = {
        "seq": 42,
        "type": EventType.ACTION_APPROVED,
        "timestamp": T0,
        "run_id": new_id(),
        "agent_id": new_id(),
        "action_execution_id": new_id(),
        "correlation_id": new_id(),
        "actor": HUMAN,
    }
    fields.update(overrides)
    return ExecutionEvent(**fields)


def test_event_json_matches_adr03_shape() -> None:
    data = make_event().model_dump(mode="json")
    assert set(data) == {
        "event_id", "seq", "schema_version", "type", "timestamp", "run_id", "agent_id",
        "action_execution_id", "correlation_id", "actor", "payload",
    }  # fmt: skip
    assert data["schema_version"] == 1
    assert data["type"] == "action.approved"
    assert data["timestamp"] == "2026-12-09T00:00:00Z"
    assert data["actor"] == {"kind": "human", "id": "alice", "channel": "cli"}
    assert data["payload"] == {}


def test_event_json_round_trips() -> None:
    event = make_event()
    assert ExecutionEvent.model_validate_json(event.model_dump_json()) == event


def test_event_seq_starts_at_one() -> None:
    with pytest.raises(ValidationError):
        make_event(seq=0)


def test_event_action_and_correlation_ids_are_optional() -> None:
    event = make_event(type=EventType.RUN_CREATED, action_execution_id=None, correlation_id=None)
    assert event.action_execution_id is None


def test_event_schema_version_is_fixed_to_1() -> None:
    with pytest.raises(ValidationError):
        make_event(schema_version=2)


# --- ADR-05: plain arguments never leak through repr/str ---------------------


def test_sensitive_arguments_hide_values_in_repr_and_str() -> None:
    plain = SensitiveArguments(action_execution_id=new_id(), arguments={"api_key": "sk-SECRET"})
    assert plain.arguments["api_key"] == "sk-SECRET"
    assert "sk-SECRET" not in repr(plain)
    assert "sk-SECRET" not in str(plain)


def test_action_definition_secret_fields_must_exist_in_schema() -> None:
    schema: dict[str, JsonValue] = {"type": "object", "properties": {"amount": {"type": "integer"}}}
    ActionDefinition(name="pay", input_schema=schema, secret_fields=frozenset())
    with pytest.raises(ValidationError):
        ActionDefinition(name="pay", input_schema=schema, secret_fields=frozenset({"api_key"}))


def test_action_execution_defaults() -> None:
    execution = ActionExecution(
        run_id=new_id(), action_name="pay", action_version=1, step_seq=1, idempotency_key="k"
    )
    assert execution.state is ActionState.PENDING
    assert execution.redacted_arguments == {}


# --- Approval invariants (FR-05, ADR-05, ADR-06) -----------------------------


def make_approval(**overrides: Any) -> Approval:
    fields: dict[str, Any] = {
        "run_id": new_id(),
        "action_execution_id": new_id(),
        "action_name": "transfer_money",
        "binding_hash": HASH,
        "requested_at": T0,
        "expires_at": T0 + timedelta(minutes=5),
    }
    fields.update(overrides)
    return Approval(**fields)


def test_pending_approval_is_valid() -> None:
    assert make_approval().status is ApprovalStatus.PENDING


def test_decided_approval_by_human_is_valid() -> None:
    approval = make_approval(
        status=ApprovalStatus.APPROVED, decided_by=HUMAN, decided_at=T0 + timedelta(minutes=1)
    )
    assert approval.decided_by == HUMAN


def test_agent_can_never_decide_an_approval() -> None:
    with pytest.raises(ValidationError, match="agent"):
        make_approval(status=ApprovalStatus.APPROVED, decided_by=AGENT, decided_at=T0)


@pytest.mark.parametrize("status", [ApprovalStatus.APPROVED, ApprovalStatus.REJECTED])
def test_decision_requires_decider_and_time(status: ApprovalStatus) -> None:
    with pytest.raises(ValidationError):
        make_approval(status=status)


@pytest.mark.parametrize("status", [ApprovalStatus.PENDING, ApprovalStatus.EXPIRED])
def test_undecided_approval_cannot_carry_a_decider(status: ApprovalStatus) -> None:
    with pytest.raises(ValidationError):
        make_approval(status=status, decided_by=HUMAN, decided_at=T0)


def test_expiry_must_follow_request() -> None:
    with pytest.raises(ValidationError):
        make_approval(expires_at=T0)


@pytest.mark.parametrize("bad", ["", "abc", "G" * 64, "A" * 64])
def test_binding_hash_is_lowercase_sha256_hex(bad: str) -> None:
    with pytest.raises(ValidationError):
        make_approval(binding_hash=bad)


# --- Command (ADR-01) --------------------------------------------------------


def test_command_defaults_to_pending() -> None:
    cmd = Command(type=CommandType.CANCEL, run_id=new_id(), target_id=new_id(), principal=HUMAN)
    assert cmd.status is CommandStatus.PENDING


@pytest.mark.parametrize("ctype", [CommandType.APPROVE, CommandType.REJECT])
def test_agent_cannot_issue_approval_commands(ctype: CommandType) -> None:
    with pytest.raises(ValidationError, match="agent"):
        Command(type=ctype, run_id=new_id(), target_id=new_id(), principal=AGENT)


# --- other models ------------------------------------------------------------


def test_run_defaults_and_claimed_result() -> None:
    run = Run(agent_id=new_id(), claimed_result={"summary": "transferred 100"})
    assert run.state is RunState.CREATED
    assert run.claimed_result == {"summary": "transferred 100"}


def test_policy_and_decision() -> None:
    policy = Policy(name="money_transfer", action="transfer_money", approval_required=True,
                    limits=(ArgumentLimit(argument="amount", max=1000),))  # fmt: skip
    decision = PolicyDecision(
        action_execution_id=new_id(),
        policy_name=policy.name,
        policy_version=policy.version,
        outcome=PolicyOutcome.REQUIRE_APPROVAL,
        reason="amount above auto-approve limit",
    )
    assert decision.policy_version == 1


def test_policy_decision_requires_a_reason() -> None:
    with pytest.raises(ValidationError):
        PolicyDecision(
            action_execution_id=new_id(), policy_name="p", policy_version=1,
            outcome=PolicyOutcome.DENY, reason="",
        )  # fmt: skip


def test_budget_rejects_negative_values() -> None:
    Budget(run_id=new_id(), max_action_calls=30)
    with pytest.raises(ValidationError):
        Budget(run_id=new_id(), max_action_calls=-1)
    with pytest.raises(ValidationError):
        Budget(run_id=new_id(), action_calls=-1)


def test_verification_record() -> None:
    v = Verification(
        action_execution_id=new_id(), verifier="broker_order_lookup",
        status=VerificationStatus.PASSED, evidence={"order_status": "FILLED"},
    )  # fmt: skip
    assert v.status is VerificationStatus.PASSED


def test_system_and_human_principals() -> None:
    assert SYSTEM.channel is None
    assert HUMAN.channel is Channel.CLI
