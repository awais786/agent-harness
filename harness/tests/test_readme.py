"""The README's quick start must run as written and print what the README shows."""

import re
import subprocess
import sys
from pathlib import Path

README = Path(__file__).parents[2] / "README.md"
MARKER = "<!-- quickstart: tested by harness/tests/test_readme.py -->"


def quickstart() -> tuple[str, str]:
    """The code block after the marker, and the output block that follows it."""
    text = README.read_text()
    assert MARKER in text, "the quick-start marker is missing from README.md"
    after = text.split(MARKER, 1)[1]
    blocks = re.findall(r"```(\w*)\n(.*?)```", after, flags=re.DOTALL)
    (lang, code), (_, output) = blocks[0], blocks[1]
    assert lang == "python"
    return code, output


def test_readme_quickstart_runs_and_matches(tmp_path: Path) -> None:
    code, expected = quickstart()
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
    text = README.read_text()
    assert marker in text, f"{marker} is missing from README.md"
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
    assert len(rule_blocks) == 4
    for i, (lang, code) in enumerate(rule_blocks):
        assert lang == "python"
        harness = Harness.sqlite(tmp_path / f"rules{i}.db")
        exec(code, {"harness": harness})  # noqa: S102 - code from our own README
        harness.close()
