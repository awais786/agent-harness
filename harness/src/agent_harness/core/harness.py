"""The `Harness` entry point: agent registration and run lifecycle (FR-01, FR-02).

    harness = Harness.sqlite(".harness/data.db")
    harness.register_agent(name="demo-agent", description="Demo agent")

    async with harness.run(agent="demo-agent") as run:
        ...                                   # the agent works; governed actions arrive in H-08
        run.complete(claimed_result={"summary": "..."})

Leaving the block normally completes the run (if not already finished); an exception marks it
FAILED and task cancellation marks it CANCELLED, and the exception is re-raised either way.
Only the exception's type is recorded: its message could contain secrets.
"""

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Self

from agent_harness.core.actions import ActionFunction, ActionRegistry
from agent_harness.core.enums import ActorKind, EventType, RunState
from agent_harness.core.errors import AgentDisabledError, AgentNotFoundError
from agent_harness.core.events import record_event
from agent_harness.core.gateway import ActionGateway, GatewayResult
from agent_harness.core.models import HARNESS_ACTOR, Agent, JsonObject, Principal, Run
from agent_harness.core.policy import DENY_ALL, PolicyEvaluator
from agent_harness.core.runs import TERMINAL_RUN_STATES, transition_run
from agent_harness.core.storage import Store

__all__ = ["HARNESS_ACTOR", "Harness", "RunContext"]


class Harness:
    """Execution-control layer for one project's agents, backed by a `Store`."""

    def __init__(self, store: Store, *, policy: PolicyEvaluator | None = None) -> None:
        """`policy` decides every action call. Without one, every call is denied (fail
        closed) until a policy is configured."""
        self.store = store
        self.actions = ActionRegistry(store)
        self.policy = policy or DENY_ALL
        self.gateway = ActionGateway(store, self.actions, self.policy)

    @classmethod
    def sqlite(cls, path: str | Path, *, policy: PolicyEvaluator | None = None) -> Self:
        """A harness backed by the SQLite database at `path` (created if missing)."""
        from agent_harness.core.storage.sqlite import SqliteStore

        return cls(SqliteStore(path), policy=policy)

    def close(self) -> None:
        self.store.close()

    # --- agents --------------------------------------------------------------------

    def register_agent(
        self,
        *,
        name: str,
        description: str = "",
        runtime: str = "python",
        metadata: JsonObject | None = None,
        enabled: bool = True,
    ) -> Agent:
        """Register an agent, or update the details of one already registered under `name`.

        Names are unique. Re-registering keeps the agent's ID and its `enabled` flag: `enabled`
        only applies on first registration, so restarting an application can't re-enable an
        agent an operator disabled. Use `set_agent_enabled` to change it.
        """
        with self.store.transaction() as tx:
            existing = tx.agents.find(where={"name": name})
            if existing:
                updated = Agent.model_validate(
                    {
                        **existing[0].model_dump(),
                        "description": description,
                        "runtime": runtime,
                        "metadata": metadata or {},
                    }
                )
                tx.agents.update(updated)
                return updated
            agent = Agent(
                name=name,
                description=description,
                runtime=runtime,
                metadata=metadata or {},
                enabled=enabled,
            )
            tx.agents.insert(agent)
            return agent

    def get_agent(self, name: str) -> Agent | None:
        with self.store.read() as tx:
            found = tx.agents.find(where={"name": name})
        return found[0] if found else None

    def set_agent_enabled(self, name: str, *, enabled: bool) -> Agent:
        with self.store.transaction() as tx:
            found = tx.agents.find(where={"name": name})
            if not found:
                raise AgentNotFoundError(name)
            updated = found[0].model_copy(update={"enabled": enabled})
            tx.agents.update(updated)
            return updated

    # --- actions -------------------------------------------------------------------------

    def action[F: ActionFunction](
        self,
        name: str | None = None,
        *,
        version: int = 1,
        description: str | None = None,
        timeout_seconds: float | None = None,
        policy: str | None = None,
        enabled: bool = True,
    ) -> Callable[[F], F]:
        """Decorator registering an async function as an action (see `core.actions`).

        Returns the function unchanged: registration doesn't wrap or expose it to agents.
        """

        def decorator(function: F) -> F:
            self.actions.register(
                function,
                name=name,
                version=version,
                description=description,
                timeout_seconds=timeout_seconds,
                policy=policy,
                enabled=enabled,
            )
            return function

        return decorator

    # --- runs ------------------------------------------------------------------------

    def create_run(self, agent: str) -> Run:
        """Create a run in CREATED for the named agent, recording `run.created`."""
        with self.store.transaction() as tx:
            found = tx.agents.find(where={"name": agent})
            if not found:
                raise AgentNotFoundError(agent)
            if not found[0].enabled:
                raise AgentDisabledError(agent)
            run = Run(agent_id=found[0].id)
            tx.runs.insert(run)
            record_event(tx, type=EventType.RUN_CREATED, run=run, actor=HARNESS_ACTOR)
        return run

    @asynccontextmanager
    async def run(self, *, agent: str) -> AsyncIterator["RunContext"]:
        """Create and start a run; finish it when the block exits (see module docstring)."""
        ctx = RunContext(self, self.create_run(agent), agent_name=agent)
        ctx._transition(RunState.RUNNING)
        try:
            yield ctx
        except asyncio.CancelledError:
            ctx._finish_if_open(RunState.CANCELLED)
            raise
        except BaseException as exc:
            ctx._finish_if_open(RunState.FAILED, failure_reason=type(exc).__name__)
            raise
        else:
            ctx._finish_if_open(RunState.COMPLETED)


class RunContext:
    """Handle on the current run, given to the code inside `async with harness.run(...)`."""

    def __init__(self, harness: Harness, run: Run, *, agent_name: str) -> None:
        self._harness = harness
        self._run = run
        self._agent = Principal(kind=ActorKind.AGENT, id=agent_name)

    @property
    def id(self) -> str:
        return self._run.id

    @property
    def state(self) -> RunState:
        return self._run.state

    @property
    def run(self) -> Run:
        """The run as last written by this context."""
        return self._run

    async def call(
        self, action: str, arguments: Mapping[str, object] | None = None
    ) -> GatewayResult:
        """Request a registered action through the Action Gateway: the only way to execute one."""
        return await self._harness.gateway.call(
            self._run.id, action, arguments or {}, agent=self._agent
        )

    def complete(self, *, claimed_result: JsonObject | None = None) -> None:
        """Finish the run. `claimed_result` is the agent's own account: stored as a claim,
        never as evidence (ADR-04)."""
        self._transition(RunState.COMPLETED, actor=self._agent, claimed_result=claimed_result)

    def fail(self, reason: str) -> None:
        """Finish the run as FAILED. `reason` is stored and shown: keep secrets out of it."""
        self._transition(RunState.FAILED, failure_reason=reason)

    def _transition(
        self,
        target: RunState,
        *,
        actor: Principal = HARNESS_ACTOR,
        claimed_result: JsonObject | None = None,
        failure_reason: str | None = None,
    ) -> None:
        with self._harness.store.transaction() as tx:
            self._run = transition_run(
                tx,
                self._run,
                target,
                actor=actor,
                claimed_result=claimed_result,
                failure_reason=failure_reason,
            )

    def _finish_if_open(self, target: RunState, *, failure_reason: str | None = None) -> None:
        """Finish the run unless it has already ended, here or in another process
        (e.g. a cancel applied by the CLI): the stored state wins over this cached copy."""
        with self._harness.store.read() as tx:
            stored = tx.runs.get(id=self._run.id)
        self._run = stored or self._run  # runs are never deleted; keep the copy if so
        if self._run.state not in TERMINAL_RUN_STATES:
            self._transition(target, failure_reason=failure_reason)
