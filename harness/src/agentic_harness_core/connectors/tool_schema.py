"""Tool-schema connector (H-22, FR-14): for raw model loops (OpenAI, Anthropic, compatible APIs).

Export the registered actions as tool definitions, send them to the model, and pass every
tool call the model makes to `dispatch_*`, which goes through the Action Gateway and returns
the tool result to send back:

    tools = openai_tools(harness)
    ...model returns message.tool_calls...
    for call in message.tool_calls:
        messages.append(await dispatch_openai(run, call))

Works on plain dicts in each provider's wire format, so no SDK is needed (SDK objects can be
converted with `.model_dump()`). Denials and errors come back as tool results, so the model
can read why and adjust; enforcement is complete only if *every* tool call goes through here.
"""

import json
from collections.abc import Mapping
from typing import Any

from agentic_harness_core.core.enums import FailureCategory
from agentic_harness_core.core.gateway import GatewayError, GatewayResult, GatewayStatus
from agentic_harness_core.core.harness import Harness, RunContext

__all__ = ["anthropic_tools", "dispatch_anthropic", "dispatch_openai", "openai_tools"]


def openai_tools(harness: Harness) -> list[dict[str, Any]]:
    """Enabled actions as OpenAI Chat Completions `tools` entries."""
    return [
        {
            "type": "function",
            "function": {
                "name": schema["name"],
                "description": schema["description"],
                "parameters": schema["input_schema"],
            },
        }
        for schema in harness.actions.schemas()
    ]


def anthropic_tools(harness: Harness) -> list[dict[str, Any]]:
    """Enabled actions as Anthropic Messages API `tools` entries."""
    return [
        {
            "name": schema["name"],
            "description": schema["description"],
            "input_schema": schema["input_schema"],
        }
        for schema in harness.actions.schemas()
    ]


def _body(result: GatewayResult) -> dict[str, Any]:
    """What the model sees: the status plus the result or the error. Never the arguments.
    Shared with the MCP server connector, so the two always answer alike."""
    body: dict[str, Any] = {"status": result.status.value}
    if result.result is not None:
        body["result"] = result.result
    if result.error is not None:
        body["error"] = result.error.model_dump(mode="json")
    return body


def _content(result: GatewayResult) -> str:
    return json.dumps(_body(result))


def _unparseable(action: str, why: str) -> GatewayResult:
    """Arguments the model sent aren't a JSON object. Nothing is requested from the gateway."""
    return GatewayResult(
        status=GatewayStatus.FAILED,
        action=action,
        error=GatewayError(
            category=FailureCategory.INPUT_VALIDATION,
            message=f"tool arguments must be a JSON object ({why}); send them again",
        ),
    )


async def _call(run: RunContext, name: str, arguments: object) -> GatewayResult:
    if not isinstance(arguments, Mapping):
        return _unparseable(name, f"got {type(arguments).__name__}")
    return await run.call(name, arguments)


async def dispatch_openai(run: RunContext, tool_call: Mapping[str, Any]) -> dict[str, Any]:
    """Execute one OpenAI `tool_calls[]` entry through the gateway; return the `tool` message."""
    function = tool_call["function"]
    name = str(function["name"])
    raw = function.get("arguments") or ""
    try:
        arguments: object = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        result = _unparseable(name, "not valid JSON")
    else:
        result = await _call(run, name, arguments)
    return {"role": "tool", "tool_call_id": tool_call["id"], "content": _content(result)}


async def dispatch_anthropic(run: RunContext, tool_use: Mapping[str, Any]) -> dict[str, Any]:
    """Execute one Anthropic `tool_use` block through the gateway; return the `tool_result`."""
    result = await _call(run, str(tool_use["name"]), tool_use.get("input", {}))
    return {
        "type": "tool_result",
        "tool_use_id": tool_use["id"],
        "content": _content(result),
        "is_error": result.status is not GatewayStatus.SUCCEEDED,
    }
