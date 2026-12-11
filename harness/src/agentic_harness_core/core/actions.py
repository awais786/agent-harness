"""Action registration (FR-03, ADR-05).

    @harness.action(name="transfer_money", version=1, timeout_seconds=10)
    async def transfer_money(amount: int, to_account: str, api_key: Secret) -> dict:
        ...

The function's signature becomes the action's input schema (Pydantic). Unknown arguments are
rejected. Mark secret inputs with `Secret` (a string) or `Annotated[T, SECRET]` (any type):
their values are redacted everywhere except the approver's view (ADR-05).

`hold_while_unknown=("symbol", "side")` holds new calls of the action, from any run, while an
earlier one with the same values for those arguments has an unknown outcome (ADR-08,
amended): for applications that start one run per command, where the in-run guard can't see
the earlier call. A person settles it with `harness.resolve(...)`.

`version` is part of the approval binding (FR-05). Registering a changed input schema under
an already-stored version is refused, so an approval can never silently cover different
inputs: bump the version instead.

Registering an action does not let anyone call it: only the Action Gateway (H-08) executes
registered actions, and the agent never receives the function itself (spec 6.4).
"""

import inspect
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Annotated, Any, Final, get_args, get_origin, get_type_hints

from pydantic import BaseModel, ConfigDict, ValidationError, create_model

from agentic_harness_core.core.errors import (
    ActionInputError,
    ActionNotFoundError,
    ActionRegistrationError,
)
from agentic_harness_core.core.models import ActionDefinition, JsonObject
from agentic_harness_core.core.redaction import REDACTED
from agentic_harness_core.core.storage import Store

__all__ = [
    "REDACTED",
    "SECRET",
    "ActionFunction",
    "ActionRegistry",
    "RegisteredAction",
    "Secret",
]

ActionFunction = Callable[..., Awaitable[Any]]


class _SecretMarker:
    def __repr__(self) -> str:
        return "SECRET"


SECRET: Final = _SecretMarker()
"""Metadata marker for a secret input: `Annotated[T, SECRET]`."""

Secret = Annotated[str, SECRET]
"""A secret string input, e.g. an API key."""

# REDACTED (imported above) is what a secret value becomes in events, logs and API responses.

_SUPPORTED_KINDS = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)


def _is_secret(annotation: object) -> bool:
    return get_origin(annotation) is Annotated and any(
        meta is SECRET for meta in get_args(annotation)[1:]
    )


@dataclass
class RegisteredAction:
    """A registered action: its stored definition, input model and the function itself."""

    definition: ActionDefinition
    function: ActionFunction = field(repr=False)
    input_model: type[BaseModel] = field(repr=False)
    hold_while_unknown: tuple[str, ...] = ()

    @property
    def name(self) -> str:
        return self.definition.name

    def validate(self, arguments: Mapping[str, object]) -> BaseModel:
        """Validate raw arguments (from the agent) against the input schema.

        Raises ActionInputError, which never includes the submitted values.
        """
        try:
            return self.input_model.model_validate(dict(arguments))
        except ValidationError as exc:
            errors = [
                {
                    "loc": ".".join(str(part) for part in e["loc"]),
                    "type": e["type"],
                    "msg": e["msg"],
                }
                for e in exc.errors(include_input=False, include_url=False, include_context=False)
            ]
            raise ActionInputError(self.name, errors) from None

    def redact(self, arguments: BaseModel) -> JsonObject:
        """JSON-safe copy of validated arguments with secret fields replaced by REDACTED."""
        data: JsonObject = arguments.model_dump(mode="json")
        for name in self.definition.secret_fields:
            data[name] = REDACTED  # every field is present: defaults are filled in
        return data


def _build_input_model(name: str, function: ActionFunction) -> tuple[type[BaseModel], set[str]]:
    if not inspect.iscoroutinefunction(function):
        raise ActionRegistrationError(f"action {name!r} must be an async function")
    try:
        hints = get_type_hints(function, include_extras=True)
    except Exception as exc:
        raise ActionRegistrationError(f"action {name!r}: can't resolve type hints: {exc}") from exc

    fields: dict[str, Any] = {}
    secrets: set[str] = set()
    for param in inspect.signature(function).parameters.values():
        if param.kind not in _SUPPORTED_KINDS:
            raise ActionRegistrationError(
                f"action {name!r}: parameter {param.name!r} must be a normal or keyword-only "
                "argument (no *args, **kwargs or positional-only)"
            )
        if param.name not in hints:
            raise ActionRegistrationError(
                f"action {name!r}: parameter {param.name!r} needs a type annotation"
            )
        annotation = hints[param.name]
        default = ... if param.default is inspect.Parameter.empty else param.default
        fields[param.name] = (annotation, default)
        if _is_secret(annotation):
            secrets.add(param.name)

    model = create_model(f"{name}_input", __config__=ConfigDict(extra="forbid"), **fields)
    return model, secrets


def _input_schema(model: type[BaseModel], secrets: set[str]) -> JsonObject:
    schema: dict[str, Any] = model.model_json_schema()
    for name in secrets:
        schema["properties"][name]["writeOnly"] = True  # JSON Schema: sent, never returned
    return schema


class ActionRegistry:
    """The actions registered in this process, backed by stored definitions."""

    def __init__(self, store: Store) -> None:
        self._store = store
        self._actions: dict[str, RegisteredAction] = {}

    def register(
        self,
        function: ActionFunction,
        *,
        name: str | None = None,
        version: int = 1,
        description: str | None = None,
        timeout_seconds: float | None = None,
        policy: str | None = None,
        enabled: bool = True,
        hold_while_unknown: tuple[str, ...] = (),
    ) -> RegisteredAction:
        """Register `function` as an action (see module docstring). Returns the registration.

        `enabled` only applies the first time this name and version is stored; afterwards the
        stored flag wins, so an application restart can't re-enable a disabled action.
        """
        action_name = name or function.__name__
        if action_name in self._actions:
            raise ActionRegistrationError(f"action {action_name!r} is already registered")
        model, secrets = _build_input_model(action_name, function)
        if isinstance(hold_while_unknown, str):
            raise ActionRegistrationError(
                f"action {action_name!r}: hold_while_unknown takes a tuple of names, e.g. "
                f"({hold_while_unknown!r},)"
            )
        not_parameters = sorted(set(hold_while_unknown) - set(model.model_fields))
        if not_parameters:
            raise ActionRegistrationError(
                f"action {action_name!r}: hold_while_unknown names {not_parameters}, which are "
                "not its parameters"
            )
        try:
            definition = ActionDefinition(
                name=action_name,
                version=version,
                description=description or inspect.getdoc(function) or "",
                input_schema=_input_schema(model, secrets),
                secret_fields=frozenset(secrets),
                timeout_seconds=timeout_seconds,
                enabled=enabled,
                policy=policy,
            )
        except ValidationError as exc:
            raise ActionRegistrationError(f"action {action_name!r}: {exc}") from None

        with self._store.transaction() as tx:
            stored = tx.action_definitions.get(name=action_name, version=version)
            if stored is None:
                tx.action_definitions.insert(definition)
            else:
                if (stored.input_schema, stored.secret_fields) != (
                    definition.input_schema,
                    definition.secret_fields,
                ):
                    raise ActionRegistrationError(
                        f"action {action_name!r} version {version} is already stored with a "
                        "different input schema; bump the version so existing approvals "
                        "can't apply to the new inputs"
                    )
                definition = definition.model_copy(update={"enabled": stored.enabled})
                tx.action_definitions.update(definition)

        action = RegisteredAction(definition=definition, function=function, input_model=model,
                                  hold_while_unknown=tuple(hold_while_unknown))  # fmt: skip
        self._actions[action_name] = action
        return action

    def get(self, name: str) -> RegisteredAction:
        try:
            return self._actions[name]
        except KeyError:
            raise ActionNotFoundError(name) from None

    def __iter__(self) -> Iterator[RegisteredAction]:
        return iter(self._actions.values())

    def set_enabled(self, name: str, *, enabled: bool) -> None:
        action = self.get(name)
        definition = action.definition.model_copy(update={"enabled": enabled})
        with self._store.transaction() as tx:
            tx.action_definitions.update(definition)
        action.definition = definition

    def schemas(self) -> list[JsonObject]:
        """Name, description and JSON Schema of each enabled action, for connectors."""
        return [
            {
                "name": action.definition.name,
                "description": action.definition.description,
                "input_schema": action.definition.input_schema,
            }
            for action in self._actions.values()
            if action.definition.enabled
        ]
