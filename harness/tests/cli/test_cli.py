"""The `agent-harness` CLI (H-19, spec FR-13, ADR-06).

Every command has a test. The approver is the OS user running the CLI. The CLI writes the
decision as a command record; the agent's process applies it through `Commands.decide`, the
same checks and compare-and-set as every other decision, against its own approver list.
"""

import asyncio
import importlib
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agentic_harness_core import Harness, OutcomeUnknownError
from agentic_harness_core.cli import app
from agentic_harness_core.core.actions import Secret
from agentic_harness_core.core.enums import ActionState, ApprovalStatus, CommandStatus, RunState
from agentic_harness_core.core.models import ArgumentLimit, Policy

runner = CliRunner()


# the module, not the `main` function that `agentic_harness_core.cli` exports under the same name
cli_main = importlib.import_module("agentic_harness_core.cli.main")
_REAL_OS_ACCOUNT = cli_main._os_account


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project folder; the CLI runs from it, as alice."""
    folder = tmp_path / "project"
    folder.mkdir()
    monkeypatch.delenv("AGENT_HARNESS_CONFIG", raising=False)
    monkeypatch.setattr(cli_main, "_os_account", lambda: "alice")
    monkeypatch.chdir(folder)
    return folder


def cli(*args: str) -> tuple[int, str]:
    result = runner.invoke(app, list(args))
    return result.exit_code, result.output


def configure(project: Path) -> Path:
    """Write harness.yaml with alice as the approver."""
    path = project / "harness.yaml"
    path.write_text("project: { name: demo }\nagents:\n  - { name: payer }\napprovers: [alice]\n")
    return path


def agent(config: Path) -> tuple[Harness, list[int]]:
    """The agent application, sharing the project's config and database."""
    harness = Harness.from_config(config)
    harness.gateway.wait_for_approval = False
    sent: list[int] = []

    @harness.action()
    async def transfer(amount: int, to: str, memo: Secret = "") -> dict[str, object]:
        """Send money."""
        sent.append(amount)
        return {"sent": amount}

    harness.add_policy(
        Policy(
            name="payments", action="transfer", limits=(ArgumentLimit(argument="amount", max=100),)
        )
    )
    return harness, sent


@contextmanager
def agent_process(config: Path) -> Iterator[None]:
    """The waiting agent's gateway in another thread: applies pending commands."""
    stop = threading.Event()

    def loop() -> None:
        harness = Harness.from_config(config)
        while not stop.is_set():
            harness.commands.apply_pending()
            stop.wait(0.01)
        harness.close()

    thread = threading.Thread(target=loop)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


def request_approval(harness: Harness) -> tuple[str, str]:
    """A run that asked to send 500: returns (run id, approval id)."""

    async def main() -> tuple[str, str]:
        async with harness.run(agent="payer") as run:
            result = await run.call("transfer", {"amount": 500, "to": "ACME", "memo": "s3cret"})
            assert result.approval_id is not None
            return run.id, result.approval_id

    return asyncio.run(main())


# --- init, config ---------------------------------------------------------------------


def test_init_writes_a_valid_config_and_never_overwrites(project: Path) -> None:
    code, out = cli("init")
    assert code == 0, out
    assert (project / "harness.yaml").exists()
    assert "harness.yaml" in out
    assert cli("config", "validate")[0] == 0
    code, out = cli("init")
    assert code == 1 and "already exists" in out


def test_config_validate_reports_problems(project: Path) -> None:
    (project / "harness.yaml").write_text(
        "project: { name: x }\nharness:\n  security: { default_action: allow }\n"
    )
    code, out = cli("config", "validate")
    assert code == 2
    assert "harness.security.default_action" in out


def test_config_validate_shows_layers_and_warnings(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentic_harness_core.core import config

    managed = project / "managed.yaml"
    managed.write_text("ceilings: { max_executions: 10 }\n")  # writable by this user
    monkeypatch.setattr(config, "managed_config_path", lambda: managed)
    (project / "harness.yaml").write_text("project: { name: x }\n")
    (project / "harness.local.yaml").write_text("ceilings: { max_executions: 5 }\n")
    code, out = cli("config", "validate")
    assert code == 0
    assert f"layers: {managed}, harness.yaml, harness.local.yaml" in out
    assert "warning: the managed config" in out and "writable" in out
    (project / "harness.yaml").write_text(
        "project: { name: x }\nharness: { execution: { max_executions: 50 } }\n"
    )
    code, out = cli("config", "validate")
    assert code == 2 and "more than the managed ceiling" in out


def test_config_option_and_missing_file(project: Path) -> None:
    code, out = cli("--config", "elsewhere.yaml", "config", "validate")
    assert code == 2 and "config file not found" in out
    (project / "other.yaml").write_text("project: { name: other }\n")
    code, out = cli("--config", "other.yaml", "config", "validate")
    assert code == 0 and "other" in out


# --- agents, runs, actions ------------------------------------------------------------------


def test_agents_list_and_inspect(project: Path) -> None:
    configure(project)
    code, out = cli("agents", "list")
    assert code == 0 and "payer" in out and "enabled" in out
    code, out = cli("agents", "inspect", "payer")
    assert code == 0 and "runtime" in out
    code, out = cli("agents", "inspect", "nobody")
    assert code == 1 and "unknown agent" in out


def test_runs_list_inspect_and_actions(project: Path) -> None:
    harness, _ = agent(configure(project))
    run_id, _ = request_approval(harness)

    code, out = cli("runs", "list")
    assert code == 0 and run_id[:8] in out and "payer" in out
    code, out = cli("runs", "list", "--state", "completed")
    assert code == 0 and run_id[:8] in out
    code, out = cli("runs", "list", "--state", "running")
    assert code == 0 and run_id[:8] not in out
    code, out = cli("runs", "list", "--state", "sleeping")
    assert code == 1 and "unknown state" in out

    code, out = cli("runs", "inspect", run_id[:8])  # a unique prefix is enough
    assert code == 0 and "completed" in out and "run.created" in out
    with harness.store.read() as tx:
        stored = tx.runs.get(id=run_id)
    assert stored is not None and stored.config_hash is not None
    assert f"config       {stored.config_hash[:12]}" in out  # ADR-09
    code, out = cli("actions", "list", run_id)
    assert code == 0 and "transfer" in out and "waiting_approval" in out
    assert "waiting" in out.split("\n")[1].split()  # the ADR-04 display status
    assert "s3cret" not in out  # stored redacted
    harness.close()


def test_runs_cancel(project: Path) -> None:
    harness, _ = agent(configure(project))
    run = harness.create_run("payer")
    code, out = cli("runs", "cancel", run.id)
    assert code == 0 and "cancelled" in out
    with harness.store.read() as tx:
        stored = tx.runs.get(id=run.id)
    assert stored is not None and stored.state is RunState.CANCELLED
    code, out = cli("runs", "cancel", run.id)
    assert code == 1 and "run is CANCELLED" in out
    harness.close()


def test_ids_must_match_exactly_one_record(project: Path) -> None:
    harness, _ = agent(configure(project))
    harness.create_run("payer")
    harness.create_run("payer")
    code, out = cli("runs", "inspect", "zzzz")
    assert code == 1 and "no run matches" in out
    code, out = cli("runs", "inspect", "")
    assert code == 1
    harness.close()


def unknown_order(config: Path) -> tuple[Harness, str]:
    """An order whose outcome is unknown, on an action that holds while unknown."""
    harness = Harness.from_config(config)

    @harness.action(hold_while_unknown=("to",))
    async def transfer(amount: int, to: str) -> dict[str, object]:
        """Send money; the bank goes silent."""
        raise OutcomeUnknownError("no answer")

    harness.add_policy(Policy(name="payments", action="transfer"))

    async def main() -> str:
        async with harness.run(agent="payer") as run:
            result = await run.call("transfer", {"amount": 5, "to": "ACME"})
            assert result.action_execution_id is not None
            return result.action_execution_id

    return harness, asyncio.run(main())


def test_actions_resolve_settles_an_unknown_outcome(project: Path) -> None:
    harness, execution_id = unknown_order(configure(project))
    code, out = cli("actions", "resolve", execution_id[:8], "--did-not-happen",
                    "--reason", "not in the bank statement", "--yes")  # fmt: skip
    assert code == 0, out
    assert "resolved by alice: failed" in out
    with harness.store.read() as tx:
        execution = tx.action_executions.get(id=execution_id)
    assert execution is not None and execution.state is ActionState.FAILED
    harness.close()


def test_actions_resolve_asks_first(project: Path) -> None:
    harness, execution_id = unknown_order(configure(project))
    args = ["actions", "resolve", execution_id, "--happened", "--reason", "seen"]
    declined = runner.invoke(app, args, input="n\n")
    assert declined.exit_code != 0 and "nothing was recorded" in declined.output
    assert "outcome_unknown" in declined.output  # shown before asking
    confirmed = runner.invoke(app, args, input="y\n")
    assert confirmed.exit_code == 0, confirmed.output
    assert "resolved by alice: succeeded" in confirmed.output
    harness.close()


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--reason", "x"], "--happened or --did-not-happen"),
        (["--happened"], "--reason is required"),
    ],
)
def test_actions_resolve_needs_an_answer_and_a_reason(
    project: Path, args: list[str], message: str
) -> None:
    harness, execution_id = unknown_order(configure(project))
    code, out = cli("actions", "resolve", execution_id, *args, "--yes")
    assert code != 0 and message in out
    harness.close()


def test_only_an_approver_may_resolve(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness, execution_id = unknown_order(configure(project))
    monkeypatch.setattr(cli_main, "_os_account", lambda: "mallory")
    code, out = cli("actions", "resolve", execution_id, "--happened", "--reason", "x", "--yes")
    assert code != 0 and "mallory is not an approver" in out
    harness.close()


# --- approvals ------------------------------------------------------------------------------


def test_approvals_list_and_inspect(project: Path) -> None:
    harness, _ = agent(configure(project))
    _, approval_id = request_approval(harness)

    code, out = cli("approvals", "list")
    assert code == 0 and approval_id[:8] in out and "transfer" in out
    assert "s3cret" not in out  # plain arguments only on inspect
    code, out = cli("approvals", "inspect", approval_id)
    assert code == 0 and "s3cret" in out
    assert "amount above 100" in out
    harness.close()


def test_approve_applies_the_decision(project: Path) -> None:
    config = configure(project)
    harness, _ = agent(config)
    _, approval_id = request_approval(harness)

    with agent_process(config):
        code, out = cli("approvals", "approve", approval_id[:8], "--yes")
    assert code == 0, out
    assert "approved by alice" in out
    approval = harness.approvals.get(approval_id)
    assert approval is not None and approval.status is ApprovalStatus.APPROVED
    assert harness.approvals.verify(approval)
    (command,) = harness.commands.find()
    assert command.status is CommandStatus.APPLIED  # through the command record and CAS
    code, out = cli("approvals", "list")
    assert approval_id[:8] not in out
    code, out = cli("approvals", "list", "--all")
    assert approval_id[:8] in out and "approved" in out
    harness.close()


def test_reject(project: Path) -> None:
    config = configure(project)
    harness, _ = agent(config)
    _, approval_id = request_approval(harness)
    with agent_process(config):
        code, out = cli("approvals", "reject", approval_id, "--yes")
    assert code == 0 and "rejected by alice" in out
    approval = harness.approvals.get(approval_id)
    assert approval is not None and approval.status is ApprovalStatus.REJECTED
    code, out = cli("approvals", "approve", approval_id, "--yes")
    assert code == 1 and "approval is already REJECTED" in out
    harness.close()


def test_approve_asks_for_confirmation(project: Path) -> None:
    harness, _ = agent(configure(project))
    _, approval_id = request_approval(harness)
    result = runner.invoke(app, ["approvals", "approve", approval_id], input="n\n")
    assert result.exit_code == 1
    assert "transfer" in result.output and "s3cret" in result.output
    pending = harness.approvals.get(approval_id)
    assert pending is not None and pending.status is ApprovalStatus.PENDING
    with agent_process(project / "harness.yaml"):
        result = runner.invoke(app, ["approvals", "approve", approval_id], input="y\n")
    assert result.exit_code == 0 and "approved by alice" in result.output
    harness.close()


def test_someone_who_is_not_an_approver_is_refused_by_the_agent(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = configure(project)
    harness, sent = agent(config)
    _, approval_id = request_approval(harness)
    monkeypatch.setattr(cli_main, "_os_account", lambda: "mallory")
    with agent_process(config):
        code, out = cli("approvals", "approve", approval_id, "--yes")
    assert code == 1 and "mallory is not a registered approver" in out
    pending = harness.approvals.get(approval_id)
    assert pending is not None and pending.status is ApprovalStatus.PENDING
    assert sent == []
    harness.close()


def test_without_a_running_agent_the_decision_is_sent_and_waits(project: Path) -> None:
    harness, _ = agent(configure(project))
    _, approval_id = request_approval(harness)
    code, out = cli("approvals", "approve", approval_id, "--yes", "--wait", "0")
    assert code == 0 and "is the agent running?" in out
    (command,) = harness.commands.find()
    assert command.status is CommandStatus.PENDING
    harness.commands.apply_pending()  # the agent, once it checks
    approval = harness.approvals.get(approval_id)
    assert approval is not None and approval.status is ApprovalStatus.APPROVED
    harness.close()


def test_unknown_approval(project: Path) -> None:
    configure(project)
    code, out = cli("approvals", "approve", "deadbeef", "--yes")
    assert code == 1 and "no approval matches" in out
    code, out = cli("approvals", "inspect", "deadbeef")
    assert code == 1


def test_help_lists_every_command(project: Path) -> None:
    code, out = cli("--help")
    assert code == 0
    for command in (
        "init",
        "config",
        "agents",
        "runs",
        "actions",
        "approvals",
    ):
        assert command in out


def test_main_runs_the_app(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agentic_harness_core.cli import main

    monkeypatch.setattr("sys.argv", ["agent-harness", "--help"])
    with pytest.raises(SystemExit) as exited:
        main()
    assert exited.value.code == 0
    assert "approvals" in capsys.readouterr().out


def test_commands_refuse_an_invalid_config(project: Path) -> None:
    (project / "harness.yaml").write_text("project: { name: x }\ncolour: blue\n")
    code, out = cli("agents", "list")
    assert code == 2 and "colour: unknown setting" in out


def test_harness_errors_are_reported_not_raised(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentic_harness_core.core.commands import Commands
    from agentic_harness_core.core.errors import StaleStateError

    harness, _ = agent(configure(project))
    run = harness.create_run("payer")

    def stale(*args: object, **kwargs: object) -> None:
        raise StaleStateError("the run changed while cancelling")

    monkeypatch.setattr(Commands, "cancel", stale)
    code, out = cli("runs", "cancel", run.id)
    assert code == 1 and "the run changed while cancelling" in out
    harness.close()


def test_invalid_principal_names_are_refused(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(project)
    monkeypatch.setattr(cli_main, "_os_account", lambda: "../../etc/x")
    code, out = cli("approvals", "approve", "x", "--yes")
    assert code == 1 and "invalid principal name" in out


def test_inspect_shows_outcomes_and_deciders(project: Path) -> None:
    config = configure(project)
    harness, _ = agent(config)
    _, approval_id = request_approval(harness)
    with agent_process(config):
        assert cli("approvals", "approve", approval_id, "--yes")[0] == 0
    code, out = cli("approvals", "inspect", approval_id)
    assert code == 0 and "decided by   alice" in out

    async def main() -> tuple[str, str]:
        async with harness.run(agent="payer") as done:
            done.complete(claimed_result={"paid": 5})
        async with harness.run(agent="payer") as failed:
            failed.fail("bank was down")
        return done.id, failed.id

    done_id, failed_id = asyncio.run(main())
    code, out = cli("runs", "inspect", done_id)
    assert code == 0 and 'claimed      {"paid": 5}' in out
    code, out = cli("runs", "inspect", failed_id)
    assert code == 0 and "reason       bank was down" in out
    harness.close()


def test_actions_list_shows_an_unknown_outcome(project: Path) -> None:
    harness, _ = agent(configure(project))

    @harness.action(timeout_seconds=0.05)
    async def slow_refund(amount: int) -> dict[str, object]:
        """Never answers in time."""
        await asyncio.sleep(10)
        return {}

    harness.add_policy(Policy(name="refunds", action="slow_refund"))

    async def main() -> str:
        async with harness.run(agent="payer") as run:
            result = await run.call("slow_refund", {"amount": 5})
            return result.action_execution_id or ""

    execution_id = asyncio.run(main())
    code, out = cli("actions", "list", first_run(harness))
    assert code == 0 and execution_id[:8] in out and "outcome_unknown" in out
    harness.close()


def first_run(harness: Harness) -> str:
    with harness.store.read() as tx:
        return tx.runs.find()[0].id


def test_a_repeat_is_shown_to_the_approver(project: Path) -> None:
    """H-36: an intentional repeat says so in approvals list, approvals inspect and actions list."""
    harness, _ = agent(configure(project))
    big = {"amount": 500, "to": "ACME"}

    async def main() -> tuple[str, str, str]:
        async with harness.run(agent="payer") as run:
            first = await run.call("transfer", big, idempotency_key="inv-9")
            again = await run.call("transfer", big, idempotency_key="inv-9", repeat=2)
            assert first.approval_id is not None and again.approval_id is not None
            return run.id, first.approval_id, again.approval_id

    run_id, first, again = asyncio.run(main())
    code, out = cli("approvals", "list")
    assert code == 0
    (line,) = [row for row in out.splitlines() if row.startswith(again[:8])]
    assert "transfer (repeat 2)" in line
    (line,) = [row for row in out.splitlines() if row.startswith(first[:8])]
    assert "repeat" not in line  # a first call is not marked
    code, out = cli("approvals", "inspect", again[:8])
    assert code == 0 and "repeat       2 (the same call again, on purpose)" in out
    code, out = cli("approvals", "inspect", first[:8])
    assert code == 0 and "repeat " not in out
    code, out = cli("actions", "list", run_id)
    assert code == 0 and "transfer (repeat 2)" in out
    harness.close()


def test_the_principal_is_the_os_account_not_an_environment_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#119: whoever starts the process sets USER and LOGNAME, so they can't name the approver."""
    import pwd

    real = pwd.getpwuid(os.getuid()).pw_name
    for name in ("LOGNAME", "USER", "LNAME", "USERNAME"):
        monkeypatch.setenv(name, "someone-else")
    assert cli_main._os_account() == real


def test_an_os_account_without_a_name_cannot_approve(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pwd

    def no_name(uid: int) -> pwd.struct_passwd:
        raise KeyError(uid)

    configure(project)
    monkeypatch.setattr(cli_main, "_os_account", _REAL_OS_ACCOUNT)  # undo the fixture's "alice"
    monkeypatch.setattr(pwd, "getpwuid", no_name)
    code, out = cli("approvals", "approve", "x", "--yes")
    assert code == 1 and "has no account name" in out
