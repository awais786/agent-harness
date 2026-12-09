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


class ActionNotFoundError(HarnessError):
    """No action is registered under that name."""


class ActionRegistrationError(HarnessError):
    """An action can't be registered: bad signature, duplicate name or version conflict."""


class PolicyConfigurationError(HarnessError):
    """A policy can't be added: duplicate name, or changed without a version bump."""


class ActionInputError(HarnessError):
    """The arguments don't match the action's input schema.

    `errors` says which fields are wrong and why. It never contains the submitted values,
    which may be secrets (ADR-05).
    """

    def __init__(self, action: str, errors: list[dict[str, str]]) -> None:
        self.action = action
        self.errors = errors
        details = "; ".join(f"{e['loc'] or '(arguments)'}: {e['msg']}" for e in errors)
        super().__init__(f"invalid arguments for {action}: {details}")
