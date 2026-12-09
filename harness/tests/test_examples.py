"""The examples must keep working: run each one as a user would."""

import subprocess
import sys
from pathlib import Path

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
