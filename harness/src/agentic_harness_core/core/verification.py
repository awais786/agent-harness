"""Outcome verification (H-17, spec FR-10).

After an action succeeds, its verifier checks the system of record:

    @harness.verifier("comment")
    async def comment_exists(request: VerifyRequest) -> VerificationResult:
        found = await github.get_comment(request.result["comment_id"])
        if found is None:
            return VerificationResult.failed("the comment is not on the issue")
        return VerificationResult.passed({"url": found.url})

The gateway runs it right after the action succeeded, before answering the agent. Every check
is kept as a `Verification` record with its evidence; the latest one counts:

| Verifier                     | Record  | Event                | Agent gets                 |
|------------------------------|---------|----------------------|----------------------------|
| passed(evidence)             | passed  | verification.passed  | succeeded                  |
| failed(reason, evidence)     | failed  | verification.failed  | failed (verification)      |
| raises / returns other stuff | pending | none                 | succeeded, unconfirmed     |

The action itself stays SUCCEEDED: it ran. Whether it is confirmed is the verification's
job, so "executed" and "verified" stay distinct (see `core.status`). Check a pending one
again with `await harness.verify(execution_id)`. Evidence and reasons are scrubbed of
secret values.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from pydantic import TypeAdapter, ValidationError

from agentic_harness_core.core.actions import ActionRegistry
from agentic_harness_core.core.enums import ActionState, EventType, VerificationStatus
from agentic_harness_core.core.errors import ActionNotFoundError, HarnessError
from agentic_harness_core.core.events import record_event
from agentic_harness_core.core.models import HARNESS_ACTOR, JsonObject, Verification
from agentic_harness_core.core.redaction import SecretValues, scrub_object, scrub_text
from agentic_harness_core.core.storage import Store

__all__ = ["VerificationResult", "Verifier", "Verifiers", "VerifyRequest"]

_JSON_OBJECT: TypeAdapter[JsonObject] = TypeAdapter(JsonObject)
_EVENTS = {
    VerificationStatus.PASSED: EventType.VERIFICATION_PASSED,
    VerificationStatus.FAILED: EventType.VERIFICATION_FAILED,
}


@dataclass(frozen=True)
class VerificationResult:
    """A verifier's answer."""

    status: VerificationStatus
    evidence: JsonObject = field(default_factory=dict)
    reason: str = ""

    @classmethod
    def passed(
        cls, evidence: JsonObject | None = None, reason: str = "confirmed"
    ) -> "VerificationResult":
        return cls(VerificationStatus.PASSED, evidence or {}, reason)

    @classmethod
    def failed(cls, reason: str, evidence: JsonObject | None = None) -> "VerificationResult":
        return cls(VerificationStatus.FAILED, evidence or {}, reason)


@dataclass(frozen=True)
class VerifyRequest:
    """What a verifier gets: the action as it ran and what it returned."""

    execution_id: str
    action: str
    arguments: JsonObject
    """The plain arguments (the redacted ones if the plain ones were purged, ADR-05)."""
    result: JsonObject | None
    """What the action returned: a claim to check, not proof."""
    idempotency_key: str


Verifier = Callable[[VerifyRequest], Awaitable[VerificationResult]]


class Verifiers:
    """Verifiers by action, and verification records. One per harness."""

    def __init__(self, store: Store, actions: ActionRegistry, secrets: SecretValues) -> None:
        self._store = store
        self._actions = actions
        self._secrets = secrets
        self._verifiers: dict[str, Verifier] = {}

    def register(self, action: str, verifier: Verifier) -> None:
        try:
            self._actions.get(action)
        except ActionNotFoundError:
            raise HarnessError(f"unknown action {action!r}: register the action first") from None
        if action in self._verifiers:
            raise HarnessError(f"a verifier for {action!r} is already registered")
        self._verifiers[action] = verifier

    def has(self, action: str) -> bool:
        return action in self._verifiers

    def records(self, execution_id: str) -> list[Verification]:
        """Every check of an action, oldest first."""
        with self._store.read() as tx:
            return tx.verifications.find(
                where={"action_execution_id": execution_id}, order_by="checked_at"
            )

    def latest(self, execution_id: str) -> Verification | None:
        records = self.records(execution_id)
        return records[-1] if records else None

    async def verify(self, execution_id: str) -> Verification | None:
        """Check a succeeded action against the system of record and keep the result.
        None if the action has no verifier."""
        with self._store.read() as tx:
            execution = tx.action_executions.get(id=execution_id)
            if execution is None:
                raise HarnessError(f"unknown action execution {execution_id!r}")
            if execution.state is not ActionState.SUCCEEDED:
                raise HarnessError(
                    f"only a succeeded action can be verified: this one is {execution.state}"
                )
            verifier = self._verifiers.get(execution.action_name)
            if verifier is None:
                return None
            stored = tx.sensitive_arguments.get(action_execution_id=execution.id)
            request = VerifyRequest(
                execution_id=execution.id,
                action=execution.action_name,
                arguments=stored.arguments if stored is not None else execution.redacted_arguments,
                result=execution.result,
                idempotency_key=execution.idempotency_key,
            )

        answer = await self._ask(verifier, request)
        record = Verification(
            action_execution_id=execution.id,
            verifier=getattr(verifier, "__name__", execution.action_name) or execution.action_name,
            status=answer.status,
            evidence=scrub_object(answer.evidence, self._secrets),
            reason=scrub_text(answer.reason, self._secrets) or None,
        )
        with self._store.transaction() as tx:
            tx.verifications.insert(record)
            event = _EVENTS.get(record.status)
            if event is not None:
                run = tx.runs.get(id=execution.run_id)
                assert run is not None  # noqa: S101
                payload: JsonObject = {"verifier": record.verifier, "reason": record.reason or ""}
                record_event(tx, type=event, run=run, actor=HARNESS_ACTOR,
                             action_execution_id=execution.id, payload=payload)  # fmt: skip
        return record

    async def _ask(self, verifier: Verifier, request: VerifyRequest) -> VerificationResult:
        pending = VerificationStatus.PENDING
        try:
            answer = await verifier(request)
        except Exception as exc:  # the check itself failed: nobody knows yet
            reason = f"the verifier failed: {type(exc).__name__}: {exc}"
            return VerificationResult(pending, {}, reason)
        if not isinstance(answer, VerificationResult):
            return VerificationResult(
                pending, {},
                f"the verifier must return a VerificationResult, got {type(answer).__name__}",
            )  # fmt: skip
        try:
            _JSON_OBJECT.validate_python(answer.evidence)
        except ValidationError:
            return VerificationResult(pending, {}, "the verifier's evidence must be a JSON object")
        return answer
