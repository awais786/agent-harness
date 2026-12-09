"""Command records (H-18, ADR-01).

The CLI and the Management API never call into the agent process. They write a command
record to the shared database, and it is applied at most once:

    harness.commands.cancel(run_id, principal)                 # from the CLI
    harness.commands.decide(approval_id, "approve", "alice")   # from the CLI

- cancel: the run becomes CANCELLED. Cooperative: it stops the next governed action (a call
  waiting for an approval stops too), never the agent mid-step. With `apply=False` the
  agent's gateway applies it at its next boundary.
- approve / reject: applied through `ApprovalManager.decide_in`, the same checks and
  compare-and-set as every other decision, by the agent's own process (its gateway applies
  pending commands while a call waits), so its approver list is the only one that counts.
  The CLI writes the command with `apply=False` and waits for the outcome.

Audit: writing a command records `run.cancel_requested` (cancel) or `command.received`
(approve/reject); applying it records `command.applied`, or `command.received` with the
reason it was rejected.
"""

from agentic_harness_core.core.approvals import ApprovalManager, Decision
from agentic_harness_core.core.enums import (
    ActorKind,
    Channel,
    CommandStatus,
    CommandType,
    EventType,
    RunState,
)
from agentic_harness_core.core.errors import HarnessError
from agentic_harness_core.core.events import record_event
from agentic_harness_core.core.models import Command, JsonObject, Principal, utc_now
from agentic_harness_core.core.runs import transition_run
from agentic_harness_core.core.storage import Store, Transaction

__all__ = ["Commands"]

_CANCELLABLE = (
    RunState.CREATED,
    RunState.RUNNING,
    RunState.WAITING_APPROVAL,
    RunState.RECOVERY_REQUIRED,
)
_DECISIONS: dict[CommandType, Decision] = {
    CommandType.APPROVE: "approve",
    CommandType.REJECT: "reject",
}


class Commands:
    """Write, list and apply command records. One per harness."""

    def __init__(self, store: Store, approvals: ApprovalManager) -> None:
        self._store = store
        self._approvals = approvals

    # --- reading -------------------------------------------------------------------------

    def get(self, command_id: str) -> Command | None:
        with self._store.read() as tx:
            return tx.commands.get(id=command_id)

    def find(self, run_id: str | None = None) -> list[Command]:
        where: dict[str, object] = {} if run_id is None else {"run_id": run_id}
        with self._store.read() as tx:
            return tx.commands.find(where=where, order_by="created_at")

    def pending(self, run_id: str | None = None) -> list[Command]:
        where: dict[str, object] = {"status": CommandStatus.PENDING}
        if run_id is not None:
            where["run_id"] = run_id
        with self._store.read() as tx:
            return tx.commands.find(where=where, order_by="created_at")

    # --- writing -------------------------------------------------------------------------

    def cancel(self, run_id: str, principal: Principal, *, apply: bool = True) -> Command:
        """Ask for `run_id` to be cancelled. Applied at once unless `apply=False` (then the
        agent's gateway applies it at its next boundary)."""
        with self._store.transaction() as tx:
            run = tx.runs.get(id=run_id)
            if run is None:
                raise HarnessError(f"unknown run {run_id!r}")
            command = Command(
                type=CommandType.CANCEL, run_id=run_id, target_id=run_id, principal=principal
            )
            tx.commands.insert(command)
            record_event(tx, type=EventType.RUN_CANCEL_REQUESTED, run=run, actor=principal,
                         payload={"command_id": command.id})  # fmt: skip
        return self.apply(command.id) if apply else command

    def decide(
        self,
        approval_id: str,
        decision: Decision,
        principal_id: str,
        *,
        channel: Channel = Channel.CLI,
        apply: bool = True,
    ) -> Command:
        """Record an approver's decision and, with `apply`, apply it here. Returns the
        command as stored: APPLIED, REJECTED with the reason (unknown approver, already
        decided, expired...), or PENDING for the agent's gateway to apply."""
        with self._store.transaction() as tx:
            approval = tx.approvals.get(id=approval_id)
            if approval is None:
                raise HarnessError(f"unknown approval {approval_id!r}")
            run = tx.runs.get(id=approval.run_id)
            assert run is not None  # noqa: S101
            principal = Principal(kind=ActorKind.HUMAN, id=principal_id, channel=channel)
            command = Command(
                type=CommandType.APPROVE if decision == "approve" else CommandType.REJECT,
                run_id=run.id,
                target_id=approval.id,
                principal=principal,
            )
            tx.commands.insert(command)
            record_event(
                tx, type=EventType.COMMAND_RECEIVED, run=run, actor=principal,
                action_execution_id=approval.action_execution_id,
                payload={"command_id": command.id, "type": command.type.value,
                         "approval_id": approval.id},
            )  # fmt: skip
        return self.apply(command.id) if apply else command

    # --- applying ------------------------------------------------------------------------

    def apply(self, command_id: str) -> Command:
        """Apply one command if it is still pending; return it as stored afterwards."""
        with self._store.transaction() as tx:
            command = tx.commands.get(id=command_id)
            if command is None:
                raise HarnessError(f"unknown command {command_id!r}")
            return self._apply_in(tx, command)

    def apply_pending(self, run_id: str | None = None) -> list[Command]:
        """Apply every pending command (of `run_id`, if given). Returns them as applied."""
        return [self.apply(command.id) for command in self.pending(run_id)]

    def _apply_in(self, tx: Transaction, command: Command) -> Command:
        if command.status is not CommandStatus.PENDING:
            return command  # applied at most once
        if command.type is CommandType.CANCEL:
            return self._cancel(tx, command)
        return self._decide(tx, command)  # approve or reject

    def _cancel(self, tx: Transaction, command: Command) -> Command:
        run = tx.runs.get(id=command.run_id)
        assert run is not None  # noqa: S101
        if run.state not in _CANCELLABLE:
            return self._finish(tx, command, applied=False, reason=f"run is {run.state}")
        transition_run(tx, run, RunState.CANCELLED, actor=command.principal,
                       payload={"command_id": command.id})  # fmt: skip
        return self._finish(tx, command, applied=True, reason=None)

    def _decide(self, tx: Transaction, command: Command) -> Command:
        approval = tx.approvals.get(id=command.target_id)
        assert approval is not None  # checked when the command was written  # noqa: S101
        result = self._approvals.decide_in(
            tx, approval, _DECISIONS[command.type], command.principal.id,
            channel=command.principal.channel or Channel.CLI, command_id=command.id,
        )  # fmt: skip  # decide_in records the command's event
        return self._update(tx, command, applied=result.applied,
                            reason=None if result.applied else result.reason)  # fmt: skip

    def _finish(
        self, tx: Transaction, command: Command, *, applied: bool, reason: str | None
    ) -> Command:
        run = tx.runs.get(id=command.run_id)
        assert run is not None  # noqa: S101
        payload: JsonObject = {"command_id": command.id, "type": command.type.value,
                               "applied": applied}  # fmt: skip
        if reason is not None:
            payload["reason"] = reason
        record_event(
            tx, type=EventType.COMMAND_APPLIED if applied else EventType.COMMAND_RECEIVED,
            run=run, actor=command.principal, payload=payload,
        )  # fmt: skip
        return self._update(tx, command, applied=applied, reason=reason)

    def _update(
        self, tx: Transaction, command: Command, *, applied: bool, reason: str | None
    ) -> Command:
        done = command.model_copy(
            update={
                "status": CommandStatus.APPLIED if applied else CommandStatus.REJECTED,
                "applied_at": utc_now(),
                "rejection_reason": reason,
            }
        )
        if tx.commands.update(done, expect={"status": CommandStatus.PENDING}):
            return done
        stored = tx.commands.get(id=command.id)  # applied by someone else first: theirs wins
        assert stored is not None  # noqa: S101
        return stored
