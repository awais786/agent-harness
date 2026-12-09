"""Outcome verification (H-17, FR-10, ADR-04).

A verifier checks the system of record after an action succeeded. "Executed" (it ran and
said it worked) and "verified" (the system of record confirms it) are recorded separately;
the agent's own text is never proof.
"""

import asyncio
from pathlib import Path

import pytest

from agentic_harness_core import Harness, VerificationResult, VerifyRequest
from agentic_harness_core.core.enums import (
    ActionState,
    DisplayStatus,
    EventType,
    FailureCategory,
    VerificationStatus,
)
from agentic_harness_core.core.errors import HarnessError
from agentic_harness_core.core.gateway import GatewayResult, GatewayStatus
from agentic_harness_core.core.models import Policy


class Tracker:
    """A fake issue tracker: the system of record."""

    def __init__(self) -> None:
        self.comments: dict[str, str] = {}  # id -> text
        self.lose_writes = False
        self.lookups_down = False


def build(db: Path, *, verifier: bool = True) -> tuple[Harness, Tracker]:
    harness = Harness.sqlite(db)
    harness.register_agent(name="bot")
    tracker = Tracker()

    @harness.action()
    async def comment(issue: int, text: str) -> dict[str, object]:
        """Post a comment; says it worked even when the write is lost."""
        comment_id = f"c{len(tracker.comments) + 1}-{issue}"
        if not tracker.lose_writes:
            tracker.comments[comment_id] = text
        return {"comment_id": comment_id}

    @harness.action()
    async def read(issue: int) -> dict[str, object]:
        """No verifier: reads need none."""
        return {"issue": issue}

    if verifier:

        @harness.verifier("comment")
        async def comment_exists(request: VerifyRequest) -> VerificationResult:
            if tracker.lookups_down:
                raise ConnectionError("tracker API unreachable")
            assert request.result is not None
            found = tracker.comments.get(str(request.result["comment_id"]))
            if found is None:
                return VerificationResult.failed("the comment is not on the issue")
            if found != request.arguments["text"]:
                return VerificationResult.failed("the comment text differs", {"found": found})
            return VerificationResult.passed({"comment_id": request.result["comment_id"]})

    harness.add_policy(Policy(name="comments", action="comment"))
    harness.add_policy(Policy(name="reads", action="read"))
    return harness, tracker


def call(
    harness: Harness, action: str, args: dict[str, object], key: str | None = None
) -> GatewayResult:
    async def main() -> GatewayResult:
        async with harness.run(agent="bot") as run:
            return await run.call(action, args, idempotency_key=key)

    return asyncio.run(main())


HELLO = {"issue": 7, "text": "hello"}


def test_a_confirmed_action_is_verified(tmp_path: Path) -> None:
    harness, _ = build(tmp_path / "h.db")
    result = call(harness, "comment", HELLO)
    assert result.status is GatewayStatus.SUCCEEDED
    assert result.verification is VerificationStatus.PASSED
    execution_id = result.action_execution_id or ""
    assert harness.display_status(execution_id) is DisplayStatus.VERIFIED

    (record,) = harness.verifications(execution_id)
    assert record.status is VerificationStatus.PASSED
    assert record.verifier == "comment_exists"
    assert record.evidence == {"comment_id": "c1-7"}
    with harness.store.read() as tx:
        execution = tx.action_executions.get(id=execution_id)
        events = [e.type for e in tx.events.list_for_run(execution.run_id if execution else "")]
    assert events.index(EventType.ACTION_COMPLETED) < events.index(EventType.VERIFICATION_PASSED)
    harness.close()


def test_executed_but_unverified_is_distinguishable_from_verified(tmp_path: Path) -> None:
    harness, _ = build(tmp_path / "h.db")
    verified = call(harness, "comment", HELLO)
    unverified = call(harness, "read", {"issue": 7})  # no verifier
    assert verified.status is unverified.status is GatewayStatus.SUCCEEDED
    assert verified.verification is VerificationStatus.PASSED
    assert unverified.verification is None
    assert harness.display_status(verified.action_execution_id or "") is DisplayStatus.VERIFIED
    assert harness.display_status(unverified.action_execution_id or "") is DisplayStatus.EXECUTED
    assert harness.verifications(unverified.action_execution_id or "") == []
    harness.close()


def test_an_action_that_claims_success_but_did_not_happen_fails_verification(
    tmp_path: Path,
) -> None:
    harness, tracker = build(tmp_path / "h.db")
    tracker.lose_writes = True
    result = call(harness, "comment", HELLO)
    assert result.status is GatewayStatus.FAILED
    assert result.verification is VerificationStatus.FAILED
    assert result.error is not None
    assert result.error.category is FailureCategory.VERIFICATION
    assert (
        result.error.message == "it ran, but verification failed: the comment is not on the issue"
    )
    assert result.result == {"comment_id": "c1-7"}  # what the action said, kept as a claim
    execution_id = result.action_execution_id or ""
    with harness.store.read() as tx:
        execution = tx.action_executions.get(id=execution_id)
        events = [e.type for e in tx.events.list_for_run(execution.run_id if execution else "")]
    assert execution is not None and execution.state is ActionState.SUCCEEDED  # it did run
    assert EventType.VERIFICATION_FAILED in events
    assert harness.display_status(execution_id) is DisplayStatus.FAILED
    harness.close()


def test_evidence_is_kept_on_failure(tmp_path: Path) -> None:
    harness, tracker = build(tmp_path / "h.db")

    @harness.action()
    async def edit(comment_id: str, text: str) -> dict[str, object]:
        """Edits, but the tracker keeps the old text."""
        return {"comment_id": comment_id}

    tracker.comments["c9"] = "old text"

    @harness.verifier("edit")
    async def edited(request: VerifyRequest) -> VerificationResult:
        found = tracker.comments[str(request.arguments["comment_id"])]
        return VerificationResult.failed("the text was not changed", {"found": found})

    harness.add_policy(Policy(name="edits", action="edit"))
    result = call(harness, "edit", {"comment_id": "c9", "text": "new"})
    (record,) = harness.verifications(result.action_execution_id or "")
    assert record.status is VerificationStatus.FAILED
    assert record.evidence == {"found": "old text"}
    assert record.reason == "the text was not changed"
    harness.close()


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ("raise", "the verifier failed: ConnectionError: tracker API unreachable"),
        ("wrong type", "the verifier must return a VerificationResult, got dict"),
        ("bad evidence", "the verifier's evidence must be a JSON object"),
    ],
)
def test_a_verifier_that_cannot_answer_leaves_it_pending(
    tmp_path: Path, answer: str, reason: str
) -> None:
    harness, _ = build(tmp_path / "h.db", verifier=False)

    @harness.verifier("comment")
    async def broken(request: VerifyRequest) -> VerificationResult:
        if answer == "raise":
            raise ConnectionError("tracker API unreachable")
        if answer == "wrong type":
            return {"ok": True}  # type: ignore[return-value]
        return VerificationResult.passed({"at": object()})  # type: ignore[dict-item]

    result = call(harness, "comment", HELLO)
    assert result.status is GatewayStatus.SUCCEEDED  # it ran; nobody could confirm it yet
    assert result.verification is VerificationStatus.PENDING
    (record,) = harness.verifications(result.action_execution_id or "")
    assert record.status is VerificationStatus.PENDING and record.reason == reason
    assert harness.display_status(result.action_execution_id or "") is DisplayStatus.EXECUTED
    harness.close()


def test_verify_again_later(tmp_path: Path) -> None:
    harness, tracker = build(tmp_path / "h.db")
    tracker.lookups_down = True
    result = call(harness, "comment", HELLO)
    execution_id = result.action_execution_id or ""
    assert result.verification is VerificationStatus.PENDING
    tracker.lookups_down = False
    record = asyncio.run(harness.verify(execution_id))
    assert record is not None and record.status is VerificationStatus.PASSED
    assert [r.status for r in harness.verifications(execution_id)] == [
        VerificationStatus.PENDING,
        VerificationStatus.PASSED,
    ]
    assert harness.display_status(execution_id) is DisplayStatus.VERIFIED  # the latest counts
    harness.close()


def test_verify_refuses_actions_that_did_not_succeed(tmp_path: Path) -> None:
    harness, _ = build(tmp_path / "h.db")
    denied = call(harness, "comment", {"issue": "not a number", "text": "x"})
    assert denied.status is GatewayStatus.FAILED  # input validation: nothing ran
    with pytest.raises(HarnessError, match="unknown action execution"):
        asyncio.run(harness.verify("nope"))
    ok = call(harness, "read", {"issue": 1})
    assert asyncio.run(harness.verify(ok.action_execution_id or "")) is None  # no verifier
    harness.close()


def test_verify_requires_a_succeeded_action(tmp_path: Path) -> None:
    harness, _ = build(tmp_path / "h.db")

    @harness.action()
    async def boom() -> dict[str, object]:
        """Always fails."""
        raise ValueError("nope")

    @harness.verifier("boom")
    async def never(request: VerifyRequest) -> VerificationResult:
        raise AssertionError("not called for a failed action")

    harness.add_policy(Policy(name="boom", action="boom"))
    failed = call(harness, "boom", {})
    assert failed.status is GatewayStatus.FAILED and failed.verification is None
    with pytest.raises(HarnessError, match="only a succeeded action can be verified"):
        asyncio.run(harness.verify(failed.action_execution_id or ""))
    harness.close()


def test_a_duplicate_reports_the_latest_verification(tmp_path: Path) -> None:
    harness, tracker = build(tmp_path / "h.db")
    tracker.lose_writes = True
    first = call(harness, "comment", HELLO, key="k1")
    again = call(harness, "comment", HELLO, key="k1")
    assert first.status is again.status is GatewayStatus.FAILED
    assert again.duplicate and again.verification is VerificationStatus.FAILED
    assert again.error is not None and again.error.category is FailureCategory.VERIFICATION

    tracker.lose_writes = False
    ok = call(harness, "comment", {"issue": 8, "text": "hi"}, key="k2")
    dup = call(harness, "comment", {"issue": 8, "text": "hi"}, key="k2")
    assert ok.verification is dup.verification is VerificationStatus.PASSED
    assert dup.status is GatewayStatus.SUCCEEDED
    harness.close()


def test_verifier_registration_rules(tmp_path: Path) -> None:
    harness, _ = build(tmp_path / "h.db")
    with pytest.raises(HarnessError, match="already registered"):

        @harness.verifier("comment")
        async def twice(request: VerifyRequest) -> VerificationResult:
            raise AssertionError

    with pytest.raises(HarnessError, match="unknown action"):

        @harness.verifier("teleport")
        async def nowhere(request: VerifyRequest) -> VerificationResult:
            raise AssertionError

    with pytest.raises(HarnessError, match="unknown action execution"):
        harness.display_status("nope")
    harness.close()


def test_secrets_never_reach_verification_records(tmp_path: Path) -> None:
    from agentic_harness_core.core.actions import Secret

    harness, _ = build(tmp_path / "h.db")

    @harness.action()
    async def login(user: str, password: Secret) -> dict[str, object]:
        """Logs in."""
        return {"user": user}

    @harness.verifier("login")
    async def logged_in(request: VerifyRequest) -> VerificationResult:
        password = request.arguments["password"]
        return VerificationResult.passed({"echo": password}, f"checked with {password}")

    harness.add_policy(Policy(name="login", action="login"))
    result = call(harness, "login", {"user": "a", "password": "hunter22"})
    (record,) = harness.verifications(result.action_execution_id or "")
    assert "hunter22" not in str(record.evidence) and "hunter22" not in (record.reason or "")
    harness.close()


def test_a_duplicate_reports_the_latest_of_several_checks(tmp_path: Path) -> None:
    harness, tracker = build(tmp_path / "h.db")
    tracker.lookups_down = True
    first = call(harness, "comment", HELLO, key="k1")
    assert first.verification is VerificationStatus.PENDING
    tracker.lookups_down = False
    asyncio.run(harness.verify(first.action_execution_id or ""))  # now it passes
    again = call(harness, "comment", HELLO, key="k1")
    assert again.duplicate and again.verification is VerificationStatus.PASSED
    harness.close()
