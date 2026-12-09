"""Builders for a consistent set of records (respecting foreign keys) used by storage tests."""

from dataclasses import dataclass
from datetime import timedelta

from agentic_harness_core.core.enums import (
    ActorKind,
    Channel,
    CommandType,
    EventType,
    PolicyOutcome,
    VerificationStatus,
)
from agentic_harness_core.core.models import (
    ActionDefinition,
    ActionExecution,
    Agent,
    Approval,
    Budget,
    Command,
    ExecutionEvent,
    Policy,
    PolicyDecision,
    Principal,
    Run,
    SensitiveArguments,
    Verification,
    utc_now,
)
from agentic_harness_core.core.storage import Transaction

HUMAN = Principal(kind=ActorKind.HUMAN, id="alice", channel=Channel.CLI)
SYSTEM = Principal(kind=ActorKind.SYSTEM, id="gateway")


@dataclass(frozen=True)
class Graph:
    """One of every entity, linked together."""

    agent: Agent
    run: Run
    budget: Budget
    definition: ActionDefinition
    execution: ActionExecution
    sensitive: SensitiveArguments
    policy: Policy
    decision: PolicyDecision
    approval: Approval
    command: Command
    event: ExecutionEvent
    verification: Verification


def build_graph(name: str = "demo-agent") -> Graph:
    agent = Agent(name=name, description="demo")
    run = Run(agent_id=agent.id)
    definition = ActionDefinition(
        name="transfer_money",
        input_schema={
            "type": "object",
            "properties": {"amount": {"type": "integer"}, "api_key": {"type": "string"}},
        },
        secret_fields=frozenset({"api_key"}),
    )
    execution = ActionExecution(
        run_id=run.id,
        action_name=definition.name,
        action_version=definition.version,
        step_seq=1,
        idempotency_key=f"{run.id}:transfer_money:1",
        redacted_arguments={"amount": 100, "api_key": "***"},
    )
    now = utc_now()
    return Graph(
        agent=agent,
        run=run,
        budget=Budget(run_id=run.id, max_action_calls=30),
        definition=definition,
        execution=execution,
        sensitive=SensitiveArguments(
            action_execution_id=execution.id, arguments={"amount": 100, "api_key": "sk-SECRET"}
        ),
        policy=Policy(name="money_transfer", action="transfer_money", approval_required=True),
        decision=PolicyDecision(
            action_execution_id=execution.id,
            policy_name="money_transfer",
            policy_version=1,
            outcome=PolicyOutcome.REQUIRE_APPROVAL,
            reason="always requires approval",
        ),
        approval=Approval(
            run_id=run.id,
            action_execution_id=execution.id,
            action_name=definition.name,
            binding_hash="b" * 64,
            requested_at=now,
            expires_at=now + timedelta(minutes=5),
        ),
        command=Command(type=CommandType.CANCEL, run_id=run.id, target_id=run.id, principal=HUMAN),
        event=ExecutionEvent(
            seq=1, type=EventType.RUN_CREATED, run_id=run.id, agent_id=agent.id, actor=SYSTEM
        ),
        verification=Verification(
            action_execution_id=execution.id,
            verifier="ledger_lookup",
            status=VerificationStatus.PASSED,
        ),
    )


def insert_graph(tx: Transaction, g: Graph) -> None:
    tx.agents.insert(g.agent)
    tx.runs.insert(g.run)
    tx.budgets.insert(g.budget)
    tx.action_definitions.insert(g.definition)
    tx.action_executions.insert(g.execution)
    tx.sensitive_arguments.insert(g.sensitive)
    tx.policies.insert(g.policy)
    tx.policy_decisions.insert(g.decision)
    tx.approvals.insert(g.approval)
    tx.commands.insert(g.command)
    tx.events.insert(g.event)
    tx.verifications.insert(g.verification)
