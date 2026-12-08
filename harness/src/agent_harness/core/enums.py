"""Enumerations shared by the core models.

Values are the wire format: they are stored in SQLite, emitted in events and exposed by the
Management API. Changing a value is a schema change (ADR-03).
"""

from enum import StrEnum


class RunState(StrEnum):
    """Lifecycle of a run (spec FR-02). Allowed transitions are enforced in H-05 (ADR-04)."""

    CREATED = "CREATED"
    RUNNING = "RUNNING"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"
    TIMED_OUT = "TIMED_OUT"


class ActionState(StrEnum):
    """Lifecycle of one action execution (spec FR-03)."""

    PENDING = "PENDING"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    AUTHORIZED = "AUTHORIZED"
    DENIED = "DENIED"
    """Blocked by policy."""
    REJECTED = "REJECTED"
    """Refused by a human approver."""
    EXPIRED = "EXPIRED"
    """Approval not given in time."""
    CANCELLED = "CANCELLED"
    EXECUTING = "EXECUTING"
    """Committed before the external call (write-ahead, ADR-08)."""
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"
    """The request may have reached the external system; never treat as FAILED."""
    REQUIRES_RECONCILIATION = "REQUIRES_RECONCILIATION"


class DisplayStatus(StrEnum):
    """Combined status shown to humans (ADR-04). Computed by `core.status.display_status`."""

    BLOCKED = "blocked"
    WAITING = "waiting"
    FAILED = "failed"
    UNKNOWN = "unknown"
    EXECUTED = "executed"
    VERIFIED = "verified"
    CANCELLED = "cancelled"


class ActorKind(StrEnum):
    """Who caused an event or issued a command (ADR-03, ADR-06)."""

    HUMAN = "human"
    AGENT = "agent"
    SYSTEM = "system"


class Channel(StrEnum):
    """How a human principal reached the harness (ADR-06)."""

    CLI = "cli"
    API = "api"


class PolicyOutcome(StrEnum):
    """Result of policy evaluation (spec FR-04)."""

    ALLOW = "ALLOW"
    DENY = "DENY"
    REQUIRE_APPROVAL = "REQUIRE_APPROVAL"


class ApprovalStatus(StrEnum):
    """State of an approval request (spec FR-05)."""

    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


class CommandType(StrEnum):
    """Management commands written by the CLI or API and consumed by the gateway (ADR-01)."""

    APPROVE = "approve"
    REJECT = "reject"
    CANCEL = "cancel"
    RECONCILE = "reconcile"


class CommandStatus(StrEnum):
    """Lifecycle of a command record (ADR-01)."""

    PENDING = "pending"
    APPLIED = "applied"
    REJECTED = "rejected"


class VerificationStatus(StrEnum):
    """Result of checking the system of record (spec FR-10)."""

    PENDING = "pending"
    PASSED = "passed"
    FAILED = "failed"


class FailureCategory(StrEnum):
    """Why an action did not succeed (spec FR-08). Mapping from exceptions is H-10."""

    POLICY = "policy"
    AUTHORIZATION = "authorization"
    APPROVAL_REJECTED = "approval_rejected"
    APPROVAL_EXPIRED = "approval_expired"
    INPUT_VALIDATION = "input_validation"
    ACTION_FAILURE = "action_failure"
    NETWORK = "network"
    EXTERNAL_SERVICE = "external_service"
    TIMEOUT = "timeout"
    BUDGET = "budget"
    RUNTIME = "runtime"
    UNKNOWN_EXTERNAL_OUTCOME = "unknown_external_outcome"
    VERIFICATION = "verification"


class EventType(StrEnum):
    """Every event type the harness emits (spec FR-11, ADR-03)."""

    RUN_CREATED = "run.created"
    RUN_STARTED = "run.started"
    RUN_COMPLETED = "run.completed"
    RUN_FAILED = "run.failed"
    RUN_CANCEL_REQUESTED = "run.cancel_requested"
    RUN_CANCELLED = "run.cancelled"
    RUN_TIMED_OUT = "run.timed_out"
    RUN_WAITING_APPROVAL = "run.waiting_approval"
    RUN_RECOVERY_REQUIRED = "run.recovery_required"
    RUN_REJECTED = "run.rejected"
    RUN_RESUMED = "run.resumed"

    ACTION_REQUESTED = "action.requested"
    ACTION_POLICY_EVALUATED = "action.policy_evaluated"
    ACTION_DENIED = "action.denied"
    ACTION_APPROVAL_REQUESTED = "action.approval_requested"
    ACTION_APPROVED = "action.approved"
    ACTION_REJECTED = "action.rejected"
    APPROVAL_EXPIRED = "approval.expired"
    ACTION_STARTED = "action.started"
    ACTION_COMPLETED = "action.completed"
    ACTION_FAILED = "action.failed"
    ACTION_OUTCOME_UNKNOWN = "action.outcome_unknown"
    ACTION_CANCELLED = "action.cancelled"

    VERIFICATION_PASSED = "verification.passed"
    VERIFICATION_FAILED = "verification.failed"

    BUDGET_EXCEEDED = "budget.exceeded"

    RECOVERY_REQUIRED = "recovery.required"
    RECONCILIATION_REQUESTED = "reconciliation.requested"
    RECONCILIATION_STARTED = "reconciliation.started"
    RECOVERY_COMPLETED = "recovery.completed"

    COMMAND_RECEIVED = "command.received"
    COMMAND_APPLIED = "command.applied"
