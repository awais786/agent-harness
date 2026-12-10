"""`deny_actions` (ADR-09, H-32): action names no rule can allow.

The managed, project and local files can each list globs; the lists are combined. The gateway
checks them on every call before it asks the policy evaluator, so neither a project policy nor
a custom evaluator can allow a denied action. The decision is recorded as `managed_deny`.
"""

import asyncio
from pathlib import Path

import pytest

from agentic_harness_core import Harness
from agentic_harness_core.core.config import ConfigError, load_layered_config
from agentic_harness_core.core.enums import ActionState, PolicyOutcome
from agentic_harness_core.core.gateway import GatewayResult
from agentic_harness_core.core.models import Policy
from agentic_harness_core.core.policy import PolicyEvaluator, StaticPolicy

PROJECT = (
    "project: { name: demo }\nagents: [{ name: bot }]\napprovers: [alice]\n"
    "harness: { security: { approval_timeout_seconds: 1 } }\n"  # a regression fails fast
)


class Setup:
    def __init__(self, tmp_path: Path) -> None:
        self.project = tmp_path / "harness.yaml"
        self.local = tmp_path / "harness.local.yaml"
        self.managed = tmp_path / "admin" / "managed.yaml"
        self.managed.parent.mkdir()
        self.project.write_text(PROJECT)
        self.ran: list[str] = []

    def harness(self, policy: PolicyEvaluator | None = None) -> Harness:
        harness = Harness.from_config(self.project, managed_path=self.managed, policy=policy)
        for name in ("wire_abroad", "delete_user", "undelete_user", "read_balance"):
            self._register(harness, name)
        if policy is None:  # the default engine: every action is allowed by a project rule
            for name in ("wire_abroad", "delete_user", "undelete_user", "read_balance"):
                harness.add_policy(Policy(name=f"allow_{name}", action=name))
        return harness

    def _register(self, harness: Harness, name: str) -> None:
        async def action() -> dict[str, str]:
            self.ran.append(name)
            return {"done": name}

        harness.action(name)(action)


@pytest.fixture
def setup(tmp_path: Path) -> Setup:
    return Setup(tmp_path)


def call(harness: Harness, action: str) -> GatewayResult:
    async def go() -> GatewayResult:
        async with harness.run(agent="bot") as run:
            return await run.call(action, {})

    return asyncio.run(go())


def decision_of(harness: Harness, result: GatewayResult) -> tuple[str, str]:
    with harness.store.read() as tx:
        (decision,) = tx.policy_decisions.find(
            where={"action_execution_id": result.action_execution_id}
        )
    return decision.policy_name, decision.reason


def test_a_managed_deny_beats_a_project_policy_that_allows(setup: Setup) -> None:
    setup.managed.write_text("deny_actions: [wire_abroad]\n")
    harness = setup.harness()
    try:
        result = call(harness, "wire_abroad")
        assert result.status == "denied"
        assert decision_of(harness, result) == (
            "managed_deny",
            "action wire_abroad matches deny_actions 'wire_abroad'",
        )
        assert call(harness, "read_balance").status == "succeeded"
    finally:
        harness.close()
    assert setup.ran == ["read_balance"]


def test_a_custom_evaluator_that_allows_everything_cannot_allow_it(setup: Setup) -> None:
    setup.managed.write_text("deny_actions: [wire_abroad]\n")
    harness = setup.harness(policy=StaticPolicy(PolicyOutcome.ALLOW, "anything goes", "yes"))
    try:
        assert call(harness, "wire_abroad").status == "denied"
        assert call(harness, "read_balance").status == "succeeded"
    finally:
        harness.close()
    assert setup.ran == ["read_balance"]


def test_a_denied_action_never_asks_for_approval(setup: Setup) -> None:
    setup.managed.write_text("deny_actions: [wire_abroad]\n")
    harness = setup.harness(
        policy=StaticPolicy(PolicyOutcome.REQUIRE_APPROVAL, "ask a human", "ask")
    )
    try:
        result = call(harness, "wire_abroad")
        assert result.status == "denied"
        assert harness.approvals.pending() == []
        with harness.store.read() as tx:
            execution = tx.action_executions.get(id=result.action_execution_id)
        assert execution is not None and execution.state is ActionState.DENIED
    finally:
        harness.close()


def test_globs_match_whole_names_case_sensitively(setup: Setup) -> None:
    setup.managed.write_text('deny_actions: ["delete_*", Read_Balance]\n')
    harness = setup.harness()
    try:
        assert call(harness, "delete_user").status == "denied"
        assert call(harness, "undelete_user").status == "succeeded"  # the whole name must match
        assert call(harness, "read_balance").status == "succeeded"  # case matters
    finally:
        harness.close()


def test_every_layer_adds_to_the_list(setup: Setup) -> None:
    setup.managed.write_text("deny_actions: [wire_abroad]\n")
    setup.project.write_text(PROJECT + 'deny_actions: ["delete_*", wire_abroad]\n')
    setup.local.write_text("deny_actions: [read_balance]\n")
    layered = load_layered_config(setup.project, managed_path=setup.managed)
    assert layered.config.deny_actions == ["wire_abroad", "delete_*", "read_balance"]
    harness = setup.harness()
    try:
        for name in ("wire_abroad", "delete_user", "read_balance"):
            assert call(harness, name).status == "denied"
        assert call(harness, "undelete_user").status == "succeeded"
    finally:
        harness.close()


def test_without_deny_actions_nothing_changes(setup: Setup) -> None:
    harness = setup.harness()
    try:
        assert harness.gateway.deny_actions == ()
        assert call(harness, "wire_abroad").status == "succeeded"
    finally:
        harness.close()


def test_an_action_registered_after_loading_is_still_denied(setup: Setup) -> None:
    setup.managed.write_text('deny_actions: ["export_*"]\n')
    harness = setup.harness()  # config loaded here
    try:

        @harness.action("export_all")
        async def export_all() -> dict[str, str]:  # registered afterwards
            setup.ran.append("export_all")
            return {}

        harness.add_policy(Policy(name="allow_export", action="export_all"))
        assert call(harness, "export_all").status == "denied"
    finally:
        harness.close()
    assert "export_all" not in setup.ran


def test_the_deny_list_is_part_of_the_config_hash(setup: Setup) -> None:
    def config_hash() -> str:
        harness = setup.harness()
        try:
            return harness.config_hash()
        finally:
            harness.close()

    before = config_hash()
    setup.managed.write_text("deny_actions: [wire_abroad]\n")
    assert config_hash() != before


@pytest.mark.parametrize("pattern", ["", "wire abroad", "wire;rm", "x" * 65, "café"])
def test_bad_patterns_are_refused(setup: Setup, pattern: str) -> None:
    setup.managed.write_text(f"deny_actions: [{pattern!r}]\n")
    with pytest.raises(ConfigError) as caught:
        load_layered_config(setup.project, managed_path=setup.managed)
    assert "deny_actions" in str(caught.value)


def test_a_harness_without_a_config_has_no_deny_list(tmp_path: Path) -> None:
    harness = Harness.sqlite(tmp_path / "db.sqlite")
    try:
        assert harness.gateway.deny_actions == ()
    finally:
        harness.close()
