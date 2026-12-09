"""Redaction of secret values (H-12, ADR-05).

The gateway learns each secret argument's value when it validates a call, and adds it to the
harness's `SecretValues`. From then on, anything that could carry it out of the sensitive
store (an action's result, a policy reason, the agent's claim, a run's failure reason, a log
record) is passed through `scrub`, which replaces every known secret value with `***`.

Logs: the harness does not configure logging. Attach its filter to your handlers, after you
have set logging up:

    logging.basicConfig(level=logging.INFO)
    harness.redact_logs()            # every handler on the root logger
    harness.redact_logs(my_handler)  # or specific handlers

Limits: only values passed as secret arguments (`Secret`, `Annotated[T, SECRET]`) are known.
A secret the harness never saw, such as a key an action reads from its own environment, is
the action's to keep out of its result.
"""

import logging
import re
import threading
from typing import Final

from pydantic import JsonValue

__all__ = ["REDACTED", "SecretFilter", "SecretValues", "scrub", "scrub_object", "scrub_text"]

REDACTED: Final = "***"


class SecretValues:
    """The secret values seen so far, as text. Shared by a harness's gateway, runs and logs."""

    def __init__(self) -> None:
        self._values: set[str] = set()
        self._pattern: re.Pattern[str] | None = None
        self._lock = threading.Lock()

    def add(self, value: object) -> None:
        """Remember a secret argument's value: a string, a number, or every leaf of a
        list or dict. Booleans, None and empty strings say nothing secret and are skipped."""
        found: set[str] = set()
        _leaves(value, found)
        if found - self._values:
            with self._lock:
                self._values |= found
                self._pattern = None

    def __len__(self) -> int:
        return len(self._values)

    def pattern(self) -> re.Pattern[str] | None:
        with self._lock:
            if self._pattern is None and self._values:
                # Longest first, so a secret is never half-replaced through a shorter one.
                ordered = sorted(self._values, key=len, reverse=True)
                self._pattern = re.compile("|".join(re.escape(v) for v in ordered))
            return self._pattern

    def __contains__(self, text: object) -> bool:
        return text in self._values


def _leaves(value: object, found: set[str]) -> None:
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, str):
        if value:
            found.add(value)
    elif isinstance(value, int | float):
        found.add(str(value))
    elif isinstance(value, dict):
        for item in value.values():
            _leaves(item, found)
    elif isinstance(value, list | tuple):
        for item in value:
            _leaves(item, found)
    else:
        found.add(str(value))


def scrub_text(text: str, secrets: SecretValues) -> str:
    pattern = secrets.pattern()
    return text if pattern is None else pattern.sub(REDACTED, text)


def scrub(value: JsonValue, secrets: SecretValues) -> JsonValue:
    """A copy of a JSON value with every known secret replaced by `***`: inside strings,
    and numbers that equal a secret."""
    if not len(secrets):
        return value
    if isinstance(value, str):
        return scrub_text(value, secrets)
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int | float):
        return REDACTED if str(value) in secrets else value
    if isinstance(value, dict):
        return {key: scrub(item, secrets) for key, item in value.items()}
    return [scrub(item, secrets) for item in value]


def scrub_object(value: dict[str, JsonValue], secrets: SecretValues) -> dict[str, JsonValue]:
    """`scrub` for a JSON object, such as an action's result."""
    return {key: scrub(item, secrets) for key, item in value.items()}


class SecretFilter(logging.Filter):
    """A logging filter that replaces known secret values in a record's message, arguments,
    traceback and stack. It never drops a record."""

    def __init__(self, secrets: SecretValues) -> None:
        super().__init__()
        self.secrets = secrets

    def filter(self, record: logging.LogRecord) -> bool:
        if not len(self.secrets):
            return True
        try:
            message = record.getMessage()
        except Exception:  # a broken format string: keep what we can, without the arguments
            message = str(record.msg)
        record.msg = scrub_text(message, self.secrets)
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = scrub_text(record.exc_text, self.secrets)
        if record.stack_info:
            record.stack_info = scrub_text(record.stack_info, self.secrets)
        return True
