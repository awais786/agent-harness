"""A pretend bank served as MCP tools: use the harness from Claude Code or any MCP client.

    pip install "agentic-harness-core[mcp]"        (in this repo: cd harness && uv sync)
    claude mcp add bank -- uv run --directory /path/to/agent-harness/harness \\
        python examples/mcp_server.py /path/to/a/workdir

Then ask Claude Code to check the balance or pay someone. Every tool call goes through the
harness: up to 10,000 is paid at once; above that it waits for your approval, which you give in
another terminal:

    uv run agent-harness -c /path/to/a/workdir/harness.yaml approvals list
    uv run agent-harness -c /path/to/a/workdir/harness.yaml approvals approve ID

Raise the client's tool timeout above the approval timeout (300 s here), or it gives up while you
decide: for Claude Code, `MCP_TOOL_TIMEOUT=600000 claude`. Deleting accounts is never allowed.
History: `agent-harness -c .../harness.yaml runs list`; each MCP session is one run.

WORKDIR (default ./mcp-bank) holds harness.yaml and the records; it is created on first use.
"""

import getpass
import sys
from pathlib import Path

from agentic_harness_core import ArgumentLimit, Harness, Policy, PolicyOutcome

AGENT = "claude-code"
CONFIG = """project: {{ name: mcp-bank }}
harness:
  storage: {{ path: .harness/data.db }}
  security: {{ approval_timeout_seconds: 300 }}
agents:
  - {{ name: {agent} }}
approvers: [{approver}]
"""

balance = {"amount": 100_000}


def build(workdir: Path) -> Harness:
    workdir.mkdir(parents=True, exist_ok=True)
    config = workdir / "harness.yaml"
    if not config.exists():
        config.write_text(CONFIG.format(agent=AGENT, approver=getpass.getuser()))
    harness = Harness.from_config(config)

    harness.add_policy(Policy(name="reading", action="get_balance"))
    harness.add_policy(Policy(
        name="payments", action="transfer_money",
        description="payments over 10,000 need a human",
        limits=(
            ArgumentLimit(argument="amount", min=1, exceeded=PolicyOutcome.DENY),
            ArgumentLimit(argument="amount", max=10_000),  # above: you approve
        ),
    ))  # fmt: skip
    harness.add_policy(Policy(name="no_deleting", action="delete_account", deny=True,
                              description="agents may never delete accounts"))  # fmt: skip

    @harness.action()
    async def get_balance() -> dict[str, int]:
        """The account's current balance."""
        return {"balance": balance["amount"]}

    @harness.action()
    async def transfer_money(amount: int, to_account: str) -> dict[str, object]:
        """Send `amount` to `to_account`."""
        balance["amount"] -= amount
        return {"transferred": amount, "to": to_account, "balance": balance["amount"]}

    @harness.action()
    async def delete_account(account: str) -> dict[str, str]:
        """Delete an account."""
        return {"deleted": account}

    return harness


if __name__ == "__main__":
    workdir = Path(sys.argv[1] if len(sys.argv) > 1 else "mcp-bank")
    harness = build(workdir)
    try:
        harness.mcp_server(agent=AGENT).run()
    finally:
        harness.close()
