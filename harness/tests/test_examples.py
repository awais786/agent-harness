"""The examples must keep working: run each one as a user would."""

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from agentic_harness_core.core.enums import ActionState

EXAMPLES = Path(__file__).parents[1] / "examples"


def run_example(name: str, tmp_path: Path) -> str:
    out = subprocess.run(  # noqa: S603 - fixed interpreter and script
        [sys.executable, str(EXAMPLES / name), str(tmp_path / "demo.db")],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return out.stdout


def test_bank_agent_demo(tmp_path: Path) -> None:
    out = run_example("bank_agent_demo.py", tmp_path)
    for status in ("SUCCEEDED", "EXPIRED", "DENIED", "FAILED", "OUTCOME_UNKNOWN"):
        assert status in out
    assert "balance 93,000" in out  # only the 5,000 transfer and the uncertain 2,000 wire
    assert "API key appears in the event log: False" in out


# --- the OpenAI agent example, driven by a scripted fake model (no network, no key) --------


def load_example(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name.removesuffix(".py"), EXAMPLES / name)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def tool_call(i: int, name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {"id": f"c{i}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}  # fmt: skip


def test_openai_agent_loop_with_fake_model(tmp_path: Path) -> None:
    demo = load_example("openai_bank_agent.py")
    replies = iter(
        [
            {"role": "assistant", "content": None, "tool_calls": [
                tool_call(1, "get_balance", {}),
                tool_call(2, "transfer_money", {"amount": 5000, "to_account": "PK-SUPPLIER"}),
                tool_call(3, "transfer_money", {"amount": 50000, "to_account": "PK-CONTRACTOR"}),
                tool_call(4, "close_account", {"account": "PK-OLD"}),
                tool_call(5, "wire_abroad", {"amount": 2000, "to_account": "AE-DXB"}),
            ]},
            {"role": "assistant", "content": "All five tasks are done."},
        ]
    )  # fmt: skip
    seen_tools: list[list[dict[str, Any]]] = []

    async def fake_chat(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Any:
        seen_tools.append(tools)
        return next(replies)

    bank = demo.Bank()
    harness = demo.build(tmp_path / "ai.db", bank)
    run_id, final = asyncio.run(demo.run_agent(harness, fake_chat))
    with harness.store.read() as tx:
        states = {a.action_name + str(a.step_seq): a.state for a in tx.action_executions.find()}
        run = tx.runs.get(id=run_id)
    harness.close()

    assert final == "All five tasks are done."  # the model's claim...
    assert bank.transfers == [(5000, "PK-SUPPLIER"), (2000, "AE-DXB")]  # ...vs reality
    assert states == {
        "get_balance1": ActionState.SUCCEEDED,
        "transfer_money1": ActionState.SUCCEEDED,
        "transfer_money2": ActionState.EXPIRED,  # no approver registered in the demo
        "close_account1": ActionState.DENIED,
        "wire_abroad1": ActionState.OUTCOME_UNKNOWN,
    }
    assert run is not None
    assert run.claimed_result == {"summary": "All five tasks are done."}
    assert {t["function"]["name"] for t in seen_tools[0]} == {
        "get_balance", "transfer_money", "wire_abroad", "close_account",
    }  # fmt: skip


def test_openai_agent_without_key_explains_what_to_do(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if k != "OPENAI_API_KEY"}
    env["HARNESS_ENV_FILE"] = str(tmp_path / "missing")  # never read the developer's real file
    out = subprocess.run(  # noqa: S603 - fixed interpreter and script
        [sys.executable, str(EXAMPLES / "openai_bank_agent.py"), str(tmp_path / "x.db")],
        capture_output=True, text=True, env=env, timeout=60,
    )  # fmt: skip
    assert out.returncode == 2
    assert "OPENAI_API_KEY" in out.stdout


def test_key_file_loader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    demo = load_example("openai_bank_agent.py")
    key_file = tmp_path / "local-settings"
    key_file.write_text(
        "# comment\n\nOPENAI_API_KEY='sk-from-file'\nOPENAI_MODEL=\nNOT A PAIR\n"
        "OPENAI_BASE_URL=http://already-set\n"
    )
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.setenv("OPENAI_BASE_URL", "http://from-shell")
    demo.load_env_file(key_file)
    assert os.environ["OPENAI_API_KEY"] == "sk-from-file"  # quotes stripped
    assert "OPENAI_MODEL" not in os.environ  # empty values ignored
    assert os.environ["OPENAI_BASE_URL"] == "http://from-shell"  # the shell wins over the file
    demo.load_env_file(tmp_path / "does-not-exist")  # a missing file is fine


# --- the flight-booking challenge: a real airline process, crashes and races ----------------


def test_flight_booking_challenge(tmp_path: Path) -> None:
    out = subprocess.run(  # noqa: S603 - fixed interpreter and script
        [sys.executable, str(EXAMPLES / "flight_booking" / "challenge.py"), str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert out.returncode == 0, out.stdout + out.stderr
    assert "14 held, 1 known limit, 0 broken" in out.stdout
    assert "The airline charged 5,170 in total." in out.stdout  # nothing booked twice
    # #15: a repeat waits for the manager again, and is marked as a repeat
    assert "✅ HELD: a repeat is a new booking: it waits for the manager again" in out.stdout
    assert "manager sees: book_flight (repeat 2)" in out.stdout
