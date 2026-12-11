# MCP server connector, stdio (design) — #32 (H-23)

## Intent
Let any MCP client (Claude Code, Claude Desktop, the Claude Agent SDK, others) use a team's harness actions as MCP tools. Every tool call goes through the Action Gateway, and the agent's process never holds the real functions: they live in the MCP server process, which the team runs. This is the first connector of the "harness for any agent" promise; #33 (Agent SDK) and #34 (Claude Code) build on it.

## Goals
- `harness.mcp_server(agent="claude-code").run()` serves the registered actions over stdio.
- The client sees one MCP tool per enabled action, with the same schema the tool-schema connector sends.
- A tool call becomes `run.call(...)`. The result, a denial, an approval wait or an error comes back as a tool result the model can read, never an exception.
- **One run per MCP session** (chosen 2026-12-11): the run starts when the client connects and ends when it disconnects. Budgets, the unknown-outcome guard and `runs inspect` cover the whole conversation.
- Approvals block (ADR-07): the tool call waits for the decision.

## Non-goals
- HTTP transport. Newer MCP versions move to self-contained requests, so a lasting session to tie a run to is not guaranteed; that needs its own decision (a follow-up issue).
- Progress notifications while an approval waits.
- Resources, prompts, sampling, elicitation: tools only.
- Automatic `harness.recover()` at startup (see Decisions).

## Anti-goals
- The client or the model choosing the agent, the run, the idempotency key or `repeat`.
- Any path from a tool call to an action that skips the gateway.
- A crashed tool handler taking the server down, or a raw traceback reaching the model.
- Core importing `mcp`.

## Constraints
- Core must not import `mcp` (`test_import_boundary.py` enforces it); the connector lives in `connectors/`.
- MCP SDK 2.3 (`mcp>=2.3,<3`), as an optional extra: `agentic-harness-core[mcp]`.
- Security-sensitive (it routes agent calls into the gateway): tests first, human review.

## Approaches (chosen in conversation)
- **A. The SDK's low-level `Server` with `on_list_tools` / `on_call_tool`, stdio first (chosen).** Full control of tool results; reuses the action schemas the harness already generates.
- B. The SDK's high-level decorator API: a generated wrapper per action, schemas derived twice, less control of results.
- C. Our own MCP protocol code: no dependency, but the protocol changes fast (SDK 2.x already serves two eras).

## Decisions
- **Where.** `agentic_harness_core/connectors/mcp_server.py` (not `mcp.py`, to avoid confusion with the SDK package). `Harness.mcp_server(agent, *, name=None)` is a thin method that imports the connector lazily, so `harness.mcp_server(...)` works as the spec says and core still has no `mcp` import. Without the extra installed, it raises an `ImportError` that says `pip install "agentic-harness-core[mcp]"`.
- **Object.** `McpServer` with `.run()` (blocking: serves stdin/stdout until the client disconnects) and `async .serve(read_stream, write_stream)` (one connection on given streams: for tests and embedding).
- **Agent.** Fixed when the server is made; it must be registered (from the config or `register_agent`), checked at once, so a typo fails at startup rather than at the first call.
- **Run per connection.** `serve()` wraps the SDK's connection loop in `async with harness.run(agent=...)`: the client connecting is the run's start; a clean disconnect completes it; an error fails it; a cancel from the CLI wins (the stored state, as today). A server killed mid-session leaves the run open for `recover()`.
- **Tools.** `on_list_tools` returns `Tool(name, description, input_schema)` for each enabled action, from `harness.actions.schemas()` (the same source as `openai_tools`/`anthropic_tools`).
- **Calls.** `on_call_tool` passes `params.name` and `params.arguments` (`{}` if missing) to `run.call`. No idempotency key and no `repeat` from the client: the gateway derives a key per call (ADR-08).
- **Results.** `CallToolResult` with one `TextContent` holding the same JSON the tool-schema connector sends (`status`, plus `result` or `error`; never the arguments), the same dict as `structured_content`, and `is_error=True` unless the status is `succeeded`. The tool-schema connector's `_content` becomes a shared helper so the two never drift.
- **Unexpected errors** in the handler (should never happen: the gateway fails closed) become an `is_error` result naming the error type, never a traceback; the server keeps serving.
- **Approval waits.** The call blocks until decided or expired (ADR-07). Docs state that the client's tool timeout must exceed `approval_timeout_seconds` (for Claude Code, the `MCP_TOOL_TIMEOUT` environment variable).
- **No automatic `recover()`.** Several MCP servers (two Claude Code windows) can share one database; recovering at one server's start could expire another live session's waiting approval. Docs show calling `harness.recover(agent=...)` at startup when one server runs per database.
- **Packaging.** `[project.optional-dependencies] mcp = ["mcp>=2.3,<3"]`; `mcp` also in the dev dependency group so CI (`uv sync --locked`) runs the tests.
- **Example.** `examples/mcp_server.py`: the bank actions and rules served over stdio, with the `claude mcp add` line in its docstring.
- **Docs.** A guide section "Any MCP client (Claude Code, Claude Desktop, Agent SDK)": the server file, the client config, the timeout, recovery, and that only routed tools are controlled (the client's own tools, such as Claude Code's Bash, are not: that is #34). README and spec: MCP stdio built; HTTP planned.

## Tests first
In-memory (the SDK's memory transport, server and client in one process):
- `list_tools` lists exactly the enabled actions, with the action schemas.
- An allowed call returns `succeeded` and the result; a denied call returns `is_error` with the reason; a bad argument returns `failed` with the validation message; an unregistered tool returns `denied`.
- An approval: the call waits; an approver decides; the call returns the outcome. Rejected comes back as `rejected`.
- One run per connection: several calls in one connection share one run; two connections make two runs; a clean close completes the run; a CLI cancel makes later calls `denied`; a budget (`max_action_calls`) applies across the session.
- No client key: two identical calls both run (derived keys), as in a plain run.
- A handler error becomes an `is_error` result, and the next call still works.
- The client cancels a call while it waits for approval: handled as any cancelled gateway call is today (nothing runs later), and the session keeps working. (Claude's call while writing the design.)
- An unknown agent fails when the server is made.
Out of process (the acceptance criteria):
- A real stdio client spawns `examples/mcp_server.py` as a subprocess, lists the tools and calls one; the action ran in the server process only, and the records show it.
- Without the extra: `harness.mcp_server()` raises the install hint (simulated by hiding `mcp`).
- Core still has no `mcp` import (the existing boundary test, unchanged).
Mutation checks on the run wrapping, the result mapping and `is_error`.

## Left to the builder
- Exact names of helpers and the server's display name (default: the project name, else "agent-harness").
- Whether `.run()` uses `anyio.run` or `asyncio.run`, as long as stdio works with real clients.
- One issue (#32) and one PR; a follow-up issue for HTTP.
