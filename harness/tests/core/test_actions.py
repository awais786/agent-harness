"""Action registration (H-07, FR-03, ADR-05)."""

from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, Any

import pytest
from pydantic import Field

from agentic_harness_core import Harness
from agentic_harness_core.core.actions import REDACTED, SECRET, Secret
from agentic_harness_core.core.errors import (
    ActionInputError,
    ActionNotFoundError,
    ActionRegistrationError,
)


@pytest.fixture
def harness(tmp_path: Path) -> Iterator[Harness]:
    h = Harness.sqlite(tmp_path / "harness.db")
    yield h
    h.close()


def register_transfer(harness: Harness, *, version: int = 1) -> None:
    @harness.action(name="transfer_money", version=version, timeout_seconds=10)
    async def transfer_money(
        amount: Annotated[int, Field(gt=0, le=1_000_000)],
        to_account: str,
        api_key: Secret,
        memo: str = "",
    ) -> dict[str, Any]:
        """Transfer money to another account."""
        return {"ok": True}


# --- registration --------------------------------------------------------------------


def test_register_builds_definition_from_signature(harness: Harness) -> None:
    register_transfer(harness)
    action = harness.actions.get("transfer_money")
    d = action.definition
    assert d.version == 1
    assert d.description == "Transfer money to another account."
    assert d.timeout_seconds == 10
    assert d.secret_fields == frozenset({"api_key"})
    props = d.input_schema["properties"]
    assert isinstance(props, dict)
    assert set(props) == {"amount", "to_account", "api_key", "memo"}
    assert d.input_schema["required"] == ["amount", "to_account", "api_key"]


def test_name_defaults_to_function_name(harness: Harness) -> None:
    @harness.action()
    async def get_weather(city: str) -> dict[str, Any]:
        return {"city": city}

    assert harness.actions.get("get_weather").definition.name == "get_weather"


def test_decorator_returns_the_function_unchanged(harness: Harness) -> None:
    async def get_weather(city: str) -> dict[str, Any]:
        return {"city": city}

    assert harness.action()(get_weather) is get_weather


def test_definition_is_persisted(harness: Harness) -> None:
    register_transfer(harness)
    with harness.store.read() as tx:
        stored = tx.action_definitions.get(name="transfer_money", version=1)
    assert stored == harness.actions.get("transfer_money").definition


def test_duplicate_name_is_refused(harness: Harness) -> None:
    register_transfer(harness)
    with pytest.raises(ActionRegistrationError, match="already registered"):
        register_transfer(harness)


@pytest.mark.parametrize(
    "source",
    [
        "def f(city: str) -> dict: ...",  # not async
        "async def f(city) -> dict: ...",  # missing annotation
        "async def f(*args: str) -> dict: ...",
        "async def f(**kwargs: str) -> dict: ...",
        "async def f(city: str, /) -> dict: ...",  # positional-only
    ],
)
def test_unsupported_signatures_are_refused(harness: Harness, source: str) -> None:
    namespace: dict[str, Any] = {}
    exec(source, namespace)  # noqa: S102 - fixed test sources
    with pytest.raises(ActionRegistrationError):
        harness.action(name="f")(namespace["f"])


def test_invalid_action_name_is_refused(harness: Harness) -> None:
    async def f(city: str) -> dict[str, Any]:
        return {}

    with pytest.raises(ActionRegistrationError):
        harness.action(name="has space")(f)


# --- version binding ------------------------------------------------------------------


def test_same_version_same_schema_registers_again_after_restart(tmp_path: Path) -> None:
    for _ in range(2):  # two processes / restarts registering the same code
        h = Harness.sqlite(tmp_path / "h.db")
        register_transfer(h)
        h.close()


def test_schema_change_without_version_bump_is_refused(tmp_path: Path) -> None:
    h = Harness.sqlite(tmp_path / "h.db")
    register_transfer(h)
    h.close()

    h = Harness.sqlite(tmp_path / "h.db")

    async def transfer_money(amount: int, to_account: str) -> dict[str, Any]:  # changed inputs
        return {}

    with pytest.raises(ActionRegistrationError, match="bump the version"):
        h.action(name="transfer_money", version=1)(transfer_money)
    h.close()


def test_schema_change_with_version_bump_is_accepted(tmp_path: Path) -> None:
    h = Harness.sqlite(tmp_path / "h.db")
    register_transfer(h)
    h.close()

    h = Harness.sqlite(tmp_path / "h.db")

    @h.action(name="transfer_money", version=2)
    async def transfer_money(amount: int, to_account: str) -> dict[str, Any]:
        return {}

    assert h.actions.get("transfer_money").definition.version == 2
    h.close()


# --- enable / disable -------------------------------------------------------------------


def test_disable_and_enable(harness: Harness) -> None:
    register_transfer(harness)
    harness.actions.set_enabled("transfer_money", enabled=False)
    assert not harness.actions.get("transfer_money").definition.enabled
    with harness.store.read() as tx:
        stored = tx.action_definitions.get(name="transfer_money", version=1)
    assert stored is not None
    assert not stored.enabled
    harness.actions.set_enabled("transfer_money", enabled=True)
    assert harness.actions.get("transfer_money").definition.enabled


def test_disabled_flag_survives_re_registration(tmp_path: Path) -> None:
    h = Harness.sqlite(tmp_path / "h.db")
    register_transfer(h)
    h.actions.set_enabled("transfer_money", enabled=False)
    h.close()
    h = Harness.sqlite(tmp_path / "h.db")
    register_transfer(h)  # app restart must not re-enable it
    assert not h.actions.get("transfer_money").definition.enabled
    h.close()


def test_unknown_action(harness: Harness) -> None:
    with pytest.raises(ActionNotFoundError):
        harness.actions.get("nope")
    with pytest.raises(ActionNotFoundError):
        harness.actions.set_enabled("nope", enabled=False)


# --- acceptance: invalid args rejected (before policy evaluation) -------------------------


GOOD = {"amount": 100, "to_account": "PK-123", "api_key": "sk-SECRET"}


def test_valid_arguments(harness: Harness) -> None:
    register_transfer(harness)
    args = harness.actions.get("transfer_money").validate(GOOD)
    assert args.model_dump() == {**GOOD, "memo": ""}


@pytest.mark.parametrize(
    "bad",
    [
        {**GOOD, "amount": "lots"},
        {**GOOD, "amount": 0},  # Field(gt=0)
        {**GOOD, "amount": 5_000_000},  # Field(le=...)
        {k: v for k, v in GOOD.items() if k != "to_account"},  # missing
        {**GOOD, "extra_field": 1},  # unknown argument
        {**GOOD, "api_key": 12345},  # wrong type for a secret
    ],
)
def test_invalid_arguments_are_rejected(harness: Harness, bad: dict[str, Any]) -> None:
    register_transfer(harness)
    with pytest.raises(ActionInputError):
        harness.actions.get("transfer_money").validate(bad)


def test_input_errors_never_echo_values(harness: Harness) -> None:
    """Pydantic errors include the input by default; a bad secret must not leak through."""
    register_transfer(harness)
    leaked = "sk-LEAKED-VALUE"
    with pytest.raises(ActionInputError) as info:
        harness.actions.get("transfer_money").validate({**GOOD, "amount": leaked})
    with pytest.raises(ActionInputError) as info2:
        harness.actions.get("transfer_money").validate({**GOOD, "api_key": [leaked]})
    for exc in (info.value, info2.value):
        assert leaked not in str(exc)
        assert leaked not in repr(exc.errors)
        assert exc.errors  # still says which field and why


# --- ADR-05 redaction of validated arguments ---------------------------------------------


def test_redacted_arguments_hide_secret_fields(harness: Harness) -> None:
    register_transfer(harness)
    action = harness.actions.get("transfer_money")
    redacted = action.redact(action.validate(GOOD))
    assert redacted == {"amount": 100, "to_account": "PK-123", "api_key": REDACTED, "memo": ""}


def test_secret_metadata_marker_works_on_any_type(harness: Harness) -> None:
    @harness.action()
    async def call_api(
        token: Annotated[bytes, SECRET], pin: Annotated[int, SECRET]
    ) -> dict[str, Any]:
        return {}

    assert harness.actions.get("call_api").definition.secret_fields == {"token", "pin"}


# --- acceptance: schema export for connectors ---------------------------------------------


def test_schema_export(harness: Harness) -> None:
    register_transfer(harness)

    @harness.action()
    async def get_weather(city: str) -> dict[str, Any]:
        """Current weather for a city."""
        return {}

    harness.actions.set_enabled("get_weather", enabled=False)
    exported = harness.actions.schemas()
    assert [s["name"] for s in exported] == ["transfer_money"]  # disabled actions hidden
    [transfer] = exported
    assert transfer["description"] == "Transfer money to another account."
    schema: Any = transfer["input_schema"]
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert schema["properties"]["amount"]["exclusiveMinimum"] == 0
    assert schema["properties"]["api_key"]["writeOnly"] is True
    assert "sk-" not in str(exported)


def test_unresolvable_type_hint_is_refused(harness: Harness) -> None:
    namespace: dict[str, Any] = {}
    exec("async def f(city: 'NoSuchType') -> dict: ...", namespace)  # noqa: S102
    with pytest.raises(ActionRegistrationError, match="type hints"):
        harness.action(name="f")(namespace["f"])


def test_registry_lists_actions_and_marker_reprs(harness: Harness) -> None:
    register_transfer(harness)
    assert [a.name for a in harness.actions] == ["transfer_money"]
    assert repr(SECRET) == "SECRET"
