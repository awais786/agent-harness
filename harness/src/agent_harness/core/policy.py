"""Policy evaluation interface used by the Action Gateway (FR-04).

The policy engine (allow/deny lists, limits, context rules) arrives in H-09. Until a policy
is configured the harness uses DENY_ALL: nothing executes (default deny, fail closed).

An evaluator is deterministic and does no I/O: it runs inside a short storage transaction.
If it raises, the gateway records a DENY (fail closed).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from agent_harness.core.enums import PolicyOutcome
from agent_harness.core.models import ActionDefinition, Run

__all__ = ["ALLOW_ALL", "DENY_ALL", "PolicyEvaluator", "PolicyVerdict", "StaticPolicy"]


@dataclass(frozen=True)
class PolicyVerdict:
    """A policy decision before it is recorded as a `PolicyDecision`."""

    outcome: PolicyOutcome
    reason: str
    policy_name: str
    policy_version: int = 1


class PolicyEvaluator(Protocol):
    def evaluate(
        self, *, run: Run, action: ActionDefinition, arguments: Mapping[str, object]
    ) -> PolicyVerdict:
        """Decide on one action call. `arguments` are the plain validated arguments."""
        ...


class StaticPolicy:
    """Returns the same outcome for every call. For tests, demos and the default."""

    def __init__(self, outcome: PolicyOutcome, reason: str, name: str = "static") -> None:
        self._verdict = PolicyVerdict(outcome=outcome, reason=reason, policy_name=name)

    def evaluate(
        self, *, run: Run, action: ActionDefinition, arguments: Mapping[str, object]
    ) -> PolicyVerdict:
        return self._verdict


DENY_ALL = StaticPolicy(PolicyOutcome.DENY, "no policy configured: default deny", "default_deny")
ALLOW_ALL = StaticPolicy(PolicyOutcome.ALLOW, "allow-all policy", "allow_all")
