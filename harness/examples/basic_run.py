"""Basic example: register an agent, run it, and print the recorded history.

uv run python examples/basic_run.py [path/to/harness.db]
"""

import asyncio
import sys
import tempfile
from pathlib import Path

from agentic_harness_core import Harness


async def main(db_path: Path) -> None:
    harness = Harness.sqlite(db_path)
    harness.register_agent(name="demo-agent", description="Demo agent")

    async with harness.run(agent="demo-agent") as run:
        print(f"run {run.id} is {run.state}")
        # ...the agent would do its work here; governed actions arrive with the gateway (H-08).
        run.complete(claimed_result={"summary": "said hello"})

    with harness.store.read() as tx:
        stored = tx.runs.get(id=run.id)
        history = tx.events.list_for_run(run.id)
    if stored is None:
        raise SystemExit("run not found")
    print(f"final state: {stored.state}")
    for event in history:
        print(f"  {event.seq}  {event.type:<15} by {event.actor.kind}:{event.actor.id}")
    harness.close()


if __name__ == "__main__":
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp()) / "harness.db"
    asyncio.run(main(path))
