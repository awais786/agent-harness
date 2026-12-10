"""Every run records the configuration it used (ADR-09, H-31).

`config_hash` covers the merged settings and each registered policy's name and version. It is
stored on the run and in `run.started`, next to `config_layers` (the files that were read) and
`config_warnings`. Two runs with different hashes: something changed in between.
"""

import asyncio
import re
from pathlib import Path

import pytest

from agentic_harness_core import Harness
from agentic_harness_core.core.enums import EventType, PolicyOutcome
from agentic_harness_core.core.models import Policy, Run
from agentic_harness_core.core.policy import StaticPolicy

HEX64 = re.compile(r"[0-9a-f]{64}")
PROJECT = "project: { name: demo }\nagents: [{ name: bot }]\napprovers: [alice, bob]\n"


class Setup:
    def __init__(self, tmp_path: Path) -> None:
        self.project = tmp_path / "harness.yaml"
        self.managed = tmp_path / "admin" / "managed.yaml"
        self.managed.parent.mkdir()
        self.project.write_text(PROJECT)

    def harness(self, *policies: Policy) -> Harness:
        harness = Harness.from_config(self.project, managed_path=self.managed)
        for policy in policies:
            harness.add_policy(policy)
        return harness


@pytest.fixture
def setup(tmp_path: Path) -> Setup:
    return Setup(tmp_path)


def started(harness: Harness) -> tuple[Run, dict[str, object]]:
    """Run once; the stored run and its run.started payload."""

    async def go() -> str:
        async with harness.run(agent="bot") as run:
            return run.id

    run_id = asyncio.run(go())
    with harness.store.read() as tx:
        run = tx.runs.get(id=run_id)
        events = tx.events.find(where={"run_id": run_id}, order_by="seq")
    assert run is not None
    (event,) = [e for e in events if e.type == EventType.RUN_STARTED]
    return run, dict(event.payload)


def hash_of(setup: Setup, *policies: Policy) -> str:
    harness = setup.harness(*policies)
    try:
        run, _ = started(harness)
        assert run.config_hash is not None
        return run.config_hash
    finally:
        harness.close()


POLICY = Policy(name="reading", action="read")


def test_the_hash_is_on_the_run_and_in_run_started(setup: Setup) -> None:
    harness = setup.harness(POLICY)
    try:
        run, payload = started(harness)
        assert run.config_hash is not None and HEX64.fullmatch(run.config_hash)
        assert payload["config_hash"] == run.config_hash
        assert payload["config_layers"] == [str(setup.project)]
        assert payload["config_warnings"] == []
        assert payload["from"] == "CREATED" and payload["to"] == "RUNNING"
    finally:
        harness.close()


def test_same_settings_and_policies_give_the_same_hash(setup: Setup) -> None:
    assert hash_of(setup, POLICY) == hash_of(setup, POLICY)


@pytest.mark.parametrize(
    "change",
    ["ceiling", "approver", "policy_version", "new_policy"],
)
def test_a_change_gives_another_hash(setup: Setup, change: str) -> None:
    before = hash_of(setup, POLICY)
    policies = [POLICY]
    if change == "ceiling":
        setup.managed.write_text("ceilings: { max_executions: 5 }\n")
    elif change == "approver":
        setup.project.write_text(PROJECT.replace("[alice, bob]", "[alice]"))
    elif change == "policy_version":
        policies = [Policy(name="reading", action="read", version=2)]
    else:
        policies.append(Policy(name="writing", action="write", approval_required=True))
    assert hash_of(setup, *policies) != before


def test_policy_order_does_not_matter(setup: Setup) -> None:
    other = Policy(name="writing", action="write")
    assert hash_of(setup, POLICY, other) == hash_of(setup, other, POLICY)


def test_layers_and_warnings_are_recorded(setup: Setup) -> None:
    setup.managed.write_text("ceilings: { max_executions: 5 }\n")  # writable: a warning
    harness = setup.harness(POLICY)
    try:
        _, payload = started(harness)
        assert payload["config_layers"] == [str(setup.managed), str(setup.project)]
        warnings = payload["config_warnings"]
        assert isinstance(warnings, list) and len(warnings) == 1
        assert "writable" in str(warnings[0])
    finally:
        harness.close()


def test_a_deleted_managed_file_shows_in_the_next_run(setup: Setup) -> None:
    setup.managed.write_text("")  # an empty managed file: same settings as none
    with_file = setup.harness(POLICY)
    try:
        run_with, payload_with = started(with_file)
    finally:
        with_file.close()
    setup.managed.unlink()
    without = setup.harness(POLICY)
    try:
        run_without, payload_without = started(without)
    finally:
        without.close()
    assert run_with.config_hash == run_without.config_hash  # the settings really are equal
    assert str(setup.managed) in payload_with["config_layers"]  # type: ignore[operator]
    assert str(setup.managed) not in payload_without["config_layers"]  # type: ignore[operator]


def test_without_a_config_file_the_policies_still_count(tmp_path: Path) -> None:
    def build(*policies: Policy) -> str:
        harness = Harness.sqlite(tmp_path / f"db{len(policies)}.sqlite")
        harness.register_agent(name="bot")
        for policy in policies:
            harness.add_policy(policy)
        try:
            run, payload = started(harness)
            assert payload["config_layers"] == [] and payload["config_warnings"] == []
            assert run.config_hash is not None
            return run.config_hash
        finally:
            harness.close()

    assert build() != build(POLICY)


def test_a_custom_evaluator_leaves_the_policies_out(tmp_path: Path) -> None:
    def build(reason: str) -> str:
        policy = StaticPolicy(PolicyOutcome.ALLOW, reason, "custom")
        harness = Harness.sqlite(tmp_path / f"{reason}.sqlite", policy=policy)
        harness.register_agent(name="bot")
        try:
            run, _ = started(harness)
            assert run.config_hash is not None
            return run.config_hash
        finally:
            harness.close()

    assert build("one") == build("two")  # the evaluator's internals are not part of the hash


def test_runs_stored_before_this_change_still_load() -> None:
    old = Run.model_validate({"id": "r1", "agent_id": "a1", "state": "COMPLETED",
                              "created_at": "2026-12-01T00:00:00Z"})  # fmt: skip
    assert old.config_hash is None
