"""Command records (H-18, ADR-01).

The CLI and the Management API never call into the agent process. They write a command
record to the shared database, and it is applied, at most once, by a process that can:

    harness.commands.cancel(run_id, principal)   # from the CLI
    harness.commands.decide(signed_decision)     # from the CLI, signed by the approver

- cancel: applied at once by whoever writes it; the run becomes CANCELLED.
- reconcile: applied by the process holding the action's reconciler (H-16).
- approve / reject: applied by the writer if it knows the approver's key, otherwise by the
  agent's gateway at its next boundary; either way through `ApprovalManager.decide`, the
  same compare-and-set path as every other decision.

Cancellation is cooperative: it stops the next governed action (a call waiting for an
approval stops too), never the agent mid-step. The gateway applies its run's pending
commands at every boundary: before a call, while waiting for an approval and after an
execution. The gateway is authoritative for decisions: it holds the approvers' public keys,
so a decision it can't verify is rejected there (ADR-06).

Audit: writing a command records `run.cancel_requested` (cancel) or `command.received`
(approve/reject); applying it records `command.applied`, or `command.received` with the
reason it was rejected.
"""

from agentic_harness_core.core.approvals import ApprovalManager, Decision, SignedDecision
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
        self, signed: SignedDecision, *, channel: Channel = Channel.CLI, apply: bool = True
    ) -> Command:
        """Write an approver's signed decision. It is applied at once if this process knows
        the approver's key; otherwise the agent's gateway verifies and applies it."""
        with self._store.transaction() as tx:
            approval = tx.approvals.get(id=signed.approval_id)
            if approval is None:
                raise HarnessError(f"unknown approval {signed.approval_id!r}")
            run = tx.runs.get(id=approval.run_id)
            assert run is not None  # noqa: S101
            principal = Principal(kind=ActorKind.HUMAN, id=signed.principal_id, channel=channel)
            command = Command(
                type=CommandType.APPROVE if signed.decision == "approve" else CommandType.REJECT,
                run_id=run.id,
                target_id=approval.id,
                principal=principal,
                created_at=signed.decided_at,  # the signed moment (ADR-06)
                signature=signed.signature,
            )
            tx.commands.insert(command)
            record_event(
                tx, type=EventType.COMMAND_RECEIVED, run=run, actor=principal,
                action_execution_id=approval.action_execution_id,
                payload={"command_id": command.id, "type": command.type.value,
                         "approval_id": approval.id},
            )  # fmt: skip
        if apply and self._approvals.knows(signed.principal_id):
            return self.apply(command.id)
        return command

    def reconcile(self, execution_id: str, principal: Principal) -> Command:
        """Ask for an unknown outcome to be reconciled (H-16). It stays pending until a
        process holding the action's reconciler applies it."""
        with self._store.transaction() as tx:
            execution = tx.action_executions.get(id=execution_id)
            if execution is None:
                raise HarnessError(f"unknown action execution {execution_id!r}")
            run = tx.runs.get(id=execution.run_id)
            assert run is not None  # noqa: S101
            command = Command(type=CommandType.RECONCILE, run_id=run.id, target_id=execution.id,
                              principal=principal)  # fmt: skip
            tx.commands.insert(command)
            record_event(tx, type=EventType.RECONCILIATION_REQUESTED, run=run, actor=principal,
                         action_execution_id=execution.id,
                         payload={"command_id": command.id})  # fmt: skip
        return command

    def finish(self, command_id: str, *, applied: bool, reason: str | None) -> Command:
        """Record the outcome of a command applied elsewhere (reconcile, H-16)."""
        with self._store.transaction() as tx:
            command = tx.commands.get(id=command_id)
            assert command is not None  # noqa: S101
            if command.status is not CommandStatus.PENDING:
                return command
            return self._finish(tx, command, applied=applied, reason=reason)

    # --- applying ------------------------------------------------------------------------

    def apply(self, command_id: str, *, authoritative: bool = False) -> Command:
        """Apply one command if it is still pending; return it as stored afterwards.

        A decision from an approver this process doesn't know stays pending, unless
        `authoritative` (the agent's gateway, which rejects it)."""
        with self._store.transaction() as tx:
            command = tx.commands.get(id=command_id)
            if command is None:
                raise HarnessError(f"unknown command {command_id!r}")
            return self._apply_in(tx, command, authoritative=authoritative)

    def apply_pending(
        self, run_id: str | None = None, *, authoritative: bool = False
    ) -> list[Command]:
        """Apply every pending command (of `run_id`, if given). Returns those that changed."""
        changed = []
        for command in self.pending(run_id):
            after = self.apply(command.id, authoritative=authoritative)
            if after.status is not CommandStatus.PENDING:
                changed.append(after)
        return changed

    def _apply_in(self, tx: Transaction, command: Command, *, authoritative: bool) -> Command:
        if command.status is not CommandStatus.PENDING:
            return command  # applied at most once
        if command.type is CommandType.CANCEL:
            return self._cancel(tx, command)
        if command.type in _DECISIONS:
            if not authoritative and not self._approvals.knows(command.principal.id):
                return command
            return self._decide(tx, command)
        return command  # reconcile: applied by the process holding the reconciler (H-16)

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
        signed = SignedDecision(
            approval_id=approval.id,
            binding_hash=approval.binding_hash,
            decision=_DECISIONS[command.type],
            principal_id=command.principal.id,
            decided_at=command.created_at,
            signature=command.signature or "",
        )
        result = self._approvals.decide_in(
            tx, approval, signed, channel=command.principal.channel or Channel.CLI,
            command_id=command.id,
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
