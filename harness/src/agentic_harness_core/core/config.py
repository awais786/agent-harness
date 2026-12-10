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

Layers (ADR-09), each able only to tighten the ones above:

1. the built-in floor (the required controls above);
2. a managed file owned by an admin, at a fixed path per platform (`managed_config_path()`);
   no environment variable or flag can point elsewhere;
3. the project file;
4. `<name>.local.yaml` next to it (git-ignored), for one developer's tightening.

The managed and local files share one format: `ceilings` (no value may be higher),
`approvers` (the most a layer below may allow) and `deny_actions` (added to every other layer's;
the project file may list them too). `load_layered_config` merges them; a layer that
would loosen another stops startup. Errors name the setting and the layers, never a value.
"""

import os
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from agentic_harness_core.core.errors import HarnessError

__all__ = [
    "AgentConfig",
    "ConfigError",
    "ExecutionConfig",
    "HarnessConfig",
    "Layered",
    "load_config",
    "load_layered_config",
    "local_config_path",
    "managed_config_path",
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


ApproverName = Annotated[str, Field(pattern=PRINCIPAL_PATTERN)]
DenyPattern = Annotated[str, Field(pattern=r"^[A-Za-z0-9_*?\[\]!-]{1,64}$")]
"""A glob over action names (`delete_*`), matched whole and case-sensitively (ADR-09)."""


def _names_only(value: object) -> object:
    if isinstance(value, list) and any(isinstance(item, dict) for item in value):
        raise ValueError("approvers are names now, e.g. `approvers: [alice]` (no keys)")
    return value


def _no_repeats(kind: str, names: list[str]) -> None:
    repeated = sorted(n for n, count in Counter(names).items() if count > 1)
    if repeated:
        raise ValueError(f"duplicate {kind} {', '.join(repeated)}")


class HarnessConfig(_Section):
    project: ProjectConfig
    harness: HarnessSection = HarnessSection()
    agents: list[AgentConfig] = []
    approvers: list[ApproverName] = []
    deny_actions: list[DenyPattern] = []
    """Action names (globs) that are always denied, whatever the policies say (ADR-09)."""

    _names = field_validator("approvers", mode="before")(_names_only)

    @model_validator(mode="after")
    def _unique(self) -> "HarnessConfig":
        _no_repeats("agent", [a.name for a in self.agents])
        _no_repeats("approver", list(self.approvers))
        return self


class Ceilings(_Section):
    """Highest values a lower layer may use (ADR-09). Unset: no ceiling."""

    max_duration_seconds: Annotated[float, Field(gt=0)] | None = None
    max_action_calls: Annotated[int, Field(ge=1)] | None = None
    max_executions: Annotated[int, Field(ge=1)] | None = None
    approval_timeout_seconds: Annotated[float, Field(gt=0)] | None = None


class OverlayConfig(_Section):
    """The managed and local files (ADR-09)."""

    ceilings: Ceilings = Ceilings()
    approvers: list[ApproverName] | None = None
    """The most a layer below may allow. Unset: no limit on approvers."""
    deny_actions: list[DenyPattern] = []
    """Added to every other layer's list (ADR-09)."""

    _names = field_validator("approvers", mode="before")(_names_only)

    @model_validator(mode="after")
    def _unique(self) -> "OverlayConfig":
        _no_repeats("approver", list(self.approvers or []))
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


def _parse(path: Path, text: str, shape: str) -> dict[str, Any]:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" (line {mark.line + 1})" if mark is not None else ""
        raise ConfigError(f"{path} is not valid YAML{where}") from None
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must be a mapping{shape}")
    return data


def load_config(path: str | Path) -> HarnessConfig:
    """Read and validate the config file at `path` alone (no layers). Raises `ConfigError`."""
    path = Path(path)
    try:
        text = path.read_text()
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}") from None
    data = _parse(path, text, " with at least a 'project' section")
    try:
        return HarnessConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"{path} is invalid:\n{_describe(exc)}") from None


def managed_config_path() -> Path:
    """Where the managed file lives (ADR-09). Fixed per platform: nothing can redirect it,
    because an agent can set environment variables and flags."""
    if sys.platform == "darwin":
        return Path("/Library/Application Support/AgentHarness/managed.yaml")
    if sys.platform == "win32":
        return Path("C:/ProgramData/AgentHarness/managed.yaml")
    return Path("/etc/agent-harness/managed.yaml")


def local_config_path(project_path: str | Path) -> Path:
    """`harness.yaml` -> `harness.local.yaml`, in the same folder."""
    path = Path(project_path)
    return path.with_name(f"{path.stem}.local.yaml")


def _load_overlay(path: Path) -> OverlayConfig | None:
    """A managed or local file, or None when it doesn't exist. Unreadable: refused."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ConfigError(f"cannot read {path} ({type(exc).__name__})") from None
    data = _parse(path, text, "") if text.strip() else {}
    try:
        return OverlayConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"{path} is invalid:\n{_describe(exc)}") from None


@dataclass(frozen=True)
class Layered:
    """The merged config, the files it came from (in order) and any warnings."""

    config: HarnessConfig
    files: tuple[Path, ...]
    warnings: tuple[str, ...]


_CEILINGS = (  # (section, setting) of HarnessSection that a ceiling bounds
    ("execution", "max_duration_seconds"),
    ("execution", "max_action_calls"),
    ("execution", "max_executions"),
    ("security", "approval_timeout_seconds"),
)
_UNLIMITED = float("inf")


def _merge(
    project: HarnessConfig, managed: OverlayConfig | None, local: OverlayConfig | None
) -> tuple[HarnessConfig, list[str]]:
    """Apply the ceilings and approver lists; return the merged config and every problem."""
    problems: list[str] = []
    sections: dict[str, dict[str, object]] = {"execution": {}, "security": {}}
    for section, name in _CEILINGS:
        current = getattr(project.harness, section)
        where = f"harness.{section}.{name}"
        value: float | None = getattr(current, name)  # None: unlimited
        cap = getattr(managed.ceilings, name) if managed is not None else None
        if cap is not None and (_UNLIMITED if value is None else value) > cap:
            if name in current.model_fields_set:  # an explicit value, not the built-in default
                problems.append(f"  {where}: the project sets more than the managed ceiling")
            value = cap
        mine = getattr(local.ceilings, name) if local is not None else None
        if mine is not None:
            if value is not None and mine > value:
                problems.append(f"  {where}: the local file sets more than the project or "
                                "managed file")  # fmt: skip
            else:
                value = mine
        sections[section][name] = value
    approvers = list(project.approvers)
    if managed is not None and managed.approvers is not None:
        outside = [a for a in approvers if a not in managed.approvers]
        if outside:
            problems.append(f"  approvers: {', '.join(outside)} not in the managed list")
    if local is not None and local.approvers is not None:
        outside = [a for a in local.approvers if a not in approvers]
        if outside:
            problems.append(f"  approvers: {', '.join(outside)} in the local file but not in "
                            "the project's list")  # fmt: skip
        approvers = list(local.approvers)
    harness = project.harness.model_copy(
        update={
            "execution": project.harness.execution.model_copy(update=sections["execution"]),
            "security": project.harness.security.model_copy(update=sections["security"]),
        }
    )
    denied = [
        *(managed.deny_actions if managed is not None else []),
        *project.deny_actions,
        *(local.deny_actions if local is not None else []),
    ]
    merged = {
        "harness": harness,
        "approvers": approvers,
        "deny_actions": list(dict.fromkeys(denied)),  # every layer's, in order, once each
    }
    return project.model_copy(update=merged), problems


def load_layered_config(path: str | Path, *, managed_path: Path | None = None) -> Layered:
    """The project file at `path` with the managed and local layers applied (ADR-09).
    `managed_path` is for tests; by default the fixed `managed_config_path()` is used.
    Raises `ConfigError` listing every problem."""
    path = Path(path)
    project = load_config(path)
    managed_file = managed_path if managed_path is not None else managed_config_path()
    local_file = local_config_path(path)
    managed, local = _load_overlay(managed_file), _load_overlay(local_file)
    merged, problems = _merge(project, managed, local)
    if problems:
        raise ConfigError(f"{path} loosens a higher layer:\n" + "\n".join(problems))
    files = tuple(
        file for file, layer in ((managed_file, managed), (path, project), (local_file, local))
        if layer is not None
    )  # fmt: skip
    warnings = []
    if managed is not None and os.access(managed_file, os.W_OK):
        warnings.append(
            f"the managed config {managed_file} is writable by this user, so an agent running "
            "as this user could change it (ADR-09)"
        )
    return Layered(merged, files, tuple(warnings))


def storage_path(config: HarnessConfig, config_file: str | Path) -> Path:
    """The database path, relative to the config file's folder."""
    path = Path(config.harness.storage.path).expanduser()
    return path if path.is_absolute() else Path(config_file).resolve().parent / path
