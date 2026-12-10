"""Layered configuration (ADR-09, H-30).

Built-in floor, then a managed file owned by an admin, then the project's `harness.yaml`, then
a git-ignored `<name>.local.yaml`. Each layer can only tighten the layers above: ceilings take
the smallest value, approvers must be a subset. A layer that would loosen stops startup. Errors
name the setting and the layers, never a number.
"""

import os
import sys
from pathlib import Path

import pytest

from agentic_harness_core import Harness
from agentic_harness_core.core import config as config_module
from agentic_harness_core.core.config import (
    ConfigError,
    Layered,
    load_config,
    load_layered_config,
    local_config_path,
    managed_config_path,
)

PROJECT = "project: { name: demo }\n"


class Files:
    def __init__(self, tmp_path: Path) -> None:
        self.project = tmp_path / "harness.yaml"
        self.local = tmp_path / "harness.local.yaml"
        self.managed = tmp_path / "admin" / "managed.yaml"
        self.managed.parent.mkdir()
        self.project.write_text(PROJECT)

    def write(self, *, project: str = PROJECT, managed: str | None = None,
              local: str | None = None) -> None:  # fmt: skip
        self.project.write_text(project)
        if managed is not None:
            self.managed.write_text(managed)
        if local is not None:
            self.local.write_text(local)

    def load(self) -> Layered:
        return load_layered_config(self.project, managed_path=self.managed)

    def error(self) -> str:
        with pytest.raises(ConfigError) as caught:
            self.load()
        return str(caught.value)


@pytest.fixture
def files(tmp_path: Path) -> Files:
    return Files(tmp_path)


def execution(layered: Layered) -> tuple[float | None, int | None, int | None]:
    e = layered.config.harness.execution
    return e.max_duration_seconds, e.max_action_calls, e.max_executions


# --- no extra layers: exactly as before --------------------------------------------------------


def test_without_managed_or_local_files_nothing_changes(files: Files) -> None:
    files.write(project=PROJECT + "harness: { execution: { max_executions: 4 } }\napprovers: [a]\n")
    layered = files.load()
    assert layered.config == load_config(files.project)
    assert layered.warnings == ()
    assert layered.files == (files.project,)


# --- ceilings ------------------------------------------------------------------------------------


def test_an_unset_value_takes_the_managed_ceiling(files: Files) -> None:
    files.write(
        managed="ceilings: { max_executions: 10, max_action_calls: 50, "
        "max_duration_seconds: 900, approval_timeout_seconds: 200 }\n"
    )
    layered = files.load()
    assert execution(layered) == (900, 50, 10)
    assert layered.config.harness.security.approval_timeout_seconds == 200
    assert layered.files == (files.managed, files.project)


def test_a_lower_project_value_is_kept(files: Files) -> None:
    files.write(project=PROJECT + "harness: { execution: { max_executions: 3 } }\n",
                managed="ceilings: { max_executions: 10 }\n")  # fmt: skip
    assert execution(files.load())[2] == 3


def test_a_project_value_above_the_ceiling_stops_startup(files: Files) -> None:
    files.write(project=PROJECT + "harness: { execution: { max_executions: 50 } }\n",
                managed="ceilings: { max_executions: 10 }\n")  # fmt: skip
    message = files.error()
    assert "harness.execution.max_executions" in message
    assert "project" in message and "managed" in message
    assert "50" not in message and "10" not in message  # never echo values


def test_an_explicit_unlimited_is_above_any_ceiling(files: Files) -> None:
    files.write(project=PROJECT + "harness: { execution: { max_executions: null } }\n",
                managed="ceilings: { max_executions: 10 }\n")  # fmt: skip
    assert "harness.execution.max_executions" in files.error()


def test_the_built_in_default_is_not_loosening(files: Files) -> None:
    files.write(managed="ceilings: { approval_timeout_seconds: 200 }\n")  # default would be 300
    assert files.load().config.harness.security.approval_timeout_seconds == 200
    files.write(project=PROJECT + "harness: { security: { approval_timeout_seconds: 250 } }\n")
    assert "harness.security.approval_timeout_seconds" in files.error()


def test_a_default_below_the_ceiling_is_kept(files: Files) -> None:
    files.write(managed="ceilings: { approval_timeout_seconds: 600 }\n")
    assert files.load().config.harness.security.approval_timeout_seconds == 300


def test_the_local_file_may_tighten(files: Files) -> None:
    tighter = "ceilings: { max_executions: 5, approval_timeout_seconds: 30 }\n"
    files.write(project=PROJECT + "harness: { execution: { max_executions: 10 } }\n", local=tighter)
    layered = files.load()
    assert execution(layered)[2] == 5
    assert layered.config.harness.security.approval_timeout_seconds == 30
    assert layered.files == (files.project, files.local)


def test_the_local_file_may_not_loosen(files: Files) -> None:
    files.write(project=PROJECT + "harness: { execution: { max_executions: 10 } }\n",
                local="ceilings: { max_executions: 20 }\n")  # fmt: skip
    message = files.error()
    assert "harness.execution.max_executions" in message and "local" in message


def test_the_local_file_may_not_loosen_the_managed_ceiling(files: Files) -> None:
    files.write(managed="ceilings: { max_executions: 10 }\n",
                local="ceilings: { max_executions: 20 }\n")  # fmt: skip
    assert "local" in files.error()


def test_every_problem_is_listed(files: Files) -> None:
    files.write(project=PROJECT + "harness: { execution: { max_executions: 50, "
                "max_action_calls: 500 } }\napprovers: [mallory]\n",
                managed="ceilings: { max_executions: 10, max_action_calls: 20 }\n"
                        "approvers: [alice]\n")  # fmt: skip
    message = files.error()
    assert "max_executions" in message and "max_action_calls" in message
    assert "mallory" in message


# --- approvers -----------------------------------------------------------------------------------


def test_project_approvers_must_be_in_the_managed_list(files: Files) -> None:
    files.write(project=PROJECT + "approvers: [alice]\n",
                managed="approvers: [security-team, alice]\n")  # fmt: skip
    assert files.load().config.approvers == ["alice"]
    files.write(project=PROJECT + "approvers: [alice, mallory]\n")
    message = files.error()
    assert "approvers" in message and "mallory" in message and "managed" in message


def test_without_a_managed_list_the_project_list_stands(files: Files) -> None:
    files.write(project=PROJECT + "approvers: [anyone]\n", managed="ceilings: {}\n")
    assert files.load().config.approvers == ["anyone"]


def test_local_approvers_narrow_the_project_list(files: Files) -> None:
    files.write(project=PROJECT + "approvers: [alice, bob]\n", local="approvers: [bob]\n")
    assert files.load().config.approvers == ["bob"]
    files.write(local="approvers: [mallory]\n")
    message = files.error()
    assert "mallory" in message and "local" in message


# --- the overlay files themselves ---------------------------------------------------------------


def test_deny_actions_is_accepted_now_that_it_is_enforced(files: Files) -> None:
    files.write(managed="deny_actions: [wire_abroad]\n")  # enforced in the gateway (H-32)
    assert files.load().config.deny_actions == ["wire_abroad"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ceilings: { max_executions: 0 }\n", "ceilings.max_executions"),
        ("ceilings: { colour: red }\n", "unknown setting"),
        ("approvers: [{ name: alice }]\n", "approvers are names"),
        ("approvers: [alice, alice]\n", "duplicate approver alice"),
        ("- just a list\n", "must be a mapping"),
        ("ceilings: [\n", "not valid YAML"),
    ],
)
def test_bad_managed_files_stop_startup(files: Files, text: str, expected: str) -> None:
    files.write(managed=text)
    message = files.error()
    assert expected in message and str(files.managed) in message


def test_an_empty_managed_file_is_allowed(files: Files) -> None:
    files.write(managed="")
    assert files.load().files == (files.managed, files.project)


def test_an_unreadable_managed_file_fails_closed(files: Files) -> None:
    files.write(managed="ceilings: { max_executions: 10 }\n")
    files.managed.chmod(0o000)
    try:
        if os.access(files.managed, os.R_OK):  # pragma: no cover - running as root
            pytest.skip("root can read any file")
        assert "cannot read" in files.error()
    finally:
        files.managed.chmod(0o644)


def test_a_writable_managed_file_is_reported(files: Files) -> None:
    files.write(managed="ceilings: { max_executions: 10 }\n")
    files.managed.chmod(0o644)  # owned by this user, so writable
    (warning,) = files.load().warnings
    assert str(files.managed) in warning and "writable" in warning
    files.managed.chmod(0o444)
    try:
        if os.access(files.managed, os.W_OK):  # pragma: no cover - running as root
            pytest.skip("root can write any file")
        assert files.load().warnings == ()
    finally:
        files.managed.chmod(0o644)


# --- where the files are -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("platform", "expected"),
    [
        ("darwin", "/Library/Application Support/AgentHarness/managed.yaml"),
        ("linux", "/etc/agent-harness/managed.yaml"),
        ("freebsd14", "/etc/agent-harness/managed.yaml"),
        ("win32", "C:/ProgramData/AgentHarness/managed.yaml"),
    ],
)
def test_the_managed_path_is_fixed_per_platform(
    monkeypatch: pytest.MonkeyPatch, platform: str, expected: str
) -> None:
    monkeypatch.undo()  # the real function, not the suite's stand-in
    monkeypatch.setattr(sys, "platform", platform)
    assert managed_config_path().as_posix() == expected


def test_no_environment_variable_redirects_the_managed_file(
    files: Files, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    other = tmp_path / "other.yaml"
    other.write_text("ceilings: { max_executions: 1 }\n")
    for name in ("AGENT_HARNESS_MANAGED", "AGENT_HARNESS_MANAGED_CONFIG", "AGENT_HARNESS_CONFIG"):
        monkeypatch.setenv(name, str(other))
    assert execution(files.load())[2] is None


def test_the_local_file_sits_next_to_the_project_file(tmp_path: Path) -> None:
    assert local_config_path(tmp_path / "harness.yaml") == tmp_path / "harness.local.yaml"
    assert local_config_path(tmp_path / "ops.yml") == tmp_path / "ops.local.yaml"


# --- the harness uses the merged config ----------------------------------------------------------


def test_from_config_applies_every_layer(files: Files, caplog: pytest.LogCaptureFixture) -> None:
    files.write(project=PROJECT + "agents: [{ name: bot }]\napprovers: [alice, bob]\n",
                managed="ceilings: { max_executions: 10, approval_timeout_seconds: 200 }\n"
                        "approvers: [alice, bob]\n",
                local="approvers: [bob]\n")  # fmt: skip
    harness = Harness.from_config(files.project, managed_path=files.managed)
    try:
        assert harness.run_defaults.max_executions == 10
        assert harness.approvals.timeout_seconds == 200
        assert harness.approvals.is_approver("bob")
        assert not harness.approvals.is_approver("alice")
        assert len(harness.config_warnings) == 1  # the managed file is writable here
        assert "writable" in caplog.text
    finally:
        harness.close()


def test_from_config_refuses_a_loosening_layer(files: Files) -> None:
    files.write(project=PROJECT + "harness: { execution: { max_executions: 50 } }\n",
                managed="ceilings: { max_executions: 10 }\n")  # fmt: skip
    with pytest.raises(ConfigError):
        Harness.from_config(files.project, managed_path=files.managed)


def test_from_config_reads_the_system_managed_file_by_default(
    files: Files, monkeypatch: pytest.MonkeyPatch
) -> None:
    files.write(managed="ceilings: { max_executions: 7 }\n")
    monkeypatch.setattr(config_module, "managed_config_path", lambda: files.managed)
    harness = Harness.from_config(files.project)
    try:
        assert harness.run_defaults.max_executions == 7
    finally:
        harness.close()
