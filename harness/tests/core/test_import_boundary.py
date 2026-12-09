"""The core package must not depend on LLM, agent-framework or web packages (spec 6.1, H-02)."""

import ast
import subprocess
import sys
from pathlib import Path

import pytest

import agentic_harness_core.core

FORBIDDEN = frozenset(
    {
        "anthropic",
        "openai",
        "mcp",
        "claude_agent_sdk",
        "claude_code_sdk",
        "langchain",
        "langchain_core",
        "langgraph",
        "fastapi",
        "starlette",
        "uvicorn",
        "typer",
    }
)

CORE_DIR = Path(agentic_harness_core.core.__file__).parent


def forbidden_imports(source: str) -> set[str]:
    """Top-level package names in FORBIDDEN that `source` imports, anywhere in the file."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            roots = {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots = {node.module.split(".")[0]}
        else:
            continue
        found |= roots & FORBIDDEN
    return found


def core_sources() -> list[Path]:
    return sorted(CORE_DIR.rglob("*.py"))


def test_core_has_sources() -> None:
    assert core_sources(), "no core modules found; boundary test would pass vacuously"


@pytest.mark.parametrize("path", core_sources(), ids=lambda p: str(p.relative_to(CORE_DIR)))
def test_core_module_has_no_forbidden_imports(path: Path) -> None:
    assert forbidden_imports(path.read_text()) == set()


@pytest.mark.parametrize(
    "source",
    [
        "import anthropic",
        "import openai.types",
        "from fastapi import FastAPI",
        "from mcp.server import Server",
        "def f():\n    import langgraph\n",
    ],
)
def test_checker_detects_forbidden_imports(source: str) -> None:
    """Guard against the checker silently passing: it must flag these."""
    assert forbidden_imports(source)


def test_importing_core_loads_no_forbidden_modules() -> None:
    """Runtime check in a fresh interpreter, catching indirect imports too."""
    code = (
        "import sys, agentic_harness_core.core, agentic_harness_core.core.models; "
        f"bad = sorted(m for m in sys.modules if m.split('.')[0] in {sorted(FORBIDDEN)!r}); "
        "print(','.join(bad))"
    )
    out = subprocess.run(  # noqa: S603 - fixed interpreter and code
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == ""
