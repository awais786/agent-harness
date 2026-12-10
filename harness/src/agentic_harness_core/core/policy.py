"""Policy evaluation (FR-04): deterministic ALLOW / DENY / REQUIRE_APPROVAL, no LLM.

The harness uses a `PolicyEngine` by default. With no policy for an action it denies the call
(default deny); if evaluation raises, the gateway records a DENY (fail closed).

    harness.add_policy(Policy(name="transfers", action="transfer_money",
                              limits=(ArgumentLimit(argument="amount", max=10_000),)))
    harness.add_policy(Policy(name="no_closing", action="close_account", deny=True))

A policy can be scoped to some agents with `applies_to_agents` (per-agent rules); an agent
no policy applies to is denied. Every applicable policy is evaluated and the most restrictive
outcome wins
(DENY > REQUIRE_APPROVAL > ALLOW); the decision names the policy and version that produced it.
A Python `check` can be attached to a policy for rules the declarative fields can't express
(e.g. business hours). It can only make the outcome stricter.

An evaluator is deterministic and does no I/O: it runs inside a short storage transaction.
Declarative YAML policies are deferred (spec FR-04).
"""

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

from agentic_harness_core.core.enums import PolicyOutcome
from agentic_harness_core.core.errors import PolicyConfigurationError
from agentic_harness_core.core.models import ActionDefinition, Agent, ArgumentLimit, Policy, Run

__all__ = [
    "ALLOW_ALL",
    "DENY_ALL",
    "PolicyCheck",
    "PolicyEngine",
    "PolicyEvaluator",
    "PolicyVerdict",
    "StaticPolicy",
]


@dataclass(frozen=True)
class PolicyVerdict:
    """A policy decision before it is recorded as a `PolicyDecision`."""

    outcome: PolicyOutcome
    reason: str
    policy_name: str
    policy_version: int = 1


class PolicyEvaluator(Protocol):
    def evaluate(
        self, *, run: Run, agent: Agent, action: ActionDefinition, arguments: Mapping[str, object]
    ) -> PolicyVerdict:
        """Decide on one action call. `arguments` are the plain validated arguments."""
        ...


PolicyCheck = Callable[[Run, Agent, Mapping[str, object]], tuple[PolicyOutcome, str] | None]
"""A Python rule: return (outcome, reason) to object, or None to have no objection."""


class StaticPolicy:
    """Returns the same outcome for every call. For tests and demos."""

    def __init__(self, outcome: PolicyOutcome, reason: str, name: str = "static") -> None:
        self._verdict = PolicyVerdict(outcome=outcome, reason=reason, policy_name=name)

    def evaluate(
        self, *, run: Run, agent: Agent, action: ActionDefinition, arguments: Mapping[str, object]
    ) -> PolicyVerdict:
        return self._verdict


DENY_ALL = StaticPolicy(PolicyOutcome.DENY, "no policy configured: default deny", "default_deny")
ALLOW_ALL = StaticPolicy(PolicyOutcome.ALLOW, "allow-all policy", "allow_all")

_STRICTNESS = {PolicyOutcome.ALLOW: 0, PolicyOutcome.REQUIRE_APPROVAL: 1, PolicyOutcome.DENY: 2}


def _strictest(verdicts: list[PolicyVerdict]) -> PolicyVerdict:
    """The most restrictive verdict; on a tie, the first (registration order)."""
    return max(verdicts, key=lambda v: _STRICTNESS[v.outcome])


def _number(value: float) -> str:
    return str(int(value)) if value.is_integer() else str(value)


def _check_limit(
    limit: ArgumentLimit, arguments: Mapping[str, object], description: str
) -> tuple[PolicyOutcome, str]:
    name = limit.argument
    why = f": {description}" if description else ""
    if name not in arguments:
        return PolicyOutcome.DENY, f"limit on {name!r}: argument missing"
    value = arguments[name]
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return PolicyOutcome.DENY, f"limit on {name!r}: not a number"
    if limit.max is not None and value > limit.max:
        return limit.exceeded, f"{name} above {_number(limit.max)}{why}"
    if limit.min is not None and value < limit.min:
        return limit.exceeded, f"{name} below {_number(limit.min)}{why}"
    return PolicyOutcome.ALLOW, f"{name} within limits"


def _evaluate_one(
    policy: Policy,
    check: PolicyCheck | None,
    run: Run,
    agent: Agent,
    arguments: Mapping[str, object],
) -> PolicyVerdict:
    def verdict(outcome: PolicyOutcome, reason: str) -> PolicyVerdict:
        return PolicyVerdict(outcome, reason, policy.name, policy.version)

    if policy.agents is not None and agent.name not in policy.agents:
        return verdict(PolicyOutcome.DENY, f"agent {agent.name!r} is not allowed")
    for name, allowed in policy.allowed_values.items():
        if arguments.get(name) not in allowed:
            return verdict(PolicyOutcome.DENY, f"{name} is not an allowed value")
    for name, pattern in policy.patterns.items():
        value = arguments.get(name)
        if not isinstance(value, str) or re.fullmatch(pattern, value) is None:
            return verdict(PolicyOutcome.DENY, f"{name} does not match the allowed pattern")

    if policy.deny:
        base = verdict(
            PolicyOutcome.DENY, policy.description or f"denied by policy {policy.name!r}"
        )
    elif policy.approval_required:
        base = verdict(
            PolicyOutcome.REQUIRE_APPROVAL,
            policy.description or f"policy {policy.name!r} needs approval",
        )
    else:
        base = verdict(PolicyOutcome.ALLOW, f"allowed by policy {policy.name!r}")
    results = [base]
    results += [
        verdict(*_check_limit(limit, arguments, policy.description)) for limit in policy.limits
    ]
    if check is not None:
        objection = check(run, agent, arguments)
        if objection is not None:
            results.append(verdict(PolicyOutcome(objection[0]), str(objection[1])))
    return _strictest(results)


class PolicyEngine:
    """Evaluates the configured `Policy` objects. With none applicable: default deny."""

    def __init__(self) -> None:
        self._policies: dict[str, tuple[Policy, PolicyCheck | None]] = {}

    def __contains__(self, name: object) -> bool:
        return name in self._policies

    def add(self, policy: Policy, *, check: PolicyCheck | None = None) -> None:
        if policy.name in self._policies:
            raise PolicyConfigurationError(f"policy {policy.name!r} is already configured")
        self._policies[policy.name] = (policy, check)

    def versions(self) -> list[tuple[str, int]]:
        """Each configured policy's name and version, sorted by name (for `config_hash`)."""
        return sorted((policy.name, policy.version) for policy, _ in self._policies.values())

    def evaluate(
        self, *, run: Run, agent: Agent, action: ActionDefinition, arguments: Mapping[str, object]
    ) -> PolicyVerdict:
        applicable = [
            (policy, check)
            for policy, check in self._policies.values()
            if (policy.action == action.name or policy.name == action.policy)
            and (policy.applies_to_agents is None or agent.name in policy.applies_to_agents)
        ]
        if action.policy is not None and action.policy not in self._policies:
            return PolicyVerdict(
                PolicyOutcome.DENY, f"policy {action.policy!r} is not configured", "default_deny"
            )
        if not applicable:
            return PolicyVerdict(
                PolicyOutcome.DENY,
                f"no policy for action {action.name!r}: default deny",
                "default_deny",
            )
        return _strictest([_evaluate_one(p, c, run, agent, arguments) for p, c in applicable])
