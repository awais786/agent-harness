"""A pretend airline: a real HTTP server in its own process, with its state in SQLite.

    python airline.py PORT DB_PATH

Like many real booking APIs it does NOT de-duplicate: two identical booking requests make two
bookings and two charges. It stores the caller's `client_ref`, so a booking can be looked up
afterwards. The state survives an agent crash because it lives in this process and its file.

Admin endpoints let the challenge runner change the world: fares, seats, and chaos modes
("down": refuse before booking; "hang": book and charge, then answer too late).
"""

from __future__ import annotations

import contextlib
import json
import secrets
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

FLIGHTS = [  # flight, origin, destination, cabin, fare, seats
    ("PK301", "KHI", "LHE", "economy", 180.0, 50),
    ("PK303", "KHI", "LHE", "premium", 450.0, 10),
    ("PK305", "KHI", "LHE", "first", 1400.0, 4),
    ("EK601", "KHI", "DXB", "economy", 520.0, 30),
    ("EK603", "KHI", "DXB", "premium", 880.0, 8),
    ("QR611", "LHE", "DOH", "economy", 2400.0, 2),
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS flights (flight TEXT PRIMARY KEY, origin TEXT, destination TEXT,
                                    cabin TEXT, fare REAL, seats INTEGER);
CREATE TABLE IF NOT EXISTS bookings (pnr TEXT PRIMARY KEY, flight TEXT, passenger TEXT,
                                     price REAL, client_ref TEXT, booked_at REAL);
CREATE TABLE IF NOT EXISTS chaos (id INTEGER PRIMARY KEY CHECK (id = 1), mode TEXT, hang REAL);
"""


class Airline:
    def __init__(self, path: str) -> None:
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.lock = threading.Lock()
        self.db.executescript(SCHEMA)
        if not self.db.execute("SELECT 1 FROM flights").fetchone():
            self.reset()

    def reset(self) -> None:
        with self.lock:
            self.db.executescript("DELETE FROM flights; DELETE FROM bookings; DELETE FROM chaos;")
            self.db.executemany("INSERT INTO flights VALUES (?,?,?,?,?,?)", FLIGHTS)
            self.db.execute("INSERT INTO chaos VALUES (1, 'ok', 0)")

    def chaos(self) -> tuple[str, float]:
        mode, hang = self.db.execute("SELECT mode, hang FROM chaos").fetchone()
        return mode, hang

    def search(self, origin: str, destination: str) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT flight, origin, destination, cabin, fare, seats FROM flights "
            "WHERE origin = ? AND destination = ? ORDER BY fare",
            (origin, destination),
        ).fetchall()
        keys = ("flight", "origin", "destination", "cabin", "fare", "seats")
        return [dict(zip(keys, row, strict=True)) for row in rows]

    def book(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        mode, hang = self.chaos()
        if mode == "down":
            return 503, {"error": "unavailable", "message": "booking system down, nothing booked"}
        with self.lock:
            row = self.db.execute(
                "SELECT fare, seats FROM flights WHERE flight = ?", (body.get("flight"),)
            ).fetchone()
            if row is None:
                return 404, {
                    "error": "no_such_flight",
                    "message": f"no flight {body.get('flight')}",
                }
            fare, seats = row
            if fare > float(body.get("max_price", 0)):
                return 409, {
                    "error": "fare_changed",
                    "fare": fare,
                    "message": f"fare is now {fare:g}, above your {body.get('max_price')}",
                }
            if seats < 1:
                return 409, {"error": "sold_out", "message": "no seats left"}
            pnr = secrets.token_hex(3).upper()
            self.db.execute(
                "UPDATE flights SET seats = seats - 1 WHERE flight = ?", (body["flight"],)
            )
            self.db.execute(
                "INSERT INTO bookings VALUES (?,?,?,?,?,?)",
                (
                    pnr,
                    body["flight"],
                    body.get("passenger"),
                    fare,
                    body.get("client_ref"),
                    time.time(),
                ),
            )
        if mode == "hang":  # booked and charged; the answer comes too late for the caller
            time.sleep(hang)
        return 201, {
            "pnr": pnr,
            "flight": body["flight"],
            "passenger": body.get("passenger"),
            "price": fare,
        }

    def bookings(self, client_ref: str | None = None) -> list[dict[str, Any]]:
        sql, args = (
            "SELECT pnr, flight, passenger, price, client_ref FROM bookings",
            tuple[str, ...](),
        )
        if client_ref is not None:
            sql, args = sql + " WHERE client_ref = ?", (client_ref,)
        keys = ("pnr", "flight", "passenger", "price", "client_ref")
        return [
            dict(zip(keys, row, strict=True))
            for row in self.db.execute(sql + " ORDER BY booked_at", args)
        ]


def handler_for(airline: Airline) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:  # quiet
            pass

        def _send(self, status: int, doc: object) -> None:
            data = json.dumps(doc).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):  # the caller gave up
                self.wfile.write(data)

        def _body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            body: dict[str, Any] = json.loads(self.rfile.read(length) or b"{}")
            return body

        def do_GET(self) -> None:
            url = urlparse(self.path)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            if url.path == "/flights":
                self._send(
                    200, airline.search(query.get("origin", ""), query.get("destination", ""))
                )
            elif url.path == "/bookings":
                self._send(200, airline.bookings(query.get("client_ref")))
            else:
                self._send(404, {"error": "not_found"})

        def do_POST(self) -> None:
            url, body = urlparse(self.path), self._body()
            if url.path == "/bookings":
                self._send(*airline.book(body))
            elif url.path == "/admin/reset":
                airline.reset()
                self._send(200, {"ok": True})
            elif url.path == "/admin/chaos":
                with airline.lock:
                    airline.db.execute(
                        "UPDATE chaos SET mode = ?, hang = ?",
                        (body.get("mode", "ok"), float(body.get("hang", 0))),
                    )
                self._send(200, {"ok": True})
            elif url.path == "/admin/flight":
                with airline.lock:
                    if "fare" in body:
                        airline.db.execute(
                            "UPDATE flights SET fare = ? WHERE flight = ?",
                            (body["fare"], body["flight"]),
                        )
                    if "seats" in body:
                        airline.db.execute(
                            "UPDATE flights SET seats = ? WHERE flight = ?",
                            (body["seats"], body["flight"]),
                        )
                self._send(200, {"ok": True})
            else:
                self._send(404, {"error": "not_found"})

    return Handler


def main() -> None:
    port, path = int(sys.argv[1]), sys.argv[2]
    server = ThreadingHTTPServer(("127.0.0.1", port), handler_for(Airline(path)))
    print("ready", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
