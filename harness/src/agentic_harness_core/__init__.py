"""Agent Harness: an execution-control layer for AI agents."""

from agentic_harness_core.core.failures import ExternalServiceError, OutcomeUnknownError
from agentic_harness_core.core.gateway import current_idempotency_key
from agentic_harness_core.core.harness import Harness, RunContext
from agentic_harness_core.core.reconciliation import ReconcileRequest, Reconciliation
from agentic_harness_core.core.verification import VerificationResult, VerifyRequest

__version__ = "0.1.0.dev0"

__all__ = [
    "ExternalServiceError",
    "Harness",
    "OutcomeUnknownError",
    "ReconcileRequest",
    "Reconciliation",
    "RunContext",
    "VerificationResult",
    "VerifyRequest",
    "__version__",
    "current_idempotency_key",
]
