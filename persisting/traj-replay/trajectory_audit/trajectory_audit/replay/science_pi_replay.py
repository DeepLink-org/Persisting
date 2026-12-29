"""ScienceAgentBench/Pi adapter backed by the existing native replay runner."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any

from ..core.replay import ReplayExecutionError


@dataclass(frozen=True, slots=True)
class SciencePiReplayConfig:
    project_root: Path
    python_executable: str = sys.executable
    pi_bin: str = "/mnt/shared-storage-user/liubangwei/npm-global/bin/pi"
    pi_provider: str | None = None
    pi_model: str | None = None
    pi_base_url: str | None = None
    pi_api_key_env: str = "AIEVOBOX_LLM_API_KEY"
    pi_thinking: str | None = None
    pi_timeout_seconds: float = 900.0
    prefix_tool_timeout_seconds: float = 900.0
    eval_timeout_seconds: int = 1200
    process_timeout_seconds: float = 3600.0
    sciencebench_repo: Path | None = None
    benchmark_path: Path | None = None
    eval_env_name: str = "/mnt/shared-storage-user/liubangwei/envs/sci-agent-eval"
    eval_env_overrides_json: Path | None = None
    restore_only: bool = False
    runner: Path | None = None


class SciencePiReplayAdapter:
    name = "science_pi"

    def __init__(self, config: SciencePiReplayConfig, artifact_root: str | Path) -> None:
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
        raw = self._load_source_record(case)
        boundary = self._boundary(case, str(spec["boundary_id"]))
        native = boundary.get("native") if isinstance(boundary.get("native"), dict) else {}
        action_seq = int(native.get("action_seq") or 0)
        tool_call_id = str(native.get("tool_call_id") or "")
        if action_seq < 1 or not tool_call_id:
            raise ReplayExecutionError(
                "Science/Pi replay boundary lacks action_seq or tool_call_id",
                category="invalid_boundary",
                censored=True,
            )
        intervention = spec.get("intervention") if isinstance(spec.get("intervention"), dict) else {}
        kind = str(intervention.get("type") or "")
        if kind not in {"neutral_continue", "reconsider", "diagnostic_hint"}:
            raise ReplayExecutionError(
                f"Science/Pi MVP does not support intervention {kind!r}",
                category="unsupported_intervention",
                censored=True,
            )

        experiment_root = self.artifact_root / experiment_id
        experiment_root.mkdir(parents=True, exist_ok=True)
        experiment_root.chmod(0o700)
        invocations_root = experiment_root / "invocations"
        invocations_root.mkdir(parents=True, exist_ok=True)
        invocations_root.chmod(0o700)
        invocation_root = Path(tempfile.mkdtemp(prefix="run-", dir=invocations_root))
        invocation_root.chmod(0o700)
        invocation_id = invocation_root.name
        trajectory_path = invocation_root / "source.trajectory.jsonl"
        plan_path = invocation_root / "plan.jsonl"
        self._write_jsonl_once(trajectory_path, raw)
        plan = self._build_plan(raw, action_seq, tool_call_id, native, intervention)
        self._write_jsonl_once(plan_path, plan)
        runner_output = invocation_root / "runner"
        command = self._command(plan_path, trajectory_path, runner_output, plan, action_seq, spec)
        completed = self._run_bounded(command, invocation_root, spec)
        if completed["returncode"] != 0:
            raise ReplayExecutionError(
                f"Science replay runner exited {completed['returncode']}",
                category="runner_failed",
                censored=True,
            )
        attempts = sorted(runner_output.rglob("attempts.jsonl"))
        if not attempts:
            raise ReplayExecutionError(
                f"Science replay produced no attempt record (returncode={completed['returncode']})",
                category="runner_no_result",
                censored=True,
            )
        attempt = self._last_jsonl_record(attempts[-1])
        evaluation = attempt.get("evaluation_after") if isinstance(attempt.get("evaluation_after"), dict) else None
        prefix = attempt.get("prefix_replay") if isinstance(attempt.get("prefix_replay"), dict) else {}
        warning_count = int(prefix.get("state_fidelity_warning_count") or 0)
        prefix_ready = bool(prefix.get("prefix_ready"))
        status = str(attempt.get("status") or "")
        if evaluation is None:
            category = status or "missing_evaluation"
            censored = category in {
                "prefix_failed",
                "continuation_timeout",
                "continuation_api_error",
                "continuation_failed",
                "runner_error",
                "missing_program_after_continuation",
            }
            if censored:
                raise ReplayExecutionError(
                    f"Science replay was censored with status {category}",
                    category=category,
                    censored=True,
                )
        verification_valid = evaluation is not None and isinstance(evaluation.get("is_correct"), bool)
        continuation = attempt.get("continuation") if isinstance(attempt.get("continuation"), dict) else {}
        continuation_events = continuation.get("stored_events")
        continuation_events = continuation_events if isinstance(continuation_events, list) else []
        final_output = continuation.get("final_output")
        replay_trajectory = None
        if continuation_events or isinstance(final_output, str):
            replay_trajectory = {
                "schema_version": "pi-continuation/v1",
                "events": continuation_events,
                "final_output": final_output if isinstance(final_output, str) else "",
            }
        result = {
            "schema_version": "science-pi-replay-result/v1",
            "experiment_id": experiment_id,
            "invocation_id": invocation_id,
            "attempt_status": status,
            "verification": {
                "valid": verification_valid,
                "is_correct": evaluation.get("is_correct") if evaluation else None,
                "success_rate": evaluation.get("success_rate") if evaluation else None,
                "valid_program": evaluation.get("valid_program") if evaluation else None,
                "evaluation_status": evaluation.get("evaluation_status") if evaluation else None,
            },
            "fidelity": {
                "declared_tier": case["replay_tier"],
                "effective_tier": "R2_reconstructed_prefix",
                "prefix_ready": prefix_ready,
                "warning_count": warning_count,
                "strict": prefix_ready and warning_count == 0,
            },
            "baseline": {
                "is_correct": (attempt.get("evaluation_before") or {}).get("is_correct"),
                "valid": isinstance((attempt.get("evaluation_before") or {}).get("is_correct"), bool),
            },
            "recovery": bool(
                (attempt.get("evaluation_before") or {}).get("is_correct") is False
                and evaluation
                and evaluation.get("is_correct") is True
            ),
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "artifact_refs": [
                {"role": "attempts", "path": str(attempts[-1]), "sha256": self._file_sha256(attempts[-1])},
                {"role": "stdout", "path": completed["stdout_path"]},
                {"role": "stderr", "path": completed["stderr_path"]},
            ],
        }
        if replay_trajectory is not None:
            result["replay_trajectory"] = replay_trajectory
        result_path = invocation_root / "result.json"
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        result_path.chmod(0o600)
        self._write_completion_manifest(
            experiment_root / "completed.json",
            {
                "schema_version": "science-pi-replay-completion/v1",
                "experiment_id": experiment_id,
                "invocation_id": invocation_id,
                "result_path": str(result_path),
                "result_sha256": self._file_sha256(result_path),
            },
        )
        return result

    @staticmethod
    def _boundary(case: dict[str, Any], boundary_id: str) -> dict[str, Any]:
        for boundary in case["normalized"].get("boundaries") or []:
            if str(boundary.get("boundary_id")) == boundary_id:
                return boundary
        raise ReplayExecutionError(
            f"unknown boundary {boundary_id}",
            category="invalid_boundary",
            censored=True,
        )

    @staticmethod
    def _load_source_record(case: dict[str, Any]) -> dict[str, Any]:
        source = case.get("source") or {}
        path = Path(str(source.get("locator") or source.get("path") or ""))
        line_number = int(source.get("line_number") or 0)
        task_id = str((case.get("normalized") or {}).get("task", {}).get("task_id") or "")
        if not path.is_file():
            raise ReplayExecutionError(
                f"source trajectory file is unavailable: {path}",
                category="missing_source",
                censored=True,
            )
        with path.open(encoding="utf-8") as handle:
            for current, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                if line_number and current != line_number:
                    continue
                value = json.loads(line)
                if not line_number and str(value.get("task_id") or "") != task_id:
                    continue
                if not isinstance(value, dict):
                    break
                return value
        raise ReplayExecutionError(
            f"source record was not found at line={line_number} task_id={task_id!r}",
            category="missing_source_record",
            censored=True,
        )

    @staticmethod
    def _build_plan(
        raw: dict[str, Any],
        action_seq: int,
        tool_call_id: str,
        native: dict[str, Any],
        intervention: dict[str, Any],
    ) -> dict[str, Any]:
        from build_sciencebench_replay_plan import build_replay_plan

        plan = build_replay_plan(raw, max_candidates=0)
        candidate = {
            "candidate_id": f"instance_{plan['instance_id']}_action_{action_seq}",
            "action_seq": action_seq,
            "replay_through_action_seq": action_seq - 1,
            "tool_call_id": tool_call_id,
            "tool_name": native.get("tool_name"),
            "trajectory_start_step": native.get("event_index"),
            "trajectory_end_step": None,
            "score": 0.0,
            "reasons": ["active_audit_selected"],
            "args_summary": {},
            "session_cut": None,
            "audit_intervention": intervention,
        }
        plan["candidates"] = [candidate]
        plan["candidate_policy"] = {"method": "active_audit_agent", "max_candidates": 1}
        return plan

    def _command(
        self,
        plan_path: Path,
        trajectory_path: Path,
        output_dir: Path,
        plan: dict[str, Any],
        action_seq: int,
        spec: dict[str, Any],
    ) -> list[str]:
        config = self.config
        project_root = config.project_root.resolve()
        sciencebench_repo = (config.sciencebench_repo or project_root / "ScienceAgentBench").resolve()
        benchmark_path = (config.benchmark_path or sciencebench_repo / "benchmark").resolve()
        overrides = config.eval_env_overrides_json or (
            project_root / "benchmarks/scienceagentbench/sciencebench_eval_env_overrides_jax.json"
        )
        branch_timeout = float((spec.get("execution_budget") or {}).get("agent_timeout_seconds") or config.pi_timeout_seconds)
        runner = (config.runner or (project_root / "run_sciencebench_replay.py")).resolve()
        command = [
            config.python_executable,
            str(runner),
            "--plan_file",
            str(plan_path),
            "--trajectory_file",
            str(trajectory_path),
            "--output_dir",
            str(output_dir),
            "--workspace_root",
            str(output_dir / "workspaces"),
            "--instance_id",
            str(plan["instance_id"]),
            "--candidate_action",
            str(action_seq),
            "--attempts_per_task",
            "1",
            "--concurrency",
            "1",
            "--no-stop_after_success",
            "--prefix_divergence_policy",
            "block",
            "--max_tool_timeout",
            str(config.prefix_tool_timeout_seconds),
            "--pi_bin",
            config.pi_bin,
            "--pi_timeout",
            str(branch_timeout),
            "--pi_empty_retries",
            "1",
            "--pi_empty_retry_delay",
            "5",
            "--no-include_failure_feedback",
            "--sciencebench_repo",
            str(sciencebench_repo),
            "--benchmark_path",
            str(benchmark_path),
            "--eval_timeout",
            str(config.eval_timeout_seconds),
            "--eval_env_name",
            config.eval_env_name,
            "--eval_env_overrides_json",
            str(overrides),
            "--skip_dependency_sync",
            "--visual_judge_provider",
            "none",
        ]
        if config.pi_provider:
            command.extend(("--pi_provider", config.pi_provider))
        if config.pi_model:
            command.extend(("--pi_model", config.pi_model))
        if config.pi_base_url:
            command.extend(("--pi_base_url", config.pi_base_url, "--pi_api_key_env", config.pi_api_key_env))
            if not os.getenv(config.pi_api_key_env):
                command.append("--pi_allow_empty_api_key")
        if config.pi_thinking:
            command.extend(("--pi_thinking", config.pi_thinking))
        if config.restore_only:
            command.append("--restore_only")
        return command

    def _run_bounded(
        self,
        command: list[str],
        experiment_root: Path,
        spec: dict[str, Any],
    ) -> dict[str, Any]:
        stdout_path = experiment_root / "runner.stdout.txt"
        stderr_path = experiment_root / "runner.stderr.txt"
        requested = float((spec.get("execution_budget") or {}).get("total_timeout_seconds") or 0)
        timeout = min(self.config.process_timeout_seconds, requested) if requested > 0 else self.config.process_timeout_seconds
        with stdout_path.open("w", encoding="utf-8") as stdout, stderr_path.open("w", encoding="utf-8") as stderr:
            stdout_path.chmod(0o600)
            stderr_path.chmod(0o600)
            process = subprocess.Popen(
                command,
                cwd=self.config.project_root,
                env=dict(os.environ),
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
                    f"Science replay exceeded outer timeout of {timeout} seconds",
                    category="runner_timeout",
                    censored=True,
                ) from exc
        return {
            "returncode": returncode,
            "stdout_path": str(stdout_path),
            "stderr_path": str(stderr_path),
        }

    @staticmethod
    def _write_jsonl_once(path: Path, value: dict[str, Any]) -> None:
        serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n"
        if path.exists():
            if path.read_text(encoding="utf-8") != serialized:
                raise RuntimeError(f"refusing to overwrite non-identical artifact: {path}")
            path.chmod(0o600)
            return
        path.write_text(serialized, encoding="utf-8")
        path.chmod(0o600)

    @staticmethod
    def _write_completion_manifest(path: Path, value: dict[str, Any]) -> None:
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(value, handle, ensure_ascii=False, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary_name, 0o600)
            os.replace(temporary_name, path)
        except Exception:
            try:
                Path(temporary_name).unlink()
            except FileNotFoundError:
                pass
            raise

    @staticmethod
    def _last_jsonl_record(path: Path) -> dict[str, Any]:
        result: dict[str, Any] | None = None
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    value = json.loads(line)
                    if isinstance(value, dict):
                        result = value
        if result is None:
            raise ReplayExecutionError(
                f"empty attempt file: {path}",
                category="runner_no_result",
                censored=True,
            )
        return result

    @staticmethod
    def _file_sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
