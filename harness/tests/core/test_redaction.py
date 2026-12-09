"""Redaction (H-12, ADR-05): secret values never reach events, records, results or logs.

Plain secret arguments live only in the `sensitive_arguments` table. Everything else that
could carry one (an action's result, a policy reason, the agent's claim, a run's failure
reason, log records) has every known secret value replaced by `***`.
"""

import asyncio
import io
import logging
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated

import pytest
from pydantic import JsonValue

from agentic_harness_core import Harness
from agentic_harness_core.core.actions import REDACTED, SECRET, Secret
from agentic_harness_core.core.enums import PolicyOutcome
from agentic_harness_core.core.models import Agent, Policy, Run
from agentic_harness_core.core.redaction import SecretFilter, SecretValues, scrub

KEY = "sk-live-7f3a9c2e"
PIN = 482913


# --- scrub ------------------------------------------------------------------------------


def test_scrub_replaces_secrets_inside_any_json_value() -> None:
    secrets = SecretValues()
    secrets.add(KEY)
    secrets.add(PIN)
    value: JsonValue = {
        "note": f"used {KEY} twice: {KEY}",
        "nested": [{"pin": PIN}, f"pin={PIN}", 7, None, True],
        "plain": "nothing secret",
    }
    assert scrub(value, secrets) == {
        "note": "used *** twice: ***",
        "nested": [{"pin": REDACTED}, "pin=***", 7, None, True],
        "plain": "nothing secret",
    }


def test_scrub_with_no_secrets_returns_the_value_unchanged() -> None:
    value: JsonValue = {"a": ["b", 1]}
    assert scrub(value, SecretValues()) == value


def test_secret_values_collect_nested_leaves_and_ignore_empty_ones() -> None:
    secrets = SecretValues()
    secrets.add({"user": "alice-secret", "codes": [1234, "abcd"], "flag": True})
    secrets.add("")
    secrets.add(None)
    assert scrub("alice-secret 1234 abcd True", secrets) == "*** *** *** True"
    assert len(secrets) == 3  # booleans, None and "" are not secrets worth hiding


def test_longer_secrets_are_replaced_before_their_prefixes() -> None:
    secrets = SecretValues()
    secrets.add("abc")
    secrets.add("abcdef")
    assert scrub("x abcdef y abc", secrets) == "x *** y ***"


# --- log filter ---------------------------------------------------------------------------


def _logger_with_filter(secrets: SecretValues) -> tuple[logging.Logger, io.StringIO]:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(SecretFilter(secrets))
    logger = logging.getLogger(f"redaction-test-{id(stream)}")
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    return logger, stream


def test_log_filter_scrubs_messages_args_and_tracebacks() -> None:
    secrets = SecretValues()
    secrets.add(KEY)
    logger, stream = _logger_with_filter(secrets)

    logger.info("calling bank with %s", KEY)
    logger.info(f"inline {KEY}")
    try:
        raise ValueError(f"bad key {KEY}")
    except ValueError:
        logger.exception("failed")
    logger.info("stack", stack_info=True)

    out = stream.getvalue()
    assert KEY not in out
    assert "calling bank with ***" in out
    assert "inline ***" in out
    assert "ValueError: bad key ***" in out


def test_log_filter_never_drops_records() -> None:
    logger, stream = _logger_with_filter(SecretValues())
    logger.info("hello %s", "world")
    assert stream.getvalue() == "hello world\n"


# --- through the harness ------------------------------------------------------------------


def _echo_check(
    run: Run, agent: Agent, arguments: Mapping[str, object]
) -> tuple[PolicyOutcome, str] | None:
    """A careless check that puts an argument value into its reason."""
    return PolicyOutcome.REQUIRE_APPROVAL, f"key {arguments['api_key']} needs a look"


def build(tmp_path: Path) -> Harness:
    harness = Harness.sqlite(tmp_path / "h.db")
    harness.register_agent(name="bot")

    @harness.action()
    async def leaky(api_key: Secret, pin: Annotated[int, SECRET], amount: int) -> dict[str, object]:
        """Returns its secrets: a careless action."""
        logging.getLogger("bank").warning("using %s and pin %s", api_key, pin)
        return {"echo": f"key={api_key}", "pin": pin, "amount": amount}

    @harness.action()
    async def careful_check(api_key: Secret) -> dict[str, object]:
        """Guarded by a policy check that echoes the key."""
        return {}

    harness.add_policy(Policy(name="leaky_ok", action="leaky"))
    harness.add_policy(Policy(name="checked", action="careful_check"), check=_echo_check)
    return harness


def everything_but_sensitive_arguments(db: Path) -> str:
    conn = sqlite3.connect(db)
    tables = [
        name
        for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        if name != "sensitive_arguments"
    ]
    dump = "\n".join(
        repr(row)
        for table in tables
        for row in conn.execute(f"SELECT * FROM {table}")  # noqa: S608
    )
    conn.close()
    return dump


def test_secrets_never_leave_the_sensitive_store(tmp_path: Path) -> None:
    harness = build(tmp_path)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    harness.redact_logs(handler)
    bank = logging.getLogger("bank")
    bank.addHandler(handler)
    try:

        async def main() -> list[object]:
            async with harness.run(agent="bot") as run:
                ok = await run.call("leaky", {"api_key": KEY, "pin": PIN, "amount": 5})
                waiting = await run.call("careful_check", {"api_key": KEY})
                run.complete(claimed_result={"summary": f"done with {KEY}", "pin": PIN})
            return [ok, waiting]

        ok, waiting = asyncio.run(main())
    finally:
        bank.removeHandler(handler)

    # What the agent gets back.
    assert ok.result == {"echo": "key=***", "pin": REDACTED, "amount": 5}  # type: ignore[attr-defined]
    assert waiting.error.message.startswith("key *** needs a look;")  # type: ignore[attr-defined]
    for reply in (ok, waiting):
        assert KEY not in reply.model_dump_json()  # type: ignore[attr-defined]

    # What is stored, and what was logged.
    harness.close()
    stored = everything_but_sensitive_arguments(tmp_path / "h.db")
    assert KEY not in stored
    assert str(PIN) not in stored
    assert "key=***" in stored  # the result was kept, only the secret removed
    logged = stream.getvalue()
    assert "using *** and pin ***" in logged
    assert KEY not in logged

    # The plain values are still there for the approver (ADR-05).
    conn = sqlite3.connect(tmp_path / "h.db")
    (plain,) = conn.execute("SELECT data FROM sensitive_arguments LIMIT 1").fetchone()
    conn.close()
    assert KEY in plain


def test_run_failure_reason_is_scrubbed(tmp_path: Path) -> None:
    harness = build(tmp_path)

    async def main() -> None:
        async with harness.run(agent="bot") as run:
            await run.call("leaky", {"api_key": KEY, "pin": PIN, "amount": 1})
            run.fail(f"gave up after {KEY} was rejected")

    asyncio.run(main())
    harness.close()
    stored = everything_but_sensitive_arguments(tmp_path / "h.db")
    assert KEY not in stored
    assert "gave up after *** was rejected" in stored


def test_redact_logs_defaults_to_the_root_handlers(tmp_path: Path) -> None:
    harness = build(tmp_path)
    handler = logging.StreamHandler(io.StringIO())
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        harness.redact_logs()
        assert harness.log_filter in handler.filters
        harness.redact_logs()  # idempotent
        assert handler.filters.count(harness.log_filter) == 1
    finally:
        root.removeHandler(handler)
        harness.close()


def test_secrets_of_one_harness_do_not_leak_into_another(tmp_path: Path) -> None:
    (tmp_path / "one").mkdir()
    one = build(tmp_path / "one")
    two = Harness.sqlite(tmp_path / "two.db")

    async def main() -> None:
        async with one.run(agent="bot") as run:
            await run.call("leaky", {"api_key": KEY, "pin": PIN, "amount": 1})

    asyncio.run(main())
    assert scrub(KEY, one.secrets) == REDACTED
    assert scrub(KEY, two.secrets) == KEY
    one.close()
    two.close()


@pytest.mark.parametrize("value", [KEY, PIN])
def test_known_secrets_are_scrubbed_in_scalars(value: object) -> None:
    secrets = SecretValues()
    secrets.add(value)
    assert scrub(value, secrets) == REDACTED  # type: ignore[arg-type]


def test_other_secret_types_are_kept_as_text() -> None:
    from decimal import Decimal

    secrets = SecretValues()
    secrets.add(Decimal("4829.13"))
    assert scrub("balance 4829.13", secrets) == "balance ***"


def test_log_filter_survives_a_broken_format_string() -> None:
    secrets = SecretValues()
    secrets.add(KEY)
    logger, stream = _logger_with_filter(secrets)
    logger.info(f"key {KEY} and %s %s", "only one argument")
    out = stream.getvalue()
    assert out == "key *** and %s %s\n"
