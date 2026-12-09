import importlib

import agentic_harness_core


def test_version_is_exposed() -> None:
    assert agentic_harness_core.__version__ == "0.1.0.dev0"


def test_subpackages_import() -> None:
    for name in ("core", "connectors", "server", "cli"):
        importlib.import_module(f"agentic_harness_core.{name}")
