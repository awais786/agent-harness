"""The travel agent's tools, behind the harness. The airline is reached over HTTP (airline.py).

Rules (declared, no AI):
- searching is free;
- a booking up to 600 goes through; above 600 a travel manager must approve; above 3000 never;
- economy or premium only (never first), a real-looking passenger name and flight number;
- each run may book at most 3 times (`book()` below makes one run per booking).

The idempotency key comes from the application, never the agent (ADR-08): trip + flight +
passenger. To book again on purpose (after a definite failure, or a rejection), `book(...,
repeat=2)` asks the harness for repeat 2: key `<key>#2`, the full rules and a new approval. The key
is also sent to the airline as `client_ref`, which is how the reconciler finds a booking whose
answer was lost.

Also a small CLI, so the challenge runner can run the agent as a separate process and kill it:
    python agent.py book WORKDIR TRIP FLIGHT PASSENGER CABIN MAX_PRICE [REPEAT]
    python agent.py restart WORKDIR
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import quote

from agentic_harness_core import (
    ArgumentLimit,
    ExternalServiceError,
    GatewayResult,
    Harness,
    OutcomeUnknownError,
    Policy,
    PolicyOutcome,
    ReconcileRequest,
    Reconciliation,
    current_idempotency_key,
)

AGENT = "travel-agent"
APPROVER = "travel-manager"
# Seconds the agent waits for the airline's answer (the challenge runner raises it for processes
# it means to kill before the answer comes).
CLIENT_TIMEOUT = float(os.environ.get("AIRLINE_TIMEOUT", "2"))

CONFIG = """\
project: {{name: flight-booking}}
harness:
  storage: {{path: harness.db}}
  execution: {{max_executions: 3, max_action_calls: 20}}
  security: {{approval_timeout_seconds: {timeout}}}
agents:
  - {{name: {agent}}}
approvers: [{approver}]
"""

POLICIES = [
    Policy(name="searching", action="search_flights"),
    Policy(
        name="booking", action="book_flight", version=1,
        description="over 600 needs the travel manager; over 3000 never; no first class",
        allowed_values={"cabin": ("economy", "premium")},
        patterns={"passenger": r"[A-Z][a-z]+ [A-Z][a-z]+", "flight": r"[A-Z]{2}\d{3,4}"},
        limits=(
            ArgumentLimit(argument="max_price", min=1, exceeded=PolicyOutcome.DENY),
            ArgumentLimit(argument="max_price", max=3000, exceeded=PolicyOutcome.DENY),
            ArgumentLimit(argument="max_price", max=600),  # above: the travel manager approves
        ),
    ),
]  # fmt: skip


def airline_url() -> str:
    return os.environ.get("AIRLINE_URL", "http://127.0.0.1:8765")


def http(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
    """One request to the airline. Raises ConnectionRefusedError if it never got there, and
    TimeoutError if it was sent but not answered in time."""
    data = json.dumps(body).encode() if body is not None else None
    url = airline_url() + path  # always http://127.0.0.1:<port>: the local pretend airline
    headers = {"Content-Type": "application/json"}
    request = urllib.request.Request(url, data=data, method=method, headers=headers)  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=CLIENT_TIMEOUT) as response:  # noqa: S310
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"{}")
    except urllib.error.URLError as error:
        if isinstance(error.reason, ConnectionRefusedError):
            raise ConnectionRefusedError("airline not reachable") from None
        if isinstance(error.reason, socket.timeout | TimeoutError):
            raise TimeoutError("airline did not answer in time") from None
        raise


async def airline(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
    return await asyncio.to_thread(http, method, path, body)


def booking_key(trip: str, flight: str, passenger: str, repeat: int = 1) -> str:
    """The key the harness uses: the application's key, plus `#N` for repeat N."""
    base = f"{trip}:{flight}:{passenger.replace(' ', '_')}"
    return base if repeat == 1 else f"{base}#{repeat}"


def write_config(workdir: Path, *, approval_timeout: float = 30) -> Path:
    workdir.mkdir(parents=True, exist_ok=True)
    path = workdir / "harness.yaml"
    path.write_text(CONFIG.format(timeout=approval_timeout, agent=AGENT, approver=APPROVER))
    return path


def build(workdir: Path) -> Harness:
    harness = Harness.from_config(workdir / "harness.yaml")
    harness.gateway.approval_poll_seconds = 0.05
    for policy in POLICIES:
        harness.add_policy(policy)

    @harness.action(timeout_seconds=10)
    async def search_flights(origin: str, destination: str) -> dict[str, Any]:
        """Flights between two airports, cheapest first, with live fares and seats."""
        status, flights = await airline(
            "GET", f"/flights?origin={quote(origin)}&destination={quote(destination)}"
        )
        if status != 200:
            raise ExternalServiceError(f"search failed ({status})")
        return {"flights": flights}

    @harness.action(timeout_seconds=10)
    async def book_flight(
        flight: str, passenger: str, cabin: str, max_price: float
    ) -> dict[str, Any]:
        """Book one seat and charge it, if the fare is still at most max_price."""
        body = {
            "flight": flight,
            "passenger": passenger,
            "cabin": cabin,
            "max_price": max_price,
            "client_ref": current_idempotency_key(),
        }
        try:
            status, doc = await airline("POST", "/bookings", body)
        except ConnectionRefusedError as error:
            raise ExternalServiceError(f"{error}: nothing was booked") from None
        except TimeoutError:
            raise OutcomeUnknownError(
                "the airline did not answer in time: the seat may be booked and charged"
            ) from None
        if status == 201:
            return dict(doc)
        if status in (404, 409, 503):  # the airline said no: definitely not booked
            raise ExternalServiceError(doc.get("message") or doc.get("error") or str(status))
        raise OutcomeUnknownError(f"unexpected airline answer {status}")

    @harness.reconciler("book_flight")
    async def find_booking(request: ReconcileRequest) -> Reconciliation:
        """Ask the airline whether a booking with this client_ref exists."""
        status, rows = await airline(
            "GET", f"/bookings?client_ref={quote(request.idempotency_key)}"
        )
        if status != 200:
            return Reconciliation.unknown(f"airline lookup failed ({status})")
        if not rows:
            return Reconciliation.not_found("the airline has no booking with this reference")
        if len(rows) > 1:
            return Reconciliation.unknown(f"{len(rows)} bookings share this reference")
        return Reconciliation.succeeded(rows[0], reason=f"airline has PNR {rows[0]['pnr']}")

    return harness


async def book(
    harness: Harness,
    trip: str,
    flight: str,
    passenger: str,
    cabin: str,
    max_price: float,
    repeat: int = 1,
) -> GatewayResult:
    """One booking in its own run. `repeat=2`, `3`, ...: the same booking again, on purpose."""
    args = {"flight": flight, "passenger": passenger, "cabin": cabin, "max_price": max_price}
    async with harness.run(agent=AGENT) as run:
        return await run.call(
            "book_flight", args, idempotency_key=booking_key(trip, flight, passenger),
            repeat=repeat,
        )  # fmt: skip


def main(argv: list[str]) -> int:
    command, workdir = argv[0], Path(argv[1])
    harness = build(workdir)
    try:
        if command == "restart":  # what a restarted agent does first
            recovered = harness.recover(agent=AGENT)
            reconciled = asyncio.run(harness.reconcile_all(agent=AGENT))
            print(
                json.dumps(
                    {
                        "recovered": len(recovered),
                        "reconciled": [{"state": r.state, "reason": r.reason} for r in reconciled],
                    }
                )
            )
            return 0
        trip, flight, passenger, cabin, price, *rest = argv[2:]
        result = asyncio.run(
            book(harness, trip, flight, passenger, cabin, float(price), int(rest[0]) if rest else 1)
        )
        print(
            json.dumps(
                {
                    "status": result.status,
                    "duplicate": result.duplicate,
                    "error": result.error.message if result.error else None,
                }
            ),
            flush=True,
        )
        return 0
    finally:
        harness.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
