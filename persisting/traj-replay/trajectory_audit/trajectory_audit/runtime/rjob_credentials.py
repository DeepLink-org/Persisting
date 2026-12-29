"""Resolve AgentCompass RJob/OpenSandbox credentials for a child process.

AgentCompass intentionally keeps the RJob endpoint and API key outside its
public ``.env`` example.  The endpoint is regenerated when the service Pod
starts and the key lives in the private TOML profile.  This module mirrors
that repository-local contract without sourcing shell code or putting the key
in audit metadata.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import subprocess
from typing import Mapping
from urllib.parse import urlparse

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - only for Python 3.10 users
    tomllib = None

try:  # Optional fallback commonly present in AgentCompass environments.
    import toml as _toml_legacy
except ModuleNotFoundError:  # pragma: no cover - minimal audit environments
    _toml_legacy = None


_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DEFAULT_ENDPOINT_ROOT = Path("sandbox/RjobOpensandbox/.rjob-server")
_DEFAULT_PRIVATE_CONFIG = Path("sandbox/RjobOpensandbox/config/swe-gym.private.toml")


class RJobCredentialError(ValueError):
    """Raised when the local AgentCompass RJob profile cannot be resolved."""


@dataclass(frozen=True, slots=True)
class RJobCredentials:
    """Resolved values kept in memory and injected only into a child env."""

    domain: str
    api_key: str = field(repr=False)
    endpoint_file: Path | None = None
    private_config: Path | None = None

    def to_env(self, *, domain_env: str = "OPEN_SANDBOX_DOMAIN", api_key_env: str = "OPEN_SANDBOX_API_KEY") -> dict[str, str]:
        return {domain_env: self.domain, api_key_env: self.api_key}


def _env_name(value: str, field_name: str) -> str:
    if _ENV_NAME_RE.fullmatch(value) is None:
        raise RJobCredentialError(f"{field_name} must be an environment-variable name")
    return value


def _read_domain(path: Path) -> str:
    try:
        value = path.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError) as exc:
        raise RJobCredentialError(f"cannot read RJob endpoint file: {path}") from exc
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise RJobCredentialError(f"RJob endpoint is not an HTTP origin: {path}")
    if parsed.username or parsed.password:
        raise RJobCredentialError("RJob endpoint must not contain userinfo")
    return value.rstrip("/")


def _read_simple_dotenv(path: Path, values: dict[str, str]) -> None:
    """Read plain dotenv assignments without sourcing arbitrary shell code."""

    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        name, raw_value = line.split("=", 1)
        name = name.strip()
        if _ENV_NAME_RE.fullmatch(name) is None or name in values:
            continue
        value = raw_value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if value:
            values[name] = value


def _select_endpoint_file(root: Path) -> Path:
    endpoint_root = root / _DEFAULT_ENDPOINT_ROOT
    candidates: list[tuple[int, Path]] = []
    if endpoint_root.is_dir():
        for path in endpoint_root.rglob("endpoint"):
            if not path.is_file():
                continue
            try:
                if not path.read_text(encoding="utf-8").strip():
                    continue
                candidates.append((path.stat().st_mtime_ns, path))
            except OSError:
                continue
    if not candidates:
        raise RJobCredentialError(
            f"no active RJob endpoint file found below {endpoint_root}"
        )
    # The server rewrites its profile endpoint on every Pod start.  Selecting
    # the newest non-empty profile handles profile names that vary by cluster.
    return max(candidates, key=lambda item: (item[0], str(item[1])))[1]


def _read_api_key(path: Path, *, agentcompass_root: Path) -> str:
    value: object | None = None
    if tomllib is not None:
        try:
            with path.open("rb") as stream:
                value = tomllib.load(stream)
        except (OSError, ValueError) as exc:
            raise RJobCredentialError(f"cannot read RJob private config: {path}") from exc
    elif _toml_legacy is not None:
        try:
            value = _toml_legacy.load(str(path))
        except (OSError, ValueError) as exc:
            raise RJobCredentialError(f"cannot read RJob private config: {path}") from exc
    else:  # Python 3.10 audit env: use the already-provisioned AgentCompass venv.
        helper = agentcompass_root / ".venv/bin/python"
        if helper.is_file() and os.access(helper, os.X_OK):
            probe = subprocess.run(
                [
                    str(helper),
                    "-c",
                    "import sys,tomllib; print(tomllib.load(open(sys.argv[1], 'rb')).get('server', {}).get('api_key', ''))",
                    str(path),
                ],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if probe.returncode == 0 and probe.stdout.strip():
                return probe.stdout.strip()
        raise RJobCredentialError(
            "reading the private TOML profile requires tomllib/tomli or AgentCompass .venv/bin/python"
        )
    server = value.get("server") if isinstance(value, dict) else None
    api_key = server.get("api_key") if isinstance(server, dict) else None
    if not isinstance(api_key, str) or not api_key.strip():
        raise RJobCredentialError(f"RJob private config has no non-empty server.api_key: {path}")
    return api_key.strip()


def resolve_rjob_credentials(
    agentcompass_root: str | Path,
    *,
    endpoint_file: str | Path | None = None,
    private_config: str | Path | None = None,
    dotenv_path: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
    domain_env: str = "OPEN_SANDBOX_DOMAIN",
    api_key_env: str = "OPEN_SANDBOX_API_KEY",
) -> RJobCredentials:
    """Resolve credentials, preferring explicit child-env overrides.

    Missing environment values are filled from AgentCompass's live endpoint
    file and private TOML profile.  No shell is sourced and the API key is not
    returned in an exception message or public descriptor.
    """

    domain_env = _env_name(domain_env, "domain_env")
    api_key_env = _env_name(api_key_env, "api_key_env")
    values = dict(os.environ if environ is None else environ)
    root = Path(agentcompass_root).resolve()
    _read_simple_dotenv(root / ".env", values)
    if dotenv_path is not None:
        _read_simple_dotenv(Path(dotenv_path).resolve(), values)
    configured_domain = str(values.get(domain_env) or values.get("OPEN_SANDBOX_DOMAIN") or "").strip()
    configured_key = str(values.get(api_key_env) or values.get("OPEN_SANDBOX_API_KEY") or "").strip()

    endpoint_path: Path | None = None
    if configured_domain:
        domain = _validate_domain(configured_domain)
    else:
        endpoint_path = (
            Path(endpoint_file).resolve()
            if endpoint_file is not None
            else _select_endpoint_file(root)
        )
        if not endpoint_path.is_file():
            raise RJobCredentialError(f"RJob endpoint file is unavailable: {endpoint_path}")
        domain = _read_domain(endpoint_path)

    private_path: Path | None = None
    if configured_key:
        api_key = configured_key
    else:
        private_path = (
            Path(private_config).resolve()
            if private_config is not None
            else (root / _DEFAULT_PRIVATE_CONFIG).resolve()
        )
        if not private_path.is_file():
            raise RJobCredentialError(f"RJob private config is unavailable: {private_path}")
        api_key = _read_api_key(private_path, agentcompass_root=root)

    return RJobCredentials(
        domain=domain,
        api_key=api_key,
        endpoint_file=endpoint_path,
        private_config=private_path,
    )


def _validate_domain(value: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise RJobCredentialError("OpenSandbox domain must be an HTTP origin")
    if parsed.username or parsed.password:
        raise RJobCredentialError("OpenSandbox domain must not contain userinfo")
    return value.rstrip("/")


__all__ = ["RJobCredentialError", "RJobCredentials", "resolve_rjob_credentials"]
