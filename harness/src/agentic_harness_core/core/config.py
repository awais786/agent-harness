"""Project configuration (H-06, spec FR-12).

A YAML file, validated when the harness starts:

    harness = Harness.from_config("harness.yaml")

Rules:
- Unknown keys anywhere are refused, so a typo can't quietly turn a control off.
- Required security controls can't be switched off (`default_action: deny`,
  `require_policy: true`, `redact_secrets: true`).
- Approvers are listed by name (ADR-06): `approvers: [alice, bob]`.
- Errors name the setting (`harness.security.default_action: ...`) and never echo a value.

Paths are relative to the config file. Only `project.name` is required.
"""

from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from agentic_harness_core.core.errors import HarnessError

__all__ = [
    "AgentConfig",
    "ConfigError",
    "ExecutionConfig",
    "HarnessConfig",
    "load_config",
]

PRINCIPAL_PATTERN = r"^[A-Za-z0-9._@-]{1,128}$"
"""What an approver name may contain: an OS user name, or an email address."""


class ConfigError(HarnessError):
    """The config file is missing, malformed or unsafe. The message lists every problem."""


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _required(expected: object) -> Callable[[object], object]:
    def check(value: object) -> object:
        if value != expected:
            raise ValueError(f"required control, must be {expected!r}")
        return value

    return check


class ProjectConfig(_Section):
    name: Annotated[str, Field(min_length=1, max_length=128)]
    environment: str = "development"


class StorageConfig(_Section):
    backend: Literal["sqlite"] = "sqlite"
    path: Annotated[str, Field(min_length=1)] = ".harness/data.db"


class ExecutionConfig(_Section):
    """Default per-run limits (H-11). Unset means unlimited; `harness.run(...)` can
    override each one."""

    max_duration_seconds: Annotated[float, Field(gt=0)] | None = None
    max_action_calls: Annotated[int, Field(ge=1)] | None = None
    max_executions: Annotated[int, Field(ge=1)] | None = None


class SecurityConfig(_Section):
    default_action: str = "deny"
    require_policy: bool = True
    approval_timeout_seconds: Annotated[float, Field(gt=0)] = 300

    _deny = field_validator("default_action")(_required("deny"))
    _policy = field_validator("require_policy")(_required(True))


class ObservabilityConfig(_Section):
    enabled: bool = True
    redact_secrets: bool = True

    _redact = field_validator("redact_secrets")(_required(True))


class HarnessSection(_Section):
    storage: StorageConfig = StorageConfig()
    execution: ExecutionConfig = ExecutionConfig()
    security: SecurityConfig = SecurityConfig()
    observability: ObservabilityConfig = ObservabilityConfig()


class AgentConfig(_Section):
    name: Annotated[str, Field(min_length=1, max_length=128)]
    description: str = ""
    runtime: str = "python"
    enabled: bool = True


class HarnessConfig(_Section):
    project: ProjectConfig
    harness: HarnessSection = HarnessSection()
    agents: list[AgentConfig] = []
    approvers: list[Annotated[str, Field(pattern=PRINCIPAL_PATTERN)]] = []

    @field_validator("approvers", mode="before")
    @classmethod
    def _names_only(cls, value: object) -> object:
        if isinstance(value, list) and any(isinstance(item, dict) for item in value):
            raise ValueError("approvers are names now, e.g. `approvers: [alice]` (no keys)")
        return value

    @model_validator(mode="after")
    def _unique(self) -> "HarnessConfig":
        for kind, names in (
            ("agent", [a.name for a in self.agents]),
            ("approver", list(self.approvers)),
        ):
            repeated = sorted(n for n, count in Counter(names).items() if count > 1)
            if repeated:
                raise ValueError(f"duplicate {kind} {', '.join(repeated)}")
        return self


def _describe(error: ValidationError) -> str:
    """One line per problem, naming the setting; never the value (it may be a secret)."""
    lines = []
    for problem in error.errors(include_input=False, include_url=False):
        where = ".".join(str(part) for part in problem["loc"]) or "config"
        if problem["type"] == "extra_forbidden":
            message = "unknown setting"
        elif problem["type"] == "missing":
            message = "required setting is missing"
        else:
            message = problem["msg"].removeprefix("Value error, ")
        lines.append(f"  {where}: {message}")
    return "\n".join(lines)


def load_config(path: str | Path) -> HarnessConfig:
    """Read and validate the config file at `path`. Raises `ConfigError`."""
    path = Path(path)
    try:
        text = path.read_text()
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}") from None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" (line {mark.line + 1})" if mark is not None else ""
        raise ConfigError(f"{path} is not valid YAML{where}") from None
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must be a mapping with at least a 'project' section")
    try:
        return HarnessConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"{path} is invalid:\n{_describe(exc)}") from None


def storage_path(config: HarnessConfig, config_file: str | Path) -> Path:
    """The database path, relative to the config file's folder."""
    path = Path(config.harness.storage.path).expanduser()
    return path if path.is_absolute() else Path(config_file).resolve().parent / path
