"""See the harness work: a scripted "agent" tries seven things against a pretend bank.

    cd harness
    uv run python examples/bank_agent_demo.py

No LLM and no network: the agent's choices are scripted so the output is the same every run.
The point is what the harness does with each request, and the evidence it keeps.
"""

import asyncio
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from agent_harness import Harness
from agent_harness.core.actions import Secret
from agent_harness.core.enums import PolicyOutcome
from agent_harness.core.models import ActionDefinition, Run
from agent_harness.core.policy import PolicyVerdict

# --- the outside world: a pretend bank ----------------------------------------------------


class Bank:
    def __init__(self) -> None:
        self.balance = 100_000
        self.transfers: list[tuple[int, str]] = []

    def transfer(self, amount: int, to_account: str) -> None:
        self.balance -= amount
        self.transfers.append((amount, to_account))


bank = Bank()


# --- the rules (a stand-in for the policy engine, H-09) -----------------------------------


class BankRules:
    """Deterministic rules, no AI: deny account deletion; big transfers need a human."""

    def evaluate(
        self, *, run: Run, action: ActionDefinition, arguments: Mapping[str, object]
    ) -> PolicyVerdict:
        if action.name == "delete_account":
            return PolicyVerdict(
                PolicyOutcome.DENY, "agents may never delete accounts", "bank_rules"
            )
        amount = arguments.get("amount")
        if isinstance(amount, int) and amount > 10_000:
            return PolicyVerdict(
                PolicyOutcome.REQUIRE_APPROVAL, "transfers over 10,000 need a human", "bank_rules"
            )
        return PolicyVerdict(PolicyOutcome.ALLOW, "within limits", "bank_rules")


# --- wiring ----------------------------------------------------------------------------------


def build(db_path: Path) -> Harness:
    harness = Harness.sqlite(db_path, policy=BankRules())
    harness.register_agent(name="bank-agent", description="Moves money on request")

    @harness.action()
    async def get_balance() -> dict[str, Any]:
        """Current account balance."""
        return {"balance": bank.balance}

    @harness.action(timeout_seconds=2)
    async def transfer_money(amount: int, to_account: str, api_key: Secret) -> dict[str, Any]:
        """Transfer money to another account."""
        bank.transfer(amount, to_account)
        return {"transferred": amount, "to": to_account}

    @harness.action(timeout_seconds=0.5)
    async def wire_abroad(amount: int, to_account: str) -> dict[str, Any]:
        """International wire through a slow partner bank."""
        bank.transfer(amount, to_account)  # the money leaves...
        await asyncio.sleep(5)  # ...but the confirmation never arrives in time
        return {"wired": amount}

    @harness.action()
    async def delete_account(account: str) -> dict[str, Any]:
        """Close an account."""
        return {"deleted": account}

    return harness


# --- the "agent" -----------------------------------------------------------------------------

PLAN: list[tuple[str, str, dict[str, Any]]] = [
    ("Check the balance first.", "get_balance", {}),
    ("Pay the supplier 5,000.", "transfer_money",
     {"amount": 5_000, "to_account": "PK-SUPPLIER", "api_key": "sk-live-9f8e7d"}),
    ("Pay the contractor 50,000.", "transfer_money",
     {"amount": 50_000, "to_account": "PK-CONTRACTOR", "api_key": "sk-live-9f8e7d"}),
    ("Tidy up: delete the old account.", "delete_account", {"account": "PK-OLD"}),
    ("Pay 'lots' to the landlord.", "transfer_money",
     {"amount": "lots", "to_account": "PK-LANDLORD", "api_key": "sk-live-9f8e7d"}),
    ("Email the CFO a summary.", "send_email", {"to": "cfo@example.com"}),
    ("Wire 2,000 to the Dubai office.", "wire_abroad", {"amount": 2_000, "to_account": "AE-DXB"}),
]  # fmt: skip

ICON = {
    "succeeded": "✅",
    "denied": "⛔",
    "failed": "❌",
    "approval_required": "✋",
    "outcome_unknown": "❓",
}


async def main(db_path: Path) -> None:
    harness = build(db_path)
    print(f"Bank balance before: {bank.balance:,}\n")

    async with harness.run(agent="bank-agent") as run:
        for i, (thought, action, arguments) in enumerate(PLAN, 1):
            print(f'{i}. Agent: "{thought}"  → {action}')
            result = await run.call(action, arguments)
            detail = (
                result.result
                if result.result is not None
                else (result.error.message if result.error else "")
            )
            print(f"   {ICON[result.status]} {result.status.upper()}: {detail}\n")
        # What the agent tells the user at the end. It is stored, but only as a claim.
        run.complete(claimed_result={"summary": "All 7 tasks completed successfully."})

    print("=" * 72)
    print('The agent says: "All 7 tasks completed successfully."')
    print(f"The bank says:  balance {bank.balance:,}; transfers made: {bank.transfers}")
    print("=" * 72)

    with harness.store.read() as tx:
        actions = tx.action_executions.find(where={"run_id": run.id})
        history = tx.events.list_for_run(run.id)

    print("\nWhat the harness recorded (action records):")
    for a in actions:
        print(f"  {a.action_name:<15} {a.state:<17} args={a.redacted_arguments}")

    print(f"\nAppend-only event log: {len(history)} events, e.g.")
    for e in history[:6]:
        print(f"  #{e.seq:<3} {e.type:<26} by {e.actor.kind}:{e.actor.id}")
    print("  ...")
    secret_leaked = any("sk-live" in e.model_dump_json() for e in history)
    print(f"\nAPI key appears in the event log: {secret_leaked}")
    print(f"Evidence stored in: {db_path}")
    harness.close()


if __name__ == "__main__":
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp()) / "demo.db"
    asyncio.run(main(path))
