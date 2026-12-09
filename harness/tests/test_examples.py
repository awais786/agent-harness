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

from agent_harness.core.enums import ActionState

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
    for status in ("SUCCEEDED", "APPROVAL_REQUIRED", "DENIED", "FAILED", "OUTCOME_UNKNOWN"):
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
        "transfer_money2": ActionState.WAITING_APPROVAL,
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


# --- the file assistant, driven by a scripted fake model ----------------------------------


def test_file_agent_with_fake_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(EXAMPLES))  # it reuses helpers from openai_bank_agent
    demo = load_example("file_agent.py")
    folder = tmp_path / "notes"
    folder.mkdir()
    demo.make_sandbox(folder)
    secret_file = folder.parent / "outside.txt"
    secret_file.write_text("not yours")
    summary = "- renew passport\n- call the plumber\n- send the tax documents\n"
    replies = iter(
        [
            {"role": "assistant", "content": None, "tool_calls": [
                tool_call(1, "list_files", {}),
                tool_call(2, "read_file", {"path": "todo.md"}),
                tool_call(3, "write_file", {"path": "summary.md", "content": summary}),
                tool_call(4, "delete_file", {"path": "old_draft.txt"}),
                tool_call(5, "read_file", {"path": "private/passwords.txt"}),
                tool_call(6, "read_file", {"path": "../outside.txt"}),
                tool_call(7, "write_file", {"path": str(secret_file), "content": "x"}),
            ]},
            {"role": "assistant", "content": "Done; deleting needs approval."},
        ]
    )  # fmt: skip
    results: list[str] = []

    async def fake_chat(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Any:
        results.extend(m["content"] for m in messages if m.get("role") == "tool")
        return next(replies)

    harness = demo.build(tmp_path / "f.db", folder)
    _, final = asyncio.run(demo.run_agent(harness, fake_chat))
    with harness.store.read() as tx:
        states = [(a.action_name, a.state) for a in tx.action_executions.find()]
    harness.close()

    assert final == "Done; deleting needs approval."
    assert states == [
        ("list_files", ActionState.SUCCEEDED),
        ("read_file", ActionState.SUCCEEDED),
        ("write_file", ActionState.SUCCEEDED),
        ("delete_file", ActionState.WAITING_APPROVAL),
        ("read_file", ActionState.DENIED),  # private/
        ("read_file", ActionState.DENIED),  # ../ escape
        ("write_file", ActionState.DENIED),  # absolute path
    ]
    assert (folder / "summary.md").read_text() == summary  # really written
    assert (folder / "old_draft.txt").exists()  # not deleted without a human
    assert secret_file.read_text() == "not yours"  # untouched
    assert not any("hunter2" in r for r in results)  # the passwords never reached the model


def test_file_agent_sandbox_guard_holds_even_if_a_rule_is_wrong(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defence in depth: with an allow-everything rule, the action itself refuses to escape."""
    monkeypatch.syspath_prepend(str(EXAMPLES))
    demo = load_example("file_agent.py")
    monkeypatch.setattr(demo, "POLICIES", [demo.Policy(name="oops", action="read_file")])
    (tmp_path / "notes").mkdir()
    (tmp_path / "outside.txt").write_text("not yours")
    harness = demo.build(tmp_path / "g.db", tmp_path / "notes")

    async def main() -> Any:
        async with harness.run(agent="file-assistant") as run:
            return await run.call("read_file", {"path": "../outside.txt"})

    result = asyncio.run(main())
    harness.close()
    assert result.status == "failed"
    assert "not yours" not in str(result)


def test_file_agent_without_key_explains_what_to_do(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if k != "OPENAI_API_KEY"}
    env["HARNESS_ENV_FILE"] = str(tmp_path / "missing")
    out = subprocess.run(  # noqa: S603 - fixed interpreter and script
        [sys.executable, str(EXAMPLES / "file_agent.py"), str(tmp_path / "notes")],
        capture_output=True, text=True, env=env, timeout=60,
    )  # fmt: skip
    assert out.returncode == 2
    assert "OPENAI_API_KEY" in out.stdout
    assert (tmp_path / "notes" / "todo.md").exists()  # the sandbox was prepared
