"""SWE-Gym/mini-swe-agent replay through AgentCompass SandboxReplay."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path

import re
import signal
import stat
import subprocess
import sys
import time
from typing import Any, Mapping

from ..core.evidence import baseline_evidence, verifier_evidence
from ..ingestion.normalizers import _sanitize
from ..core.replay import ReplayExecutionError
from ..runtime.rjob_credentials import RJobCredentialError, resolve_rjob_credentials


_SUPPORTED_INTERVENTIONS = {"neutral_continue", "reconsider", "diagnostic_hint"}
_RECONSIDER_MESSAGE = (
    "An offline audit restored execution immediately before the selected action. "
    "Reconsider the next decision using only the task, conversation, workspace, and "
    "tool evidence already available. Do not assume evaluator feedback or a reference patch."
)
_MAX_HINT_CHARS = 4_000


def _preflight_swe_gym_evaluator(root: Path) -> dict[str, Any]:
    """Verify the owned evaluator fork and its imports in an isolated process."""

    evaluator_root = root / "docker-data/swe_gym_images/SWE-Bench-Fork"
    package_root = evaluator_root / "swebench"
    agent_python = root / ".venv/bin/python"
    result: dict[str, Any] = {
        "root": str(evaluator_root),
        "fork_exists": package_root.is_dir(),
        "importable": False,
        "source_matches_fork": False,
    }
    if not package_root.is_dir():
        result["error"] = "evaluator_fork_missing"
        return result
    if not agent_python.is_file() or not os.access(agent_python, os.X_OK):
        result["error"] = "agentcompass_python_missing"
        return result

    probe = """
import sys
from pathlib import Path

expected = Path(sys.argv[1]).resolve()
try:
    from swebench.harness import constants, run_evaluation
    from swebench.harness.grading import get_eval_report
    try:
        from swebench.harness.test_spec.test_spec import make_test_spec
    except ImportError:
        from swebench.harness.test_spec import make_test_spec
except Exception:
    raise SystemExit(2)
origin = Path(run_evaluation.__file__).resolve()
raise SystemExit(0 if origin.is_relative_to(expected) else 3)
"""
    probe_env = os.environ.copy()
    probe_env["PYTHONPATH"] = str(evaluator_root)
    try:
        completed = subprocess.run(
            [str(agent_python), "-c", probe, str(evaluator_root)],
            env=probe_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        result["error"] = "evaluator_import_probe_failed"
        return result

    if completed.returncode == 0:
        result["importable"] = True
        result["source_matches_fork"] = True
    elif completed.returncode == 3:
        result["importable"] = True
        result["error"] = "evaluator_import_resolved_outside_owned_fork"
    else:
        result["error"] = "evaluator_import_failed"
    return result


@dataclass(frozen=True, slots=True)
class MiniSweReplayConfig:
    agentcompass_root: Path
    environment_type: str = "rjob_opensandbox"
    launcher_path: Path | None = None
    results_root: Path | None = None
    process_timeout_seconds: float = 14_400.0
    agent_timeout_seconds: int = 14_400
    command_timeout_seconds: int = 600
    watchdog_timeout_seconds: int = 14_400
    max_steps: int = 100
    open_qps: float = 1.0
    model_name: str | None = None
    model_base_url: str | None = None
    # ``None`` preserves legacy launcher behavior.  A public config that
    # declares a model sets this to its resolved key or the explicit sentinel
    # ``EMPTY`` for keyless endpoints.
    model_api_key: str | None = field(default=None, repr=False)
    dependency_cache: Path | None = None
    dotenv_path: Path | None = None
    rjob_endpoint_file: Path | None = None
    rjob_private_config: Path | None = None
    rjob_domain_env: str = "OPEN_SANDBOX_DOMAIN"
    rjob_api_key_env: str = "OPEN_SANDBOX_API_KEY"
    docker_socket: Path = Path("/var/run/docker.sock")

    def __post_init__(self) -> None:
        if not self.agentcompass_root.is_absolute():
            raise ValueError("agentcompass_root must be absolute")
        if self.environment_type not in {"docker", "rjob_opensandbox"}:
            raise ValueError("environment_type must be docker or rjob_opensandbox")
        for name in (
            "process_timeout_seconds",
            "agent_timeout_seconds",
            "command_timeout_seconds",
            "watchdog_timeout_seconds",
            "max_steps",
            "open_qps",
        ):
            if float(getattr(self, name)) <= 0:
                raise ValueError(f"{name} must be positive")
        for name in (
            "launcher_path",
            "results_root",
            "dependency_cache",
            "dotenv_path",
            "rjob_endpoint_file",
            "rjob_private_config",
            "docker_socket",
        ):
            value = getattr(self, name)
            if value is not None and not value.is_absolute():
                raise ValueError(f"{name} must be absolute")


def preflight_mini_swe_replay(config: MiniSweReplayConfig) -> dict[str, Any]:
    """Inspect local replay prerequisites without returning configuration values."""

    root = config.agentcompass_root.resolve()
    default_launcher = (
        "tools/run_swe_gym_rjob_replays.sh"
        if config.environment_type == "rjob_opensandbox"
        else "tools/run_swe_gym_replays.sh"
    )
    launcher = (config.launcher_path or root / default_launcher).resolve()
    dotenv = (config.dotenv_path or root / ".env").resolve()
    env_keys = (
        "OPEN_SANDBOX_DOMAIN",
        "OPEN_SANDBOX_API_KEY",
        "MODEL_NAME",
        "MODEL_BASE_URL",
        "MODEL_API_KEY",
    )
    presence = {key: bool(os.environ.get(key)) for key in env_keys}
    if dotenv.is_file():
        try:
            for line in dotenv.read_text(encoding="utf-8").splitlines():
                match = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$", line)
                if match is None or match.group(1) not in presence or presence[match.group(1)]:
                    continue
                raw = match.group(2).strip()
                if raw and not raw.startswith("#") and raw not in {"''", '\"\"'}:
                    presence[match.group(1)] = True
        except OSError:
            pass
    credential_source: dict[str, str] = {}
    credential_error: str | None = None
    credential_resolved: bool | None = None
    if config.environment_type == "rjob_opensandbox":
        credential_resolved = False
        try:
            credentials = resolve_rjob_credentials(
                root,
                endpoint_file=config.rjob_endpoint_file,
                private_config=config.rjob_private_config,
                dotenv_path=config.dotenv_path,
                environ=os.environ,
                domain_env=config.rjob_domain_env,
                api_key_env=config.rjob_api_key_env,
            )
            credential_resolved = True
            if credentials.endpoint_file is not None:
                credential_source["endpoint_file"] = str(credentials.endpoint_file)
            if credentials.private_config is not None:
                credential_source["private_config"] = str(credentials.private_config)
        except RJobCredentialError as exc:
            credential_error = str(exc)
    socket_path = config.docker_socket.resolve()
    try:
        socket_is_unix = stat.S_ISSOCK(socket_path.stat().st_mode)
    except OSError:
        socket_is_unix = False
    socket_available = (
        socket_is_unix
        and os.access(socket_path, os.R_OK)
        and os.access(socket_path, os.W_OK)
    )
    sandbox_runtime = root / "sandbox/SandboxReplay/runtime/_out/bin/sandbox-replay"
    agent_runtime = root / "sandbox/SweEval/runtimes/_out/mini-swe-agent/bin/mini-swe-agent"
    evaluator = _preflight_swe_gym_evaluator(root)
    evaluator_ready = bool(evaluator["importable"] and evaluator["source_matches_fork"])
    remote_ready = credential_resolved is True
    model_ready = bool(config.model_name or presence["MODEL_NAME"]) and bool(
        config.model_base_url or presence["MODEL_BASE_URL"]
    ) and bool(config.model_api_key or presence["MODEL_API_KEY"] or (config.model_name and config.model_base_url))
    local_ready = socket_available
    runtimes_ready = all(path.is_file() and os.access(path, os.X_OK) for path in (sandbox_runtime, agent_runtime))
    launcher_ready = launcher.is_file() and os.access(launcher, os.X_OK)
    return {
        "schema_version": "mini-swe-replay-preflight/v1",
        "agentcompass_root": str(root),
        "root_exists": root.is_dir(),
        "launcher": str(launcher),
        "launcher_exists": launcher.is_file(),
        "launcher_executable": launcher_ready,
        "dotenv": {"path": str(dotenv), "exists": dotenv.is_file()},
        "env_key_presence": presence,
        "rjob_credentials": {
            "resolved": credential_resolved,
            "sources": credential_source,
            **({"error": credential_error} if credential_error else {}),
        },
        "remote_sandbox_available": remote_ready,
        "model_configuration_available": model_ready,
        "docker": {
            "socket_path": str(socket_path),
            "socket_is_unix": socket_is_unix,
            "socket_available": socket_available,
        },
        "runtimes": {
            "sandbox_replay_executable": sandbox_runtime.is_file() and os.access(sandbox_runtime, os.X_OK),
            "mini_swe_agent_executable": agent_runtime.is_file() and os.access(agent_runtime, os.X_OK),
        },
        "evaluator": evaluator,
        "rjob_ready": (
            config.environment_type == "rjob_opensandbox"
            and root.is_dir()
            and launcher_ready
            and runtimes_ready
            and evaluator_ready
            and remote_ready
            and model_ready
        ),
        "local_docker_ready": (
            config.environment_type == "docker"
            and root.is_dir()
            and launcher_ready
            and runtimes_ready
            and evaluator_ready
            and local_ready
            and model_ready
        ),
    }

class MiniSweReplayAdapter:
    """Run one isolated AgentCompass replay and read its fresh verifier result."""

    name = "mini_swe_agent"

    def __init__(self, config: MiniSweReplayConfig, artifact_root: str | Path) -> None:
        self.config = config
        self.artifact_root = Path(artifact_root)
        self.artifact_root.mkdir(parents=True, exist_ok=True)
        self.artifact_root.chmod(0o700)

    def run(
        self,
        *,
        case: dict[str, Any],
        experiment_id: str,
        spec: dict[str, Any],
    ) -> dict[str, Any]:
        started = time.monotonic()
        boundary = self._boundary(case, str(spec.get("boundary_id") or ""))
        native = boundary.get("native") if isinstance(boundary.get("native"), dict) else {}
        after_step = native.get("after_step")
        if boundary.get("phase") != "before_action" or boundary.get("replayable") is not True:
            raise ReplayExecutionError(
                "mini-swe replay requires a replayable before_action boundary",
                category="invalid_boundary",
                censored=True,
            )
        if isinstance(after_step, bool) or not isinstance(after_step, int) or after_step < 0:
            raise ReplayExecutionError(
                "mini-swe replay boundary lacks a non-negative after_step",
                category="invalid_boundary",
                censored=True,
            )

        normalized = case.get("normalized") if isinstance(case.get("normalized"), dict) else {}
        task = normalized.get("task") if isinstance(normalized.get("task"), dict) else {}
        task_id = str(task.get("task_id") or task.get("instance_id") or "").strip()
        if not task_id:
            raise ReplayExecutionError(
                "mini-swe replay requires a SWE-Gym task_id",
                category="missing_task_id",
                censored=True,
            )
        attempt = self._positive_int(task.get("attempt_id") or 1, "source attempt")
        source_record = self._load_source_record(case, task_id)
        intervention = spec.get("intervention") if isinstance(spec.get("intervention"), dict) else {}
        continuation_messages = self._continuation_messages(intervention)

        experiment_root = self.artifact_root / experiment_id
        experiment_root.mkdir(parents=True, exist_ok=True)
        experiment_root.chmod(0o700)
        source_path = experiment_root / "source.detail.json"
        manifest_path = experiment_root / "playback-manifest.json"
        self._write_private_json_once(source_path, source_record)
        max_steps = self._max_steps(spec)
        manifest_case: dict[str, Any] = {
            "trajectory": str(source_path.resolve()),
            "source_attempt": attempt,
            "after_step": after_step,
            "max_steps": max_steps,
        }
        if continuation_messages:
            manifest_case["continuation_messages"] = continuation_messages
        manifest = {task_id: manifest_case}
        self._write_private_json_once(manifest_path, manifest)

        experiment_name = self._experiment_name(experiment_id)
        command = self._command(manifest_path, experiment_name)
        completed = self._run_bounded(command, experiment_root, spec, max_steps)
        run_root = self._resolve_run_root(completed["stdout_path"], experiment_name)
        details_path, detail = self._load_result_detail(
            run_root,
            task_id,
            min_mtime_ns=completed["started_at_epoch_ns"],
        )
        result = self._parse_result(
            case=case,
            experiment_id=experiment_id,
            task_id=task_id,
            after_step=after_step,
            continuation_messages=continuation_messages,
            detail=detail,
            details_path=details_path,
            completed=completed,
            elapsed_seconds=time.monotonic() - started,
        )
        result["matching"] = {
            "seed_requested": spec.get("seed"), "seed_applied": None,
            "seed_note": "launcher_does_not_attest_model_rng_seed; seed_is_pairing_identifier_only",
            "execution_budget": spec.get("execution_budget") or {},
            "model": self.config.model_name,
        }
        result["intervention_evidence"]["requested_intervention"] = intervention
        result["artifact_refs"].append(
            {"role": "manifest", "path": str(manifest_path), "sha256": self._file_sha256(manifest_path)}
        )
        result_path = experiment_root / "result.json"
        self._write_json_once(result_path, result)
        if result.get("verification", {}).get("valid") is not True:
            error = result.get("error") if isinstance(result.get("error"), dict) else {}
            raise ReplayExecutionError(
                str(error.get("message") or "mini-swe replay verifier produced no valid result"),
                category=str(error.get("category") or "invalid_verifier_result"),
                censored=True,
                result=result,
            )
        return result

    @staticmethod
    def _boundary(case: dict[str, Any], boundary_id: str) -> dict[str, Any]:
        normalized = case.get("normalized") if isinstance(case.get("normalized"), dict) else {}
        for boundary in normalized.get("boundaries") or []:
            if isinstance(boundary, dict) and str(boundary.get("boundary_id")) == boundary_id:
                return boundary
        raise ReplayExecutionError(
            f"unknown mini-swe boundary {boundary_id!r}",
            category="invalid_boundary",
            censored=True,
        )

    @staticmethod
    def _load_source_record(case: dict[str, Any], task_id: str) -> dict[str, Any]:
        source = case.get("source") if isinstance(case.get("source"), dict) else {}
        path = Path(str(source.get("locator") or source.get("path") or ""))
        line_number = int(source.get("line_number") or 0)
        if not path.is_file():
            raise ReplayExecutionError(
                f"source trajectory file is unavailable: {path}",
                category="missing_source",
                censored=True,
            )
        try:
            with path.open(encoding="utf-8") as stream:
                for current, line in enumerate(stream, 1):
                    if not line.strip():
                        continue
                    if line_number and current != line_number:
                        continue
                    value = json.loads(line)
                    if not line_number and isinstance(value, dict):
                        candidate = str(value.get("task_id") or value.get("instance_id") or "")
                        if candidate and candidate != task_id:
                            continue
                    if isinstance(value, dict):
                        return value
                    break
        except (OSError, json.JSONDecodeError) as exc:
            raise ReplayExecutionError(
                f"cannot load mini-swe source record: {exc}",
                category="invalid_source",
                censored=True,
            ) from exc
        raise ReplayExecutionError(
            f"source record was not found at line={line_number} task_id={task_id!r}",
            category="missing_source_record",
            censored=True,
        )

    @staticmethod
    def _continuation_messages(intervention: Mapping[str, Any]) -> list[dict[str, str]]:
        kind = str(intervention.get("type") or intervention.get("kind") or "")
        if kind not in _SUPPORTED_INTERVENTIONS:
            raise ReplayExecutionError(
                f"mini-swe MVP does not support intervention {kind!r}",
                category="unsupported_intervention",
                censored=True,
            )
        if kind == "neutral_continue":
            return []
        if kind == "reconsider":
            payload = intervention.get("payload") if isinstance(intervention.get("payload"), Mapping) else {}
            prompt = str(payload.get("prompt") or "").strip()
            if len(prompt) > _MAX_HINT_CHARS:
                raise ReplayExecutionError(
                    f"reconsider prompt exceeds {_MAX_HINT_CHARS} characters",
                    category="invalid_intervention",
                    censored=True,
                )
            content = _RECONSIDER_MESSAGE
            if prompt:
                content += "\n\nAudit-requested reconsideration:\n" + prompt
            return [{"role": "user", "content": content}]
        payload = intervention.get("payload") if isinstance(intervention.get("payload"), Mapping) else {}
        hint = str(payload.get("message") or payload.get("hint") or "").strip()
        if not hint:
            raise ReplayExecutionError(
                "diagnostic_hint intervention requires payload.message",
                category="invalid_intervention",
                censored=True,
            )
        if len(hint) > _MAX_HINT_CHARS:
            raise ReplayExecutionError(
                f"diagnostic_hint exceeds {_MAX_HINT_CHARS} characters",
                category="invalid_intervention",
                censored=True,
            )
        return [{
            "role": "user",
            "content": (
                "Continue solving after reconsidering this non-oracle diagnostic hint. "
                "Do not assume a reference patch or hidden evaluator feedback:\n\n" + hint
            ),
        }]

    def _max_steps(self, spec: dict[str, Any]) -> int:
        execution = spec.get("execution_budget") if isinstance(spec.get("execution_budget"), dict) else {}
        configured = self._positive_int(self.config.max_steps, "max_steps")
        raw = execution.get("max_steps")
        if raw in (None, ""):
            return configured
        return min(self._positive_int(raw, "max_steps"), configured)

    def _command(self, manifest_path: Path, experiment_name: str) -> list[str]:
        config = self.config
        default_launcher = (
            "tools/run_swe_gym_rjob_replays.sh"
            if config.environment_type == "rjob_opensandbox"
            else "tools/run_swe_gym_replays.sh"
        )
        launcher = config.launcher_path or config.agentcompass_root / default_launcher
        if not launcher.is_file():
            raise ReplayExecutionError(
                f"AgentCompass replay launcher is unavailable: {launcher}",
                category="missing_runner",
                censored=True,
            )
        command = [
            str(launcher),
            str(manifest_path.resolve()),
            "--experiment",
            experiment_name,
            "--limit",
            "1",
            "--concurrency",
            "1",
            "--open-qps",
            str(config.open_qps),
            "--run-id",
            "run",
        ]
        if config.model_name:
            command.extend(("--model-name", config.model_name))
        if config.model_base_url:
            command.extend(("--model-base-url", config.model_base_url))
        if config.model_api_key is not None:
            command.extend(("--model-api-key", config.model_api_key))
        if config.dependency_cache is None:
            command.append("--no-dependency-cache")
        else:
            command.extend(("--dependency-cache", str(config.dependency_cache.resolve())))
        return command

    def _run_bounded(
        self,
        command: list[str],
        experiment_root: Path,
        spec: dict[str, Any],
        max_steps: int,
    ) -> dict[str, Any]:
        stdout_path = experiment_root / "runner.stdout.txt"
        stderr_path = experiment_root / "runner.stderr.txt"
        execution = spec.get("execution_budget") if isinstance(spec.get("execution_budget"), dict) else {}
        requested = float(execution.get("total_timeout_seconds") or 0)
        timeout = (
            min(self.config.process_timeout_seconds, requested)
            if requested > 0
            else self.config.process_timeout_seconds
        )
        agent_timeout = min(
            self.config.agent_timeout_seconds,
            self._positive_int(execution.get("agent_timeout_seconds") or self.config.agent_timeout_seconds, "agent timeout"),
        )
        command_timeout = min(
            self.config.command_timeout_seconds,
            self._positive_int(execution.get("command_timeout_seconds") or self.config.command_timeout_seconds, "command timeout"),
        )
        env = dict(os.environ)
        if self.config.environment_type == "rjob_opensandbox":
            try:
                credentials = resolve_rjob_credentials(
                    self.config.agentcompass_root,
                    endpoint_file=self.config.rjob_endpoint_file,
                    private_config=self.config.rjob_private_config,
                    dotenv_path=self.config.dotenv_path,
                    environ=env,
                    domain_env=self.config.rjob_domain_env,
                    api_key_env=self.config.rjob_api_key_env,
                )
            except RJobCredentialError as exc:
                raise ReplayExecutionError(
                    f"cannot resolve AgentCompass RJob credentials: {exc}",
                    category="missing_rjob_credentials",
                    censored=True,
                ) from exc
            env.update(
                credentials.to_env(
                    domain_env=self.config.rjob_domain_env,
                    api_key_env=self.config.rjob_api_key_env,
                )
            )
            # The stock AgentCompass launcher consumes these fixed names even
            # when the public audit config uses custom env references.
            env.update(
                {
                    "OPEN_SANDBOX_DOMAIN": credentials.domain,
                    "OPEN_SANDBOX_API_KEY": credentials.api_key,
                }
            )
            # AgentCompass's shell launcher sources its .env.  The command
            # override in _command is authoritative, while this value also
            # supports custom launchers and keeps the child self-contained.
        if self.config.model_api_key is not None:
            env["MODEL_API_KEY"] = self.config.model_api_key
        env.update({
            "SWE_GYM_STEP_LIMIT": str(max_steps),
            "SWE_GYM_ROLLOUT_TIMEOUT": str(agent_timeout),
            "SWE_GYM_COMMAND_TIMEOUT": str(command_timeout),
            "SWE_GYM_WATCHDOG_TIMEOUT": str(min(self.config.watchdog_timeout_seconds, max(1, int(timeout)))),
        })
        started_at_epoch_ns = time.time_ns()
        with stdout_path.open("w", encoding="utf-8") as stdout, stderr_path.open("w", encoding="utf-8") as stderr:
            stdout_path.chmod(0o600)
            stderr_path.chmod(0o600)
            process = subprocess.Popen(
                command,
                cwd=self.config.agentcompass_root,
                env=env,
                stdout=stdout,
                stderr=stderr,
                text=True,
                start_new_session=True,
            )
            try:
                returncode = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=10)
                raise ReplayExecutionError(
                    f"mini-swe replay exceeded outer timeout of {timeout} seconds",
                    category="runner_timeout",
                    censored=True,
                ) from exc
        return {
            "returncode": returncode,
            "started_at_epoch_ns": started_at_epoch_ns,
            "stdout_path": str(stdout_path),
            "stderr_path": str(stderr_path),
        }

    def _resolve_run_root(self, stdout_path: str, experiment_name: str) -> Path:
        candidates: list[Path] = []
        for line in Path(stdout_path).read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("latest_run="):
                candidates.append(Path(line.split("=", 1)[1].strip()))
        pointer = self.config.agentcompass_root / "run-logs" / f"swe-gym-rjob-{experiment_name}.latest"
        if pointer.is_file():
            candidates.append(Path(pointer.read_text(encoding="utf-8").strip()))
        namespace = (self.config.results_root or self.config.agentcompass_root / "results")
        allowed = (namespace / "swe-gym-rjob" / experiment_name).resolve()
        for candidate in reversed(candidates):
            try:
                resolved = candidate.resolve(strict=True)
            except OSError:
                continue
            if resolved.is_dir() and resolved.is_relative_to(allowed):
                return resolved
        raise ReplayExecutionError(
            "AgentCompass replay produced no isolated latest_run directory",
            category="runner_no_result",
            censored=True,
        )

    @staticmethod
    def _load_result_detail(
        run_root: Path,
        task_id: str,
        *,
        min_mtime_ns: int,
    ) -> tuple[Path, dict[str, Any]]:
        details_root = run_root / "details"
        if not details_root.is_dir():
            raise ReplayExecutionError(
                f"AgentCompass replay has no details directory: {details_root}",
                category="runner_no_result",
                censored=True,
            )
        matches: list[tuple[Path, dict[str, Any]]] = []
        for path in sorted(details_root.glob("*.json")):
            try:
                if path.stat().st_mtime_ns < min_mtime_ns:
                    continue
                value = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(value, dict) and str(value.get("task_id") or "") == task_id:
                matches.append((path, value))
        if len(matches) != 1:
            raise ReplayExecutionError(
                f"expected one fresh detail for {task_id!r}, found {len(matches)}",
                category="ambiguous_runner_result",
                censored=True,
            )
        return matches[0]

    def _parse_result(
        self,
        *,
        case: dict[str, Any],
        experiment_id: str,
        task_id: str,
        after_step: int,
        continuation_messages: list[dict[str, str]],
        detail: dict[str, Any],
        details_path: Path,
        completed: dict[str, Any],
        elapsed_seconds: float,
    ) -> dict[str, Any]:
        attempts = detail.get("attempts") if isinstance(detail.get("attempts"), dict) else {}
        if not attempts:
            raise ReplayExecutionError(
                "AgentCompass replay detail has no attempts",
                category="runner_no_result",
                censored=True,
            )
        attempt_key = sorted(attempts, key=self._attempt_sort_key)[-1]
        attempt = attempts[attempt_key]
        if not isinstance(attempt, dict):
            raise ReplayExecutionError(
                "AgentCompass replay attempt is malformed",
                category="invalid_runner_result",
                censored=True,
            )
        artifacts = attempt.get("artifacts") if isinstance(attempt.get("artifacts"), dict) else {}
        sandbox = artifacts.get("sandbox_replay") if isinstance(artifacts.get("sandbox_replay"), dict) else {}
        sdk = sandbox.get("result") if isinstance(sandbox.get("result"), dict) else {}
        if sdk.get("schema_version") != "sandbox-playback.result/v2":
            raise ReplayExecutionError(
                "fresh result lacks SandboxReplay v2 evidence",
                category="missing_sandbox_replay_result",
                censored=True,
            )
        if sdk.get("status") != "completed":
            error = sdk.get("error") if isinstance(sdk.get("error"), dict) else {}
            category = str(error.get("category") or "sandbox_replay_failed")
            raise ReplayExecutionError(
                str(error.get("message") or f"SandboxReplay status is {sdk.get('status')!r}"),
                category=category,
                censored=True,
            )
        agent = sdk.get("agent") if isinstance(sdk.get("agent"), dict) else {}
        if agent.get("type") != "mini-swe-agent" or agent.get("version") != "2.4.6":
            raise ReplayExecutionError(
                f"unexpected SandboxReplay agent identity: {agent!r}",
                category="invalid_runner_result",
                censored=True,
            )
        if sdk.get("after_step") != after_step:
            raise ReplayExecutionError(
                f"SandboxReplay used after_step={sdk.get('after_step')!r}, expected {after_step}",
                category="boundary_mismatch",
                censored=True,
            )
        transport_error = None
        try:
            self._validate_continuation_transport(sdk, continuation_messages)
        except ReplayExecutionError as exc:
            transport_error = {"category": exc.category, "message": str(exc)}

        summary = sandbox.get("summary") if isinstance(sandbox.get("summary"), dict) else {}
        comparisons = sandbox.get("observation_comparison")
        comparisons = comparisons if isinstance(comparisons, list) else []
        exact_count = sum(item.get("exact") is True for item in comparisons if isinstance(item, dict))
        different_count = sum(item.get("exact") is not True for item in comparisons if isinstance(item, dict))
        if not comparisons and isinstance(summary.get("exact_observations"), int):
            exact_count = int(summary["exact_observations"])
        if not comparisons and isinstance(summary.get("different_observations"), int):
            different_count = int(summary["different_observations"])
        replayed_calls = sdk.get("replayed_tool_calls")
        strict = (
            type(replayed_calls) is int
            and replayed_calls >= 0
            and (not comparisons or len(comparisons) == replayed_calls)
            and replayed_calls == exact_count
            and different_count == 0
        )

        verification = _sanitize(verifier_evidence(attempt))
        if attempt.get("status") != "completed":
            verification["valid"] = False
            verification["is_correct"] = None
            verification["invalid_reasons"].append("attempt_not_completed")
        verification_valid = verification["valid"]
        correct = verification["is_correct"]
        verifier_error = self._verifier_error(attempt) if not verification_valid else None
        normalized = case.get("normalized") if isinstance(case.get("normalized"), dict) else {}
        outcome = normalized.get("outcome") if isinstance(normalized.get("outcome"), dict) else {}
        baseline = baseline_evidence(outcome)
        baseline_correct = baseline["is_correct"]
        transport_payload = json.dumps(
            continuation_messages,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode()
        replay_trajectory = attempt.get("trajectory")
        if not isinstance(replay_trajectory, dict):
            replay_trajectory = artifacts.get("mini_swe_agent_raw_trajectory")
        if not isinstance(replay_trajectory, dict):
            replay_trajectory = None
        submission = str(attempt.get("final_answer") or "")
        submission_payload = submission.encode("utf-8")
        result = {
            "schema_version": "mini-swe-sandbox-replay-result/v1",
            "experiment_id": experiment_id,
            "task_id": task_id,
            "attempt_status": attempt.get("status"),
            "runner_returncode": completed["returncode"],
            "verification": {
                **verification,
                "valid": verification_valid,
                "is_correct": correct if verification_valid else None,
                "verifier": "swe_gym_fresh_container",
                **({"error": verifier_error} if verifier_error is not None else {}),
            },
            "fidelity": {
                "declared_tier": case.get("replay_tier") or normalized.get("capabilities", {}).get("replay_tier"),
                "effective_tier": "R2_reconstructed_prefix",
                "after_step": after_step,
                "replayed_tool_calls": replayed_calls,
                "exact_observations": exact_count,
                "different_observations": different_count,
                "strict": strict,
                "strict_fidelity": strict,
            },
            "baseline": baseline,
            "recovery": bool(baseline_correct is False and verification_valid and correct is True),
            "intervention_requested": bool(continuation_messages),
            "intervention_transported": transport_error is None if continuation_messages else False,
            "intervention_applied": (
                (sdk.get("metadata") or {}).get("continuation_messages_applied")
                if continuation_messages and transport_error is None else False
            ),
            "intervention_effective": None if continuation_messages else False,
            "intervention_evidence": {
                "transport_error": transport_error,
                "application_source": "sandbox_continued_transcript_attestation",
                "effectiveness_reason": "behavioral_adherence_not_measured; verifier_success_is_not_adherence",
                "continued_steps": sdk.get("continued_steps"),
            },
            "cost": {"sandbox_seconds": round(elapsed_seconds, 3), "sandbox_seconds_source": "adapter_wall_time_upper_bound", "verifier_calls": verification["verifier_calls"]},
            "intervention_transport": {
                "message_count": len(continuation_messages),
                "messages_sha256": hashlib.sha256(transport_payload).hexdigest(),
            },
            "submission": {
                "captured": bool(submission.strip()),
                "bytes": len(submission_payload),
                "sha256": hashlib.sha256(submission_payload).hexdigest(),
                "source": "attempt.final_answer",
            },
            "elapsed_seconds": round(elapsed_seconds, 3),
            "artifact_refs": [
                {"role": "details", "path": str(details_path), "sha256": self._file_sha256(details_path)},
                {"role": "stdout", "path": completed["stdout_path"]},
                {"role": "stderr", "path": completed["stderr_path"]},
            ],
        }
        if replay_trajectory is not None:
            result["replay_trajectory"] = replay_trajectory
        if verifier_error is not None:
            result["error"] = verifier_error
        if transport_error is not None:
            result["error"] = transport_error
            raise ReplayExecutionError(transport_error["message"], category=transport_error["category"], censored=True, result=result)
        return result

    @staticmethod
    def _verifier_error(attempt: Mapping[str, Any]) -> dict[str, str]:
        status = str(attempt.get("status") or "").strip()
        attempt_error = str(attempt.get("error") or "").strip()
        extra = attempt.get("extra") if isinstance(attempt.get("extra"), Mapping) else {}
        eval_raw = extra.get("eval_raw_data") if isinstance(extra.get("eval_raw_data"), Mapping) else {}
        eval_error = str(eval_raw.get("error") or "").strip()
        message = attempt_error or eval_error or (
            f"mini-swe replay verifier produced no valid result (attempt_status={status or 'unknown'})"
        )
        if status in {"eval_error", "run_error_or_eval_error"} or eval_error:
            category = "verifier_eval_error"
        elif status == "run_error":
            category = "replay_attempt_error"
        else:
            category = "invalid_verifier_result"
        return {"category": category, "message": message}

    @staticmethod
    def _validate_continuation_transport(
        result: Mapping[str, Any], expected: list[dict[str, str]]
    ) -> None:
        reported = result.get("continuation_message_count")
        metadata = result.get("metadata") if isinstance(result.get("metadata"), Mapping) else {}
        metadata_count = metadata.get("continuation_message_count")
        if not expected:
            if reported not in (None, 0) or metadata_count not in (None, 0):
                raise ReplayExecutionError(
                    "neutral replay unexpectedly transported continuation messages",
                    category="intervention_transport_mismatch",
                    censored=True,
                )
            return
        serialized = json.dumps(expected, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
        digest = hashlib.sha256(serialized).hexdigest()
        if (
            reported != len(expected)
            or metadata_count != len(expected)
            or metadata.get("continuation_messages_sha256") != digest
        ):
            raise ReplayExecutionError(
                "SandboxReplay did not attest the requested continuation messages",
                category="intervention_transport_mismatch",
                censored=True,
            )

    def _experiment_name(self, experiment_id: str) -> str:
        safe = re.sub(r"[^A-Za-z0-9._-]", "-", experiment_id).strip(".-")
        if not safe:
            safe = hashlib.sha256(experiment_id.encode()).hexdigest()[:16]
        return f"trajectory-audit-{safe[:80]}"

    @staticmethod
    def _attempt_sort_key(value: Any) -> tuple[int, int | str]:
        try:
            return (0, int(str(value)))
        except ValueError:
            return (1, str(value))

    @staticmethod
    def _positive_int(value: Any, label: str) -> int:
        if isinstance(value, bool):
            raise ReplayExecutionError(
                f"{label} must be a positive integer",
                category="invalid_configuration",
                censored=True,
            )
        try:
            parsed = int(value)
        except (TypeError, ValueError) as exc:
            raise ReplayExecutionError(
                f"{label} must be a positive integer",
                category="invalid_configuration",
                censored=True,
            ) from exc
        if parsed < 1:
            raise ReplayExecutionError(
                f"{label} must be a positive integer",
                category="invalid_configuration",
                censored=True,
            )
        return parsed

    @staticmethod
    def _write_private_json_once(path: Path, value: Any) -> None:
        serialized = json.dumps(value, ensure_ascii=True, indent=2, sort_keys=True) + "\n"
        if path.exists():
            if path.read_text(encoding="utf-8") != serialized:
                raise RuntimeError(f"refusing to overwrite non-identical artifact: {path}")
            path.chmod(0o600)
            return
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(serialized)

    @staticmethod
    def _write_json_once(path: Path, value: Any) -> None:
        serialized = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        if path.exists():
            if path.read_text(encoding="utf-8") != serialized:
                raise RuntimeError(f"refusing to overwrite non-identical artifact: {path}")
            path.chmod(0o600)
            return
        path.write_text(serialized, encoding="utf-8")
        path.chmod(0o600)

    @staticmethod
    def _file_sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()


__all__ = ["MiniSweReplayAdapter", "MiniSweReplayConfig", "preflight_mini_swe_replay"]
