"""MCP server connector, stdio (H-23, #32).

`harness.mcp_server(agent=...)` serves the registered actions as MCP tools. Every tool call goes
through the Action Gateway, and its outcome comes back as a tool result the model can read.
One MCP session is one run: it starts when the client connects and ends when it disconnects.
"""

import asyncio
import json
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.shared.memory import create_client_server_memory_streams
from mcp.types import CallToolResult, TextContent

from agentic_harness_core import ArgumentLimit, Harness, Policy, PolicyOutcome, RunContext
from agentic_harness_core.connectors.mcp_server import McpServer
from agentic_harness_core.core.enums import ActionState, ActorKind, RunState
from agentic_harness_core.core.errors import AgentNotFoundError
from agentic_harness_core.core.models import Principal

AGENT = "claude-code"
EXAMPLE = Path(__file__).parents[2] / "examples" / "mcp_server.py"


class Bank:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []


def build(db: Path, *, max_action_calls: int | None = None) -> tuple[Harness, Bank]:
    harness = Harness.sqlite(db, approval_timeout_seconds=30)
    harness.gateway.approval_poll_seconds = 0.01
    harness.register_agent(name=AGENT)
    harness.add_approver("alice")
    if max_action_calls is not None:
        harness.run_defaults = harness.run_defaults.model_copy(
            update={"max_action_calls": max_action_calls}
        )
    bank = Bank()

    @harness.action()
    async def transfer(amount: int, to: str) -> dict[str, object]:
        """Send money to an account."""
        bank.sent.append((amount, to))
        return {"sent": amount, "to": to}

    @harness.action()
    async def balance() -> dict[str, object]:
        """Read the balance."""
        return {"balance": 1000}

    harness.add_policy(Policy(name="reading", action="balance"))
    harness.add_policy(Policy(name="payments", action="transfer", limits=(
        ArgumentLimit(argument="amount", max=100),  # above: needs approval
    )))  # fmt: skip
    harness.add_policy(Policy(name="ceiling", action="transfer", limits=(
        ArgumentLimit(argument="amount", max=1000, exceeded=PolicyOutcome.DENY),
    )))  # fmt: skip
    return harness, bank


@pytest.fixture
def bank_harness(tmp_path: Path) -> Iterator[tuple[Harness, Bank]]:
    harness, bank = build(tmp_path / "h.db")
    yield harness, bank
    harness.close()


@asynccontextmanager
async def connected(server: McpServer) -> AsyncIterator[ClientSession]:
    """An MCP client connected to `server` in memory; disconnects when the block ends."""
    async with (
        create_client_server_memory_streams() as (client, served),
        anyio.create_task_group() as tasks,
    ):
        tasks.start_soon(server.serve, served[0], served[1])
        async with ClientSession(client[0], client[1]) as session:
            await session.initialize()
            yield session
        await client[1].aclose()  # the client hangs up: the server's connection ends


def body(result: CallToolResult) -> dict[str, Any]:
    (content,) = result.content
    assert isinstance(content, TextContent)
    parsed = json.loads(content.text)
    assert parsed == result.structured_content  # the same answer, as text and as data
    return dict(parsed)


def runs(harness: Harness) -> list[Any]:
    with harness.store.read() as tx:
        return tx.runs.find(order_by="created_at")


# --- tools -----------------------------------------------------------------------------------


def test_the_tools_are_the_actions(bank_harness: tuple[Harness, Bank]) -> None:
    harness, _ = bank_harness

    async def main() -> list[Any]:
        async with connected(harness.mcp_server(agent=AGENT)) as session:
            return (await session.list_tools()).tools

    tools = asyncio.run(main())
    expected = {s["name"]: s for s in harness.actions.schemas()}
    assert {t.name for t in tools} == set(expected) == {"transfer", "balance"}
    for tool in tools:
        assert tool.description == expected[tool.name]["description"]
        assert tool.input_schema == expected[tool.name]["input_schema"]


def test_a_disabled_action_is_not_a_tool(bank_harness: tuple[Harness, Bank]) -> None:
    harness, _ = bank_harness
    harness.actions.set_enabled("transfer", enabled=False)

    async def main() -> set[str]:
        async with connected(harness.mcp_server(agent=AGENT)) as session:
            return {t.name for t in (await session.list_tools()).tools}

    assert asyncio.run(main()) == {"balance"}


# --- calls -----------------------------------------------------------------------------------


def test_calls_go_through_the_gateway(bank_harness: tuple[Harness, Bank]) -> None:
    harness, bank = bank_harness

    async def main() -> list[CallToolResult]:
        async with connected(harness.mcp_server(agent=AGENT)) as session:
            return [
                await session.call_tool("transfer", {"amount": 50, "to": "ACME"}),
                await session.call_tool("transfer", {"amount": 5000, "to": "ACME"}),
                await session.call_tool("transfer", {"amount": "lots", "to": "ACME"}),
                await session.call_tool("delete_account", {"account": "A-1"}),
                await session.call_tool("balance", None),
            ]

    ok, huge, bad, unknown, read = asyncio.run(main())
    assert not ok.is_error and body(ok) == {"status": "succeeded",
                                            "result": {"sent": 50, "to": "ACME"}}  # fmt: skip
    assert huge.is_error and body(huge)["status"] == "denied"
    assert "amount above 1000" in body(huge)["error"]["message"]
    assert bad.is_error and body(bad)["status"] == "failed"
    assert "amount" in body(bad)["error"]["message"]
    assert unknown.is_error and body(unknown)["status"] == "denied"
    assert not read.is_error and body(read)["result"] == {"balance": 1000}
    assert bank.sent == [(50, "ACME")]


def test_the_model_never_sees_the_arguments_echoed(bank_harness: tuple[Harness, Bank]) -> None:
    harness, _ = bank_harness

    async def main() -> CallToolResult:
        async with connected(harness.mcp_server(agent=AGENT)) as session:
            return await session.call_tool("transfer", {"amount": 5000, "to": "SECRET-ACCT"})

    result = asyncio.run(main())
    assert "SECRET-ACCT" not in json.dumps(body(result))


def test_identical_calls_both_run(bank_harness: tuple[Harness, Bank]) -> None:
    """The client sends no key: the gateway derives one per call, as in a plain run."""
    harness, bank = bank_harness

    async def main() -> None:
        async with connected(harness.mcp_server(agent=AGENT)) as session:
            await session.call_tool("transfer", {"amount": 50, "to": "ACME"})
            await session.call_tool("transfer", {"amount": 50, "to": "ACME"})

    asyncio.run(main())
    assert bank.sent == [(50, "ACME"), (50, "ACME")]


def test_an_approval_blocks_until_decided(bank_harness: tuple[Harness, Bank]) -> None:
    harness, bank = bank_harness

    async def approver(decision: Any) -> None:
        for _ in range(1000):
            if harness.approvals.pending():
                break
            await asyncio.sleep(0.01)
        (approval,) = harness.approvals.pending()
        harness.approvals.decide(approval.id, decision, "alice")

    async def main() -> tuple[CallToolResult, CallToolResult]:
        async with connected(harness.mcp_server(agent=AGENT)) as session:
            deciding = asyncio.create_task(approver("approve"))
            yes = await session.call_tool("transfer", {"amount": 500, "to": "ACME"})
            await deciding
            deciding = asyncio.create_task(approver("reject"))
            no = await session.call_tool("transfer", {"amount": 600, "to": "ACME"})
            await deciding
            return yes, no

    yes, no = asyncio.run(main())
    assert body(yes)["status"] == "succeeded" and not yes.is_error
    assert body(no)["status"] == "rejected" and no.is_error
    assert bank.sent == [(500, "ACME")]


def test_a_call_cancelled_while_waiting_never_runs(bank_harness: tuple[Harness, Bank]) -> None:
    harness, bank = bank_harness

    async def main() -> CallToolResult:
        async with connected(harness.mcp_server(agent=AGENT)) as session:
            with anyio.move_on_after(0.3):  # the client gives up on the call
                await session.call_tool("transfer", {"amount": 500, "to": "ACME"})
            for _ in range(100):  # the server notices and stops waiting
                if not harness.approvals.pending():
                    break
                await asyncio.sleep(0.02)
            return await session.call_tool("balance", None)  # the session still works

    after = asyncio.run(main())
    assert body(after)["status"] == "succeeded"
    assert harness.approvals.pending() == []
    with harness.store.read() as tx:
        (execution,) = tx.action_executions.find(where={"action_name": "transfer"})
    assert execution.state is not ActionState.SUCCEEDED
    assert bank.sent == []


def test_a_handler_error_is_a_tool_error_not_a_crash(
    bank_harness: tuple[Harness, Bank], monkeypatch: pytest.MonkeyPatch
) -> None:
    harness, _ = bank_harness
    real_call = RunContext.call

    async def broken(self: RunContext, action: str, *args: Any, **kwargs: Any) -> Any:
        if action == "transfer":
            raise RuntimeError("boom with a secret: s3cret")
        return await real_call(self, action, *args, **kwargs)

    monkeypatch.setattr(RunContext, "call", broken)

    async def main() -> tuple[CallToolResult, CallToolResult]:
        async with connected(harness.mcp_server(agent=AGENT)) as session:
            failed = await session.call_tool("transfer", {"amount": 50, "to": "ACME"})
            after = await session.call_tool("balance", None)
            return failed, after

    failed, after = asyncio.run(main())
    assert failed.is_error and body(failed)["status"] == "failed"
    assert "RuntimeError" in body(failed)["error"]["message"]
    assert "s3cret" not in json.dumps(body(failed))  # the message is not echoed
    assert body(after)["status"] == "succeeded"


# --- one run per session ---------------------------------------------------------------------


def test_one_session_is_one_run(bank_harness: tuple[Harness, Bank]) -> None:
    harness, _ = bank_harness
    server = harness.mcp_server(agent=AGENT)

    async def session_with(calls: int) -> None:
        async with connected(server) as session:
            for _ in range(calls):
                await session.call_tool("balance", None)

    asyncio.run(session_with(3))
    asyncio.run(session_with(1))
    first, second = runs(harness)
    assert first.state is second.state is RunState.COMPLETED
    with harness.store.read() as tx:
        counts = [len(tx.action_executions.find(where={"run_id": r.id})) for r in (first, second)]
    assert counts == [3, 1]


def test_a_budget_covers_the_whole_session(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db", max_action_calls=2)

    async def main() -> list[CallToolResult]:
        async with connected(harness.mcp_server(agent=AGENT)) as session:
            return [await session.call_tool("transfer", {"amount": 10, "to": "A"}) for _ in "abc"]

    results = asyncio.run(main())
    assert [body(r)["status"] for r in results] == ["succeeded", "succeeded", "denied"]
    assert "budget" in body(results[2])["error"]["message"]
    assert len(bank.sent) == 2
    harness.close()


def test_a_cancel_from_the_cli_stops_the_session(bank_harness: tuple[Harness, Bank]) -> None:
    harness, bank = bank_harness

    async def main() -> CallToolResult:
        async with connected(harness.mcp_server(agent=AGENT)) as session:
            await session.call_tool("balance", None)
            (run,) = runs(harness)
            harness.commands.cancel(run.id, Principal(kind=ActorKind.HUMAN, id="alice"))
            return await session.call_tool("transfer", {"amount": 10, "to": "A"})

    after = asyncio.run(main())
    assert after.is_error and body(after)["status"] == "denied"
    assert bank.sent == []
    (run,) = runs(harness)
    assert run.state is RunState.CANCELLED  # the stored end state wins over a clean close


def test_run_serves_stdio_as_one_run(
    bank_harness: tuple[Harness, Bank], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`run()` serves stdin/stdout: here a client that connects and hangs up at once."""
    import agentic_harness_core.connectors.mcp_server as module

    @asynccontextmanager
    async def silent_stdio() -> AsyncIterator[tuple[Any, Any]]:
        async with create_client_server_memory_streams() as (client, served):
            await client[1].aclose()  # the client side closes: end of input
            yield served

    monkeypatch.setattr(module, "stdio_server", silent_stdio)
    harness, _ = bank_harness
    harness.mcp_server(agent=AGENT).run()  # returns once the client is gone
    (run,) = runs(harness)
    assert run.state is RunState.COMPLETED


def test_the_server_name_is_the_project_name(tmp_path: Path) -> None:
    config = tmp_path / "harness.yaml"
    config.write_text(f"project: {{ name: shop }}\nagents: [{{ name: {AGENT} }}]\n")
    harness = Harness.from_config(config)
    try:
        assert harness.mcp_server(agent=AGENT)._name == "shop"
        assert harness.mcp_server(agent=AGENT, name="custom")._name == "custom"
    finally:
        harness.close()
    plain = Harness.sqlite(tmp_path / "p.db")
    plain.register_agent(name=AGENT)
    try:
        assert plain.mcp_server(agent=AGENT)._name == "agent-harness"
    finally:
        plain.close()


def test_an_unknown_agent_fails_at_once(bank_harness: tuple[Harness, Bank]) -> None:
    harness, _ = bank_harness
    with pytest.raises(AgentNotFoundError):
        harness.mcp_server(agent="nobody")


# --- packaging and the real transport --------------------------------------------------------


def test_without_the_extra_the_error_says_what_to_install(
    bank_harness: tuple[Harness, Bank], monkeypatch: pytest.MonkeyPatch
) -> None:
    harness, _ = bank_harness
    monkeypatch.delitem(sys.modules, "agentic_harness_core.connectors.mcp_server")
    monkeypatch.setitem(sys.modules, "mcp", None)  # as if the mcp package were not installed
    with pytest.raises(ImportError, match=r"agentic-harness-core\[mcp\]"):
        harness.mcp_server(agent=AGENT)


def test_a_real_client_over_stdio_uses_a_separate_server_process(tmp_path: Path) -> None:
    """The acceptance check: the agent's side only sees tools; the actions run in the server."""
    workdir = tmp_path / "bank"

    async def main() -> tuple[set[str], CallToolResult]:
        params = StdioServerParameters(command=sys.executable, args=[str(EXAMPLE), str(workdir)])
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            tools = {t.name for t in (await session.list_tools()).tools}
            return tools, await session.call_tool(
                "transfer_money", {"amount": 50, "to_account": "PK-1"}
            )

    tools, result = asyncio.run(main())
    assert tools == {"get_balance", "transfer_money", "delete_account"}
    assert body(result)["status"] == "succeeded"
    harness = Harness.from_config(workdir / "harness.yaml")  # what the server process wrote
    try:
        with harness.store.read() as tx:
            (execution,) = tx.action_executions.find(where={"action_name": "transfer_money"})
            (run,) = tx.runs.find()
            (agent,) = tx.agents.find()
        assert execution.state is ActionState.SUCCEEDED and execution.run_id == run.id
        assert agent.name == "claude-code" and run.state is RunState.COMPLETED
    finally:
        harness.close()
