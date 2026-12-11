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
import hashlib
import json
import logging
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Self

from agentic_harness_core.core.actions import ActionFunction, ActionRegistry
from agentic_harness_core.core.approvals import ApprovalManager
from agentic_harness_core.core.commands import Commands
from agentic_harness_core.core.config import (
    ExecutionConfig,
    HarnessConfig,
    load_layered_config,
    storage_path,
)
from agentic_harness_core.core.enums import ActorKind, DisplayStatus, EventType, RunState
from agentic_harness_core.core.errors import (
    AgentDisabledError,
    AgentNotFoundError,
    HarnessError,
    PolicyConfigurationError,
)
from agentic_harness_core.core.events import record_event
from agentic_harness_core.core.gateway import ActionGateway, GatewayResult
from agentic_harness_core.core.models import (
    HARNESS_ACTOR,
    ActionExecution,
    Agent,
    Budget,
    JsonObject,
    Policy,
    Principal,
    Run,
    Verification,
)
from agentic_harness_core.core.policy import PolicyCheck, PolicyEngine, PolicyEvaluator
from agentic_harness_core.core.reconciliation import Reconciled, Reconciler, Reconciliations
from agentic_harness_core.core.redaction import (
    SecretFilter,
    SecretValues,
    scrub_object,
    scrub_text,
)
from agentic_harness_core.core.runs import TERMINAL_RUN_STATES, transition_run
from agentic_harness_core.core.status import display_status
from agentic_harness_core.core.storage import Store
from agentic_harness_core.core.verification import Verifier, Verifiers

if TYPE_CHECKING:  # the connector imports mcp; core never does at runtime
    from agentic_harness_core.connectors.mcp_server import McpServer

__all__ = ["HARNESS_ACTOR", "Harness", "RunContext"]

_log = logging.getLogger(__name__)


class Harness:
    """Execution-control layer for one project's agents, backed by a `Store`."""

    def __init__(
        self,
        store: Store,
        *,
        policy: PolicyEvaluator | None = None,
        approval_timeout_seconds: float = 300,
    ) -> None:
        """`policy` decides every action call. By default it is a `PolicyEngine` configured
        with `add_policy`; until a policy covers an action, calls to it are denied."""
        self.store = store
        self.config: HarnessConfig | None = None
        """The loaded config, with every layer applied, when built with `from_config` (H-06,
        ADR-09)."""
        self.config_layers: tuple[Path, ...] = ()
        """The config files that were read, in layer order (ADR-09)."""
        self.config_warnings: tuple[str, ...] = ()
        """Warnings found while loading the config, e.g. a writable managed file (ADR-09)."""
        self.run_defaults = ExecutionConfig()
        """Limits applied to runs that don't set their own (from the config file)."""
        self.actions = ActionRegistry(store)
        self.policy: PolicyEvaluator = policy or PolicyEngine()
        self.secrets = SecretValues()
        """Secret argument values seen by this harness: scrubbed from results, reasons, claims
        and (with `redact_logs`) log records."""
        self.log_filter = SecretFilter(self.secrets)
        self.approvals = ApprovalManager(store, timeout_seconds=approval_timeout_seconds)
        """Approval requests: list, inspect, decide, expire, verify (H-13)."""
        self.commands = Commands(store, self.approvals)
        """Command records from the CLI or API: cancel, approve, reject (H-18, ADR-01)."""
        self.reconciliations = Reconciliations(store, self.actions, self.secrets)
        """Reconcilers by action, for unknown outcomes (H-16)."""
        self.verifiers = Verifiers(store, self.actions, self.secrets)
        """Verifiers by action, and verification records (H-17)."""
        self.gateway = ActionGateway(
            store, self.actions, self.policy, self.secrets, self.approvals, self.commands,
            self.reconciliations, self.verifiers,
        )  # fmt: skip

    @classmethod
    def sqlite(
        cls,
        path: str | Path,
        *,
        policy: PolicyEvaluator | None = None,
        approval_timeout_seconds: float = 300,
    ) -> Self:
        """A harness backed by the SQLite database at `path` (created if missing)."""
        from agentic_harness_core.core.storage.sqlite import SqliteStore

        return cls(
            SqliteStore(path), policy=policy, approval_timeout_seconds=approval_timeout_seconds
        )

    @classmethod
    def from_config(
        cls,
        path: str | Path,
        *,
        policy: PolicyEvaluator | None = None,
        managed_path: Path | None = None,
    ) -> Self:
        """A harness built from a validated config file (H-06): its database, approval
        timeout, default run limits, agents and approvers, with the managed and local layers
        applied (ADR-09). `managed_path` is for tests only. Raises `ConfigError`."""
        layered = load_layered_config(path, managed_path=managed_path)
        config = layered.config
        db = storage_path(config, path)
        db.parent.mkdir(parents=True, exist_ok=True)
        harness = cls.sqlite(
            db,
            policy=policy,
            approval_timeout_seconds=config.harness.security.approval_timeout_seconds,
        )
        harness.config = config
        harness.config_layers = layered.files
        harness.gateway.deny_actions = tuple(config.deny_actions)
        harness.config_warnings = layered.warnings
        for warning in layered.warnings:
            _log.warning("%s", warning)
        harness.run_defaults = config.harness.execution
        for agent in config.agents:
            harness.register_agent(name=agent.name, description=agent.description,
                                   runtime=agent.runtime, enabled=agent.enabled)  # fmt: skip
        for approver in config.approvers:
            harness.add_approver(approver)
        return harness

    def verifier(self, action: str) -> Callable[[Verifier], Verifier]:
        """Decorator registering the verifier of `action` (see `core.verification`)."""

        def decorator(function: Verifier) -> Verifier:
            self.verifiers.register(action, function)
            return function

        return decorator

    async def verify(self, execution_id: str) -> Verification | None:
        """Check a succeeded action against the system of record again (None: no verifier)."""
        return await self.verifiers.verify(execution_id)

    def verifications(self, execution_id: str) -> list[Verification]:
        """Every check of an action, oldest first; the latest counts."""
        return self.verifiers.records(execution_id)

    def display_status(self, execution_id: str) -> DisplayStatus:
        """What people see for an action (ADR-04): verified, executed, failed, unknown..."""
        with self.store.read() as tx:
            execution = tx.action_executions.get(id=execution_id)
        if execution is None:
            raise HarnessError(f"unknown action execution {execution_id!r}")
        latest = self.verifiers.latest(execution_id)
        return display_status(execution.state, latest.status if latest else None)

    def reconciler(self, action: str) -> Callable[[Reconciler], Reconciler]:
        """Decorator registering the reconciler of `action` (see `core.reconciliation`)."""

        def decorator(function: Reconciler) -> Reconciler:
            self.reconciliations.register(action, function)
            return function

        return decorator

    async def reconcile(self, execution_id: str, *, by: Principal | None = None) -> Reconciled:
        """Ask the action's reconciler what happened to an unknown outcome, and record it."""
        return await self.reconciliations.reconcile(execution_id, by=by)

    async def reconcile_all(self, *, agent: str | None = None) -> list[Reconciled]:
        """Reconcile every open unknown outcome that has a reconciler (of `agent`'s runs, if
        given). At startup: `harness.recover(agent=...)`, then `reconcile_all(agent=...)`."""
        return await self.reconciliations.reconcile_all(agent=agent)

    def recover(self, *, agent: str | None = None) -> list[ActionExecution]:
        """After a crash: mark actions left EXECUTING (of `agent`'s runs, if given) as
        REQUIRES_RECONCILIATION, and their runs RECOVERY_REQUIRED (ADR-08). They are never
        resent. Approvals a stopped call was waiting for are expired, their runs FAILED,
        and decisions sent for them afterwards rejected: nothing runs them after a restart.

        Call it at startup, when no other process is running the same agent: an action
        running in another live process looks the same as an interrupted one."""
        return self.gateway.recover(agent=agent)

    def add_approver(self, principal_id: str) -> None:
        """Allow `principal_id` (a person, by name) to decide approvals (ADR-06)."""
        self.approvals.add_approver(principal_id)

    def close(self) -> None:
        self.store.close()

    def redact_logs(self, *handlers: logging.Handler) -> None:
        """Hide secret values in log output: add this harness's filter to `handlers`, or to
        every handler on the root logger if none are given. Call it after logging is set up;
        adding it twice is harmless."""
        for handler in handlers or tuple(logging.getLogger().handlers):
            handler.addFilter(self.log_filter)

    # --- policies ------------------------------------------------------------------

    def add_policy(self, policy: Policy, *, check: PolicyCheck | None = None) -> None:
        """Configure a policy on the default `PolicyEngine` and record it in the store.

        A stored policy with the same name and version must be identical: change the version
        when the rules change, so recorded decisions and approvals stay traceable. A `check`
        function isn't stored; bump the version when you change it too.
        """
        engine = self.policy
        if not isinstance(engine, PolicyEngine):
            raise HarnessError("add_policy needs the default PolicyEngine, not a custom evaluator")
        if policy.name in engine:
            raise PolicyConfigurationError(f"policy {policy.name!r} is already configured")
        with self.store.transaction() as tx:
            stored = tx.policies.get(name=policy.name, version=policy.version)
            if stored is None:
                tx.policies.insert(policy)
            elif stored != policy:
                raise PolicyConfigurationError(
                    f"policy {policy.name!r} v{policy.version} changed: bump its version"
                )
        engine.add(policy, check=check)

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

    # --- connectors ------------------------------------------------------------------

    def mcp_server(self, agent: str, *, name: str | None = None) -> "McpServer":
        """An MCP server exposing the registered actions as tools, as the named agent (H-23):
        `harness.mcp_server(agent="claude-code").run()` serves stdio. One MCP session is one
        run. Needs the `mcp` extra; core itself never imports `mcp`."""
        try:
            from agentic_harness_core.connectors.mcp_server import McpServer
        except ImportError as exc:
            raise ImportError(
                'the MCP server needs the mcp extra: pip install "agentic-harness-core[mcp]"'
            ) from exc
        return McpServer(self, agent=agent, name=name)

    # --- runs ------------------------------------------------------------------------

    def config_hash(self) -> str:
        """SHA-256 (hex) of the configuration a run uses now (ADR-09): the merged settings, and
        each policy's name and version when the policies are a `PolicyEngine` (a custom
        evaluator's internals are not visible). Policy code is not covered: bump a policy's
        `version` when you change it."""
        policies = self.policy.versions() if isinstance(self.policy, PolicyEngine) else None
        material = {
            "settings": self.config.model_dump(mode="json") if self.config is not None else None,
            "policies": policies,
        }
        return hashlib.sha256(
            json.dumps(material, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    def create_run(
        self,
        agent: str,
        *,
        max_action_calls: int | None = None,
        max_executions: int | None = None,
        max_duration_seconds: float | None = None,
    ) -> Run:
        """Create a run in CREATED for the named agent, recording `run.created`.

        The limits (H-11) are enforced at the gateway; None means the config file's default
        (`run_defaults`), and unlimited if it sets none. Consumption is
        counted either way, in the run's `Budget`."""
        with self.store.transaction() as tx:
            found = tx.agents.find(where={"name": agent})
            if not found:
                raise AgentNotFoundError(agent)
            if not found[0].enabled:
                raise AgentDisabledError(agent)
            run = Run(agent_id=found[0].id, config_hash=self.config_hash())
            tx.runs.insert(run)
            defaults = self.run_defaults
            tx.budgets.insert(
                Budget(
                    run_id=run.id,
                    max_action_calls=_or(max_action_calls, defaults.max_action_calls),
                    max_executions=_or(max_executions, defaults.max_executions),
                    max_duration_seconds=_or(max_duration_seconds, defaults.max_duration_seconds),
                )
            )
            record_event(tx, type=EventType.RUN_CREATED, run=run, actor=HARNESS_ACTOR)
        return run

    @asynccontextmanager
    async def run(
        self,
        *,
        agent: str,
        max_action_calls: int | None = None,
        max_executions: int | None = None,
        max_duration_seconds: float | None = None,
    ) -> AsyncIterator["RunContext"]:
        """Create and start a run; finish it when the block exits (see module docstring).
        The limits are those of `create_run`."""
        run = self.create_run(
            agent,
            max_action_calls=max_action_calls,
            max_executions=max_executions,
            max_duration_seconds=max_duration_seconds,
        )
        ctx = RunContext(self, run, agent_name=agent)
        ctx._transition(
            RunState.RUNNING,
            payload={
                "config_hash": run.config_hash,
                "config_layers": [str(path) for path in self.config_layers],
                "config_warnings": list(self.config_warnings),
            },
        )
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
        self,
        action: str,
        arguments: Mapping[str, object] | None = None,
        *,
        idempotency_key: str | None = None,
        repeat: int = 1,
    ) -> GatewayResult:
        """Request a registered action through the Action Gateway: the only way to execute one.

        `idempotency_key` is the application's (never the agent's): a repeat with the same key
        returns the stored result instead of running again (ADR-08). Without one, the gateway
        derives a fresh key per call. `repeat=2`, `3`, ... does the same call again on purpose
        (key `<idempotency_key>#N`): a new execution, with the full rules and a new approval."""
        return await self._harness.gateway.call(
            self._run.id, action, arguments or {}, agent=self._agent,
            idempotency_key=idempotency_key, repeat=repeat,
        )  # fmt: skip

    def complete(self, *, claimed_result: JsonObject | None = None) -> None:
        """Finish the run. `claimed_result` is the agent's own account: stored as a claim,
        never as evidence (ADR-04). If the run has already ended (its deadline passed, or it
        was cancelled from elsewhere), this does nothing: the stored end state wins."""
        if self._refresh_ended():
            return
        self._transition(RunState.COMPLETED, actor=self._agent, claimed_result=claimed_result)

    def fail(self, reason: str) -> None:
        """Finish the run as FAILED, unless it has already ended (see `complete`)."""
        if self._refresh_ended():
            return
        self._transition(RunState.FAILED, failure_reason=reason)

    def _transition(
        self,
        target: RunState,
        *,
        actor: Principal = HARNESS_ACTOR,
        claimed_result: JsonObject | None = None,
        failure_reason: str | None = None,
        payload: JsonObject | None = None,
    ) -> None:
        secrets = self._harness.secrets
        if claimed_result is not None:
            claimed_result = scrub_object(claimed_result, secrets)
        if failure_reason is not None:
            failure_reason = scrub_text(failure_reason, secrets)
        with self._harness.store.transaction() as tx:
            self._run = transition_run(
                tx,
                self._run,
                target,
                actor=actor,
                claimed_result=claimed_result,
                failure_reason=failure_reason,
                payload=payload,
            )

    def _finish_if_open(self, target: RunState, *, failure_reason: str | None = None) -> None:
        """Finish the run unless it has already ended, here or in another process
        (e.g. a cancel applied by the CLI): the stored state wins over this cached copy."""
        if not self._refresh_ended():
            self._transition(target, failure_reason=failure_reason)

    def _refresh_ended(self) -> bool:
        """Reload the run; True if it has already ended."""
        with self._harness.store.read() as tx:
            stored = tx.runs.get(id=self._run.id)
        self._run = stored or self._run  # runs are never deleted; keep the copy if so
        return self._run.state in TERMINAL_RUN_STATES


def _or[T](value: T | None, default: T | None) -> T | None:
    return default if value is None else value
