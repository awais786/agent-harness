import importlib

import agent_harness


def test_version_is_exposed() -> None:
    assert agent_harness.__version__ == "0.1.0.dev0"


def test_subpackages_import() -> None:
    for name in ("core", "connectors", "server", "cli"):
        importlib.import_module(f"agent_harness.{name}")
