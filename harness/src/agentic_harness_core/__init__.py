"""Agent Harness: an execution-control layer for AI agents.

The names a user needs are exported here; import them from `agentic_harness_core`."""

from importlib.metadata import version as _version

from agentic_harness_core.core.actions import Secret
from agentic_harness_core.core.config import ConfigError
from agentic_harness_core.core.enums import PolicyOutcome
from agentic_harness_core.core.failures import ExternalServiceError, OutcomeUnknownError
from agentic_harness_core.core.gateway import GatewayResult, current_idempotency_key
from agentic_harness_core.core.harness import Harness, RunContext
from agentic_harness_core.core.models import ArgumentLimit, Policy
from agentic_harness_core.core.policy import PolicyVerdict, StaticPolicy
from agentic_harness_core.core.reconciliation import ReconcileRequest, Reconciliation
from agentic_harness_core.core.verification import VerificationResult, VerifyRequest

__version__ = _version("agentic-harness-core")

__all__ = [
    "ArgumentLimit",
    "ConfigError",
    "ExternalServiceError",
    "GatewayResult",
    "Harness",
    "OutcomeUnknownError",
    "Policy",
    "PolicyOutcome",
    "PolicyVerdict",
    "ReconcileRequest",
    "Reconciliation",
    "RunContext",
    "Secret",
    "StaticPolicy",
    "VerificationResult",
    "VerifyRequest",
    "__version__",
    "current_idempotency_key",
]
