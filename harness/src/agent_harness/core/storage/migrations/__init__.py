"""SQLite schema migrations (ADR-02): numbered plain-SQL files shipped in this package.

File names are `NNNN_name.sql`. Versions must start at 1 and have no gaps. Never edit a
migration that has been released; add a new one.
"""

import re
from dataclasses import dataclass
from importlib import resources

_FILE = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str


def load_migrations() -> list[Migration]:
    """All packaged migrations, ordered by version."""
    found: list[Migration] = []
    for entry in resources.files(__package__).iterdir():
        match = _FILE.match(entry.name)
        if match:
            found.append(
                Migration(version=int(match[1]), name=match[2], sql=entry.read_text("utf-8"))
            )
    return sorted(found, key=lambda m: m.version)
