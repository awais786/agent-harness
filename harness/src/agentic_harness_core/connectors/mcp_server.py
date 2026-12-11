"""MCP server connector, stdio (H-23, #32): harness actions as MCP tools for any MCP client.

    harness = Harness.from_config("harness.yaml")
    ... @harness.action() functions and harness.add_policy(...) rules ...
    harness.mcp_server(agent="claude-code").run()

    # then, for example:  claude mcp add bank -- uv run python server.py

The client sees one tool per enabled action, with the action's schema. Every tool call goes
through the Action Gateway (`run.call`), and its outcome comes back as a tool result the model
can read: a denial, an approval wait or an error is never an exception. The functions stay in
this process; the agent's side only ever sees tools.

One MCP session is one run (it starts when the client connects and ends when it disconnects), so
budgets and the unknown-outcome guard cover the whole conversation. The agent is fixed here,
never chosen by the client, and the client sends no idempotency key: the gateway derives one per
call (ADR-08). Approvals block (ADR-07): the client's tool timeout must exceed
`approval_timeout_seconds` (for Claude Code, the `MCP_TOOL_TIMEOUT` environment variable).

Needs the `mcp` extra: `pip install "agentic-harness-core[mcp]"`.
"""

import json
from typing import Any

import anyio
import mcp.types as mcp_types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from agentic_harness_core.connectors.tool_schema import _body, _call
from agentic_harness_core.core.enums import FailureCategory
from agentic_harness_core.core.errors import AgentNotFoundError
from agentic_harness_core.core.gateway import GatewayError, GatewayResult, GatewayStatus
from agentic_harness_core.core.harness import Harness, RunContext

__all__ = ["McpServer"]


def _tool_result(result: GatewayResult) -> mcp_types.CallToolResult:
    """The gateway's answer as an MCP tool result: the same JSON the tool-schema connector
    sends (never the arguments), as text and as structured content."""
    body = _body(result)
    return mcp_types.CallToolResult(
        content=[mcp_types.TextContent(type="text", text=json.dumps(body))],
        structured_content=body,
        is_error=result.status is not GatewayStatus.SUCCEEDED,
    )


class McpServer:
    """Serves a harness's actions over MCP as one fixed agent. Made by `Harness.mcp_server`."""

    def __init__(self, harness: Harness, *, agent: str, name: str | None = None) -> None:
        with harness.store.read() as tx:
            if not tx.agents.find(where={"name": agent}):
                raise AgentNotFoundError(agent)
        self._harness = harness
        self._agent = agent
        project = harness.config.project.name if harness.config is not None else None
        self._name = name or project or "agent-harness"

    def run(self) -> None:
        """Serve one client over stdin/stdout until it disconnects (how MCP clients start a
        stdio server). Blocks."""
        anyio.run(self._serve_stdio)

    async def _serve_stdio(self) -> None:
        async with stdio_server() as (read_stream, write_stream):
            await self.serve(read_stream, write_stream)

    async def serve(self, read_stream: Any, write_stream: Any) -> None:
        """Serve one MCP connection on the given streams, as one run of the agent."""
        async with self._harness.run(agent=self._agent) as run:
            server: Server[Any] = Server(
                self._name,
                on_list_tools=self._list_tools,
                on_call_tool=self._tool_caller(run),
            )
            await server.run(read_stream, write_stream, server.create_initialization_options())

    async def _list_tools(
        self, _context: Any, _params: mcp_types.PaginatedRequestParams | None
    ) -> mcp_types.ListToolsResult:
        return mcp_types.ListToolsResult(
            tools=[
                mcp_types.Tool(
                    name=str(schema["name"]),
                    description=str(schema["description"]),
                    input_schema=dict(schema["input_schema"]),  # type: ignore[arg-type]
                )
                for schema in self._harness.actions.schemas()
            ]
        )

    def _tool_caller(self, run: RunContext) -> Any:
        async def call_tool(
            _context: Any, params: mcp_types.CallToolRequestParams
        ) -> mcp_types.CallToolResult:
            arguments: object = params.arguments if params.arguments is not None else {}
            try:
                result = await _call(run, params.name, arguments)
            except Exception as exc:  # never a crash or a traceback for the model; fail closed
                result = GatewayResult(
                    status=GatewayStatus.FAILED,
                    action=params.name,
                    error=GatewayError(
                        category=FailureCategory.RUNTIME,
                        message=f"the harness could not handle this call ({type(exc).__name__})",
                    ),
                )
            return _tool_result(result)

        return call_tool
