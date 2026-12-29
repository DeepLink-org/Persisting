"""OpenHands replay adapter over a configured SandboxReplay runner.

The adapter owns experiment artifacts, timeout enforcement, and protocol
validation.  Environment allocation and benchmark verification remain the
responsibility of the external runner because those details are deployment
specific.  The runner command is an argv template, never a shell command.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import time
from typing import Any, Mapping

from ..ingestion.db_source import OPENHANDS_NATIVE_FORMAT
from ..core.replay import ReplayExecutionError


RUNNER_REQUEST_SCHEMA = "active-audit.sandbox-replay-request/v1"
RUNNER_RESULT_SCHEMA = "active-audit.sandbox-replay-result/v1"
RAW_SANDBOX_RESULT_SCHEMA = "sandbox-playback.result/v2"
MAX_RUNNER_OUTPUT_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class OpenHandsReplayConfig:
    """Configuration for a host-side wrapper that launches benchmark replay."""

    runner_argv_template: tuple[str, ...]
    working_directory: Path | None = None
    process_timeout_seconds: float = 3600.0
    native_format: str = OPENHANDS_NATIVE_FORMAT

    def __post_init__(self) -> None:
        if not self.runner_argv_template:
            raise ValueError("runner_argv_template cannot be empty")
        joined = "\0".join(self.runner_argv_template)
        if "{request}" not in joined:
            raise ValueError("runner_argv_template must contain {request}")
        allowed = {"{request}", "{output_dir}", "{experiment_id}"}
        for argument in self.runner_argv_template:
            remainder = argument
            for placeholder in allowed:
                remainder = remainder.replace(placeholder, "")
            if "{" in remainder or "}" in remainder:
                raise ValueError(f"unsupported runner argv placeholder in {argument!r}")
        if not 0 < self.process_timeout_seconds <= 86_400:
            raise ValueError("process_timeout_seconds must be in (0, 86400]")
        if self.working_directory is not None and not self.working_directory.is_absolute():
            raise ValueError("working_directory must be absolute")


class OpenHandsSandboxReplayAdapter:
    """Execute a matched OpenHands continuation through an external runner."""

    name = "openhands_sandbox_replay"

    def __init__(self, config: OpenHandsReplayConfig, artifact_root: str | Path) -> None:
        self.config = config
        self.artifact_root = Path(artifact_root).resolve()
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
        native = boundary.get("native") if isinstance(boundary.get("native"), Mapping) else {}
        action_seq = int(native.get("action_seq") or 0)
        after_step = int(native.get("after_step") if native.get("after_step") is not None else action_seq - 1)
        if action_seq < 1 or after_step < 0:
            raise ReplayExecutionError(
                "OpenHands boundary lacks a valid action_seq/after_step",
                category="invalid_boundary",
                censored=True,
            )
        intervention = spec.get("intervention") if isinstance(spec.get("intervention"), Mapping) else {}
        intervention_type = str(intervention.get("type") or intervention.get("kind") or "")
        if intervention_type not in {"neutral_continue", "reconsider", "diagnostic_hint"}:
            raise ReplayExecutionError(
                f"OpenHands MVP does not support intervention {intervention_type!r}",
                category="unsupported_intervention",
                censored=True,
            )

        source_record = self._load_source_record(case)
        playback = source_record.get("playback") if isinstance(source_record.get("playback"), Mapping) else {}
        native_format = str(playback.get("native_format") or "")
        if native_format != self.config.native_format:
            raise ReplayExecutionError(
                f"OpenHands native format {native_format!r} is not {self.config.native_format!r}",
                category="unsupported_native_format",
                censored=True,
            )
        events = self._native_events(source_record)
        experiment_root = self.artifact_root / experiment_id
        experiment_root.mkdir(parents=True, exist_ok=True)
        experiment_root.chmod(0o700)
        native_path = experiment_root / "source.openhands.json"
        self._write_private_json(native_path, events)
        assets = playback.get("trajectory_assets")
        request = {
            "schema_version": RUNNER_REQUEST_SCHEMA,
            "experiment_id": experiment_id,
            "source": {
                "trajectory": str(native_path),
                "trajectory_sha256": self._file_sha256(native_path),
                "native_format": native_format,
                "trajectory_assets": str(assets) if assets not in (None, "") else None,
                "task": (case.get("normalized") or {}).get("task"),
            },
            "sandbox_replay": {
                "agent": "openhands",
                "after_step": after_step,
                "max_steps": (spec.get("execution_budget") or {}).get("max_steps"),
            },
            "experiment": {
                "arm": spec.get("arm"),
                "seed": spec.get("seed"),
                "trial_index": spec.get("trial_index"),
                "matched_group_id": spec.get("matched_group_id"),
                "boundary_id": spec.get("boundary_id"),
                "intervention": {**dict(intervention), "type": intervention_type},
            },
        }
        request["source"] = {key: value for key, value in request["source"].items() if value is not None}
        request["sandbox_replay"] = {
            key: value for key, value in request["sandbox_replay"].items() if value is not None
        }
        request_path = experiment_root / "request.json"
        self._write_private_json(request_path, request)
        execution_budget = spec.get("execution_budget") or {}
        requested_total_timeout = float(
            execution_budget.get("total_timeout_seconds") or self.config.process_timeout_seconds
        )
        requested_agent_timeout = float(
            execution_budget.get("agent_timeout_seconds") or self.config.process_timeout_seconds
        )
        completed = self._run_bounded(
            self._runner_argv(request_path, experiment_root, experiment_id),
            experiment_root,
            min(
                self.config.process_timeout_seconds,
                max(0.001, requested_total_timeout),
                max(0.001, requested_agent_timeout),
            ),
        )
        result = self._parse_runner_result(completed["stdout"])
        if result.get("schema_version") == RAW_SANDBOX_RESULT_SCHEMA:
            result = self._raw_sandbox_result(result)
        self._validate_audit_result(result)
        if completed["returncode"] != 0 or result.get("status") == "failed":
            error = result.get("error") if isinstance(result.get("error"), Mapping) else {}
            raise ReplayExecutionError(
                str(error.get("message") or f"OpenHands replay runner exited {completed['returncode']}"),
                category=str(error.get("category") or "runner_failed"),
                censored=bool(error.get("censored", True)),
            )
        verification = self._selected_fields(
            result.get("verification"),
            {"valid", "is_correct", "score", "success_rate", "status", "verifier", "verifier_revision"},
        )
        fidelity = self._selected_fields(
            result.get("fidelity"),
            {"effective_tier", "prefix_ready", "strict", "strict_fidelity", "replayed_tool_calls", "exact_observations", "different_observations", "warning_count", "note"},
        )
        baseline = self._selected_fields(
            result.get("baseline"),
            {"valid", "is_correct", "score", "status"},
        )
        recovery = bool(
            baseline.get("valid")
            and baseline.get("is_correct") is False
            and verification.get("valid")
            and verification.get("is_correct") is True
        )
        adapter_result = {
            "schema_version": "openhands-sandbox-replay-result/v1",
            "experiment_id": experiment_id,
            "attempt_status": result.get("status"),
            "verification": verification,
            "fidelity": {
                "declared_tier": case.get("replay_tier"),
                **fidelity,
            },
            "baseline": baseline,
            "recovery": recovery,
            **{key: result.get(key) for key in ("intervention_requested", "intervention_transported", "intervention_applied", "intervention_effective", "intervention_evidence") if key in result},
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "artifact_refs": [
                {
                    "role": "request",
                    "path": str(request_path),
                    "sha256": self._file_sha256(request_path),
                },
                {
                    "role": "stdout",
                    "path": completed["stdout_path"],
                    "sha256": self._file_sha256(Path(completed["stdout_path"])),
                },
                {
                    "role": "stderr",
                    "path": completed["stderr_path"],
                    "sha256": self._file_sha256(Path(completed["stderr_path"])),
                },
                *self._validated_artifact_refs(result.get("artifact_refs"), experiment_root),
            ],
        }
        replay_trajectory = result.get("trajectory")
        if isinstance(replay_trajectory, (dict, list)):
            adapter_result["replay_trajectory"] = replay_trajectory
        result_path = experiment_root / "result.json"
        self._write_private_json(result_path, adapter_result)
        return adapter_result

    @staticmethod
    def _boundary(case: Mapping[str, Any], boundary_id: str) -> Mapping[str, Any]:
        normalized = case.get("normalized") if isinstance(case.get("normalized"), Mapping) else {}
        for boundary in normalized.get("boundaries") or []:
            if isinstance(boundary, Mapping) and str(boundary.get("boundary_id")) == boundary_id:
                return boundary
        raise ReplayExecutionError(
            f"unknown boundary {boundary_id!r}",
            category="invalid_boundary",
            censored=True,
        )

    @staticmethod
    def _load_source_record(case: Mapping[str, Any]) -> dict[str, Any]:
        source = case.get("source") if isinstance(case.get("source"), Mapping) else {}
        locator = Path(str(source.get("locator") or source.get("path") or ""))
        line_number = int(source.get("line_number") or 0)
        if not locator.is_file() or line_number < 1:
            raise ReplayExecutionError(
                "OpenHands source requires an available JSONL locator and positive line_number",
                category="missing_source",
                censored=True,
            )
        try:
            with locator.open(encoding="utf-8") as handle:
                for current, line in enumerate(handle, 1):
                    if current == line_number:
                        value = json.loads(line)
                        if not isinstance(value, dict):
                            break
                        return value
        except (OSError, json.JSONDecodeError) as exc:
            raise ReplayExecutionError(
                f"cannot read OpenHands source record: {type(exc).__name__}: {exc}",
                category="missing_source",
                censored=True,
            ) from exc
        raise ReplayExecutionError(
            f"OpenHands source record is absent at line {line_number}",
            category="missing_source_record",
            censored=True,
        )

    @staticmethod
    def _native_events(record: Mapping[str, Any]) -> list[dict[str, Any]]:
        candidates: list[Any] = [record.get("events"), record.get("history")]
        for key in ("state", "payload", "result"):
            container = record.get(key)
            if isinstance(container, Mapping):
                candidates.extend((container.get("events"), container.get("history")))
        for candidate in candidates:
            if isinstance(candidate, list) and candidate and all(isinstance(item, Mapping) for item in candidate):
                return [dict(item) for item in candidate]
        raise ReplayExecutionError(
            "OpenHands wrapper contains no native event list",
            category="invalid_native_trajectory",
            censored=True,
        )

    def _runner_argv(self, request: Path, output_dir: Path, experiment_id: str) -> list[str]:
        replacements = {
            "{request}": str(request),
            "{output_dir}": str(output_dir),
            "{experiment_id}": experiment_id,
        }
        argv: list[str] = []
        for original in self.config.runner_argv_template:
            value = original
            for placeholder, replacement in replacements.items():
                value = value.replace(placeholder, replacement)
            argv.append(value)
        return argv

    def _run_bounded(self, argv: list[str], root: Path, timeout_seconds: float) -> dict[str, Any]:
        stdout_path = root / "runner.stdout"
        stderr_path = root / "runner.stderr"
        with stdout_path.open("w", encoding="utf-8") as stdout_handle, stderr_path.open(
            "w", encoding="utf-8"
        ) as stderr_handle:
            os.chmod(stdout_path, 0o600)
            os.chmod(stderr_path, 0o600)
            try:
                process = subprocess.Popen(
                    argv,
                    cwd=str(self.config.working_directory) if self.config.working_directory else None,
                    stdin=subprocess.DEVNULL,
                    stdout=stdout_handle,
                    stderr=stderr_handle,
                    text=True,
                    start_new_session=True,
                )
            except OSError as exc:
                raise ReplayExecutionError(
                    f"cannot launch OpenHands replay runner: {type(exc).__name__}: {exc}",
                    category="runner_launch_failed",
                    censored=True,
                ) from exc
            try:
                process.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired as exc:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=5.0)
                except (ProcessLookupError, subprocess.TimeoutExpired):
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
                raise ReplayExecutionError(
                    f"OpenHands replay exceeded {timeout_seconds:.3f}s",
                    category="replay_timeout",
                    censored=True,
                ) from exc
            finally:
                stdout_handle.flush()
                stderr_handle.flush()
        os.chmod(stdout_path, 0o600)
        os.chmod(stderr_path, 0o600)
        if stdout_path.stat().st_size > MAX_RUNNER_OUTPUT_BYTES:
            raise ReplayExecutionError(
                "OpenHands replay runner stdout exceeded 8 MiB",
                category="runner_output_too_large",
                censored=True,
            )
        if stderr_path.stat().st_size > MAX_RUNNER_OUTPUT_BYTES:
            raise ReplayExecutionError(
                "OpenHands replay runner stderr exceeded 8 MiB",
                category="runner_output_too_large",
                censored=True,
            )
        try:
            stdout = stdout_path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise ReplayExecutionError(
                "OpenHands replay runner stdout is not UTF-8",
                category="invalid_runner_output",
                censored=True,
            ) from exc
        return {
            "returncode": process.returncode,
            "stdout": stdout,
            "stdout_path": str(stdout_path),
            "stderr_path": str(stderr_path),
        }

    @staticmethod
    def _parse_runner_result(stdout: str) -> dict[str, Any]:
        lines = [line for line in stdout.splitlines() if line.strip()]
        if len(lines) != 1:
            raise ReplayExecutionError(
                "OpenHands replay runner stdout must contain exactly one JSON object",
                category="invalid_runner_output",
                censored=True,
            )
        try:
            value = json.loads(lines[0])
        except json.JSONDecodeError as exc:
            raise ReplayExecutionError(
                "OpenHands replay runner stdout is not valid JSON",
                category="invalid_runner_output",
                censored=True,
            ) from exc
        if not isinstance(value, dict):
            raise ReplayExecutionError(
                "OpenHands replay runner result must be an object",
                category="invalid_runner_output",
                censored=True,
            )
        return value

    @staticmethod
    def _raw_sandbox_result(result: Mapping[str, Any]) -> dict[str, Any]:
        status = str(result.get("status") or "")
        error = result.get("error") if isinstance(result.get("error"), Mapping) else {}
        return {
            "schema_version": RUNNER_RESULT_SCHEMA,
            "status": status,
            "verification": {"valid": False, "is_correct": None},
            "fidelity": {
                "effective_tier": "R3_restart_only",
                "prefix_ready": status == "completed",
                "strict": False,
                "note": "raw SandboxReplay output has no benchmark verifier outcome",
            },
            "baseline": {"valid": False, "is_correct": None},
            "error": dict(error),
        }

    @staticmethod
    def _validate_audit_result(result: Mapping[str, Any]) -> None:
        if result.get("schema_version") != RUNNER_RESULT_SCHEMA:
            raise ReplayExecutionError(
                f"unsupported OpenHands runner result schema {result.get('schema_version')!r}",
                category="invalid_runner_output",
                censored=True,
            )
        if result.get("status") not in {"completed", "failed"}:
            raise ReplayExecutionError(
                f"invalid OpenHands runner status {result.get('status')!r}",
                category="invalid_runner_output",
                censored=True,
            )
        for field in ("verification", "fidelity"):
            if not isinstance(result.get(field), Mapping):
                raise ReplayExecutionError(
                    f"OpenHands runner result requires object field {field}",
                    category="invalid_runner_output",
                    censored=True,
                )
        verification = result["verification"]
        if not isinstance(verification.get("valid"), bool):
            raise ReplayExecutionError(
                "OpenHands verification.valid must be boolean",
                category="invalid_runner_output",
                censored=True,
            )
        if verification.get("valid") and not isinstance(verification.get("is_correct"), bool):
            raise ReplayExecutionError(
                "verified OpenHands result requires boolean is_correct",
                category="invalid_runner_output",
                censored=True,
            )

    @staticmethod
    def _selected_fields(value: Any, allowed: set[str]) -> dict[str, Any]:
        if not isinstance(value, Mapping):
            return {}
        return {str(key): item for key, item in value.items() if str(key) in allowed}

    @classmethod
    def _validated_artifact_refs(cls, value: Any, experiment_root: Path) -> list[dict[str, Any]]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ReplayExecutionError(
                "OpenHands runner artifact_refs must be an array",
                category="invalid_runner_output",
                censored=True,
            )
        refs: list[dict[str, Any]] = []
        for item in value:
            if not isinstance(item, Mapping) or not item.get("role") or not item.get("path"):
                raise ReplayExecutionError(
                    "OpenHands runner artifact ref requires role and path",
                    category="invalid_runner_output",
                    censored=True,
                )
            candidate = Path(str(item["path"]))
            path = candidate if candidate.is_absolute() else experiment_root / candidate
            try:
                resolved = path.resolve(strict=True)
                resolved.relative_to(experiment_root.resolve(strict=True))
            except (OSError, ValueError) as exc:
                raise ReplayExecutionError(
                    "OpenHands runner artifact must be an existing file inside the experiment directory",
                    category="invalid_runner_output",
                    censored=True,
                ) from exc
            if not resolved.is_file():
                raise ReplayExecutionError(
                    "OpenHands runner artifact must be a regular file",
                    category="invalid_runner_output",
                    censored=True,
                )
            refs.append(
                {
                    "role": str(item["role"]),
                    "path": str(resolved),
                    "sha256": cls._file_sha256(resolved),
                }
            )
        return refs

    @staticmethod
    def _write_private_json(path: Path, value: Any) -> None:
        path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(path, 0o600)

    @staticmethod
    def _file_sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()


__all__ = [
    "RAW_SANDBOX_RESULT_SCHEMA",
    "RUNNER_REQUEST_SCHEMA",
    "RUNNER_RESULT_SCHEMA",
    "OpenHandsReplayConfig",
    "OpenHandsSandboxReplayAdapter",
]
