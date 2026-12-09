"""Policy engine (H-09, FR-04): deterministic ALLOW / DENY / REQUIRE_APPROVAL."""

import asyncio
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from agentic_harness_core import Harness
from agentic_harness_core.core.enums import PolicyOutcome
from agentic_harness_core.core.errors import HarnessError, PolicyConfigurationError
from agentic_harness_core.core.models import ActionDefinition, Agent, ArgumentLimit, Policy, Run
from agentic_harness_core.core.policy import ALLOW_ALL, PolicyEngine, PolicyVerdict

ALLOW, DENY, APPROVAL = PolicyOutcome.ALLOW, PolicyOutcome.DENY, PolicyOutcome.REQUIRE_APPROVAL

AGENT = Agent(name="bank-agent")
RUN = Run(agent_id=AGENT.id)
TRANSFER = ActionDefinition(
    name="transfer_money",
    input_schema={"type": "object", "properties": {"amount": {}, "to_account": {}}},
)


def verdict(engine: PolicyEngine, action: ActionDefinition = TRANSFER, agent: Agent = AGENT,
            **arguments: Any) -> PolicyVerdict:  # fmt: skip
    args = {"amount": 100, "to_account": "PK-1", **arguments}
    return engine.evaluate(run=RUN, agent=agent, action=action, arguments=args)


def engine_with(*policies: Policy) -> PolicyEngine:
    engine = PolicyEngine()
    for policy in policies:
        engine.add(policy)
    return engine


# --- default deny -----------------------------------------------------------------------


def test_no_policy_means_deny() -> None:
    v = verdict(PolicyEngine())
    assert v.outcome is DENY
    assert v.policy_name == "default_deny"
    assert "no policy" in v.reason


def test_policy_for_another_action_does_not_apply() -> None:
    v = verdict(engine_with(Policy(name="reads", action="get_balance")))
    assert v.outcome is DENY


# --- effects ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("deny", "approval", "expected"),
    [(False, False, ALLOW), (True, False, DENY), (False, True, APPROVAL)],
)
def test_base_outcome(deny: bool, approval: bool, expected: PolicyOutcome) -> None:
    policy = Policy(name="p", action="transfer_money", deny=deny, approval_required=approval)
    v = verdict(engine_with(policy))
    assert v.outcome is expected
    assert v.policy_name == "p"
    assert v.reason


def test_deny_and_approval_together_are_refused() -> None:
    with pytest.raises(ValidationError):
        Policy(name="p", deny=True, approval_required=True)


def test_policy_attached_from_the_action() -> None:
    action = TRANSFER.model_copy(update={"policy": "sensitive"})
    v = verdict(engine_with(Policy(name="sensitive", approval_required=True)), action=action)
    assert v.outcome is APPROVAL
    assert v.policy_name == "sensitive"


def test_action_naming_a_missing_policy_is_denied() -> None:
    action = TRANSFER.model_copy(update={"policy": "nonexistent"})
    v = verdict(engine_with(Policy(name="t", action="transfer_money")), action=action)
    assert v.outcome is DENY
    assert "nonexistent" in v.reason


# --- numeric limits --------------------------------------------------------------------------


def limit_policy(**limit: Any) -> Policy:  # Any: tests pass deliberately invalid values
    return Policy(name="limits", action="transfer_money",
                  limits=(ArgumentLimit(argument="amount", **limit),))  # fmt: skip


@pytest.mark.parametrize(
    ("amount", "expected"),
    [(10_000, ALLOW), (10_001, APPROVAL), (0, DENY), (-5, DENY)],
)
def test_limits(amount: int, expected: PolicyOutcome) -> None:
    engine = engine_with(
        limit_policy(max=10_000),  # over → approval (the default)
        Policy(name="positive", action="transfer_money",
               limits=(ArgumentLimit(argument="amount", min=1, exceeded=PolicyOutcome.DENY),)),
    )  # fmt: skip
    assert verdict(engine, amount=amount).outcome is expected


def test_limit_with_deny() -> None:
    assert verdict(engine_with(limit_policy(max=10, exceeded=DENY)), amount=11).outcome is DENY


def test_limit_reason_names_the_argument_and_bound() -> None:
    v = verdict(engine_with(limit_policy(max=10_000)), amount=50_000)
    assert "amount" in v.reason
    assert "10000" in v.reason or "10,000" in v.reason


def test_limit_reason_keeps_fractions() -> None:
    v = verdict(engine_with(limit_policy(max=0.5)), amount=1)
    assert "0.5" in v.reason


@pytest.mark.parametrize("value", ["lots", True, None, [1], float("nan")])
def test_limit_on_non_number_fails_closed(value: object) -> None:
    assert verdict(engine_with(limit_policy(max=10)), amount=value).outcome is DENY


def test_limit_on_missing_argument_fails_closed() -> None:
    policy = Policy(name="typo", action="transfer_money",
                    limits=(ArgumentLimit(argument="amout", max=10),))  # fmt: skip
    v = verdict(engine_with(policy))
    assert v.outcome is DENY
    assert "amout" in v.reason


@pytest.mark.parametrize(
    "bad",
    [{}, {"max": 1, "exceeded": ALLOW}, {"min": 5, "max": 1}],
)
def test_invalid_limits_are_refused(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ArgumentLimit(argument="amount", **bad)


# --- allow lists and patterns ----------------------------------------------------------------


def test_allowed_values() -> None:
    engine = engine_with(Policy(name="known", action="transfer_money",
                                allowed_values={"to_account": ("PK-1", "PK-2")}))  # fmt: skip
    assert verdict(engine, to_account="PK-2").outcome is ALLOW
    v = verdict(engine, to_account="PK-EVIL")
    assert v.outcome is DENY
    assert "to_account" in v.reason


@pytest.mark.parametrize(("account", "expected"), [("PK-ABC1", ALLOW), ("AE-DXB", DENY),
                                                   ("PK-1; drop", DENY), (42, DENY)])  # fmt: skip
def test_patterns_must_match_the_whole_value(account: object, expected: PolicyOutcome) -> None:
    engine = engine_with(Policy(name="domestic", action="transfer_money",
                                patterns={"to_account": r"PK-[A-Z0-9]+"}))  # fmt: skip
    assert verdict(engine, to_account=account).outcome is expected


def test_invalid_pattern_is_refused() -> None:
    with pytest.raises(ValidationError):
        Policy(name="bad", patterns={"to_account": "PK-("})


# --- context: which agents --------------------------------------------------------------------


def test_agent_restriction() -> None:
    engine = engine_with(Policy(name="only_bank", action="transfer_money",
                                agents=frozenset({"bank-agent"})))  # fmt: skip
    assert verdict(engine).outcome is ALLOW
    v = verdict(engine, agent=Agent(name="intern-bot"))
    assert v.outcome is DENY
    assert "intern-bot" in v.reason


# --- Python-defined checks -----------------------------------------------------------------------


def test_custom_check() -> None:
    def business_hours(run: Run, agent: Agent, arguments: Mapping[str, object]) -> Any:
        return (APPROVAL, "outside business hours") if arguments["amount"] == 7 else None

    engine = PolicyEngine()
    engine.add(Policy(name="hours", action="transfer_money"), check=business_hours)
    assert verdict(engine).outcome is ALLOW
    v = verdict(engine, amount=7)
    assert (v.outcome, v.reason) == (APPROVAL, "outside business hours")


def test_custom_check_cannot_loosen_other_rules() -> None:
    engine = PolicyEngine()
    engine.add(Policy(name="lenient", action="transfer_money", deny=True),
               check=lambda run, agent, args: (ALLOW, "fine by me"))  # fmt: skip
    assert verdict(engine).outcome is DENY


# --- combining policies ---------------------------------------------------------------


def test_most_restrictive_wins_and_is_recorded() -> None:
    engine = engine_with(
        Policy(name="base", version=4, action="transfer_money"),
        Policy(name="big_ones", version=2, action="transfer_money",
               limits=(ArgumentLimit(argument="amount", max=1000),)),
    )  # fmt: skip
    assert verdict(engine, amount=10).policy_name in {"base", "big_ones"}
    v = verdict(engine, amount=5000)
    assert (v.outcome, v.policy_name, v.policy_version) == (APPROVAL, "big_ones", 2)


def test_evaluation_is_deterministic() -> None:
    engine = engine_with(limit_policy(max=10))
    assert {verdict(engine, amount=50) for _ in range(20)} == {verdict(engine, amount=50)}


def test_duplicate_policy_names_are_refused(tmp_path: Path) -> None:
    engine = engine_with(Policy(name="p"))
    with pytest.raises(PolicyConfigurationError):
        engine.add(Policy(name="p", version=2))
    h = Harness.sqlite(tmp_path / "d.db")
    h.add_policy(Policy(name="p"))
    with pytest.raises(PolicyConfigurationError):
        h.add_policy(Policy(name="p", version=2))
    with h.store.read() as tx:
        assert tx.policies.get(name="p", version=2) is None  # refused before it was stored
    h.close()


# --- through the harness: recorded decisions and fail closed -------------------------


@pytest.fixture
def harness(tmp_path: Path) -> Iterator[Harness]:
    h = Harness.sqlite(tmp_path / "h.db")
    h.register_agent(name="bank-agent")

    @h.action()
    async def transfer_money(amount: int, to_account: str) -> dict[str, Any]:
        return {"ok": True}

    yield h
    h.close()


def call(harness: Harness, **args: Any) -> Any:
    async def main() -> Any:
        async with harness.run(agent="bank-agent") as run:
            return await run.call("transfer_money", {"amount": 5, "to_account": "PK-1", **args})

    return asyncio.run(main())


def test_every_decision_is_recorded_with_reason_and_version(harness: Harness) -> None:
    harness.add_policy(Policy(name="transfers", version=3, action="transfer_money",
                              limits=(ArgumentLimit(argument="amount", max=10),)))  # fmt: skip
    assert call(harness, amount=5).status == "succeeded"
    assert call(harness, amount=50).status == "expired"  # no approvers registered
    with harness.store.read() as tx:
        decisions = tx.policy_decisions.find()
    assert [(d.outcome, d.policy_name, d.policy_version) for d in decisions] == [
        (ALLOW, "transfers", 3), (APPROVAL, "transfers", 3),
    ]  # fmt: skip
    assert all(d.reason for d in decisions)


def test_failing_custom_check_fails_closed(harness: Harness) -> None:
    def broken(run: Run, agent: Agent, arguments: Mapping[str, object]) -> Any:
        raise RuntimeError("bug in a rule")

    harness.add_policy(Policy(name="t", action="transfer_money"), check=broken)
    result = call(harness)
    with harness.store.read() as tx:
        [decision] = tx.policy_decisions.find()
    assert result.status == "denied"
    assert decision.outcome is DENY
    assert decision.policy_name == "fail_closed"


def test_policies_are_persisted(harness: Harness) -> None:
    policy = Policy(name="t", action="transfer_money")
    harness.add_policy(policy)
    with harness.store.read() as tx:
        assert tx.policies.get(name="t", version=1) == policy


def test_changed_policy_needs_a_new_version(tmp_path: Path) -> None:
    h = Harness.sqlite(tmp_path / "v.db")
    h.add_policy(Policy(name="t", action="transfer_money"))
    h.close()
    h = Harness.sqlite(tmp_path / "v.db")
    h.add_policy(Policy(name="t", action="transfer_money"))  # same: fine
    h.close()
    h = Harness.sqlite(tmp_path / "v.db")
    with pytest.raises(PolicyConfigurationError, match="version"):
        h.add_policy(Policy(name="t", action="transfer_money", deny=True))
    h.add_policy(Policy(name="t", version=2, action="transfer_money", deny=True))
    h.close()


def test_add_policy_with_a_custom_evaluator_is_refused(tmp_path: Path) -> None:
    h = Harness.sqlite(tmp_path / "c.db", policy=ALLOW_ALL)
    with pytest.raises(HarnessError):
        h.add_policy(Policy(name="t"))
    h.close()


def test_unloadable_agent_fails_closed(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    """If the run's agent can't be loaded (foreign keys make this a damaged database), the
    policy can't be evaluated against it: DENY."""
    from agentic_harness_core.core.storage import sqlite

    harness.add_policy(Policy(name="t", action="transfer_money"))
    real_get = sqlite._Repository.get

    def get_without_agents(self: Any, **key: object) -> Any:
        return None if self._spec.table == "agents" else real_get(self, **key)

    async def main() -> Any:
        async with harness.run(agent="bank-agent") as run:
            monkeypatch.setattr(sqlite._Repository, "get", get_without_agents)
            result = await run.call("transfer_money", {"amount": 5, "to_account": "PK-1"})
            monkeypatch.undo()
            return result

    assert asyncio.run(main()).status == "denied"
    with harness.store.read() as tx:
        [decision] = tx.policy_decisions.find()
    assert decision.policy_name == "fail_closed"


def test_description_explains_the_decision() -> None:
    engine = engine_with(
        Policy(name="no_closing", action="close_account", deny=True,
               description="agents may never close accounts"),
        Policy(name="big", action="transfer_money", description="large payments need a human",
               limits=(ArgumentLimit(argument="amount", max=10),)),
    )  # fmt: skip
    close = ActionDefinition(name="close_account", input_schema={"type": "object"})
    assert verdict(engine, action=close).reason == "agents may never close accounts"
    assert verdict(engine, amount=50).reason == "amount above 10: large payments need a human"
    approval = engine_with(Policy(name="a", action="transfer_money", approval_required=True,
                                  description="every transfer needs a human"))  # fmt: skip
    assert verdict(approval).reason == "every transfer needs a human"


# --- scoping a policy to some agents (per-agent rules) --------------------------------------


PAYROLL, INVOICE, INTERN = (
    Agent(name="payroll-bot"),
    Agent(name="invoice-bot"),
    Agent(name="intern"),
)


def per_agent_engine() -> PolicyEngine:
    return engine_with(
        Policy(name="payroll", action="transfer_money",
               applies_to_agents=frozenset({"payroll-bot"}),
               limits=(ArgumentLimit(argument="amount", max=100_000),)),
        Policy(name="invoices", action="transfer_money",
               applies_to_agents=frozenset({"invoice-bot"}),
               limits=(ArgumentLimit(argument="amount", max=5_000),)),
    )  # fmt: skip


@pytest.mark.parametrize(
    ("agent", "amount", "expected", "policy"),
    [
        (PAYROLL, 50_000, ALLOW, "payroll"),  # the invoices policy doesn't block it
        (PAYROLL, 200_000, APPROVAL, "payroll"),
        (INVOICE, 4_000, ALLOW, "invoices"),
        (INVOICE, 50_000, APPROVAL, "invoices"),  # payroll's higher limit doesn't help it
    ],
)
def test_per_agent_limits(agent: Agent, amount: int, expected: PolicyOutcome, policy: str) -> None:
    v = verdict(per_agent_engine(), agent=agent, amount=amount)
    assert (v.outcome, v.policy_name) == (expected, policy)


def test_agent_outside_every_scope_gets_default_deny() -> None:
    v = verdict(per_agent_engine(), agent=INTERN)
    assert (v.outcome, v.policy_name) == (DENY, "default_deny")


def test_scoped_and_global_policies_combine() -> None:
    engine = engine_with(
        Policy(name="everyone", action="transfer_money", patterns={"to_account": r"PK-\w+"}),
        Policy(name="interns", action="transfer_money", applies_to_agents=frozenset({"intern"}),
               approval_required=True),
    )  # fmt: skip
    assert verdict(engine, agent=PAYROLL).outcome is ALLOW
    assert verdict(engine, agent=INTERN).outcome is APPROVAL
    assert verdict(engine, agent=INTERN, to_account="AE-1").outcome is DENY  # global rule holds
