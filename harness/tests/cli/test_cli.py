"""The `agent-harness` CLI (H-19, spec FR-13, ADR-06).

Every command has a test. Approvals are signed with the approver's private key, which lives
outside the harness data directory; the CLI applies them through `Commands.decide`, the same
compare-and-set path as every other decision.
"""

import asyncio
import os
import stat
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agentic_harness_core import Harness
from agentic_harness_core.cli import app
from agentic_harness_core.core.actions import Secret
from agentic_harness_core.core.approvals import new_private_key, public_key_text
from agentic_harness_core.core.enums import ApprovalStatus, CommandStatus, RunState
from agentic_harness_core.core.models import ArgumentLimit, Policy

runner = CliRunner()


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project folder with a key folder outside it; the CLI runs from the project."""
    keys = tmp_path / "keys"
    folder = tmp_path / "project"
    folder.mkdir()
    monkeypatch.setenv("AGENT_HARNESS_KEY_DIR", str(keys))
    monkeypatch.delenv("AGENT_HARNESS_CONFIG", raising=False)
    monkeypatch.setenv("AGENT_HARNESS_PRINCIPAL", "alice")
    monkeypatch.chdir(folder)
    return folder


def cli(*args: str) -> tuple[int, str]:
    result = runner.invoke(app, list(args))
    return result.exit_code, result.output


def configure(project: Path, *, approver_key: str | None = None) -> Path:
    """Write harness.yaml, with alice's public key from `keys init` unless given."""
    if approver_key is None:
        code, out = cli("keys", "init")
        assert code == 0, out
        approver_key = out.split('public_key: "')[1].split('"')[0]
    path = project / "harness.yaml"
    path.write_text(
        "project: { name: demo }\n"
        "agents:\n  - { name: payer }\n"
        f'approvers:\n  - {{ principal_id: alice, public_key: "{approver_key}" }}\n'
    )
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


def request_approval(harness: Harness) -> tuple[str, str]:
    """A run that asked to send 500: returns (run id, approval id)."""

    async def main() -> tuple[str, str]:
        async with harness.run(agent="payer") as run:
            result = await run.call("transfer", {"amount": 500, "to": "ACME", "memo": "s3cret"})
            assert result.approval_id is not None
            return run.id, result.approval_id

    return asyncio.run(main())


# --- init, config, keys ---------------------------------------------------------------------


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


def test_config_option_and_missing_file(project: Path) -> None:
    code, out = cli("--config", "elsewhere.yaml", "config", "validate")
    assert code == 2 and "config file not found" in out
    (project / "other.yaml").write_text("project: { name: other }\n")
    code, out = cli("--config", "other.yaml", "config", "validate")
    assert code == 0 and "other" in out


def test_keys_init_creates_a_private_key_only_its_owner_can_read(project: Path) -> None:
    code, out = cli("keys", "init")
    assert code == 0, out
    key = Path(os.environ["AGENT_HARNESS_KEY_DIR"]) / "alice.key"
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    assert stat.S_IMODE(key.parent.stat().st_mode) == 0o700
    assert 'principal_id: alice, public_key: "ed25519:' in out
    assert key.read_text().strip() not in out  # the private key is never printed
    code, out = cli("keys", "init")
    assert code == 1 and "already exists" in out


def test_keys_init_refuses_a_key_folder_inside_the_data_folder(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (project / "harness.yaml").write_text("project: { name: x }\n")
    monkeypatch.setenv("AGENT_HARNESS_KEY_DIR", str(project / ".harness" / "keys"))
    code, out = cli("keys", "init", "--principal", "bob")
    assert code == 1
    assert "outside the harness data folder" in out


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
    harness, _ = agent(configure(project))
    _, approval_id = request_approval(harness)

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
    harness, _ = agent(configure(project))
    _, approval_id = request_approval(harness)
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
    result = runner.invoke(app, ["approvals", "approve", approval_id], input="y\n")
    assert result.exit_code == 0 and "approved by alice" in result.output
    harness.close()


def test_an_agent_without_the_private_key_cannot_approve(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness, _ = agent(configure(project))
    _, approval_id = request_approval(harness)
    monkeypatch.setenv("AGENT_HARNESS_KEY_DIR", str(project.parent / "empty"))
    code, out = cli("approvals", "approve", approval_id, "--yes")
    assert code == 1 and "no private key for alice" in out
    pending = harness.approvals.get(approval_id)
    assert pending is not None and pending.status is ApprovalStatus.PENDING
    harness.close()


def test_someone_who_is_not_an_approver_is_refused(project: Path) -> None:
    harness, _ = agent(configure(project))
    _, approval_id = request_approval(harness)
    assert cli("keys", "init", "--principal", "mallory")[0] == 0
    code, out = cli("approvals", "approve", approval_id, "--as", "mallory", "--yes")
    assert code == 1 and "mallory is not an approver" in out
    assert harness.commands.find() == []
    harness.close()


def test_a_key_that_does_not_match_the_config_is_rejected(project: Path) -> None:
    other = f"ed25519:{public_key_text(new_private_key())}"
    harness, _ = agent(configure(project, approver_key=other))
    _, approval_id = request_approval(harness)
    assert cli("keys", "init")[0] == 0  # alice's local key is not the configured one
    code, out = cli("approvals", "approve", approval_id, "--yes")
    assert code == 1 and "invalid signature" in out
    pending = harness.approvals.get(approval_id)
    assert pending is not None and pending.status is ApprovalStatus.PENDING
    harness.close()


def test_a_key_file_others_can_read_is_refused(project: Path) -> None:
    harness, _ = agent(configure(project))
    _, approval_id = request_approval(harness)
    key = Path(os.environ["AGENT_HARNESS_KEY_DIR"]) / "alice.key"
    key.chmod(0o644)
    code, out = cli("approvals", "approve", approval_id, "--yes")
    assert code == 1 and "readable by other users" in out
    harness.close()


def test_a_damaged_key_file_is_refused(project: Path) -> None:
    harness, _ = agent(configure(project))
    _, approval_id = request_approval(harness)
    key = Path(os.environ["AGENT_HARNESS_KEY_DIR"]) / "alice.key"
    key.write_text("not a key\n")
    code, out = cli("approvals", "approve", approval_id, "--yes")
    assert code == 1 and "not an agent-harness private key" in out
    harness.close()


def test_approve_with_an_explicit_key_file(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness, _ = agent(configure(project))
    _, approval_id = request_approval(harness)
    key = Path(os.environ["AGENT_HARNESS_KEY_DIR"]) / "alice.key"
    monkeypatch.setenv("AGENT_HARNESS_KEY_DIR", str(project.parent / "empty"))
    code, out = cli("approvals", "approve", approval_id, "--key", str(key), "--yes")
    assert code == 0 and "approved by alice" in out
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
        "keys",
        "agents",
        "runs",
        "actions",
        "approvals",
        "reconcile",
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
    code, out = cli("keys", "init")
    assert code == 2 and "colour" in out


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


def test_invalid_principal_names_are_refused(project: Path) -> None:
    code, out = cli("keys", "init", "--principal", "../../etc/x")
    assert code == 1 and "invalid principal name" in out


def test_inspect_shows_outcomes_and_deciders(project: Path) -> None:
    harness, _ = agent(configure(project))
    _, approval_id = request_approval(harness)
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


def test_a_key_file_without_the_private_prefix_is_refused(project: Path) -> None:
    harness, _ = agent(configure(project))
    _, approval_id = request_approval(harness)
    key = Path(os.environ["AGENT_HARNESS_KEY_DIR"]) / "alice.key"
    # e.g. the public key pasted by mistake: 32 bytes would load as a (wrong) private key
    key.write_text(public_key_text(new_private_key()) + "\n")
    code, out = cli("approvals", "approve", approval_id, "--yes")
    assert code == 1 and "not an agent-harness private key" in out
    harness.close()


def test_reconcile_requests_a_reconciliation(project: Path) -> None:
    from agentic_harness_core.core.enums import CommandType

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
    code, out = cli("reconcile", execution_id[:8])
    assert code == 0 and "requested" in out
    (command,) = harness.commands.find()
    assert command.type is CommandType.RECONCILE and command.target_id == execution_id
    code, out = cli("reconcile", "zzzz")
    assert code == 1 and "no action with an unknown outcome matches" in out
    harness.close()


def first_run(harness: Harness) -> str:
    with harness.store.read() as tx:
        return tx.runs.find()[0].id
