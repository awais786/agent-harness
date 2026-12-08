"""Core data models (spec section 8).

Conventions for every model:

- Immutable (`frozen`); change state with `model.model_copy(update=...)` and persist the copy.
- Unknown fields are rejected (`extra="forbid"`).
- IDs are UUID4 strings, generated once and never reused.
- Timestamps must be timezone-aware and are normalised to UTC; naive datetimes are rejected.
- Fields that can hold user data in events, logs or API responses hold *redacted* copies only.
  Plain arguments live only in `SensitiveArguments` (ADR-05).

These models describe shape and local invariants. Lifecycle rules (allowed transitions,
single-use approvals, budget enforcement) belong to the services that use them.
"""

import uuid
from datetime import UTC, datetime
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    NonNegativeFloat,
    NonNegativeInt,
    PositiveInt,
    StringConstraints,
    model_validator,
)

from agent_harness.core.enums import (
    ActionState,
    ActorKind,
    ApprovalStatus,
    Channel,
    CommandStatus,
    CommandType,
    EventType,
    FailureCategory,
    PolicyOutcome,
    RunState,
    VerificationStatus,
)

__all__ = [
    "HARNESS_ACTOR",
    "ActionDefinition",
    "ActionExecution",
    "Agent",
    "Approval",
    "Budget",
    "Command",
    "ExecutionEvent",
    "Policy",
    "PolicyDecision",
    "Principal",
    "Run",
    "SensitiveArguments",
    "Verification",
    "new_id",
    "utc_now",
]


def new_id() -> str:
    """A new stable identifier (UUID4 string)."""
    return str(uuid.uuid4())


def utc_now() -> datetime:
    """The current time, timezone-aware in UTC."""
    return datetime.now(UTC)


def _to_utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


UtcDatetime = Annotated[AwareDatetime, AfterValidator(_to_utc)]
"""A timezone-aware datetime, stored in UTC. Naive datetimes fail validation."""

Id = Annotated[str, StringConstraints(min_length=1, max_length=64)]
"""Reference to another record's ID."""

Name = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
"""Agent and action names. Also valid as an Anthropic/OpenAI tool name."""

Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]

JsonObject = dict[str, JsonValue]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# --- identity ----------------------------------------------------------------


class Principal(_Model):
    """Who acted: the `actor` on every event and the issuer of every command (ADR-03, ADR-06).

    ADR-06 calls the identifier `principal_id`; it is serialised as `id` to match the
    ADR-03 event shape. `channel` is set for humans (cli or api) and None for agents and
    the system.
    """

    kind: ActorKind
    id: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    channel: Channel | None = None


HARNESS_ACTOR = Principal(kind=ActorKind.SYSTEM, id="harness")
"""The actor recorded for changes the harness makes on its own."""

# --- agents and runs -----------------------------------------------------------


class Agent(_Model):
    """A registered agent (FR-01). `name` is unique; uniqueness is enforced by storage."""

    id: Id = Field(default_factory=new_id)
    name: Name
    description: str = ""
    runtime: str = "python"
    enabled: bool = True
    metadata: JsonObject = Field(default_factory=dict)
    created_at: UtcDatetime = Field(default_factory=utc_now)


class Run(_Model):
    """One execution of an agent (FR-02).

    `claimed_result` is what the agent said happened, redacted. It is a claim, never evidence
    (ADR-04): it does not affect any status.
    """

    id: Id = Field(default_factory=new_id)
    agent_id: Id
    state: RunState = RunState.CREATED
    created_at: UtcDatetime = Field(default_factory=utc_now)
    started_at: UtcDatetime | None = None
    ended_at: UtcDatetime | None = None
    claimed_result: JsonObject | None = None
    failure_reason: str | None = None


class Budget(_Model):
    """Limits on a run's governed execution, and what has been consumed (FR-07).

    A limit of None means unlimited. Only actions that pass through the gateway count.
    """

    run_id: Id
    max_duration_seconds: NonNegativeFloat | None = None
    max_action_calls: NonNegativeInt | None = None
    max_executions: NonNegativeInt | None = None
    max_retries: NonNegativeInt | None = None
    action_calls: NonNegativeInt = 0
    executions: NonNegativeInt = 0
    retries: NonNegativeInt = 0


# --- actions -------------------------------------------------------------------


class ActionDefinition(_Model):
    """A registered action (FR-03): its name, input schema and version.

    `input_schema` is a JSON Schema object. `secret_fields` names the top-level properties
    whose values are redacted everywhere except the approver's view (ADR-05). `version` is
    part of the approval binding hash (FR-05): bump it when the action's behaviour changes.
    """

    name: Name
    version: PositiveInt = 1
    description: str = ""
    input_schema: JsonObject
    secret_fields: frozenset[str] = frozenset()
    timeout_seconds: Annotated[float, Field(gt=0)] | None = None
    enabled: bool = True
    policy: Name | None = None

    @model_validator(mode="after")
    def _secret_fields_exist(self) -> Self:
        properties = self.input_schema.get("properties")
        known = set(properties) if isinstance(properties, dict) else set()
        unknown = self.secret_fields - known
        if unknown:
            raise ValueError(f"secret_fields not in input_schema properties: {sorted(unknown)}")
        return self


class ActionExecution(_Model):
    """One requested (and possibly executed) action within a run (FR-03, FR-06).

    `step_seq` is the per-run count of governed calls to this action; with `run_id` and
    `action_name` it derives the idempotency key when the application supplies none (ADR-08).
    `redacted_arguments` and `result` never hold secret values.
    """

    id: Id = Field(default_factory=new_id)
    run_id: Id
    action_name: Name
    action_version: PositiveInt
    step_seq: PositiveInt
    idempotency_key: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    state: ActionState = ActionState.PENDING
    redacted_arguments: JsonObject = Field(default_factory=dict)
    result: JsonObject | None = None
    failure_category: FailureCategory | None = None
    failure_message: str | None = None
    created_at: UtcDatetime = Field(default_factory=utc_now)
    updated_at: UtcDatetime = Field(default_factory=utc_now)


class SensitiveArguments(_Model):
    """Plain validated arguments for one action execution (ADR-05).

    Stored once, in an access-controlled table; returned only to approvers. The values are
    excluded from `repr()` and `str()` so they cannot leak through logging or tracebacks.
    """

    action_execution_id: Id
    arguments: JsonObject = Field(repr=False)
    created_at: UtcDatetime = Field(default_factory=utc_now)


# --- policy --------------------------------------------------------------------


class Policy(_Model):
    """A deterministic policy (FR-04). Evaluation logic arrives with the policy engine (H-09).

    `action` is None for a policy that is attached to actions by name (`@harness.action(
    policy=...)`) rather than bound to one action. `version` is recorded on every decision
    and is part of the approval binding hash.
    """

    name: Name
    version: PositiveInt = 1
    action: Name | None = None
    approval_required: bool = False
    rules: JsonObject = Field(default_factory=dict)


class PolicyDecision(_Model):
    """A recorded policy evaluation: outcome, reason and the policy version used (FR-04)."""

    id: Id = Field(default_factory=new_id)
    action_execution_id: Id
    policy_name: Name
    policy_version: PositiveInt
    outcome: PolicyOutcome
    reason: Annotated[str, StringConstraints(min_length=1)]
    decided_at: UtcDatetime = Field(default_factory=utc_now)


# --- approvals and commands ----------------------------------------------------


class Approval(_Model):
    """A request for a human decision on one action execution (FR-05, ADR-05, ADR-06).

    `binding_hash` is the SHA-256 (lowercase hex) of the plain canonical arguments, action
    version and policy version: any change to them invalidates the approval. `signature` is
    the approver's Ed25519 signature over the decision (ADR-06), verified by the gateway.

    Local invariants enforced here: an agent never decides; APPROVED/REJECTED carry a decider
    and decision time; PENDING/EXPIRED carry neither; expiry is after the request.
    Single use (compare-and-set) is enforced by storage (H-13).
    """

    id: Id = Field(default_factory=new_id)
    run_id: Id
    action_execution_id: Id
    action_name: Name
    binding_hash: Sha256Hex
    status: ApprovalStatus = ApprovalStatus.PENDING
    context: JsonObject = Field(default_factory=dict)
    requested_at: UtcDatetime = Field(default_factory=utc_now)
    expires_at: UtcDatetime
    decided_by: Principal | None = None
    decided_at: UtcDatetime | None = None
    signature: str | None = None

    @model_validator(mode="after")
    def _check_invariants(self) -> Self:
        if self.expires_at <= self.requested_at:
            raise ValueError("expires_at must be after requested_at")
        if self.decided_by is not None and self.decided_by.kind is ActorKind.AGENT:
            raise ValueError("an agent principal can never decide an approval")
        decided = self.status in (ApprovalStatus.APPROVED, ApprovalStatus.REJECTED)
        has_decision = self.decided_by is not None or self.decided_at is not None
        if decided and (self.decided_by is None or self.decided_at is None):
            raise ValueError(f"{self.status} approval needs decided_by and decided_at")
        if not decided and has_decision:
            raise ValueError(f"{self.status} approval cannot have decided_by or decided_at")
        return self


_APPROVAL_COMMANDS = (CommandType.APPROVE, CommandType.REJECT)


class Command(_Model):
    """A management command written by the CLI or API and applied by the gateway (ADR-01).

    `target_id` is the approval ID (approve/reject), the run ID (cancel) or the action
    execution ID (reconcile). `run_id` lets the gateway poll only its own run's commands.
    """

    id: Id = Field(default_factory=new_id)
    type: CommandType
    run_id: Id
    target_id: Id
    principal: Principal
    status: CommandStatus = CommandStatus.PENDING
    created_at: UtcDatetime = Field(default_factory=utc_now)
    applied_at: UtcDatetime | None = None
    rejection_reason: str | None = None
    signature: str | None = None

    @model_validator(mode="after")
    def _agent_cannot_decide(self) -> Self:
        if self.type in _APPROVAL_COMMANDS and self.principal.kind is ActorKind.AGENT:
            raise ValueError("an agent principal can never issue approve/reject commands")
        return self


# --- evidence ------------------------------------------------------------------


class ExecutionEvent(_Model):
    """One append-only event (FR-11, ADR-03 schema v1).

    `seq` is monotonic per run, starting at 1, and is assigned by storage in the same
    transaction as the state change. `payload` never contains secret values (ADR-05).
    """

    event_id: Id = Field(default_factory=new_id)
    seq: PositiveInt
    schema_version: Literal[1] = 1
    type: EventType
    timestamp: UtcDatetime = Field(default_factory=utc_now)
    run_id: Id
    agent_id: Id
    action_execution_id: Id | None = None
    correlation_id: Id | None = None
    actor: Principal
    payload: JsonObject = Field(default_factory=dict)


class Verification(_Model):
    """Evidence from checking the system of record after execution (FR-10).

    Distinguishes "executed" from "verified": the agent's own text is never proof.
    """

    id: Id = Field(default_factory=new_id)
    action_execution_id: Id
    verifier: Annotated[str, StringConstraints(min_length=1)]
    status: VerificationStatus
    evidence: JsonObject = Field(default_factory=dict)
    reason: str | None = None
    checked_at: UtcDatetime = Field(default_factory=utc_now)
