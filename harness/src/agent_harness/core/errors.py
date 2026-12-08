"""Errors raised by the harness core (storage errors live in `core.storage.errors`)."""


class HarnessError(Exception):
    """Base class for harness errors."""


class AgentNotFoundError(HarnessError):
    """No agent is registered under that name."""


class AgentDisabledError(HarnessError):
    """The agent exists but is disabled, so it can't start runs."""


class InvalidTransitionError(HarnessError):
    """The requested state change isn't in the ADR-04 transition table."""


class StaleStateError(HarnessError):
    """The record changed since it was read (another process moved it on); re-read and retry."""
