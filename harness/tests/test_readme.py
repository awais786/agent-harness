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
