"""The README's simple example and the guide's examples must run as written."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

README = Path(__file__).parents[2] / "README.md"
GUIDE = Path(__file__).parents[2] / "docs" / "guide.md"
PACKAGE_README = Path(__file__).parents[1] / "README.md"  # the PyPI page
MARKER = "<!-- quickstart: tested by harness/tests/test_readme.py -->"


def quickstart(page: Path = README) -> tuple[str, str]:
    """The code block after the marker, and the output block that follows it."""
    text = page.read_text()
    assert MARKER in text, f"the quick-start marker is missing from {page}"
    after = text.split(MARKER, 1)[1]
    blocks = re.findall(r"```(\w*)\n(.*?)```", after, flags=re.DOTALL)
    (lang, code), (_, output) = blocks[0], blocks[1]
    assert lang == "python"
    return code, output


@pytest.mark.parametrize("page", [README, PACKAGE_README], ids=["repo", "package"])
def test_readme_quickstart_runs_and_matches(tmp_path: Path, page: Path) -> None:
    code, expected = quickstart(page)
    script = tmp_path / "quickstart.py"
    script.write_text(code)
    out = subprocess.run(  # noqa: S603 - fixed interpreter, code from our own README
        [sys.executable, str(script)], cwd=tmp_path, capture_output=True, text=True, timeout=60
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.split() == expected.split()


AGENT_MARKER = "<!-- example agent: tested by harness/tests/test_readme.py -->"
RULES_MARKER = "<!-- example rules: tested by harness/tests/test_readme.py -->"

# Stands in for the `openai` package: plays back three tool calls, then a final answer.
FAKE_OPENAI = """
import json
from types import SimpleNamespace as NS

SCRIPT = [
    ("look_up_order", {"order_id": "A-2"}),
    ("refund", {"order_id": "A-2", "amount": 500}),
    ("delete_customer", {"customer_id": "C-9"}),
]

class _Call:
    def __init__(self, i, name, args):
        self.id, self.type = f"c{i}", "function"
        self.function = NS(name=name, arguments=json.dumps(args))
    def model_dump(self):
        return {"id": self.id, "type": self.type,
                "function": {"name": self.function.name, "arguments": self.function.arguments}}

class _Completions:
    turn = 0
    async def create(self, **kwargs):
        assert {t["function"]["name"] for t in kwargs["tools"]} == {n for n, _ in SCRIPT}
        _Completions.turn += 1
        if _Completions.turn == 1:
            calls = [_Call(i, n, a) for i, (n, a) in enumerate(SCRIPT)]
            message = NS(content=None, tool_calls=calls)
        else:
            message = NS(content="Done.", tool_calls=None)
        return NS(choices=[NS(message=message)])

class AsyncOpenAI:
    def __init__(self):
        self.chat = NS(completions=_Completions())
"""


def blocks_after(marker: str) -> list[list[tuple[str, str]]]:
    """For each place the marker appears: the fenced blocks that follow it, as (lang, code)."""
    text = GUIDE.read_text()
    assert marker in text, f"{marker} is missing from docs/guide.md"
    found: list[list[tuple[str, str]]] = []
    for part in text.split(marker)[1:]:
        blocks = re.findall(r"```(\w*)\n(.*?)```", part, flags=re.DOTALL)
        found.append([(lang, code) for lang, code in blocks])
    return found


def test_readme_example_agent_runs_with_a_scripted_model(tmp_path: Path) -> None:
    blocks = blocks_after(AGENT_MARKER)[0]
    code_block, output_block = blocks[0], blocks[2]  # code, run command, output
    assert code_block[0] == "python"
    (tmp_path / "openai.py").write_text(FAKE_OPENAI)  # found before any installed openai
    script = tmp_path / "agent.py"
    script.write_text(code_block[1])
    out = subprocess.run(  # noqa: S603 - fixed interpreter, code from our own README
        [sys.executable, str(script)], cwd=tmp_path, capture_output=True, text=True, timeout=60
    )
    assert out.returncode == 0, out.stderr
    tool_lines = [line for line in output_block[1].splitlines() if " -> " in line]
    assert out.stdout.splitlines()[:3] == tool_lines
    assert (tmp_path / "support.db").exists()


def test_readme_example_rules_are_valid(tmp_path: Path) -> None:
    from agentic_harness_core import Harness

    rule_blocks = [blocks[0] for blocks in blocks_after(RULES_MARKER)]
    assert len(rule_blocks) == 2
    for i, (lang, code) in enumerate(rule_blocks):
        assert lang == "python"
        harness = Harness.sqlite(tmp_path / f"rules{i}.db")
        exec(code, {"harness": harness})  # noqa: S102 - code from our own README
        harness.close()


OUTCOMES_MARKER = "<!-- rule outcomes: tested by harness/tests/test_readme.py -->"


def test_readme_rule_outcomes_table_matches_the_harness(tmp_path: Path) -> None:
    """Every row of the flight-booking table is what the harness really decides."""
    import asyncio

    from agentic_harness_core import Harness

    flight_rule = blocks_after(RULES_MARKER)[0][0][1]
    text = GUIDE.read_text().split(OUTCOMES_MARKER)[1]
    rows = [
        [cell.strip() for cell in line.strip().strip("|").split("|")]
        for line in text.split("\n\n")[0].strip().splitlines()[2:]
    ]
    assert len(rows) == 6
    expected = {"ALLOW": "succeeded", "REQUIRE_APPROVAL": "approval_required", "DENY": "denied"}

    harness = Harness.sqlite(tmp_path / "flights.db")
    harness.gateway.wait_for_approval = False  # report REQUIRE_APPROVAL instead of waiting
    exec(flight_rule, {"harness": harness})  # noqa: S102 - code from our own README
    harness.register_agent(name="travel")

    @harness.action()
    async def book_flight(
        flight: str, passenger: str, cabin: str, max_price: float
    ) -> dict[str, str]:
        return {"booked": flight}

    async def decide(cabin: str, passenger: str, price: str) -> str:
        async with harness.run(agent="travel") as run:
            args = {"flight": "PK301", "passenger": passenger, "cabin": cabin}
            result = await run.call("book_flight", {**args, "max_price": float(price)})
            return str(result.status)

    try:
        for cabin, passenger, price, outcome, _why in rows:
            decided = asyncio.run(decide(cabin, passenger, price))
            assert decided == expected[outcome], (cabin, passenger, price)
    finally:
        harness.close()


APPROVAL_MARKER = "<!-- approval example: tested by harness/tests/test_readme.py -->"
CLI = "from agentic_harness_core.cli import main; main()"


def _approval_example(tmp_path: Path, decision: str) -> str:
    """Run the README's approval example: the agent waits; we decide from the real CLI."""
    import os
    import pwd
    import time

    from agentic_harness_core import Harness

    blocks = blocks_after(APPROVAL_MARKER)[0]
    (yaml_lang, yaml_text), (py_lang, code) = blocks[0], blocks[1]
    assert (yaml_lang, py_lang) == ("yaml", "python")
    login = pwd.getpwuid(os.getuid()).pw_name
    (tmp_path / "harness.yaml").write_text(yaml_text.replace("your-login", login))
    (tmp_path / "payments.py").write_text(code)
    agent = subprocess.Popen(
        [sys.executable, "payments.py"], cwd=tmp_path, stdout=subprocess.PIPE, text=True
    )
    try:
        harness = Harness.from_config(tmp_path / "harness.yaml")
        deadline = time.monotonic() + 30
        while not harness.approvals.pending():
            assert time.monotonic() < deadline, "the agent never asked for approval"
            time.sleep(0.05)
        (approval,) = harness.approvals.pending()
        harness.close()
        decided = subprocess.run(  # noqa: S603 - fixed interpreter, our own CLI
            [sys.executable, "-c", CLI, "approvals", decision, approval.id[:8], "--yes"],
            cwd=tmp_path, capture_output=True, text=True, timeout=60,
        )  # fmt: skip
        assert decided.returncode == 0, decided.stdout + decided.stderr
        out, _ = agent.communicate(timeout=60)
    finally:
        agent.kill()
    assert agent.returncode == 0
    return out


def test_readme_approval_example_runs_once_approved(tmp_path: Path) -> None:
    out = _approval_example(tmp_path, "approve")
    assert "succeeded {'sent': 500, 'to': 'ACME'}" in out


def test_readme_approval_example_sends_nothing_when_rejected(tmp_path: Path) -> None:
    out = _approval_example(tmp_path, "reject")
    assert "rejected" in out and "'sent'" not in out
