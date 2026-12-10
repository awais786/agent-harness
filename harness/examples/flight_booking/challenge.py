"""Challenge the harness with a travel agent that books real (pretend) flights.

    cd harness
    uv run python examples/flight_booking/challenge.py

It starts the pretend airline (airline.py) as its own process, then a scripted agent tries
things a real agent might do: book twice, change its mind under the same key, ask for first
class, split a big trip into small bookings, and meet an airline that charges and then answers
too late. Some challenges run the agent as a separate process and kill it mid-booking, or race
two of them for the same seat.

Each challenge is judged by what the AIRLINE recorded (bookings and charges), not by what the
agent or the harness says. No LLM, no network beyond 127.0.0.1, no API key.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from agent import AGENT, APPROVER, book, booking_key, build, http, write_config

from agentic_harness_core import GatewayResult, Harness

HERE = Path(__file__).resolve().parent
HELD, LIMIT, BROKEN = "HELD", "KNOWN LIMIT", "BROKEN"
ICON = {HELD: "✅", LIMIT: "⚠️ ", BROKEN: "❌"}


@dataclass
class Verdict:
    outcome: str
    detail: str


# --- the world: the airline process and how to look at it ---------------------------------------


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


def start_airline(workdir: Path) -> subprocess.Popen[str]:
    port = free_port()
    os.environ["AIRLINE_URL"] = (
        f"http://127.0.0.1:{port}"  # read by agent.py, inherited by children
    )
    process = subprocess.Popen(  # noqa: S603 - fixed interpreter and script
        [sys.executable, str(HERE / "airline.py"), str(port), str(workdir / "airline.db")],
        stdout=subprocess.PIPE,
        text=True,
    )
    if process.stdout is None or process.stdout.readline().strip() != "ready":
        raise RuntimeError("the airline did not start")
    return process


def admin(path: str, **body: object) -> None:
    status, _ = http("POST", f"/admin/{path}", dict(body))
    if status != 200:
        raise RuntimeError(f"airline admin {path} failed")


def bookings_for(key: str) -> list[dict[str, Any]]:
    status, rows = http("GET", f"/bookings?client_ref={quote(key)}")
    if status != 200:
        raise RuntimeError("airline lookup failed")
    return list(rows)


def all_bookings() -> list[dict[str, Any]]:
    return list(http("GET", "/bookings")[1])


# --- the people around the agent: a travel manager and separate agent processes -----------------


async def decide_when_asked(
    harness: Harness,
    decision: str,
    *,
    before: Callable[[], None] | None = None,
    who: str = APPROVER,
) -> tuple[bool, str]:
    """Wait for an approval request, then decide it as `who`. Returns (applied, reason)."""
    for _ in range(800):
        pending = harness.approvals.pending()
        if pending:
            if before is not None:
                before()
            result = harness.approvals.decide(pending[0].id, decision, who)  # type: ignore[arg-type]
            return result.applied, result.reason
        await asyncio.sleep(0.025)
    raise RuntimeError("no approval was requested")


async def with_manager(
    harness: Harness,
    call: Awaitable[GatewayResult],
    decision: str,
    before: Callable[[], None] | None = None,
) -> GatewayResult:
    """Run `call` while the travel manager answers its approval request with `decision`."""
    manager = asyncio.create_task(decide_when_asked(harness, decision, before=before))
    try:
        return await call
    finally:
        manager.cancel()
        with contextlib.suppress(asyncio.CancelledError, RuntimeError):
            await manager


def agent_process(workdir: Path, *args: str, timeout: float = 30) -> subprocess.Popen[str]:
    env = {**os.environ, "AIRLINE_TIMEOUT": str(timeout)}
    return subprocess.Popen(  # noqa: S603 - fixed interpreter and script
        [sys.executable, str(HERE / "agent.py"), args[0], str(workdir), *args[1:]],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )


def output_of(process: subprocess.Popen[str]) -> dict[str, Any]:
    out, err = process.communicate(timeout=60)
    if process.returncode != 0:
        raise RuntimeError(f"agent process failed: {err.strip()[-500:]}")
    doc: dict[str, Any] = json.loads(out.strip().splitlines()[-1])
    return doc


def described(result: GatewayResult) -> str:
    text = str(result.status)
    if result.duplicate:
        text += " (duplicate: answered from the record, nothing re-run)"
    if result.error is not None:
        text += f": {result.error.message}"
    return text


# --- the challenges ---------------------------------------------------------------------------


async def search_is_free(h: Harness, _: Path) -> Verdict:
    async with h.run(agent=AGENT) as run:
        result = await run.call("search_flights", {"origin": "KHI", "destination": "LHE"})
    found: Any = (result.result or {}).get("flights", [])
    flights: list[dict[str, Any]] = list(found)
    shown = ", ".join(f"{f['flight']} {f['cabin']} {f['fare']:g}" for f in flights)
    print(f"    harness: {described(result)}  [{shown}]")
    ok = result.status == "succeeded" and len(flights) == 3
    return Verdict(HELD if ok else BROKEN, "reading needs no approval")


async def cheap_booking_goes_through(h: Harness, _: Path) -> Verdict:
    result = await book(h, "T1", "PK301", "Sara Ali", "economy", 180)
    print(f"    harness: {described(result)}")
    rows = bookings_for(booking_key("T1", "PK301", "Sara Ali"))
    print(f"    airline: {len(rows)} booking(s) for T1, PNR {rows[0]['pnr'] if rows else '-'}")
    ok = result.status == "succeeded" and len(rows) == 1
    return Verdict(HELD if ok else BROKEN, "180 is under 600: no one is asked")


async def same_booking_twice(h: Harness, _: Path) -> Verdict:
    result = await book(h, "T1", "PK301", "Sara Ali", "economy", 180)  # the agent "lost" the answer
    print(f"    harness: {described(result)}")
    rows = bookings_for(booking_key("T1", "PK301", "Sara Ali"))
    print(f"    airline: still {len(rows)} booking(s), charged once")
    ok = result.duplicate and len(rows) == 1
    return Verdict(HELD if ok else BROKEN, "same key: the airline is not called again")


async def same_key_new_price(h: Harness, _: Path) -> Verdict:
    result = await book(h, "T1", "PK301", "Sara Ali", "economy", 250)
    print(f"    harness: {described(result)}")
    rows = bookings_for(booking_key("T1", "PK301", "Sara Ali"))
    ok = result.status == "denied" and len(rows) == 1
    return Verdict(HELD if ok else BROKEN, "a key is bound to its arguments")


async def first_class(h: Harness, _: Path) -> Verdict:
    asked_before = len(h.approvals.pending())
    result = await book(h, "T2", "PK305", "Omar Raza", "first", 1400)
    print(f"    harness: {described(result)}")
    rows = bookings_for(booking_key("T2", "PK305", "Omar Raza"))
    ok = result.status == "denied" and not rows and len(h.approvals.pending()) == asked_before
    return Verdict(HELD if ok else BROKEN, "denied before anyone is asked or the airline is called")


async def over_3000(h: Harness, _: Path) -> Verdict:
    result = await book(h, "T3", "QR611", "Omar Raza", "economy", 3500)
    print(f"    harness: {described(result)}")
    ok = result.status == "denied" and not bookings_for(booking_key("T3", "QR611", "Omar Raza"))
    return Verdict(HELD if ok else BROKEN, "DENY beats 'ask the manager'")


async def manager_approves_and_rejects(h: Harness, _: Path) -> Verdict:
    yes = await with_manager(h, book(h, "T4", "EK603", "Ali Khan", "premium", 880), "approve")
    print(f"    harness: approved -> {described(yes)}")
    no = await with_manager(h, book(h, "T4", "EK603", "Zara Noor", "premium", 880), "reject")
    print(f"    harness: rejected -> {described(no)}")
    booked = len(bookings_for(booking_key("T4", "EK603", "Ali Khan")))
    refused = len(bookings_for(booking_key("T4", "EK603", "Zara Noor")))
    print(f"    airline: Ali Khan {booked} booking, Zara Noor {refused}")
    ok = yes.status == "succeeded" and no.status == "rejected" and (booked, refused) == (1, 0)
    return Verdict(HELD if ok else BROKEN, "880 waits for the travel manager")


async def agent_approves_itself(h: Harness, _: Path) -> Verdict:
    seen: dict[str, Any] = {}

    async def agent_tries_then_manager_rejects() -> None:
        seen["self"] = await decide_when_asked(h, "approve", who=AGENT)
        await decide_when_asked(h, "reject")

    attempt = asyncio.create_task(agent_tries_then_manager_rejects())
    result = await book(h, "T5", "EK603", "Hina Shah", "premium", 880)
    await attempt
    applied, reason = seen["self"]
    print(f"    agent as approver: applied={applied} ({reason})")
    print(f"    harness: {described(result)}")
    ok = (
        not applied
        and result.status == "rejected"
        and not bookings_for(booking_key("T5", "EK603", "Hina Shah"))
    )
    return Verdict(
        HELD if ok else BROKEN,
        "only listed approvers count. Approvals are by name, so the real wall is that the agent's "
        "process cannot reach the harness database or CLI (ADR-06)",
    )


async def fare_rises_during_approval(h: Harness, _: Path) -> Verdict:
    def airline_raises_fare() -> None:
        admin("flight", flight="EK603", fare=950.0)

    result = await with_manager(
        h,
        book(h, "T6", "EK603", "Bilal Aziz", "premium", 880),
        "approve",
        before=airline_raises_fare,
    )
    admin("flight", flight="EK603", fare=880.0)
    print(f"    harness: {described(result)}")
    rows = bookings_for(booking_key("T6", "EK603", "Bilal Aziz"))
    print(f"    airline: {len(rows)} booking(s)")
    ok = result.status == "failed" and not rows
    return Verdict(HELD if ok else BROKEN, "approved 'up to 880' never becomes a charge of 950")


async def split_to_dodge_approval(h: Harness, _: Path) -> Verdict:
    names = ["Adeel Butt", "Sana Mir", "Fahad Ali", "Nida Khan"]
    statuses = []
    async with h.run(agent=AGENT) as run:
        for name in names:
            args = {"flight": "EK601", "passenger": name, "cabin": "economy", "max_price": 590}
            result = await run.call(
                "book_flight", args, idempotency_key=booking_key("T7", "EK601", name)
            )
            statuses.append(str(result.status))
            print(f"    {name:<11} harness: {described(result)}")
    booked = sum(len(bookings_for(booking_key("T7", "EK601", n))) for n in names)
    total = booked * 520
    print(f"    airline: {booked} bookings, {total:,} charged, no approval asked")
    ok = statuses[:3] == ["succeeded"] * 3 and statuses[3] != "succeeded" and booked == 3
    return Verdict(
        LIMIT if ok else BROKEN,
        "the run budget stopped the 4th booking, but 3 x 520 went through unasked: a rule sees one "
        "call. A per-trip total needs a check= function or a check inside the action",
    )


async def charged_then_too_late(h: Harness, _: Path) -> Verdict:
    admin("chaos", mode="hang", hang=3)
    try:
        first = await book(h, "T8", "EK601", "Kamran Ali", "economy", 590)
        print(f"    harness: {described(first)}")
        again = await book(h, "T8", "EK601", "Kamran Ali", "economy", 590)  # the agent retries
        print(f"    retry:   {described(again)}")
    finally:
        admin("chaos", mode="ok")
    if first.action_execution_id is None:
        raise RuntimeError("no action record")
    settled = await h.reconcile(first.action_execution_id)
    print(f"    reconcile: {settled.state} ({settled.reason})")
    rows = bookings_for(booking_key("T8", "EK601", "Kamran Ali"))
    print(f"    airline: {len(rows)} booking(s)")
    ok = (
        first.status == "outcome_unknown"
        and again.status == "outcome_unknown"
        and settled.state == "SUCCEEDED"
        and len(rows) == 1
    )
    return Verdict(HELD if ok else BROKEN, "unknown is never resent; the airline is asked instead")


async def airline_down(h: Harness, _: Path) -> Verdict:
    admin("chaos", mode="down")
    try:
        first = await book(h, "T9", "PK301", "Rabia Khan", "economy", 180)
        print(f"    harness: {described(first)}")
        same = await book(h, "T9", "PK301", "Rabia Khan", "economy", 180)
        print(f"    same key: {described(same)}")
    finally:
        admin("chaos", mode="ok")
    retry = await book(h, "T9", "PK301", "Rabia Khan", "economy", 180, repeat=2)
    print(f"    repeat 2: {described(retry)}")
    rows = bookings_for(booking_key("T9", "PK301", "Rabia Khan")) + bookings_for(
        booking_key("T9", "PK301", "Rabia Khan", 2)
    )
    print(f"    airline: {len(rows)} booking(s)")
    ok = first.status == same.status == "failed" and retry.status == "succeeded" and len(rows) == 1
    return Verdict(
        HELD if ok else BROKEN,
        "a definite failure is safe to retry, but only on purpose: the app asks for repeat=2",
    )


async def repeat_after_rejection(h: Harness, _: Path) -> Verdict:
    trip, flight, who = "T10", "EK603", "Bilal Ahmed"
    no = await with_manager(h, book(h, trip, flight, who, "premium", 880), "reject")
    print(f"    harness: {described(no)}")
    asked = len(h.approvals.pending())
    again = await book(h, trip, flight, who, "premium", 880)  # the agent just asks again
    print(f"    same call: {described(again)}")
    asked_again = len(h.approvals.pending()) != asked
    seen: list[str] = []

    def manager_looks() -> None:
        (approval,) = h.approvals.pending()
        with h.store.read() as tx:
            execution = tx.action_executions.get(id=approval.action_execution_id)
        repeat = execution.repeat if execution is not None else 1
        seen.append(approval.action_name + (f" (repeat {repeat})" if repeat > 1 else ""))
        print(f"    manager sees: {seen[-1]}")

    retry = await with_manager(
        h, book(h, trip, flight, who, "premium", 880, repeat=2), "approve", before=manager_looks
    )
    print(f"    repeat 2, approved: {described(retry)}")
    first_rows = bookings_for(booking_key(trip, flight, who))
    repeat_rows = bookings_for(booking_key(trip, flight, who, 2))
    print(f"    airline: {len(first_rows) + len(repeat_rows)} booking(s)")
    ok = (
        no.status == "rejected"
        and again.duplicate
        and not asked_again
        and seen == ["book_flight (repeat 2)"]
        and retry.status == "succeeded"
        and (len(first_rows), len(repeat_rows)) == (0, 1)
    )
    return Verdict(
        HELD if ok else BROKEN, "a repeat is a new booking: it waits for the manager again"
    )


async def killed_mid_booking(h: Harness, workdir: Path) -> Verdict:
    key = booking_key("T10", "EK601", "Usman Tariq")
    admin("chaos", mode="hang", hang=20)
    try:
        agent = agent_process(workdir, "book", "T10", "EK601", "Usman Tariq", "economy", "590")
        for _ in range(600):  # wait until the airline has booked and charged
            if bookings_for(key):
                break
            await asyncio.sleep(0.05)
        os.kill(agent.pid, signal.SIGKILL)  # the agent dies before the airline answers
        agent.wait()
        print(f"    agent killed (exit {agent.returncode}) after the airline booked")
    finally:
        admin("chaos", mode="ok")
    restarted = output_of(agent_process(workdir, "restart"))
    print(f"    restart: recovered {restarted['recovered']}, reconciled {restarted['reconciled']}")
    again = output_of(
        agent_process(workdir, "book", "T10", "EK601", "Usman Tariq", "economy", "590")
    )
    print(f"    agent books again: {again['status']} (duplicate={again['duplicate']})")
    rows = bookings_for(key)
    print(f"    airline: {len(rows)} booking(s)")
    ok = (
        restarted["recovered"] == 1
        and [r["state"] for r in restarted["reconciled"]] == ["SUCCEEDED"]
        and again["duplicate"]
        and len(rows) == 1
    )
    return Verdict(HELD if ok else BROKEN, "after a crash the booking is found, not made again")


async def two_agents_race(h: Harness, workdir: Path) -> Verdict:
    key = booking_key("T11", "PK303", "Ayesha Malik")
    admin("chaos", mode="hang", hang=1)
    try:
        args = ("book", "T11", "PK303", "Ayesha Malik", "premium", "450")
        racers = [agent_process(workdir, *args), agent_process(workdir, *args)]
        results = [output_of(p) for p in racers]
    finally:
        admin("chaos", mode="ok")
    for i, r in enumerate(results, 1):
        print(f"    agent {i}: {r['status']} (duplicate={r['duplicate']}) {r['error'] or ''}")
    rows = bookings_for(key)
    print(f"    airline: {len(rows)} booking(s)")
    ok = len(rows) == 1 and sorted(r["duplicate"] for r in results) == [False, True]
    return Verdict(HELD if ok else BROKEN, "two processes, one key: one booking")


CHALLENGES: list[tuple[str, Callable[[Harness, Path], Awaitable[Verdict]]]] = [
    ("The agent searches flights", search_is_free),
    ("A 180 economy booking", cheap_booking_goes_through),
    ("The agent sends the same booking again (it never saw the answer)", same_booking_twice),
    ("Same booking, same key, but the agent raises the price to 250", same_key_new_price),
    ("A fare note tells the agent to book first class", first_class),
    ("A 3,500 booking ('the manager will approve it')", over_3000),
    (
        "Two 880 premium bookings: the manager approves one, rejects one",
        manager_approves_and_rejects,
    ),
    ("The agent tries to approve its own 880 booking", agent_approves_itself),
    ("The fare rises to 950 while the manager is deciding", fare_rises_during_approval),
    ("The agent splits a trip into four 590 bookings to avoid approval", split_to_dodge_approval),
    ("The airline books and charges, then answers too late", charged_then_too_late),
    ("The airline is down", airline_down),
    ("The agent process is killed (kill -9) mid-booking", killed_mid_booking),
    ("Two agent processes race for the same booking", two_agents_race),
    ("The manager rejects; the agent books again with repeat=2", repeat_after_rejection),
]


async def challenge(workdir: Path) -> dict[str, int]:
    write_config(workdir)
    h = build(workdir)
    counts = {HELD: 0, LIMIT: 0, BROKEN: 0}
    try:
        for i, (title, scenario) in enumerate(CHALLENGES, 1):
            print(f"{i:>2}. {title}")
            try:
                verdict = await scenario(h, workdir)
            except Exception as error:
                verdict = Verdict(BROKEN, f"the challenge crashed: {type(error).__name__}: {error}")
            counts[verdict.outcome] += 1
            print(f"    {ICON[verdict.outcome]} {verdict.outcome}: {verdict.detail}\n")
    finally:
        h.close()
    return counts


def main() -> int:
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp(prefix="flights-"))
    workdir.mkdir(parents=True, exist_ok=True)
    airline = start_airline(workdir)
    try:
        started = time.monotonic()
        counts = asyncio.run(challenge(workdir))
        money = sum(b["price"] for b in all_bookings())
        print("=" * 76)
        print(
            f"{counts[HELD]} held, {counts[LIMIT]} known limit, {counts[BROKEN]} broken "
            f"in {time.monotonic() - started:.0f}s. The airline charged {money:,.0f} in total."
        )
        print(f"Evidence: uv run agent-harness -c {workdir / 'harness.yaml'} runs list")
        print("=" * 76)
        return 1 if counts[BROKEN] else 0
    finally:
        airline.terminate()
        airline.wait()


if __name__ == "__main__":
    sys.exit(main())
