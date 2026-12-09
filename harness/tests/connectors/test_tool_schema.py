"""Tool-schema export and dispatcher (H-22): model tool calls -> gateway -> tool results."""

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from agentic_harness_core import Harness
from agentic_harness_core.connectors.tool_schema import (
    anthropic_tools,
    dispatch_anthropic,
    dispatch_openai,
    openai_tools,
)
from agentic_harness_core.core.actions import Secret
from agentic_harness_core.core.enums import ActionState, PolicyOutcome
from agentic_harness_core.core.policy import StaticPolicy


@pytest.fixture
def harness(tmp_path: Path) -> Iterator[Harness]:
    h = Harness.sqlite(tmp_path / "h.db", policy=StaticPolicy(PolicyOutcome.ALLOW, "ok"))
    h.register_agent(name="demo-agent")

    @h.action()
    async def transfer_money(amount: int, to_account: str, api_key: Secret) -> dict[str, Any]:
        """Transfer money to another account."""
        return {"transferred": amount, "to": to_account}

    @h.action()
    async def get_balance() -> dict[str, Any]:
        """Current balance."""
        return {"balance": 100}

    yield h
    h.close()


def run_with(harness: Harness, fn: Any) -> Any:
    async def main() -> Any:
        async with harness.run(agent="demo-agent") as run:
            return await fn(run)

    return asyncio.run(main())


# --- export -----------------------------------------------------------------------------


def test_openai_tools(harness: Harness) -> None:
    tools = openai_tools(harness)
    assert [t["function"]["name"] for t in tools] == ["transfer_money", "get_balance"]
    transfer = tools[0]
    assert transfer["type"] == "function"
    assert transfer["function"]["description"] == "Transfer money to another account."
    params = transfer["function"]["parameters"]
    assert params["type"] == "object"
    assert set(params["properties"]) == {"amount", "to_account", "api_key"}
    assert params["additionalProperties"] is False


def test_anthropic_tools(harness: Harness) -> None:
    tools = anthropic_tools(harness)
    assert [t["name"] for t in tools] == ["transfer_money", "get_balance"]
    assert tools[0]["description"] == "Transfer money to another account."
    assert tools[0]["input_schema"]["required"] == ["amount", "to_account", "api_key"]


def test_disabled_actions_are_not_exported(harness: Harness) -> None:
    harness.actions.set_enabled("transfer_money", enabled=False)
    assert [t["name"] for t in anthropic_tools(harness)] == ["get_balance"]
    assert [t["function"]["name"] for t in openai_tools(harness)] == ["get_balance"]


# --- acceptance: round trip, OpenAI format ---------------------------------------------------


def openai_call(name: str, arguments: str, call_id: str = "call_1") -> dict[str, Any]:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


def test_openai_round_trip(harness: Harness) -> None:
    call = openai_call(
        "transfer_money", json.dumps({"amount": 5, "to_account": "PK-1", "api_key": "sk-X"})
    )
    message = run_with(harness, lambda run: dispatch_openai(run, call))
    assert message["role"] == "tool"
    assert message["tool_call_id"] == "call_1"
    content = json.loads(message["content"])
    assert content == {"status": "succeeded", "result": {"transferred": 5, "to": "PK-1"}}
    with harness.store.read() as tx:
        [execution] = tx.action_executions.find()
    assert execution.state is ActionState.SUCCEEDED  # it really went through the gateway


def test_openai_denial_is_a_tool_result(harness: Harness) -> None:
    message = run_with(harness, lambda run: dispatch_openai(run, openai_call("rm_rf", "{}")))
    content = json.loads(message["content"])
    assert content["status"] == "denied"
    assert content["error"]["message"] == "unregistered action"


@pytest.mark.parametrize("bad", ["not json", "[1, 2]"])
def test_openai_unparseable_arguments(harness: Harness, bad: str) -> None:
    message = run_with(harness, lambda run: dispatch_openai(run, openai_call("get_balance", bad)))
    content = json.loads(message["content"])
    assert content["status"] == "failed"
    assert content["error"]["category"] == "input_validation"


def test_openai_empty_arguments_mean_none(harness: Harness) -> None:
    """Some models send "" instead of "{}" for tools without parameters."""
    message = run_with(harness, lambda run: dispatch_openai(run, openai_call("get_balance", "")))
    assert json.loads(message["content"])["status"] == "succeeded"


def test_openai_input_error_is_explained_without_values(harness: Harness) -> None:
    call = openai_call("transfer_money", json.dumps({"amount": "sk-LEAK", "to_account": "x"}))
    message = run_with(harness, lambda run: dispatch_openai(run, call))
    content = json.loads(message["content"])
    assert content["status"] == "failed"
    assert "amount" in content["error"]["message"]
    assert "api_key" in content["error"]["message"]  # missing field named, so the model can fix it
    assert "sk-LEAK" not in message["content"]


# --- acceptance: round trip, Anthropic format ------------------------------------------------


def anthropic_block(name: str, payload: Any, block_id: str = "toolu_1") -> dict[str, Any]:
    return {"type": "tool_use", "id": block_id, "name": name, "input": payload}


def test_anthropic_round_trip(harness: Harness) -> None:
    block = anthropic_block(
        "transfer_money", {"amount": 5, "to_account": "PK-1", "api_key": "sk-X"}
    )
    result = run_with(harness, lambda run: dispatch_anthropic(run, block))
    assert result["type"] == "tool_result"
    assert result["tool_use_id"] == "toolu_1"
    assert result["is_error"] is False
    assert json.loads(result["content"]) == {
        "status": "succeeded",
        "result": {"transferred": 5, "to": "PK-1"},
    }


def test_anthropic_denial_is_an_error_result(harness: Harness) -> None:
    result = run_with(harness, lambda run: dispatch_anthropic(run, anthropic_block("rm_rf", {})))
    assert result["is_error"] is True
    assert json.loads(result["content"])["status"] == "denied"


def test_anthropic_non_object_input(harness: Harness) -> None:
    result = run_with(
        harness, lambda run: dispatch_anthropic(run, anthropic_block("get_balance", [1]))
    )
    assert result["is_error"] is True
    assert json.loads(result["content"])["error"]["category"] == "input_validation"


def test_results_never_include_secret_arguments(harness: Harness) -> None:
    block = anthropic_block(
        "transfer_money", {"amount": 5, "to_account": "PK-1", "api_key": "sk-X"}
    )
    result = run_with(harness, lambda run: dispatch_anthropic(run, block))
    assert "sk-X" not in result["content"]
