"""What a user installing the package relies on (H-35)."""

import importlib
from importlib.metadata import metadata, version
from pathlib import Path

import agentic_harness_core
from agentic_harness_core.core.actions import Secret
from agentic_harness_core.core.config import ConfigError
from agentic_harness_core.core.enums import PolicyOutcome
from agentic_harness_core.core.gateway import GatewayResult
from agentic_harness_core.core.models import ArgumentLimit, Policy
from agentic_harness_core.core.policy import PolicyVerdict, StaticPolicy

HARNESS = Path(__file__).parents[1]


def test_the_main_names_import_from_the_top_level() -> None:
    # The same objects as the internal paths, which keep working.
    expected = {
        "ArgumentLimit": ArgumentLimit,
        "ConfigError": ConfigError,
        "GatewayResult": GatewayResult,
        "Policy": Policy,
        "PolicyOutcome": PolicyOutcome,
        "PolicyVerdict": PolicyVerdict,
        "Secret": Secret,
        "StaticPolicy": StaticPolicy,
    }
    for name, obj in expected.items():
        assert getattr(agentic_harness_core, name) is obj, name
        assert name in agentic_harness_core.__all__, name


def test_the_version_is_written_once() -> None:
    assert agentic_harness_core.__version__ == version("agentic-harness-core")
    assert '__version__ = "' not in (HARNESS / "src/agentic_harness_core/__init__.py").read_text()


def test_the_package_ships_the_license() -> None:
    # The copy next to pyproject.toml is the one built into the package.
    assert (HARNESS / "LICENSE").read_text() == (HARNESS.parent / "LICENSE").read_text()
    assert metadata("agentic-harness-core").get_all("License-File") == ["LICENSE"]


def test_subpackages_import() -> None:
    for name in ("core", "connectors", "cli"):
        importlib.import_module(f"agentic_harness_core.{name}")
