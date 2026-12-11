"""`agent-harness`: the local command line (H-19, spec FR-13).

    agent-harness init                       write a starter harness.yaml
    agent-harness config validate
    agent-harness agents list | inspect NAME
    agent-harness runs list | inspect ID | cancel ID
    agent-harness actions list RUN
    agent-harness approvals list | inspect ID | approve ID | reject ID

IDs can be shortened to any unique prefix (lists show the first 8 characters).

The CLI never calls into an agent's process (ADR-01): it opens the same database through the
project config and writes command records. The approver is the OS user running the command;
the agent's process applies the decision, and it counts only if that name is in the agent's
`approvers` (ADR-06). `--wait` is how long to wait for that outcome.

Plain (unredacted) arguments are shown only by `approvals inspect` and the approve/reject
confirmation, so an approver sees exactly what they approve (ADR-05).
"""

import getpass
import json
import os
import re
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, NoReturn, Protocol

import typer

from agentic_harness_core.core.approvals import Decision
from agentic_harness_core.core.config import PRINCIPAL_PATTERN, ConfigError, load_layered_config
from agentic_harness_core.core.enums import (
    ActorKind,
    ApprovalStatus,
    Channel,
    CommandStatus,
    RunState,
)
from agentic_harness_core.core.errors import HarnessError
from agentic_harness_core.core.harness import Harness
from agentic_harness_core.core.models import Approval, Principal, Run

__all__ = ["app", "main"]

_PRINCIPAL = re.compile(PRINCIPAL_PATTERN)

app = typer.Typer(
    name="agent-harness",
    help="Inspect agent runs, approve or reject actions, and cancel runs.",
    no_args_is_help=True,
    add_completion=False,
)
config_app = typer.Typer(help="Check the project config.", no_args_is_help=True)
agents_app = typer.Typer(help="Registered agents.", no_args_is_help=True)
runs_app = typer.Typer(help="Agent runs.", no_args_is_help=True)
actions_app = typer.Typer(help="Actions requested in a run.", no_args_is_help=True)
approvals_app = typer.Typer(help="Approval requests.", no_args_is_help=True)
for sub, name in (
    (config_app, "config"),
    (agents_app, "agents"),
    (runs_app, "runs"),
    (actions_app, "actions"),
    (approvals_app, "approvals"),
):
    app.add_typer(sub, name=name)

ConfigOption = Annotated[
    Path,
    typer.Option("--config", "-c", envvar="AGENT_HARNESS_CONFIG", help="The project config file."),
]
WaitOption = Annotated[
    float, typer.Option("--wait", min=0, help="Seconds to wait for the agent to apply it.")
]
YesOption = Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation.")]


def main() -> None:
    app()


# --- plumbing ---------------------------------------------------------------------------


class _Identified(Protocol):
    @property
    def id(self) -> str: ...


def _fail(message: str, code: int = 1) -> NoReturn:
    typer.echo(message, err=True)
    raise typer.Exit(code)


@app.callback()
def _root(ctx: typer.Context, config: ConfigOption = Path("harness.yaml")) -> None:
    ctx.obj = config


def _config_path(ctx: typer.Context) -> Path:
    path: Path = ctx.find_root().obj
    return path


@contextmanager
def _open(ctx: typer.Context) -> Iterator[Harness]:
    try:
        harness = Harness.from_config(_config_path(ctx))
    except ConfigError as exc:
        _fail(str(exc), 2)
    try:
        yield harness
    except HarnessError as exc:
        _fail(str(exc))
    finally:
        harness.close()


def _one[T: _Identified](kind: str, items: Sequence[T], prefix: str) -> T:
    matches = [item for item in items if item.id.startswith(prefix)]
    if not matches:
        _fail(f"no {kind} matches {prefix!r}")
    if len(matches) > 1:
        _fail(f"{prefix!r} matches several {kind}s; give more characters")
    return matches[0]


def _short(identifier: str) -> str:
    return identifier[:8]


def _when(moment: datetime | None) -> str:
    return "-" if moment is None else moment.strftime("%Y-%m-%d %H:%M:%S")


def _state(value: object) -> str:
    return str(value).lower()


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def _table(rows: list[list[str]], header: list[str]) -> None:
    if not rows:
        typer.echo("(none)")
        return
    widths = [max(len(row[i]) for row in [header, *rows]) for i in range(len(header))]
    for row in [header, *rows]:
        typer.echo(
            "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        )


def _os_account() -> str:
    """The OS account running this process (ADR-06), from the operating system itself.

    Not `getpass.getuser()` on POSIX: it reads LOGNAME, USER, LNAME and USERNAME first, so any
    process could act as an approver by setting a variable (`USER=alice agent-harness ...`).
    Windows has no `pwd` module, so there it is still `getpass.getuser()`."""
    try:
        import pwd
    except ImportError:  # pragma: no cover - Windows
        return getpass.getuser()
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:  # a uid with no account name (some containers): refuse, never guess
        _fail(f"OS user id {os.getuid()} has no account name, so it cannot be an approver")


def _principal() -> str:
    """Who is running this command: the OS account (ADR-06)."""
    principal = _os_account()
    if not _PRINCIPAL.fullmatch(principal):
        _fail(f"invalid principal name {principal!r}")
    return principal


# --- init, config -----------------------------------------------------------------

_TEMPLATE = """\
# Agent Harness project config. Checked at startup: unknown keys are refused, and the
# required security controls can't be switched off. Never put secrets here.
project:
  name: {name}
  environment: development
harness:
  storage: {{ backend: sqlite, path: .harness/data.db }}   # relative to this file
  execution: {{ max_duration_seconds: 300, max_action_calls: 30 }}
  security: {{ default_action: deny, require_policy: true, approval_timeout_seconds: 300 }}
  observability: {{ enabled: true, redact_secrets: true }}
agents: []
  # - {{ name: my-agent, runtime: python }}
approvers: []
  # - your-os-user-name     # who may approve, by name
"""


@app.command()
def init(ctx: typer.Context) -> None:
    """Write a starter harness.yaml (never overwrites one)."""
    path = _config_path(ctx)
    if path.exists():
        _fail(f"{path} already exists")
    name = re.sub(r"[^A-Za-z0-9._-]", "-", Path.cwd().name) or "my-project"
    path.write_text(_TEMPLATE.format(name=name))
    typer.echo(
        f"wrote {path}: add your agents and approvers, then run `agent-harness config validate`"
    )


@config_app.command("validate")
def config_validate(ctx: typer.Context) -> None:
    """Check the config file and its managed and local layers (ADR-09); exit 2 with every
    problem listed if they are invalid."""
    path = _config_path(ctx)
    try:
        layered = load_layered_config(path)
    except ConfigError as exc:
        _fail(str(exc), 2)
    config = layered.config
    typer.echo(
        f"{path} is valid: project {config.project.name}, {len(config.agents)} agent(s), "
        f"{len(config.approvers)} approver(s)"
    )
    if len(layered.files) > 1:
        typer.echo("layers: " + ", ".join(str(file) for file in layered.files))
    for warning in layered.warnings:
        typer.echo(f"warning: {warning}")


# --- agents, runs, actions ----------------------------------------------------------------


@agents_app.command("list")
def agents_list(ctx: typer.Context) -> None:
    """List registered agents."""
    with _open(ctx) as harness, harness.store.read() as tx:
        agents = tx.agents.find(order_by="name")
    _table(
        [[a.name, a.runtime, "enabled" if a.enabled else "disabled", a.description]
         for a in agents],
        ["NAME", "RUNTIME", "STATUS", "DESCRIPTION"],
    )  # fmt: skip


@agents_app.command("inspect")
def agents_inspect(ctx: typer.Context, name: str) -> None:
    """Show one agent."""
    with _open(ctx) as harness:
        agent = harness.get_agent(name)
    if agent is None:
        _fail(f"unknown agent {name!r}")
    for label, value in (
        ("name", agent.name),
        ("id", agent.id),
        ("runtime", agent.runtime),
        ("status", "enabled" if agent.enabled else "disabled"),
        ("description", agent.description or "-"),
        ("registered", _when(agent.created_at)),
    ):
        typer.echo(f"{label:12} {value}")


def _runs(harness: Harness) -> list[Run]:
    with harness.store.read() as tx:
        return tx.runs.find(order_by="-created_at")


def _agent_names(harness: Harness) -> dict[str, str]:
    with harness.store.read() as tx:
        return {agent.id: agent.name for agent in tx.agents.find()}


@runs_app.command("list")
def runs_list(
    ctx: typer.Context,
    state: Annotated[str | None, typer.Option(help="Only runs in this state.")] = None,
    agent: Annotated[str | None, typer.Option(help="Only this agent's runs.")] = None,
    limit: Annotated[int, typer.Option(min=1)] = 20,
) -> None:
    """List recent runs, newest first."""
    wanted = None
    if state is not None:
        try:
            wanted = RunState(state.upper())
        except ValueError:
            _fail(f"unknown state {state!r}; one of: {', '.join(_state(s) for s in RunState)}")
    with _open(ctx) as harness:
        names = _agent_names(harness)
        runs = [
            run
            for run in _runs(harness)
            if (wanted is None or run.state is wanted)
            and (agent is None or names.get(run.agent_id) == agent)
        ][:limit]
    _table(
        [[_short(r.id), names.get(r.agent_id, "?"), _state(r.state), _when(r.created_at),
          _when(r.ended_at)] for r in runs],
        ["RUN", "AGENT", "STATE", "CREATED", "ENDED"],
    )  # fmt: skip


@runs_app.command("inspect")
def runs_inspect(ctx: typer.Context, run_id: str) -> None:
    """Show a run: its state, budget and events."""
    with _open(ctx) as harness:
        run = _one("run", _runs(harness), run_id)
        names = _agent_names(harness)
        with harness.store.read() as tx:
            budget = tx.budgets.get(run_id=run.id)
            events = tx.events.list_for_run(run.id)
    typer.echo(f"run          {run.id}")
    typer.echo(f"agent        {names.get(run.agent_id, '?')}")
    typer.echo(f"state        {_state(run.state)}")
    typer.echo(f"created      {_when(run.created_at)}")
    typer.echo(f"config       {run.config_hash[:12] if run.config_hash else '-'}  (config_hash)")
    typer.echo(f"ended        {_when(run.ended_at)}")
    if run.failure_reason:
        typer.echo(f"reason       {run.failure_reason}")
    if run.claimed_result is not None:
        typer.echo(f"claimed      {_json(run.claimed_result)}")
    assert budget is not None  # every run gets one (H-11)  # noqa: S101
    typer.echo(
        f"budget       calls {budget.action_calls}/{budget.max_action_calls or '-'}, "
        f"executions {budget.executions}/{budget.max_executions or '-'}, "
        f"deadline {budget.max_duration_seconds or '-'}s"
    )
    typer.echo("")
    _table(
        [[str(e.seq), _when(e.timestamp), e.type.value, f"{e.actor.kind}:{e.actor.id}"]
         for e in events],
        ["SEQ", "TIME", "EVENT", "BY"],
    )  # fmt: skip


@runs_app.command("cancel")
def runs_cancel(ctx: typer.Context, run_id: str) -> None:
    """Cancel a run: its next governed action is refused (ADR-01)."""
    principal = Principal(kind=ActorKind.HUMAN, id=_principal(), channel=Channel.CLI)
    with _open(ctx) as harness:
        run = _one("run", _runs(harness), run_id)
        command = harness.commands.cancel(run.id, principal)
    if command.status is not CommandStatus.APPLIED:
        _fail(command.rejection_reason or "not applied")
    typer.echo(f"run {_short(run.id)} cancelled")


def _labelled(action: str, repeat: int) -> str:
    """The action's name, marked when the call is an intentional repeat (H-36)."""
    return action if repeat == 1 else f"{action} (repeat {repeat})"


@actions_app.command("list")
def actions_list(ctx: typer.Context, run_id: str) -> None:
    """List a run's actions (arguments redacted). STATUS is ADR-04's: verified, executed,
    failed, unknown, waiting, blocked or cancelled."""
    with _open(ctx) as harness:
        run = _one("run", _runs(harness), run_id)
        with harness.store.read() as tx:
            executions = tx.action_executions.find(where={"run_id": run.id}, order_by="created_at")
        statuses = {e.id: harness.display_status(e.id).value for e in executions}
    _table(
        [[_short(e.id), str(e.step_seq), _labelled(e.action_name, e.repeat), statuses[e.id],
          _state(e.state),
          _json(e.redacted_arguments), e.failure_message or ""] for e in executions],
        ["ID", "STEP", "ACTION", "STATUS", "STATE", "ARGUMENTS", "REASON"],
    )  # fmt: skip


@actions_app.command("resolve")
def actions_resolve(
    ctx: typer.Context,
    execution_id: str,
    happened: Annotated[
        bool | None,
        typer.Option("--happened/--did-not-happen", help="What you found in the real system."),
    ] = None,
    reason: Annotated[str, typer.Option("--reason", help="What you checked.")] = "",
    yes: YesOption = False,
) -> None:
    """Record what happened to an action whose outcome is unknown, after checking the real
    system. Settles it (succeeded or failed) and lifts any hold it puts on new calls.
    Approvers only."""
    if happened is None:
        _fail("say what you found: --happened or --did-not-happen")
    if not reason.strip():
        _fail("--reason is required: what you checked")
    principal = _principal()
    with _open(ctx) as harness:
        with harness.store.read() as tx:
            executions = tx.action_executions.find(order_by="created_at")
        execution = _one("action", executions, execution_id)
        if not yes:
            typer.echo(f"action     {_labelled(execution.action_name, execution.repeat)}")
            typer.echo(f"arguments  {_json(execution.redacted_arguments)}")
            typer.echo(f"state      {_state(execution.state)}")
            found = "happened" if happened else "did NOT happen"
            if not typer.confirm(f"record that it {found}, as {principal}?"):
                _fail("nothing was recorded")
        command = harness.resolve(execution.id, happened=happened, by=principal, reason=reason,
                                  channel=Channel.CLI)  # fmt: skip
    if command.status is not CommandStatus.APPLIED:
        _fail(command.rejection_reason or "not applied")
    state = "succeeded" if happened else "failed"
    typer.echo(f"{execution.action_name} resolved by {principal}: {state}")


# --- approvals ------------------------------------------------------------------------------


def _approvals(harness: Harness) -> list[Approval]:
    with harness.store.read() as tx:
        return tx.approvals.find(order_by="expires_at")


@approvals_app.command("list")
def approvals_list(
    ctx: typer.Context,
    all_: Annotated[bool, typer.Option("--all", help="Include decided and expired ones.")] = False,
) -> None:
    """List approval requests waiting for a decision (arguments redacted)."""
    with _open(ctx) as harness:
        approvals = [a for a in _approvals(harness) if all_ or a.status is ApprovalStatus.PENDING]
        with harness.store.read() as tx:
            executions = {
                a.id: execution
                for a in approvals
                if (execution := tx.action_executions.get(id=a.action_execution_id))
            }
    arguments = {i: e.redacted_arguments for i, e in executions.items()}
    repeats = {i: e.repeat for i, e in executions.items()}
    _table(
        [[_short(a.id), _labelled(a.action_name, repeats.get(a.id, 1)), _state(a.status),
          _json(arguments.get(a.id, {})),
          _when(a.expires_at)] for a in approvals],
        ["APPROVAL", "ACTION", "STATUS", "ARGUMENTS", "EXPIRES"],
    )  # fmt: skip


def _show(harness: Harness, approval: Approval) -> None:
    typer.echo(f"approval     {approval.id}")
    typer.echo(f"action       {approval.action_name}")
    with harness.store.read() as tx:
        execution = tx.action_executions.get(id=approval.action_execution_id)
    if execution is not None and execution.repeat > 1:
        typer.echo(f"repeat       {execution.repeat} (the same call again, on purpose)")
    typer.echo(f"arguments    {_json(harness.approvals.arguments(approval.id))}")
    typer.echo(f"reason       {approval.context.get('reason', '-')}")
    typer.echo(f"run          {approval.run_id}")
    typer.echo(f"status       {_state(approval.status)}")
    typer.echo(f"requested    {_when(approval.requested_at)}")
    typer.echo(f"expires      {_when(approval.expires_at)}")
    if approval.decided_by is not None:
        typer.echo(f"decided by   {approval.decided_by.id} at {_when(approval.decided_at)}")


@approvals_app.command("inspect")
def approvals_inspect(ctx: typer.Context, approval_id: str) -> None:
    """Show one approval request, with its plain arguments."""
    with _open(ctx) as harness:
        _show(harness, _one("approval", _approvals(harness), approval_id))


def _decide(
    ctx: typer.Context, approval_id: str, decision: Decision, wait: float, yes: bool
) -> None:
    principal = _principal()
    with _open(ctx) as harness:
        approval = _one("approval", _approvals(harness), approval_id)
        if approval.status is not ApprovalStatus.PENDING:
            _fail(f"approval is already {approval.status}")
        if not yes:
            _show(harness, approval)
            if not typer.confirm(f"{decision} this as {principal}?"):
                _fail("nothing was decided")
        command = harness.commands.decide(approval.id, decision, principal, apply=False)
        deadline = time.monotonic() + wait
        while command.status is CommandStatus.PENDING and time.monotonic() < deadline:
            time.sleep(0.05)
            command = harness.commands.get(command.id) or command
    if command.status is CommandStatus.PENDING:
        typer.echo("sent: the agent applies it when it next checks (is the agent running?)")
        return
    if command.status is not CommandStatus.APPLIED:
        _fail(command.rejection_reason or "not applied")
    verb = "approved" if decision == "approve" else "rejected"
    typer.echo(f"{approval.action_name} {verb} by {principal}")


@approvals_app.command("approve")
def approvals_approve(
    ctx: typer.Context, approval_id: str, wait: WaitOption = 10, yes: YesOption = False
) -> None:
    """Approve a request. The agent's process applies it."""
    _decide(ctx, approval_id, "approve", wait, yes)


@approvals_app.command("reject")
def approvals_reject(
    ctx: typer.Context, approval_id: str, wait: WaitOption = 10, yes: YesOption = False
) -> None:
    """Reject a request. The agent's process applies it."""
    _decide(ctx, approval_id, "reject", wait, yes)
