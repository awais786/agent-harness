"""Project configuration (H-06, spec FR-12).

YAML validated at startup. Unknown keys are rejected, required security controls can't be
switched off, and secrets never belong in the file (approvers are public keys only, ADR-06).
Every error names the setting and never echoes its value.
"""

import asyncio
from pathlib import Path

import pytest

from agentic_harness_core import Harness
from agentic_harness_core.core.approvals import new_private_key, private_key_text, public_key_text
from agentic_harness_core.core.config import ConfigError, HarnessConfig, load_config

ALICE = new_private_key()
ALICE_PUBLIC = f"ed25519:{public_key_text(ALICE)}"

FULL = f"""
project:
  name: demo-agent
  environment: development
harness:
  storage: {{ backend: sqlite, path: .harness/data.db }}
  execution:
    {{ max_duration_seconds: 300, max_action_calls: 30, max_executions: 10, max_retries: 2 }}
  security: {{ default_action: deny, require_policy: true, approval_timeout_seconds: 120 }}
  observability: {{ enabled: true, redact_secrets: true }}
agents:
  - {{ name: demo-agent, runtime: python, enabled: true }}
approvers:
  - {{ principal_id: alice, public_key: "{ALICE_PUBLIC}" }}
"""


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "harness.yaml"
    path.write_text(text)
    return path


def error_of(tmp_path: Path, text: str) -> str:
    with pytest.raises(ConfigError) as caught:
        load_config(write(tmp_path, text))
    return str(caught.value)


# --- valid files ----------------------------------------------------------------------------


def test_the_spec_example_loads(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, FULL))
    assert isinstance(config, HarnessConfig)
    assert config.project.name == "demo-agent"
    assert config.harness.storage.path == ".harness/data.db"
    assert config.harness.execution.max_action_calls == 30
    assert config.harness.security.approval_timeout_seconds == 120
    assert [a.name for a in config.agents] == ["demo-agent"]
    assert config.approvers[0].principal_id == "alice"


def test_only_the_project_name_is_required(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, "project: { name: tiny }\n"))
    assert config.harness.storage.path == ".harness/data.db"
    assert config.harness.security.default_action == "deny"
    assert config.harness.security.approval_timeout_seconds == 300
    assert config.harness.execution.max_action_calls is None
    assert config.agents == [] and config.approvers == []


# --- refused files --------------------------------------------------------------------------


def test_unknown_keys_are_refused_with_their_location(tmp_path: Path) -> None:
    message = error_of(
        tmp_path, "project: { name: x }\nharness:\n  security: { allow_all: true }\n"
    )
    assert "harness.security.allow_all" in message
    assert "unknown setting" in message
    assert "colour: unknown setting" in error_of(tmp_path, "project: { name: x }\ncolour: blue\n")


@pytest.mark.parametrize(
    ("setting", "line"),
    [
        ("harness.security.default_action", "security: { default_action: allow }"),
        ("harness.security.require_policy", "security: { require_policy: false }"),
        ("harness.observability.redact_secrets", "observability: { redact_secrets: false }"),
    ],
)
def test_required_controls_cannot_be_switched_off(tmp_path: Path, setting: str, line: str) -> None:
    message = error_of(tmp_path, f"project: {{ name: x }}\nharness:\n  {line}\n")
    assert setting in message
    assert "required control" in message


def test_secrets_are_refused_and_never_echoed(tmp_path: Path) -> None:
    message = error_of(
        tmp_path, "project: { name: x }\nagents:\n  - { name: a, api_key: sk-live-123456 }\n"
    )
    assert "agents.0.api_key" in message
    assert "sk-live-123456" not in message


def test_a_private_key_in_place_of_a_public_key_is_refused(tmp_path: Path) -> None:
    private = f"ed25519-private:{private_key_text(ALICE)}"
    message = error_of(
        tmp_path,
        f'project: {{ name: x }}\napprovers:\n  - {{ principal_id: a, public_key: "{private}" }}\n',
    )
    assert "approvers.0.public_key" in message
    assert "private key" in message
    assert private_key_text(ALICE) not in message


@pytest.mark.parametrize(
    "key",
    ["nonsense", "ed25519:nonsense", "ed25519:not*base64", "ed25519:AAAA", public_key_text(ALICE)],
)
def test_public_keys_must_be_ed25519_with_prefix(tmp_path: Path, key: str) -> None:
    message = error_of(
        tmp_path,
        f'project: {{ name: x }}\napprovers:\n  - {{ principal_id: a, public_key: "{key}" }}\n',
    )
    assert "approvers.0.public_key" in message
    assert 'expected "ed25519:<base64 public key>"' in message


def test_duplicate_names_are_refused(tmp_path: Path) -> None:
    approvers = f'  - {{ principal_id: a, public_key: "{ALICE_PUBLIC}" }}\n'
    assert "duplicate approver" in error_of(
        tmp_path, f"project: {{ name: x }}\napprovers:\n{approvers}{approvers}"
    )
    assert "duplicate agent" in error_of(
        tmp_path, "project: { name: x }\nagents:\n  - { name: a }\n  - { name: a }\n"
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("project: [unclosed", "not valid YAML"),
        ("- just\n- a list\n", "must be a mapping"),
        ("", "must be a mapping"),
        ("harness: {}\n", "project"),
        ("project: { name: x }\nharness:\n  execution: { max_action_calls: -1 }\n",
         "harness.execution.max_action_calls"),
        ("project: { name: x }\nharness:\n  storage: { backend: postgres }\n",
         "harness.storage.backend"),
    ],
)  # fmt: skip
def test_malformed_files(tmp_path: Path, text: str, expected: str) -> None:
    assert expected in error_of(tmp_path, text)


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="config file not found"):
        load_config(tmp_path / "nope.yaml")


# --- building a harness from it ------------------------------------------------------------


def test_harness_from_config(tmp_path: Path) -> None:
    path = write(tmp_path, FULL)
    harness = Harness.from_config(path)

    assert (tmp_path / ".harness" / "data.db").exists()  # relative to the config file
    assert harness.approvals.knows("alice")
    assert harness.approvals.timeout_seconds == 120
    agent = harness.get_agent("demo-agent")
    assert agent is not None and agent.enabled
    assert harness.config is not None and harness.config.project.name == "demo-agent"

    run = harness.create_run("demo-agent")
    override = harness.create_run("demo-agent", max_action_calls=5)
    with harness.store.read() as tx:
        defaults = tx.budgets.get(run_id=run.id)
        overridden = tx.budgets.get(run_id=override.id)
    assert defaults is not None
    assert (defaults.max_duration_seconds, defaults.max_action_calls) == (300, 30)
    assert (defaults.max_executions, defaults.max_retries) == (10, 2)
    assert overridden is not None and overridden.max_action_calls == 5
    harness.close()


def test_a_disabled_agent_in_config_is_registered_disabled(tmp_path: Path) -> None:
    path = write(tmp_path, "project: { name: x }\nagents:\n  - { name: paused, enabled: false }\n")
    harness = Harness.from_config(path)
    agent = harness.get_agent("paused")
    assert agent is not None and not agent.enabled
    harness.close()


def test_an_absolute_storage_path_is_kept(tmp_path: Path) -> None:
    db = tmp_path / "elsewhere" / "h.db"
    db.parent.mkdir()
    harness = Harness.from_config(
        write(tmp_path, f"project: {{ name: x }}\nharness:\n  storage: {{ path: {db} }}\n")
    )
    harness.close()
    assert db.exists()


def test_runs_from_a_config_harness_use_its_defaults(tmp_path: Path) -> None:
    harness = Harness.from_config(write(tmp_path, FULL))

    async def main() -> str:
        async with harness.run(agent="demo-agent") as run:
            return run.id

    run_id = asyncio.run(main())
    with harness.store.read() as tx:
        budget = tx.budgets.get(run_id=run_id)
    assert budget is not None and budget.max_action_calls == 30
    harness.close()
