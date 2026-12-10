"""Suite-wide fixtures."""

from collections.abc import Iterator
from pathlib import Path

import pytest

from agentic_harness_core.core import config


@pytest.fixture(autouse=True)
def _no_system_managed_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Tests never read the machine's real managed config (ADR-09): it points at a file that
    does not exist. Tests about the managed file pass `managed_path=` or patch this."""
    monkeypatch.setattr(config, "managed_config_path", lambda: tmp_path / "no-managed.yaml")
    yield
