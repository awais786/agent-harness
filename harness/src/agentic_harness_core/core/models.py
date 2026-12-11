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

import re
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

from agentic_harness_core.core.enums import (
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
    "ArgumentLimit",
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
    config_hash: str | None = None
    """SHA-256 of the configuration this run used: the merged settings and each policy's name
    and version (ADR-09). None for runs stored before it existed."""


class Budget(_Model):
    """Limits on a run's governed execution, and what has been consumed (FR-07).

    A limit of None means unlimited. Only actions that pass through the gateway count.
    """

    run_id: Id
    max_duration_seconds: NonNegativeFloat | None = None
    max_action_calls: NonNegativeInt | None = None
    max_executions: NonNegativeInt | None = None
    action_calls: NonNegativeInt = 0
    executions: NonNegativeInt = 0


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
    repeat: PositiveInt = 1
    """1, or N for an intentional repeat (`run.call(..., repeat=N)`, H-36): then the key is
    `<application key>#N`."""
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


class ArgumentLimit(_Model):
    """A numeric bound on one argument. Outside it, the call gets `exceeded`.

    A value that is missing or not a number (booleans included) is always a DENY.
    """

    argument: Name
    min: float | None = None
    max: float | None = None
    exceeded: Literal[PolicyOutcome.DENY, PolicyOutcome.REQUIRE_APPROVAL] = (
        PolicyOutcome.REQUIRE_APPROVAL
    )

    @model_validator(mode="after")
    def _bounds(self) -> Self:
        if self.min is None and self.max is None:
            raise ValueError("a limit needs min, max or both")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("min is greater than max")
        return self


class Policy(_Model):
    """A deterministic policy (FR-04), evaluated by the policy engine.

    It applies to the action named `action`, and to any action registered with
    `@harness.action(policy=<name>)`, for every agent unless `applies_to_agents` limits it
    to some agents (by name): for any other agent it is skipped, which allows per-agent
    rules. Its checks, in order of strictness:

    - `agents`: only these agents (by name) may make the call, otherwise DENY.
    - `allowed_values` / `patterns`: an argument must be one of the values / fully match the
      regular expression, otherwise DENY.
    - `limits`: numeric bounds, outside which the call is denied or needs approval.
    - `deny` / `approval_required`: the outcome when every check passes (default ALLOW).

    `version` is recorded on every decision and is part of the approval binding hash: bump it
    whenever the policy changes. `description`, if given, is the reason recorded (and shown to
    the agent) when the policy denies or needs approval.
    """

    name: Name
    version: PositiveInt = 1
    description: str = ""
    action: Name | None = None
    applies_to_agents: frozenset[Name] | None = None
    deny: bool = False
    approval_required: bool = False
    agents: frozenset[Name] | None = None
    allowed_values: dict[Name, tuple[JsonValue, ...]] = Field(default_factory=dict)
    patterns: dict[Name, str] = Field(default_factory=dict)
    limits: tuple[ArgumentLimit, ...] = ()

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.deny and self.approval_required:
            raise ValueError("a policy can't both deny and require approval")
        for argument, pattern in self.patterns.items():
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"invalid pattern for {argument!r}: {exc}") from None
        return self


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
    version and policy version: any change to them invalidates the approval.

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


_PEOPLE_ONLY_COMMANDS = (CommandType.APPROVE, CommandType.REJECT, CommandType.RESOLVE)


class Command(_Model):
    """A management command written by the CLI or API and applied by the gateway (ADR-01).

    `target_id` is the approval ID (approve/reject), the run ID (cancel) or the action
    execution ID (resolve). `run_id` lets the gateway poll only its own run's commands.
    A resolve carries the person's answer: `happened`, and `reason` (required).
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
    happened: bool | None = None
    reason: str | None = None

    @model_validator(mode="after")
    def _agent_cannot_decide(self) -> Self:
        if self.type in _PEOPLE_ONLY_COMMANDS and self.principal.kind is ActorKind.AGENT:
            raise ValueError("an agent principal can never issue approve/reject/resolve commands")
        if self.type is CommandType.RESOLVE and (
            self.happened is None or not (self.reason or "").strip()
        ):
            raise ValueError("a resolve needs happened and a reason")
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
