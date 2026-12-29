"""Public, backend-neutral configuration for trajectory audits.

The adapters in :mod:`trajectory_audit` intentionally retain their native
configuration classes.  This module is the stable SDK-facing layer that turns
one YAML/JSON document into those backend-specific settings.  Credentials are
represented by environment-variable names; their values are never included in
``to_dict`` output or persisted configuration descriptors.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import re
from typing import Any, Mapping

try:  # PyYAML is an optional dependency for callers that only use JSON.
    import yaml
except ImportError:  # pragma: no cover - exercised only in minimal installs
    yaml = None

from .core.contracts import Budget


CONFIG_API_VERSION = "trajectory-audit/v1"
REPLAY_BACKEND_STAGES = {
    "science_pi": "science",
    "swe_gym_mini_swe": "mini-swe",
    "openhands": "openhands",
}
SUPPORTED_REPLAY_BACKENDS = frozenset(REPLAY_BACKEND_STAGES)
SUPPORTED_ENVIRONMENT_TYPES = frozenset({"docker", "rjob_opensandbox"})
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class ConfigError(ValueError):
    """Raised when a public audit configuration is invalid."""


def _object(value: Any, field_name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ConfigError(f"{field_name} must be an object")
    return value


def _unknown(value: Mapping[str, Any], allowed: set[str], field_name: str) -> None:
    extra = set(value) - allowed
    if extra:
        raise ConfigError(f"unknown {field_name} fields: {', '.join(sorted(extra))}")


def _string(value: Any, field_name: str, *, required: bool = True) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        suffix = "" if required else " or null"
        raise ConfigError(f"{field_name} must be a non-empty string{suffix}")
    return value.strip()


def _env_name(value: Any, field_name: str, *, required: bool = False) -> str | None:
    value = _string(value, field_name, required=required)
    if value is not None and _ENV_NAME_RE.fullmatch(value) is None:
        raise ConfigError(f"{field_name} must be an environment-variable name")
    return value


def _absolute_path(value: Any, field_name: str) -> Path:
    text = _string(value, field_name)
    path = Path(text or "")
    if not path.is_absolute():
        raise ConfigError(f"{field_name} must be absolute")
    return path


def _optional_absolute_path(value: Any, field_name: str) -> Path | None:
    if value is None:
        return None
    return _absolute_path(value, field_name)


def _location_string(value: Any, field_name: str) -> str | None:
    """Accept a conda-style name or an absolute path, never a relative path."""

    text = _string(value, field_name, required=False)
    if text is None:
        return None
    path = Path(text)
    if path.is_absolute() or len(path.parts) == 1 and not text.startswith("."):
        return text
    raise ConfigError(f"{field_name} must be an absolute path or a single environment name")


def _runner_argv(value: Any, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or not all(isinstance(item, str) and item.strip() for item in value):
        raise ConfigError(f"{field_name} must be a non-empty list of strings")
    items = tuple(item.strip() for item in value)
    if not any("{request}" in item for item in items):
        raise ConfigError(f"{field_name} must include {{request}}")
    for item in items:
        if "{request}" in item:
            continue
        path = Path(item)
        if len(path.parts) > 1 and not path.is_absolute():
            raise ConfigError(f"{field_name} entries that are paths must be absolute")
    return items


def _positive(value: Any, field_name: str, *, integer: bool = False) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{field_name} must be a positive number")
    if value <= 0:
        raise ConfigError(f"{field_name} must be positive")
    if integer and (not isinstance(value, int) or isinstance(value, bool)):
        raise ConfigError(f"{field_name} must be a positive integer")
    return value


def resolve_env_ref(
    env_name: str | None,
    *,
    environ: Mapping[str, str] | None = None,
    required: bool = False,
) -> str | None:
    """Resolve a configured environment-variable reference.

    ``env_name`` is a variable name, not a secret.  The helper is deliberately
    explicit so loading a configuration never unexpectedly reads credentials.
    """

    if env_name is None:
        if required:
            raise ConfigError("an environment-variable reference is required")
        return None
    if _ENV_NAME_RE.fullmatch(env_name) is None:
        raise ConfigError("environment reference must be an environment-variable name")
    values = os.environ if environ is None else environ
    value = values.get(env_name)
    if required and not value:
        raise ConfigError(f"environment variable {env_name} is not set")
    return value or None


@dataclass(frozen=True, slots=True)
class ModelConfig:
    """Model endpoint used by either the auditor or the replay agent."""

    provider: str
    name: str
    base_url: str | None = None
    api_key_env: str | None = None

    def __post_init__(self) -> None:
        _string(self.provider, "model.provider")
        _string(self.name, "model.name")
        if self.base_url is not None:
            _string(self.base_url, "model.base_url")
        _env_name(self.api_key_env, "model.api_key_env")

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any], *, field_name: str = "model") -> "ModelConfig":
        value = _object(value, field_name)
        _unknown(value, {"provider", "name", "base_url", "api_key_env"}, field_name)
        if "provider" not in value or "name" not in value:
            raise ConfigError(f"{field_name}.provider and {field_name}.name are required")
        return cls(
            provider=_string(value["provider"], f"{field_name}.provider") or "",
            name=_string(value["name"], f"{field_name}.name") or "",
            base_url=_string(value.get("base_url"), f"{field_name}.base_url", required=False),
            api_key_env=_env_name(value.get("api_key_env"), f"{field_name}.api_key_env"),
        )

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ModelConfig":
        return cls.from_mapping(value)

    def resolve_api_key(
        self, *, environ: Mapping[str, str] | None = None, required: bool = False
    ) -> str | None:
        return resolve_env_ref(self.api_key_env, environ=environ, required=required)

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "name": self.name,
            "base_url": self.base_url,
            "api_key_env": self.api_key_env,
        }

    public_descriptor = to_dict


@dataclass(frozen=True, slots=True)
class AuditorConfig:
    """Configuration for the Pi-based audit decision agent."""

    model: ModelConfig
    thinking: str = "high"
    max_tokens: int = 8_192
    context_window: int = 131_072
    deferred_tools_mode: str = "auto"
    startup_timeout_seconds: float = 30.0
    command_timeout_seconds: float = 30.0
    wall_timeout_seconds: float = 43_200.0
    pi_bin: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.model, ModelConfig):
            raise ConfigError("auditor.model must be ModelConfig")
        _string(self.thinking, "auditor.generation.thinking")
        _positive(self.max_tokens, "auditor.generation.max_tokens", integer=True)
        _positive(self.context_window, "auditor.runtime.context_window", integer=True)
        if self.deferred_tools_mode not in {"auto", "kimi", "none"}:
            raise ConfigError("auditor.runtime.deferred_tools_mode must be auto, kimi, or none")
        for name in ("startup_timeout_seconds", "command_timeout_seconds", "wall_timeout_seconds"):
            _positive(getattr(self, name), f"auditor.runtime.{name}")
        if self.pi_bin is not None:
            _string(self.pi_bin, "auditor.runtime.pi_bin")

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "AuditorConfig":
        value = _object(value, "auditor")
        _unknown(value, {"model", "generation", "runtime"}, "auditor")
        model = ModelConfig.from_mapping(_object(value.get("model"), "auditor.model"), field_name="auditor.model")
        generation = _object(value.get("generation", {}), "auditor.generation")
        _unknown(generation, {"thinking", "max_tokens"}, "auditor.generation")
        runtime = _object(value.get("runtime", {}), "auditor.runtime")
        _unknown(
            runtime,
            {
                "context_window",
                "deferred_tools_mode",
                "startup_timeout_seconds",
                "command_timeout_seconds",
                "wall_timeout_seconds",
                "pi_bin",
            },
            "auditor.runtime",
        )
        return cls(
            model=model,
            thinking=generation.get("thinking", "high"),
            max_tokens=generation.get("max_tokens", 8_192),
            context_window=runtime.get("context_window", 131_072),
            deferred_tools_mode=runtime.get("deferred_tools_mode", "auto"),
            startup_timeout_seconds=runtime.get("startup_timeout_seconds", 30.0),
            command_timeout_seconds=runtime.get("command_timeout_seconds", 30.0),
            wall_timeout_seconds=runtime.get("wall_timeout_seconds", 43_200.0),
            pi_bin=_string(runtime.get("pi_bin"), "auditor.runtime.pi_bin", required=False)
            if "pi_bin" in runtime
            else None,
        )

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "AuditorConfig":
        return cls.from_mapping(value)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": self.model.to_dict(),
            "generation": {"thinking": self.thinking, "max_tokens": self.max_tokens},
            "runtime": {
                "context_window": self.context_window,
                "deferred_tools_mode": self.deferred_tools_mode,
                "startup_timeout_seconds": self.startup_timeout_seconds,
                "command_timeout_seconds": self.command_timeout_seconds,
                "wall_timeout_seconds": self.wall_timeout_seconds,
                **({} if self.pi_bin is None else {"pi_bin": self.pi_bin}),
            },
        }


@dataclass(frozen=True, slots=True)
class OpenSandboxConfig:
    """Environment-variable references for an OpenSandbox control plane."""

    domain_env: str = "OPEN_SANDBOX_DOMAIN"
    api_key_env: str = "OPEN_SANDBOX_API_KEY"

    def __post_init__(self) -> None:
        _env_name(self.domain_env, "replay.environment.opensandbox.domain_env", required=True)
        _env_name(self.api_key_env, "replay.environment.opensandbox.api_key_env", required=True)

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | None) -> "OpenSandboxConfig":
        value = _object(value or {}, "replay.environment.opensandbox")
        _unknown(value, {"domain_env", "api_key_env"}, "replay.environment.opensandbox")
        return cls(
            domain_env=_env_name(value.get("domain_env", cls.domain_env), "replay.environment.opensandbox.domain_env", required=True) or cls.domain_env,
            api_key_env=_env_name(value.get("api_key_env", cls.api_key_env), "replay.environment.opensandbox.api_key_env", required=True) or cls.api_key_env,
        )

    def resolve_credentials(
        self, *, environ: Mapping[str, str] | None = None, required: bool = True
    ) -> dict[str, str | None]:
        return {
            "domain": resolve_env_ref(self.domain_env, environ=environ, required=required),
            "api_key": resolve_env_ref(self.api_key_env, environ=environ, required=required),
        }

    def to_dict(self) -> dict[str, str]:
        return {"domain_env": self.domain_env, "api_key_env": self.api_key_env}


@dataclass(frozen=True, slots=True)
class ReplayEnvironmentConfig:
    """Execution environment used by a replay backend."""

    type: str = "docker"
    agentcompass_root: Path | None = None
    dependency_cache: Path | None = None
    dotenv_path: Path | None = None
    docker_socket: Path = Path("/var/run/docker.sock")
    opensandbox: OpenSandboxConfig | None = None
    resources: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.type not in SUPPORTED_ENVIRONMENT_TYPES:
            raise ConfigError(
                f"replay.environment.type must be one of {sorted(SUPPORTED_ENVIRONMENT_TYPES)}"
            )
        for field_name in ("agentcompass_root", "dependency_cache", "dotenv_path", "docker_socket"):
            value = getattr(self, field_name)
            if value is not None and not isinstance(value, Path):
                object.__setattr__(self, field_name, Path(value))
            value = getattr(self, field_name)
            if value is not None and not value.is_absolute():
                raise ConfigError(f"replay.environment.{field_name} must be absolute")
        if not isinstance(self.resources, Mapping):
            raise ConfigError("replay.environment.resources must be an object")
        if self.type == "rjob_opensandbox" and self.opensandbox is None:
            object.__setattr__(self, "opensandbox", OpenSandboxConfig())
        if self.opensandbox is not None and not isinstance(self.opensandbox, OpenSandboxConfig):
            raise ConfigError("replay.environment.opensandbox must be OpenSandboxConfig")

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | None) -> "ReplayEnvironmentConfig":
        value = _object(value or {}, "replay.environment")
        _unknown(
            value,
            {"type", "agentcompass_root", "dependency_cache", "dotenv_path", "docker_socket", "opensandbox", "resources"},
            "replay.environment",
        )
        path_fields = {name: (Path(value[name]) if value.get(name) is not None else None) for name in ("agentcompass_root", "dependency_cache", "dotenv_path", "docker_socket") if name in value}
        kwargs: dict[str, Any] = {"type": value.get("type", "docker"), **path_fields}
        if "opensandbox" in value and value["opensandbox"] is not None:
            kwargs["opensandbox"] = OpenSandboxConfig.from_mapping(value["opensandbox"])
        if "resources" in value:
            kwargs["resources"] = dict(_object(value["resources"], "replay.environment.resources"))
        return cls(**kwargs)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ReplayEnvironmentConfig":
        return cls.from_mapping(value)

    def resolve_opensandbox(
        self, *, environ: Mapping[str, str] | None = None, required: bool = True
    ) -> dict[str, str | None] | None:
        if self.type != "rjob_opensandbox":
            return None
        assert self.opensandbox is not None
        return self.opensandbox.resolve_credentials(environ=environ, required=required)

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"type": self.type}
        for name in ("agentcompass_root", "dependency_cache", "dotenv_path", "docker_socket"):
            value = getattr(self, name)
            if value is not None:
                result[name] = str(value)
        if self.opensandbox is not None:
            result["opensandbox"] = self.opensandbox.to_dict()
        if self.resources:
            result["resources"] = dict(self.resources)
        return result


@dataclass(frozen=True, slots=True)
class ReplayLimits:
    """Per-case replay limits exposed by the SDK."""

    max_attempts: int = 3
    max_steps_per_attempt: int = 100
    total_timeout_seconds: float = 14_400.0
    max_cost: float = 3.0

    def __post_init__(self) -> None:
        _positive(self.max_attempts, "replay.limits.max_attempts", integer=True)
        _positive(self.max_steps_per_attempt, "replay.limits.max_steps_per_attempt", integer=True)
        _positive(self.total_timeout_seconds, "replay.limits.total_timeout_seconds")
        if isinstance(self.max_cost, bool) or not isinstance(self.max_cost, (int, float)) or self.max_cost < 0:
            raise ConfigError("replay.limits.max_cost must be a non-negative number")

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | None) -> "ReplayLimits":
        value = _object(value or {}, "replay.limits")
        _unknown(value, set(cls.__dataclass_fields__), "replay.limits")
        return cls(**dict(value))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ScienceReplaySettings:
    """Explicit ScienceAgentBench paths. Omitted paths are reported by preflight."""

    runner: Path | None = None
    repo: Path | None = None
    benchmark_path: Path | None = None
    eval_env: str | None = None
    python: str | None = None
    eval_overrides: Path | None = None

    def __post_init__(self) -> None:
        for name in ("runner", "repo", "benchmark_path", "eval_overrides"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, Path):
                object.__setattr__(self, name, Path(value))
            value = getattr(self, name)
            if value is not None and not value.is_absolute():
                raise ConfigError(f"replay.science.{name} must be absolute")
        if self.eval_env is not None:
            object.__setattr__(self, "eval_env", _location_string(self.eval_env, "replay.science.eval_env"))
        if self.python is not None:
            _string(self.python, "replay.science.python")

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "ScienceReplaySettings":
        value = _object(value, "replay.science")
        _unknown(value, set(cls.__dataclass_fields__), "replay.science")
        return cls(
            runner=_optional_absolute_path(value.get("runner"), "replay.science.runner"),
            repo=_optional_absolute_path(value.get("repo"), "replay.science.repo"),
            benchmark_path=_optional_absolute_path(value.get("benchmark_path"), "replay.science.benchmark_path"),
            eval_env=_location_string(value.get("eval_env"), "replay.science.eval_env"),
            python=_string(value.get("python"), "replay.science.python", required=False),
            eval_overrides=_optional_absolute_path(value.get("eval_overrides"), "replay.science.eval_overrides"),
        )

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for name in ("runner", "repo", "benchmark_path", "eval_overrides"):
            value = getattr(self, name)
            if value is not None:
                result[name] = str(value)
        if self.eval_env is not None:
            result["eval_env"] = self.eval_env
        if self.python is not None:
            result["python"] = self.python
        return result


@dataclass(frozen=True, slots=True)
class OpenHandsReplaySettings:
    """External runner that emits active-audit.sandbox-replay-result/v1."""

    runner: tuple[str, ...] = ()
    cwd: Path | None = None
    db_config: Path | None = None
    native_format: str = "openhands/native-json-0.53.0"
    process_timeout_seconds: float = 3600.0

    def __post_init__(self) -> None:
        if self.runner:
            object.__setattr__(self, "runner", _runner_argv(list(self.runner), "replay.openhands.runner"))
        for name in ("cwd", "db_config"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, Path):
                object.__setattr__(self, name, Path(value))
            value = getattr(self, name)
            if value is not None and not value.is_absolute():
                raise ConfigError(f"replay.openhands.{name} must be absolute")
        _string(self.native_format, "replay.openhands.native_format")
        _positive(self.process_timeout_seconds, "replay.openhands.process_timeout_seconds")
        if self.process_timeout_seconds > 86_400:
            raise ConfigError("replay.openhands.process_timeout_seconds must be <= 86400")

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "OpenHandsReplaySettings":
        value = _object(value, "replay.openhands")
        _unknown(
            value,
            {"runner", "cwd", "db_config", "native_format", "process_timeout_seconds"},
            "replay.openhands",
        )
        kwargs: dict[str, Any] = {}
        if "runner" in value and value["runner"] is not None:
            kwargs["runner"] = _runner_argv(value["runner"], "replay.openhands.runner")
        if "cwd" in value:
            kwargs["cwd"] = _optional_absolute_path(value.get("cwd"), "replay.openhands.cwd")
        if "db_config" in value:
            kwargs["db_config"] = _optional_absolute_path(value.get("db_config"), "replay.openhands.db_config")
        if "native_format" in value:
            kwargs["native_format"] = _string(value.get("native_format"), "replay.openhands.native_format")
        if "process_timeout_seconds" in value:
            kwargs["process_timeout_seconds"] = value.get("process_timeout_seconds")
        return cls(**kwargs)

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "runner": list(self.runner),
            "native_format": self.native_format,
            "process_timeout_seconds": self.process_timeout_seconds,
        }
        if self.cwd is not None:
            result["cwd"] = str(self.cwd)
        if self.db_config is not None:
            result["db_config"] = str(self.db_config)
        return result


@dataclass(frozen=True, slots=True)
class ReplayConfig:
    """Backend, model, environment, and limits for counterfactual replay."""

    backend: str
    model: ModelConfig
    environment: ReplayEnvironmentConfig = field(default_factory=ReplayEnvironmentConfig)
    limits: ReplayLimits = field(default_factory=ReplayLimits)
    science: ScienceReplaySettings | None = None
    openhands: OpenHandsReplaySettings | None = None

    def __post_init__(self) -> None:
        if self.backend not in SUPPORTED_REPLAY_BACKENDS:
            raise ConfigError(f"replay.backend must be one of {sorted(SUPPORTED_REPLAY_BACKENDS)}")
        if not isinstance(self.model, ModelConfig):
            raise ConfigError("replay.model must be ModelConfig")
        if not isinstance(self.environment, ReplayEnvironmentConfig):
            raise ConfigError("replay.environment must be ReplayEnvironmentConfig")
        if not isinstance(self.limits, ReplayLimits):
            raise ConfigError("replay.limits must be ReplayLimits")
        if self.science is not None and not isinstance(self.science, ScienceReplaySettings):
            raise ConfigError("replay.science must be ScienceReplaySettings")
        if self.openhands is not None and not isinstance(self.openhands, OpenHandsReplaySettings):
            raise ConfigError("replay.openhands must be OpenHandsReplaySettings")

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "ReplayConfig":
        value = _object(value, "replay")
        _unknown(value, {"backend", "model", "environment", "limits", "science", "openhands"}, "replay")
        if "backend" not in value or "model" not in value:
            raise ConfigError("replay.backend and replay.model are required")
        return cls(
            backend=_string(value["backend"], "replay.backend") or "",
            model=ModelConfig.from_mapping(_object(value["model"], "replay.model"), field_name="replay.model"),
            environment=ReplayEnvironmentConfig.from_mapping(value.get("environment")),
            limits=ReplayLimits.from_mapping(value.get("limits")),
            science=ScienceReplaySettings.from_mapping(value["science"]) if value.get("science") is not None else None,
            openhands=(
                OpenHandsReplaySettings.from_mapping(value["openhands"])
                if value.get("openhands") is not None
                else None
            ),
        )

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ReplayConfig":
        return cls.from_mapping(value)

    def to_dict(self) -> dict[str, Any]:
        result = {
            "backend": self.backend,
            "model": self.model.to_dict(),
            "environment": self.environment.to_dict(),
            "limits": self.limits.to_dict(),
        }
        if self.science is not None:
            result["science"] = self.science.to_dict()
        if self.openhands is not None:
            result["openhands"] = self.openhands.to_dict()
        return result


@dataclass(frozen=True, slots=True)
class RuntimeScheduleConfig:
    """Process-wide auditor and sandbox concurrency for one audit driver."""

    audit_concurrency: int = 1
    replay_concurrency: int = 2
    replay_open_qps: float = 2.0

    def __post_init__(self) -> None:
        _positive(self.audit_concurrency, "runtime.audit_concurrency", integer=True)
        _positive(self.replay_concurrency, "runtime.replay_concurrency", integer=True)
        if self.replay_concurrency < 2:
            raise ConfigError("runtime.replay_concurrency must be at least 2 so matched pairs can run together")
        _positive(self.replay_open_qps, "runtime.replay_open_qps")

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | None) -> "RuntimeScheduleConfig":
        value = _object(value or {}, "runtime")
        _unknown(value, set(cls.__dataclass_fields__), "runtime")
        return cls(**dict(value))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class StorageConfig:
    """Paths for public JSONL output and private resumable state."""

    output_jsonl: Path = Path("processed.jsonl")
    metadata_dir: Path = Path("audit-run")
    sqlite_path: Path = Path("audit-run/audit_state.sqlite")

    def __post_init__(self) -> None:
        for name in self.__dataclass_fields__:
            value = getattr(self, name)
            if not isinstance(value, Path):
                object.__setattr__(self, name, Path(value))

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | None) -> "StorageConfig":
        value = _object(value or {}, "storage")
        _unknown(value, set(cls.__dataclass_fields__), "storage")
        paths: dict[str, Path] = {}
        for key, item in value.items():
            if not isinstance(item, (str, Path)) or not str(item).strip():
                raise ConfigError(f"storage.{key} must be a non-empty path")
            paths[key] = Path(item)
        return cls(**paths)

    def to_dict(self) -> dict[str, str]:
        return {name: str(getattr(self, name)) for name in self.__dataclass_fields__}


@dataclass(frozen=True, slots=True)
class AuditRunConfig:
    """Complete ``trajectory-audit/v1`` SDK configuration."""

    auditor: AuditorConfig
    replay: ReplayConfig
    storage: StorageConfig = field(default_factory=StorageConfig)
    budget: Budget = field(default_factory=Budget)
    runtime: RuntimeScheduleConfig = field(default_factory=RuntimeScheduleConfig)
    api_version: str = CONFIG_API_VERSION

    def __post_init__(self) -> None:
        if self.api_version != CONFIG_API_VERSION:
            raise ConfigError(f"unsupported api_version {self.api_version!r}; expected {CONFIG_API_VERSION!r}")
        if not isinstance(self.auditor, AuditorConfig):
            raise ConfigError("auditor must be AuditorConfig")
        if not isinstance(self.replay, ReplayConfig):
            raise ConfigError("replay must be ReplayConfig")
        if not isinstance(self.storage, StorageConfig):
            raise ConfigError("storage must be StorageConfig")
        if not isinstance(self.budget, Budget):
            raise ConfigError("budget must be Budget")
        if not isinstance(self.runtime, RuntimeScheduleConfig):
            raise ConfigError("runtime must be RuntimeScheduleConfig")

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "AuditRunConfig":
        value = _object(value, "config")
        _unknown(value, {"api_version", "auditor", "replay", "storage", "budget", "runtime"}, "config")
        if "auditor" not in value or "replay" not in value:
            raise ConfigError("auditor and replay are required")
        budget_value = value.get("budget")
        if budget_value is not None:
            budget_mapping = _object(budget_value, "budget")
            _unknown(budget_mapping, set(Budget.__dataclass_fields__), "budget")
            budget = Budget.from_dict(dict(budget_mapping))
        else:
            budget = Budget()
        return cls(
            api_version=value.get("api_version", CONFIG_API_VERSION),
            auditor=AuditorConfig.from_mapping(value["auditor"]),
            replay=ReplayConfig.from_mapping(value["replay"]),
            storage=StorageConfig.from_mapping(value.get("storage")),
            budget=budget,
            runtime=RuntimeScheduleConfig.from_mapping(value.get("runtime")),
        )

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "AuditRunConfig":
        return cls.from_mapping(value)

    @classmethod
    def from_file(cls, path: str | Path) -> "AuditRunConfig":
        return load_audit_config(path)

    def missing_environment(self, *, environ: Mapping[str, str] | None = None) -> list[str]:
        values = os.environ if environ is None else environ
        references: list[str] = []
        for model in (self.auditor.model, self.replay.model):
            if model.api_key_env:
                references.append(model.api_key_env)
        if self.replay.environment.type == "rjob_opensandbox":
            assert self.replay.environment.opensandbox is not None
            references.extend(
                [
                    self.replay.environment.opensandbox.domain_env,
                    self.replay.environment.opensandbox.api_key_env,
                ]
            )
        return sorted({name for name in references if not values.get(name)})

    def validate_environment(
        self, *, environ: Mapping[str, str] | None = None, require_secrets: bool = False
    ) -> list[str]:
        missing = self.missing_environment(environ=environ)
        if require_secrets and missing:
            raise ConfigError("missing configured environment variables: " + ", ".join(missing))
        return missing

    def to_dict(self) -> dict[str, Any]:
        return {
            "api_version": self.api_version,
            "auditor": self.auditor.to_dict(),
            "replay": self.replay.to_dict(),
            "storage": self.storage.to_dict(),
            "budget": self.budget.to_dict(),
            "runtime": self.runtime.to_dict(),
        }


def load_audit_config(path: str | Path) -> AuditRunConfig:
    """Load and validate a YAML or JSON ``trajectory-audit/v1`` document."""

    config_path = Path(path)
    try:
        raw = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read config {config_path}: {exc}") from exc
    try:
        if config_path.suffix.lower() == ".json":
            value = json.loads(raw)
        else:
            if yaml is None:
                raise ConfigError("PyYAML is required to load YAML configuration")
            value = yaml.safe_load(raw)
    except (json.JSONDecodeError, yaml.YAMLError if yaml is not None else ValueError) as exc:
        raise ConfigError(f"invalid configuration syntax in {config_path}: {exc}") from exc
    if not isinstance(value, Mapping):
        raise ConfigError("configuration root must be an object")
    return AuditRunConfig.from_mapping(value)


load_config = load_audit_config
AuditConfig = AuditRunConfig


def config_to_dict(config: AuditRunConfig | Mapping[str, Any]) -> dict[str, Any]:
    """Return a JSON-safe, redacted public representation of a config.

    Mapping inputs are parsed first, which makes this helper convenient for
    callers that receive an already-decoded JSON/YAML object.  Environment
    variable names are retained while their values are intentionally omitted.
    """

    if isinstance(config, AuditRunConfig):
        return config.to_dict()
    return AuditRunConfig.from_mapping(config).to_dict()


def flatten_config(config: AuditRunConfig | Mapping[str, Any]) -> dict[str, Any]:
    """Flatten a redacted configuration into dotted keys for logging/CLI use."""

    value = config_to_dict(config)
    flattened: dict[str, Any] = {}

    def visit(node: Any, prefix: str) -> None:
        if isinstance(node, Mapping):
            for key, child in node.items():
                visit(child, f"{prefix}.{key}" if prefix else str(key))
            return
        flattened[prefix] = node

    visit(value, "")
    return flattened


__all__ = [
    "CONFIG_API_VERSION",
    "REPLAY_BACKEND_STAGES",
    "SUPPORTED_ENVIRONMENT_TYPES",
    "SUPPORTED_REPLAY_BACKENDS",
    "AuditRunConfig",
    "AuditConfig",
    "AuditorConfig",
    "ConfigError",
    "ModelConfig",
    "OpenHandsReplaySettings",
    "OpenSandboxConfig",
    "ReplayConfig",
    "ScienceReplaySettings",
    "ReplayEnvironmentConfig",
    "ReplayLimits",
    "RuntimeScheduleConfig",
    "StorageConfig",
    "load_audit_config",
    "load_config",
    "config_to_dict",
    "flatten_config",
    "resolve_env_ref",
]
