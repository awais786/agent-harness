"""ADR-02 test plan: three processes (agent, CLI, API) writing one SQLite file concurrently.

Duration defaults to 3 s per run so CI stays fast. Run the full ADR-02 plan with:

    HARNESS_CONCURRENCY_SECONDS=60 uv run pytest tests/core/storage/test_concurrency.py
"""

import multiprocessing as mp
import os
import time
from pathlib import Path

from agentic_harness_core.core.enums import CommandType, EventType, RunState
from agentic_harness_core.core.models import Agent, Command, ExecutionEvent, Run
from agentic_harness_core.core.storage.sqlite import SqliteStore

from .factories import HUMAN, SYSTEM

DURATION = float(os.environ.get("HARNESS_CONCURRENCY_SECONDS", "3"))
WORKERS = ("agent", "cli", "api")


def worker(
    db_path: str, role: str, start_at: float, results: "mp.Queue[tuple[str, int, str]]"
) -> None:
    """Write as fast as possible until the deadline; report writes made and any error."""
    writes = 0
    try:
        store = SqliteStore(
            Path(db_path), require_events=False
        )  # every process also races the migrations
        while time.time() < start_at:
            time.sleep(0.001)
        agent = Agent(name=f"agent-{role}")
        run = Run(agent_id=agent.id)
        with store.transaction() as tx:
            tx.agents.insert(agent)
            tx.runs.insert(run)
        writes += 1
        seq = 0
        deadline = start_at + DURATION
        while time.time() < deadline:
            seq += 1
            with store.transaction() as tx:
                tx.events.insert(
                    ExecutionEvent(
                        seq=seq,
                        type=EventType.RUN_STARTED,
                        run_id=run.id,
                        agent_id=agent.id,
                        actor=SYSTEM,
                    )
                )
                tx.commands.insert(
                    Command(
                        type=CommandType.CANCEL, run_id=run.id, target_id=run.id, principal=HUMAN
                    )
                )
                state = RunState.RUNNING if seq % 2 else RunState.WAITING_APPROVAL
                assert tx.runs.update(run.model_copy(update={"state": state}))
            writes += 1
            with store.read() as tx:  # interleave reads, as the API would
                tx.commands.find(where={"run_id": run.id}, limit=5)
        store.close()
        results.put((role, writes, ""))
    except Exception as exc:  # report, don't hang the parent
        results.put((role, writes, f"{type(exc).__name__}: {exc}"))


def test_three_processes_write_concurrently(tmp_path: Path) -> None:
    db_path = tmp_path / "harness.db"
    ctx = mp.get_context("spawn")
    results: mp.Queue[tuple[str, int, str]] = ctx.Queue()
    start_at = time.time() + 2.0  # let all interpreters start, then write together
    procs = [
        ctx.Process(target=worker, args=(str(db_path), role, start_at, results)) for role in WORKERS
    ]
    for p in procs:
        p.start()
    reports = [results.get(timeout=DURATION + 60) for _ in procs]
    for p in procs:
        p.join(timeout=30)

    errors = {role: err for role, _, err in reports if err}
    assert errors == {}, errors

    # No lost writes: every committed transaction is in the database.
    store = SqliteStore(db_path)
    with store.read() as tx:
        for role, writes, _ in reports:
            agents = tx.agents.find(where={"name": f"agent-{role}"})
            assert len(agents) == 1
            runs = tx.runs.find(where={"agent_id": agents[0].id})
            events = tx.events.list_for_run(runs[0].id)
            commands = tx.commands.find(where={"run_id": runs[0].id})
            loop_writes = writes - 1  # first write created the agent and run
            assert loop_writes > 0, f"{role} made no progress"
            assert len(events) == loop_writes
            assert len(commands) == loop_writes
            assert [e.seq for e in events] == list(range(1, loop_writes + 1))
    store.close()
