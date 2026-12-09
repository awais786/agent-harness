"""`agent-harness`: the local command line (H-19, spec FR-13).

    agent-harness init                       write a starter harness.yaml
    agent-harness config validate
    agent-harness keys init [--principal P]  create an approver key pair (ADR-06)
    agent-harness agents list | inspect NAME
    agent-harness runs list | inspect ID | cancel ID
    agent-harness actions list RUN
    agent-harness approvals list | inspect ID | approve ID | reject ID
    agent-harness reconcile ACTION           ask the agent to settle an unknown outcome

IDs can be shortened to any unique prefix (lists show the first 8 characters).

The CLI never calls into an agent's process (ADR-01): it opens the same database through the
project config and writes command records. Approvals are signed with the approver's private
key, kept outside the harness data folder in `$AGENT_HARNESS_KEY_DIR` (default
`~/.config/agent-harness/keys`), readable only by its owner. The harness itself holds only
public keys, from `approvers` in the config (ADR-06). The approver is
`$AGENT_HARNESS_PRINCIPAL`, or the OS user name, or `--as`.

Plain (unredacted) arguments are shown only by `approvals inspect` and the approve/reject
confirmation, so an approver sees exactly what they approve (ADR-05).
"""

import getpass
import json
import os
import re
import stat
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, NoReturn, Protocol

import typer
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from agentic_harness_core.core.approvals import (
    Decision,
    load_private_key,
    new_private_key,
    private_key_text,
    public_key_text,
    sign_decision,
)
from agentic_harness_core.core.config import (
    PUBLIC_KEY_PREFIX,
    ConfigError,
    load_config,
    storage_path,
)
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
from agentic_harness_core.core.reconciliation import UNKNOWN_STATES

__all__ = ["app", "main"]

PRIVATE_KEY_PREFIX = "ed25519-private:"
_PRINCIPAL = re.compile(r"^[A-Za-z0-9._@-]{1,128}$")

app = typer.Typer(
    name="agent-harness",
    help="Inspect agent runs, approve or reject actions, and cancel runs.",
    no_args_is_help=True,
    add_completion=False,
)
config_app = typer.Typer(help="Check the project config.", no_args_is_help=True)
keys_app = typer.Typer(help="Approver keys (ADR-06).", no_args_is_help=True)
agents_app = typer.Typer(help="Registered agents.", no_args_is_help=True)
runs_app = typer.Typer(help="Agent runs.", no_args_is_help=True)
actions_app = typer.Typer(help="Actions requested in a run.", no_args_is_help=True)
approvals_app = typer.Typer(help="Approval requests.", no_args_is_help=True)
for sub, name in (
    (config_app, "config"),
    (keys_app, "keys"),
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
AsOption = Annotated[
    str | None,
    typer.Option("--as", help="Approver principal (default: $AGENT_HARNESS_PRINCIPAL or you)."),
]
KeyOption = Annotated[
    Path | None, typer.Option("--key", help="Private key file (default: from the key folder).")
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


def _principal(name: str | None) -> str:
    principal = name or os.environ.get("AGENT_HARNESS_PRINCIPAL") or getpass.getuser()
    if not _PRINCIPAL.fullmatch(principal):
        _fail(f"invalid principal name {principal!r}")
    return principal


def _key_dir() -> Path:
    folder = os.environ.get("AGENT_HARNESS_KEY_DIR") or "~/.config/agent-harness/keys"
    return Path(folder).expanduser()


# --- init, config, keys -----------------------------------------------------------------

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
  # Run `agent-harness keys init` and paste the line it prints here (public keys only).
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
    """Check the config file; exit 2 with every problem listed if it is invalid."""
    path = _config_path(ctx)
    try:
        config = load_config(path)
    except ConfigError as exc:
        _fail(str(exc), 2)
    typer.echo(
        f"{path} is valid: project {config.project.name}, {len(config.agents)} agent(s), "
        f"{len(config.approvers)} approver(s)"
    )


@keys_app.command("init")
def keys_init(
    ctx: typer.Context,
    principal: Annotated[str | None, typer.Option(help="Who the key belongs to.")] = None,
) -> None:
    """Create your approver key pair. The private key stays in your key folder; put the
    printed public key in the project's `approvers`."""
    who = _principal(principal)
    folder = _key_dir().resolve()
    config_file = _config_path(ctx)
    if config_file.exists():
        try:
            data = storage_path(load_config(config_file), config_file).parent.resolve()
        except ConfigError as exc:
            _fail(str(exc), 2)
        if folder.is_relative_to(data):
            _fail(f"keep keys outside the harness data folder ({data}): set AGENT_HARNESS_KEY_DIR")
    path = folder / f"{who}.key"
    if path.exists():
        _fail(f"{path} already exists")
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder.chmod(0o700)
    key = new_private_key()
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as file:
        file.write(f"{PRIVATE_KEY_PREFIX}{private_key_text(key)}\n")
    typer.echo(f"private key: {path} (only you can read it; never share it)")
    typer.echo("add this to approvers in harness.yaml:")
    typer.echo(
        f'  - {{ principal_id: {who}, public_key: "{PUBLIC_KEY_PREFIX}{public_key_text(key)}" }}'
    )


def _load_key(who: str, key_file: Path | None) -> Ed25519PrivateKey:
    path = key_file or _key_dir() / f"{who}.key"
    if not path.exists():
        _fail(f"no private key for {who} ({path}): create one with `agent-harness keys init`")
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        _fail(f"{path} is readable by other users: run `chmod 600 {path}`")
    text = path.read_text().strip()
    try:
        if not text.startswith(PRIVATE_KEY_PREFIX):
            raise HarnessError("missing prefix")
        return load_private_key(text.removeprefix(PRIVATE_KEY_PREFIX))
    except HarnessError:
        _fail(f"{path} is not an agent-harness private key")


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
    principal = Principal(kind=ActorKind.HUMAN, id=_principal(None), channel=Channel.CLI)
    with _open(ctx) as harness:
        run = _one("run", _runs(harness), run_id)
        command = harness.commands.cancel(run.id, principal)
    if command.status is not CommandStatus.APPLIED:
        _fail(command.rejection_reason or "not applied")
    typer.echo(f"run {_short(run.id)} cancelled")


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
        [[_short(e.id), str(e.step_seq), e.action_name, statuses[e.id], _state(e.state),
          _json(e.redacted_arguments), e.failure_message or ""] for e in executions],
        ["ID", "STEP", "ACTION", "STATUS", "STATE", "ARGUMENTS", "REASON"],
    )  # fmt: skip


@app.command()
def reconcile(ctx: typer.Context, action_id: str) -> None:
    """Ask for an action with an unknown outcome to be reconciled. The agent's process (which
    holds the reconciler) applies it at its next governed call or at startup."""
    principal = Principal(kind=ActorKind.HUMAN, id=_principal(None), channel=Channel.CLI)
    with _open(ctx) as harness:
        with harness.store.read() as tx:
            executions = [
                e
                for state in UNKNOWN_STATES
                for e in tx.action_executions.find(where={"state": state})
            ]
        execution = _one("action with an unknown outcome", executions, action_id)
        harness.commands.reconcile(execution.id, principal)
    typer.echo(
        f"reconciliation of {execution.action_name} {_short(execution.id)} requested: the agent "
        "applies it at its next action or at startup (harness.reconcile_all)"
    )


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
            arguments = {
                a.id: execution.redacted_arguments
                for a in approvals
                if (execution := tx.action_executions.get(id=a.action_execution_id))
            }
    _table(
        [[_short(a.id), a.action_name, _state(a.status), _json(arguments.get(a.id, {})),
          _when(a.expires_at)] for a in approvals],
        ["APPROVAL", "ACTION", "STATUS", "ARGUMENTS", "EXPIRES"],
    )  # fmt: skip


def _show(harness: Harness, approval: Approval) -> None:
    typer.echo(f"approval     {approval.id}")
    typer.echo(f"action       {approval.action_name}")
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
    ctx: typer.Context,
    approval_id: str,
    decision: Decision,
    who: str | None,
    key_file: Path | None,
    yes: bool,
) -> None:
    principal = _principal(who)
    with _open(ctx) as harness:
        approval = _one("approval", _approvals(harness), approval_id)
        if not harness.approvals.knows(principal):
            _fail(f"{principal} is not an approver in {_config_path(ctx)}")
        key = _load_key(principal, key_file)
        if not yes:
            _show(harness, approval)
            if not typer.confirm(f"{decision} this as {principal}?"):
                _fail("nothing was decided")
        command = harness.commands.decide(sign_decision(key, approval, decision, principal))
    if command.status is not CommandStatus.APPLIED:
        _fail(command.rejection_reason or "not applied")
    verb = "approved" if decision == "approve" else "rejected"
    typer.echo(f"{approval.action_name} {verb} by {principal}")


@approvals_app.command("approve")
def approvals_approve(
    ctx: typer.Context,
    approval_id: str,
    as_: AsOption = None,
    key: KeyOption = None,
    yes: YesOption = False,
) -> None:
    """Approve a request, signed with your private key."""
    _decide(ctx, approval_id, "approve", as_, key, yes)


@approvals_app.command("reject")
def approvals_reject(
    ctx: typer.Context,
    approval_id: str,
    as_: AsOption = None,
    key: KeyOption = None,
    yes: YesOption = False,
) -> None:
    """Reject a request, signed with your private key."""
    _decide(ctx, approval_id, "reject", as_, key, yes)
