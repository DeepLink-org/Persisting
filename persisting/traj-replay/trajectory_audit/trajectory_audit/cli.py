"""Command-line orchestration for durable active trajectory audits."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import shutil
import sys
import threading
import time
import traceback
from typing import Any, Iterable

from .core.contracts import AuditStatus, Budget
from .config import REPLAY_BACKEND_STAGES, AuditRunConfig, config_to_dict, load_audit_config
from .core.replay_gate import ReplayGate
from .ingestion.db_source import export_database_to_jsonl, load_db_source_config, preflight_database_source
from .export.exporter import export_store, write_errors_jsonl
from .core.ids import canonical_sha256
from .ingestion.ingest import ingest_jsonl
from .core.replay import ReplayRegistry
from .replay.science_pi_replay import SciencePiReplayAdapter, SciencePiReplayConfig
from .core.service import AuditToolService
from .core.store import AuditStore
from .runtime.pi_model_config import write_generic_pi_model_config
from .runtime.supervisor import PiAuditConfig, PiAuditSupervisor


TERMINAL_AUDIT_STATUSES = {
    AuditStatus.COMPLETED.value,
    AuditStatus.NOT_FAILED.value,
    AuditStatus.NOT_REPLAYABLE.value,
    AuditStatus.BUDGET_EXHAUSTED.value,
}

PROGRESS_SCHEMA_VERSION = "trajectory-audit-progress/v1"
_PROGRESS_LOCK = threading.Lock()


def _emit_progress(args: argparse.Namespace, event: str, **details: Any) -> None:
    """Write one machine-readable progress record without touching result stdout."""

    if not getattr(args, "progress", True):
        return
    record = {
        **details,
        "schema_version": PROGRESS_SCHEMA_VERSION,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "event": event,
        "pid": os.getpid(),
    }
    try:
        serialized = json.dumps(
            record,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        with _PROGRESS_LOCK:
            sys.stderr.write(serialized + "\n")
            sys.stderr.flush()
    except (OSError, TypeError, ValueError):
        # Progress reporting must never change the audit outcome.
        return


def _project_root() -> Path:
    return Path(__file__).resolve().parents[1]


_LEGACY_PI_BIN = Path("/mnt/shared-storage-user/liubangwei/npm-global/bin/pi")
_LEGACY_SCIENCE_EVAL_ENV = Path("/mnt/shared-storage-user/liubangwei/envs/sci-agent-eval")
_PI_MISSING = "set auditor.runtime.pi_bin, TRAJECTORY_AUDIT_PI_BIN, or --pi-bin"
_SCIENCE_ENV_MISSING = (
    "set replay.science.eval_env, TRAJECTORY_AUDIT_SCIENCE_EVAL_ENV, or --science-eval-env-name"
)
_AGENTCOMPASS_MISSING = (
    "set replay.environment.agentcompass_root, TRAJECTORY_AUDIT_AGENTCOMPASS_ROOT, or --agentcompass-root"
)


def _default_pi_bin() -> str | None:
    """Resolve Pi without pointing a new machine at one developer's home directory."""

    configured = os.environ.get("TRAJECTORY_AUDIT_PI_BIN")
    if configured:
        return configured
    found = shutil.which("pi")
    if found:
        return found
    if _LEGACY_PI_BIN.is_file() and os.access(_LEGACY_PI_BIN, os.X_OK):
        return str(_LEGACY_PI_BIN)
    return None


def _default_science_eval_env() -> str | None:
    configured = os.environ.get("TRAJECTORY_AUDIT_SCIENCE_EVAL_ENV")
    if configured:
        return configured
    if _LEGACY_SCIENCE_EVAL_ENV.exists():
        return str(_LEGACY_SCIENCE_EVAL_ENV)
    return None


def _default_agentcompass_root() -> Path | None:
    """Locate the owned replay stack without depending on another user's mount."""

    configured = os.environ.get("TRAJECTORY_AUDIT_AGENTCOMPASS_ROOT")
    if configured:
        return Path(configured).expanduser().resolve()
    bundled = (_project_root() / "third_party" / "AgentCompass").resolve()
    if bundled.is_dir():
        return bundled
    return None


def _add_storage(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--output-dir", type=Path)


def _add_progress(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--progress",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="emit structured JSONL progress to stderr (default: enabled)",
    )


def _add_budget(parser: argparse.ArgumentParser) -> None:
    defaults = Budget()
    parser.add_argument("--max-auditor-turns", type=int, default=defaults.max_auditor_turns)
    parser.add_argument("--max-auditor-tokens", type=int, default=defaults.max_auditor_tokens)
    parser.add_argument("--max-replay-jobs", type=int, default=defaults.max_replay_jobs)
    parser.add_argument("--max-environment-seconds", type=float, default=defaults.max_environment_seconds)
    parser.add_argument("--max-verifier-calls", type=int, default=defaults.max_verifier_calls)
    parser.add_argument("--max-wall-seconds", type=float, default=defaults.max_wall_seconds)


def _add_run_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--config",
        type=Path,
        help="trajectory-audit/v1 YAML/JSON configuration; explicit legacy flags override it",
    )
    parser.add_argument("--audit-id", action="append", default=[])
    parser.add_argument("--max-cases", type=int)
    parser.add_argument(
        "--audit-concurrency",
        type=int,
        default=1,
        help="how many audit cases to run at once (default: 1)",
    )
    parser.add_argument(
        "--replay-concurrency",
        type=int,
        default=2,
        help="how many sandbox rjobs may run at once; matched pairs take two slots (default: 2)",
    )
    parser.add_argument(
        "--replay-open-qps",
        type=float,
        default=2.0,
        help="process-wide cap on OpenSandbox creates per second (default: 2)",
    )
    parser.add_argument("--retry-errors", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--stop-on-error", action="store_true")
    parser.add_argument(
        "--pi-bin",
        default=_default_pi_bin(),
        help="Pi executable. Defaults to TRAJECTORY_AUDIT_PI_BIN, then PATH, then a local binary if it exists.",
    )
    parser.add_argument("--auditor-provider", default="pjlab-token")
    parser.add_argument("--auditor-model", default="minimax-m3")
    parser.add_argument("--auditor-thinking", default="high")
    parser.add_argument("--pi-config-dir")
    parser.add_argument("--auditor-base-url")
    parser.add_argument("--auditor-api-key-env", default="AIEVOBOX_LLM_API_KEY")
    parser.add_argument("--auditor-context-window", type=int, default=131_072)
    parser.add_argument("--auditor-max-tokens", type=int, default=8_192)
    parser.add_argument(
        "--auditor-deferred-tools-mode",
        choices=("auto", "kimi", "none"),
        default="auto",
    )
    parser.add_argument("--auditor-startup-timeout", type=float, default=30.0)
    parser.add_argument("--auditor-command-timeout", type=float, default=30.0)
    parser.add_argument("--auditor-wall-timeout", type=float, default=43_200.0)
    parser.add_argument("--protocol-repair-attempts", type=int, default=1)
    parser.add_argument("--science-python", default=sys.executable)
    parser.add_argument("--science-runner", type=Path)
    parser.add_argument("--sciencebench-repo", type=Path)
    parser.add_argument("--science-benchmark-path", type=Path)
    parser.add_argument(
        "--science-eval-env-name",
        default=_default_science_eval_env(),
        help="Science eval environment. Set replay.science.eval_env or TRAJECTORY_AUDIT_SCIENCE_EVAL_ENV.",
    )
    parser.add_argument("--science-eval-overrides", type=Path)
    parser.add_argument("--replay-provider")
    parser.add_argument("--replay-model")
    parser.add_argument("--replay-base-url")
    parser.add_argument("--replay-api-key-env", default="AIEVOBOX_LLM_API_KEY")
    parser.add_argument("--replay-thinking")
    parser.add_argument("--replay-agent-timeout", type=float, default=900.0)
    parser.add_argument("--prefix-tool-timeout", type=float, default=900.0)
    parser.add_argument("--science-eval-timeout", type=int, default=1200)
    parser.add_argument("--replay-process-timeout", type=float, default=3600.0)
    parser.add_argument("--science-restore-only", action="store_true")
    parser.add_argument(
        "--agentcompass-root",
        type=Path,
        default=_default_agentcompass_root(),
        help=(
            "AgentCompass checkout. Defaults to TRAJECTORY_AUDIT_AGENTCOMPASS_ROOT or "
            "third_party/AgentCompass when that directory exists."
        ),
    )
    parser.add_argument("--mini-swe-launcher", type=Path)
    parser.add_argument("--mini-swe-results-root", type=Path)
    parser.add_argument("--mini-swe-process-timeout", type=float, default=14400.0)
    parser.add_argument("--mini-swe-agent-timeout", type=int, default=14400)
    parser.add_argument("--mini-swe-command-timeout", type=int, default=600)
    parser.add_argument("--mini-swe-watchdog-timeout", type=int, default=14400)
    parser.add_argument("--mini-swe-max-steps", type=int, default=100)
    parser.add_argument("--mini-swe-open-qps", type=float, default=1.0)
    parser.add_argument("--mini-swe-model-name")
    parser.add_argument("--mini-swe-model-base-url")
    parser.add_argument(
        "--mini-swe-model-api-key",
        help="Override the replay model key; use EMPTY for a keyless endpoint.",
    )
    parser.add_argument("--mini-swe-dependency-cache", type=Path)
    parser.add_argument("--mini-swe-docker-socket", type=Path, default=Path("/var/run/docker.sock"))
    parser.add_argument(
        "--openhands-runner-arg",
        action="append",
        default=[],
        help="One argv item for the OpenHands runner; repeat and include {request}.",
    )
    parser.add_argument("--openhands-runner-cwd", type=Path)
    parser.add_argument("--openhands-process-timeout", type=float, default=3600.0)
    parser.add_argument("--openhands-native-format", default="openhands/native-json-0.53.0")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run a Pi-based active audit over heterogeneous JSONL trajectories."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    ingest_parser = subparsers.add_parser("ingest", help="normalize JSONL into SQLite")
    ingest_parser.add_argument("--input", type=Path, required=True)
    _add_storage(ingest_parser)
    _add_progress(ingest_parser)
    _add_budget(ingest_parser)
    ingest_parser.add_argument("--max-records", type=int)

    run_parser = subparsers.add_parser("run", help="run or resume Pi audit sessions")
    _add_storage(run_parser)
    _add_progress(run_parser)
    _add_run_options(run_parser)

    export_parser = subparsers.add_parser("export", help="export deterministic JSONL views")
    _add_storage(export_parser)
    _add_progress(export_parser)

    preflight_parser = subparsers.add_parser("preflight", help="check one deployment stage without running it")
    _add_storage(preflight_parser)
    _add_progress(preflight_parser)
    _add_run_options(preflight_parser)
    preflight_parser.add_argument("--stage", choices=("science", "mini-swe", "openhands"))
    preflight_parser.add_argument("--db-config", type=Path)

    db_parser = subparsers.add_parser("db-export", help="materialize a configured read-only DB source")
    db_parser.add_argument("--config", type=Path, required=True)
    db_parser.add_argument("--output", type=Path)
    db_parser.add_argument("--overwrite", action="store_true")
    db_parser.add_argument("--preflight-only", action="store_true")
    _add_progress(db_parser)

    all_parser = subparsers.add_parser("all", help="ingest, run, and export")
    all_parser.add_argument("--input", type=Path, required=True)
    _add_storage(all_parser)
    _add_progress(all_parser)
    _add_budget(all_parser)
    all_parser.add_argument("--max-records", type=int)
    _add_run_options(all_parser)

    stack_parser = subparsers.add_parser("stack", help="check a pinned replay stack without running an audit")
    stack_commands = stack_parser.add_subparsers(dest="stack_command", required=True)
    check_parser = stack_commands.add_parser("check", help="compare a local replay stack to its lock file")
    check_parser.add_argument("--lock", type=Path)
    check_parser.add_argument("--stack-root", type=Path)
    return parser.parse_args(argv)


def _flag_present(argv: list[str], *flags: str) -> bool:
    return any(item == flag or item.startswith(f"{flag}=") for item in argv for flag in flags)


def _set_config_default(
    args: argparse.Namespace,
    argv: list[str],
    attribute: str,
    value: Any,
    *flags: str,
) -> None:
    """Apply a public-config value only when its legacy CLI option was omitted."""

    if value is not None and not _flag_present(argv, *flags):
        setattr(args, attribute, value)


def _resolve_config_path(value: str | Path, base_dir: Path) -> Path:
    path = Path(value)
    return path.resolve() if path.is_absolute() else (base_dir / path).resolve()


def _load_dotenv_safely(path: Path) -> None:
    """Load simple KEY=VALUE entries without executing shell code."""

    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        name, raw_value = line.split("=", 1)
        name = name.strip()
        if not name or not name.replace("_", "a").isalnum() or name[0].isdigit():
            continue
        value = raw_value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        os.environ.setdefault(name, value)


def _apply_public_config(args: argparse.Namespace, argv: list[str]) -> AuditRunConfig | None:
    """Translate ``trajectory-audit/v1`` into the existing adapter namespace."""

    config_path = getattr(args, "config", None)
    if config_path is None:
        if args.command == "preflight" and args.stage is None:
            raise ValueError("--stage is required unless --config supplies replay.backend")
        return None
    path = Path(config_path).resolve()
    config = load_audit_config(path)
    args.audit_config = config
    args.config_path = str(path)
    base_dir = path.parent

    # A config file is allowed to carry a private dotenv path.  Parse it in
    # process without sourcing shell syntax; AgentCompass still loads its own
    # repository .env when its launcher starts.
    if config.replay.environment.dotenv_path is not None:
        _load_dotenv_safely(_resolve_config_path(config.replay.environment.dotenv_path, base_dir))

    auditor_model = config.auditor.model
    _set_config_default(args, argv, "auditor_provider", auditor_model.provider, "--auditor-provider")
    _set_config_default(args, argv, "auditor_model", auditor_model.name, "--auditor-model")
    _set_config_default(args, argv, "auditor_base_url", auditor_model.base_url, "--auditor-base-url")
    _set_config_default(args, argv, "auditor_api_key_env", auditor_model.api_key_env, "--auditor-api-key-env")
    _set_config_default(args, argv, "auditor_thinking", config.auditor.thinking, "--auditor-thinking")
    _set_config_default(args, argv, "auditor_context_window", config.auditor.context_window, "--auditor-context-window")
    _set_config_default(args, argv, "auditor_max_tokens", config.auditor.max_tokens, "--auditor-max-tokens")
    _set_config_default(
        args,
        argv,
        "auditor_deferred_tools_mode",
        config.auditor.deferred_tools_mode,
        "--auditor-deferred-tools-mode",
    )
    _set_config_default(
        args,
        argv,
        "auditor_startup_timeout",
        config.auditor.startup_timeout_seconds,
        "--auditor-startup-timeout",
    )
    _set_config_default(
        args,
        argv,
        "auditor_command_timeout",
        config.auditor.command_timeout_seconds,
        "--auditor-command-timeout",
    )
    _set_config_default(
        args,
        argv,
        "auditor_wall_timeout",
        config.auditor.wall_timeout_seconds,
        "--auditor-wall-timeout",
    )
    if config.auditor.pi_bin:
        _set_config_default(args, argv, "pi_bin", config.auditor.pi_bin, "--pi-bin")

    replay_model = config.replay.model
    _set_config_default(args, argv, "replay_provider", replay_model.provider, "--replay-provider")
    _set_config_default(args, argv, "replay_model", replay_model.name, "--replay-model")
    _set_config_default(args, argv, "replay_base_url", replay_model.base_url, "--replay-base-url")
    _set_config_default(args, argv, "replay_api_key_env", replay_model.api_key_env, "--replay-api-key-env")
    _set_config_default(args, argv, "mini_swe_model_name", replay_model.name, "--mini-swe-model-name")
    _set_config_default(args, argv, "mini_swe_model_base_url", replay_model.base_url, "--mini-swe-model-base-url")
    _set_config_default(
        args,
        argv,
        "mini_swe_model_api_key",
        replay_model.resolve_api_key(required=False) or "EMPTY",
        "--mini-swe-model-api-key",
    )

    environment = config.replay.environment
    if environment.agentcompass_root is not None:
        _set_config_default(
            args,
            argv,
            "agentcompass_root",
            _resolve_config_path(environment.agentcompass_root, base_dir),
            "--agentcompass-root",
        )
    if environment.dependency_cache is not None:
        _set_config_default(
            args,
            argv,
            "mini_swe_dependency_cache",
            _resolve_config_path(environment.dependency_cache, base_dir),
            "--mini-swe-dependency-cache",
        )
    if environment.docker_socket is not None:
        _set_config_default(
            args,
            argv,
            "mini_swe_docker_socket",
            _resolve_config_path(environment.docker_socket, base_dir),
            "--mini-swe-docker-socket",
        )
    if environment.type == "rjob_opensandbox":
        # Credential discovery happens inside the replay adapter and is
        # injected into only the launcher child.  Keep custom public env names
        # as adapter metadata without mutating the audit process environment.
        opensandbox = environment.opensandbox
        assert opensandbox is not None
        args._rjob_domain_env = opensandbox.domain_env
        args._rjob_api_key_env = opensandbox.api_key_env
        for key, value in environment.resources.items():
            env_name = {
                "cpu": "SWE_GYM_RJOB_CPU",
                "memory": "SWE_GYM_RJOB_MEMORY",
                "storage": "SWE_GYM_RJOB_STORAGE",
            }.get(str(key))
            if env_name and value is not None:
                os.environ.setdefault(env_name, str(value))

    # AgentCompass's runner consumes a fixed MODEL_API_KEY environment name,
    # while the public schema permits a caller-specific secret reference.
    replay_api_key = replay_model.resolve_api_key(required=False)
    if replay_api_key:
        os.environ.setdefault("MODEL_API_KEY", replay_api_key)

    limits = config.replay.limits
    _set_config_default(args, argv, "mini_swe_max_steps", limits.max_steps_per_attempt, "--mini-swe-max-steps")
    _set_config_default(args, argv, "mini_swe_process_timeout", limits.total_timeout_seconds, "--mini-swe-process-timeout")
    _set_config_default(args, argv, "replay_process_timeout", limits.total_timeout_seconds, "--replay-process-timeout")
    if not _flag_present(argv, "--mini-swe-agent-timeout"):
        args.mini_swe_agent_timeout = min(args.mini_swe_agent_timeout, int(limits.total_timeout_seconds))
    if not _flag_present(argv, "--mini-swe-command-timeout"):
        args.mini_swe_command_timeout = min(args.mini_swe_command_timeout, int(limits.total_timeout_seconds))
    os.environ.setdefault("SWE_GYM_COST_LIMIT", str(limits.max_cost))

    budget = config.budget
    for field_name, option in (
        ("max_auditor_turns", "--max-auditor-turns"),
        ("max_auditor_tokens", "--max-auditor-tokens"),
        ("max_replay_jobs", "--max-replay-jobs"),
        ("max_environment_seconds", "--max-environment-seconds"),
        ("max_verifier_calls", "--max-verifier-calls"),
        ("max_wall_seconds", "--max-wall-seconds"),
    ):
        _set_config_default(args, argv, field_name, getattr(budget, field_name), option)
    runtime = config.runtime
    _set_config_default(args, argv, "audit_concurrency", runtime.audit_concurrency, "--audit-concurrency")
    _set_config_default(args, argv, "replay_concurrency", runtime.replay_concurrency, "--replay-concurrency")
    _set_config_default(args, argv, "replay_open_qps", runtime.replay_open_qps, "--replay-open-qps")

    science = config.replay.science
    if science is not None:
        if science.runner is not None:
            _set_config_default(
                args,
                argv,
                "science_runner",
                _resolve_config_path(science.runner, base_dir),
                "--science-runner",
            )
        if science.repo is not None:
            _set_config_default(
                args,
                argv,
                "sciencebench_repo",
                _resolve_config_path(science.repo, base_dir),
                "--sciencebench-repo",
            )
        if science.benchmark_path is not None:
            _set_config_default(
                args,
                argv,
                "science_benchmark_path",
                _resolve_config_path(science.benchmark_path, base_dir),
                "--science-benchmark-path",
            )
        if science.eval_env:
            _set_config_default(args, argv, "science_eval_env_name", science.eval_env, "--science-eval-env-name")
        if science.python:
            _set_config_default(args, argv, "science_python", science.python, "--science-python")
        if science.eval_overrides is not None:
            _set_config_default(
                args,
                argv,
                "science_eval_overrides",
                _resolve_config_path(science.eval_overrides, base_dir),
                "--science-eval-overrides",
            )
    hands = config.replay.openhands
    if hands is not None:
        if hands.runner and not _flag_present(argv, "--openhands-runner-arg"):
            args.openhands_runner_arg = list(hands.runner)
        if hands.cwd is not None:
            _set_config_default(
                args,
                argv,
                "openhands_runner_cwd",
                _resolve_config_path(hands.cwd, base_dir),
                "--openhands-runner-cwd",
            )
        _set_config_default(
            args,
            argv,
            "openhands_native_format",
            hands.native_format,
            "--openhands-native-format",
        )
        _set_config_default(
            args,
            argv,
            "openhands_process_timeout",
            hands.process_timeout_seconds,
            "--openhands-process-timeout",
        )
        if hands.db_config is not None and not _flag_present(argv, "--db-config"):
            args.db_config = _resolve_config_path(hands.db_config, base_dir)

    stage = REPLAY_BACKEND_STAGES[config.replay.backend]
    _set_config_default(args, argv, "stage", stage, "--stage")

    metadata_dir = _resolve_config_path(config.storage.metadata_dir, base_dir)
    output_jsonl = _resolve_config_path(config.storage.output_jsonl, base_dir)
    sqlite_path = _resolve_config_path(config.storage.sqlite_path, base_dir)
    _set_config_default(args, argv, "output_dir", metadata_dir, "--output-dir")
    args._config_output_jsonl = output_jsonl
    args._config_sqlite_path = sqlite_path
    args._config_backend = config.replay.backend
    args._config_environment_type = environment.type
    return config


def _validate_storage_args(args: argparse.Namespace) -> None:
    if args.command in {"ingest", "run", "export", "preflight", "all"} and args.output_dir is None:
        raise ValueError("--output-dir is required unless --config supplies storage.metadata_dir")


def _budget(args: argparse.Namespace) -> Budget:
    return Budget(
        max_auditor_turns=args.max_auditor_turns,
        max_auditor_tokens=args.max_auditor_tokens,
        max_replay_jobs=args.max_replay_jobs,
        max_environment_seconds=args.max_environment_seconds,
        max_verifier_calls=args.max_verifier_calls,
        max_wall_seconds=args.max_wall_seconds,
    )


def _paths(output_dir: Path, sqlite_path: Path | None = None) -> dict[str, Path]:
    root = output_dir.resolve()
    return {
        "root": root,
        "store": (sqlite_path or root / "audit_state.sqlite").resolve(),
        "artifacts": root / "artifacts",
        "sessions": root / "pi_sessions",
        "exports": root / "exports",
        "errors": root / "errors.jsonl",
    }


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            value = json.loads(line)
            if isinstance(value, dict):
                records.append(value)
    return records


def _deduplicate(records: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    by_hash: dict[str, dict[str, Any]] = {}
    for record in records:
        identity = {
            "schema_version": record.get("schema_version"),
            "source": record.get("source"),
            "audit_id": record.get("audit_id"),
            "experiment_id": record.get("experiment_id"),
            "error": record.get("error"),
        }
        by_hash[canonical_sha256(identity)] = {key: value for key, value in record.items() if key != "error_id"}
    return [by_hash[key] for key in sorted(by_hash)]


def _run_meta(args: argparse.Namespace, *, ingest_summary: dict[str, Any] | None = None) -> dict[str, Any]:
    public_args = {
        key: str(value) if isinstance(value, Path) else value
        for key, value in vars(args).items()
        if key not in {"replay_api_key", "api_key", "audit_config"}
        and not key.startswith("_")
    }
    runner_args = public_args.pop("openhands_runner_arg", None)
    if runner_args:
        public_args["openhands_runner"] = {
            "argv_count": len(runner_args),
            "argv_sha256": canonical_sha256(runner_args),
        }
    value = {
        "run_id": canonical_sha256({"args": public_args, "input": (ingest_summary or {}).get("input")})[:20],
        "started_at": datetime.now(timezone.utc).isoformat(),
        "command": args.command,
        "configuration": public_args,
        "runtime": {"python": sys.version.split()[0], "platform": platform.platform()},
    }
    if ingest_summary is not None:
        value["ingest"] = ingest_summary
    config = getattr(args, "audit_config", None)
    if config is not None:
        value["audit_config"] = config_to_dict(config)
    return value


def _registry(args: argparse.Namespace, paths: dict[str, Path]) -> ReplayRegistry:
    project_root = _project_root()
    registry = ReplayRegistry()
    science = SciencePiReplayAdapter(
        SciencePiReplayConfig(
            project_root=project_root,
            python_executable=args.science_python,
            pi_bin=args.pi_bin or SciencePiReplayConfig.__dataclass_fields__["pi_bin"].default,
            pi_provider=args.replay_provider or (args.auditor_provider if args.auditor_base_url else None),
            pi_model=args.replay_model or (args.auditor_model if args.auditor_base_url else None),
            pi_base_url=args.replay_base_url or args.auditor_base_url,
            pi_api_key_env=args.replay_api_key_env,
            pi_thinking=args.replay_thinking,
            pi_timeout_seconds=args.replay_agent_timeout,
            prefix_tool_timeout_seconds=args.prefix_tool_timeout,
            eval_timeout_seconds=args.science_eval_timeout,
            process_timeout_seconds=args.replay_process_timeout,
            sciencebench_repo=args.sciencebench_repo,
            benchmark_path=args.science_benchmark_path,
            eval_env_name=args.science_eval_env_name
            or SciencePiReplayConfig.__dataclass_fields__["eval_env_name"].default,
            eval_env_overrides_json=args.science_eval_overrides,
            restore_only=args.science_restore_only,
            runner=args.science_runner,
        ),
        paths["artifacts"] / "science_pi",
    )
    registry.register("pi", "science_pi", "scienceagentbench", adapter=science)
    if args.agentcompass_root is not None:
        _register_mini_swe(registry, args, paths)
    if args.openhands_runner_arg:
        from .replay.openhands_replay import OpenHandsReplayConfig, OpenHandsSandboxReplayAdapter

        openhands = OpenHandsSandboxReplayAdapter(
            OpenHandsReplayConfig(
                runner_argv_template=tuple(args.openhands_runner_arg),
                working_directory=args.openhands_runner_cwd.resolve() if args.openhands_runner_cwd else None,
                process_timeout_seconds=args.openhands_process_timeout,
                native_format=args.openhands_native_format,
            ),
            paths["artifacts"] / "openhands",
        )
        registry.register("openhands", adapter=openhands)
    return registry


def _register_mini_swe(registry: ReplayRegistry, args: argparse.Namespace, paths: dict[str, Path]) -> None:
    from .replay.mini_swe_replay import MiniSweReplayAdapter, MiniSweReplayConfig

    assert args.agentcompass_root is not None
    mini_model_name = args.mini_swe_model_name or args.replay_model
    mini_model_base_url = args.mini_swe_model_base_url or args.replay_base_url
    mini_model_api_key = args.mini_swe_model_api_key
    if mini_model_api_key is None and (mini_model_name or mini_model_base_url):
        mini_model_api_key = "EMPTY"

    mini_swe = MiniSweReplayAdapter(
        MiniSweReplayConfig(
            agentcompass_root=args.agentcompass_root.resolve(),
            environment_type=getattr(args, "_config_environment_type", "rjob_opensandbox"),
            launcher_path=args.mini_swe_launcher.resolve() if args.mini_swe_launcher else None,
            results_root=args.mini_swe_results_root.resolve() if args.mini_swe_results_root else None,
            process_timeout_seconds=args.mini_swe_process_timeout,
            agent_timeout_seconds=args.mini_swe_agent_timeout,
            command_timeout_seconds=args.mini_swe_command_timeout,
            watchdog_timeout_seconds=args.mini_swe_watchdog_timeout,
            max_steps=args.mini_swe_max_steps,
            open_qps=args.mini_swe_open_qps,
            model_name=mini_model_name,
            model_base_url=mini_model_base_url,
            model_api_key=mini_model_api_key,
            dependency_cache=(
                args.mini_swe_dependency_cache.resolve() if args.mini_swe_dependency_cache else None
            ),
            rjob_domain_env=getattr(args, "_rjob_domain_env", "OPEN_SANDBOX_DOMAIN"),
            rjob_api_key_env=getattr(args, "_rjob_api_key_env", "OPEN_SANDBOX_API_KEY"),
            docker_socket=args.mini_swe_docker_socket.resolve(),
        ),
        paths["artifacts"] / "mini_swe_agent",
    )
    registry.register("mini_swe_agent", adapter=mini_swe)


def _resolve_pi_config_dir(args: argparse.Namespace, paths: dict[str, Path]) -> str | None:
    if args.pi_config_dir and args.auditor_base_url:
        raise ValueError("use either --pi-config-dir or --auditor-base-url, not both")
    if args.pi_config_dir:
        return str(Path(args.pi_config_dir).resolve())
    if not args.auditor_base_url:
        return None
    config_dir = paths["root"] / "pi_config"
    api_key_ref = (
        f"${args.auditor_api_key_env}" if os.getenv(args.auditor_api_key_env) else "EMPTY"
    )
    deferred_mode = args.auditor_deferred_tools_mode
    if deferred_mode == "auto":
        deferred_mode = "kimi" if "kimi" in args.auditor_model.lower() else "none"
    write_generic_pi_model_config(
        config_dir=config_dir,
        provider=args.auditor_provider,
        model=args.auditor_model,
        base_url=args.auditor_base_url,
        api_key_ref=api_key_ref,
        context_window=args.auditor_context_window,
        max_tokens=args.auditor_max_tokens,
        multimodal=False,
        deferred_tools_mode=deferred_mode,
    )
    config_dir.chmod(0o700)
    (config_dir / "models.json").chmod(0o600)
    (config_dir / "settings.json").chmod(0o600)
    return str(config_dir)


def _preflight(args: argparse.Namespace, paths: dict[str, Path]) -> dict[str, Any]:
    extension = Path(__file__).with_name("runtime") / "pi_extension.ts"
    pi_bin = args.pi_bin
    pi_path = Path(pi_bin) if pi_bin else None
    auditor_configured = bool(args.auditor_base_url) or bool(
        args.pi_config_dir and (Path(args.pi_config_dir) / "models.json").is_file()
    )
    pi_executable = bool(pi_path is not None and pi_path.is_file() and os.access(pi_path, os.X_OK))
    checks: dict[str, Any] = {
        "pi": {
            "binary": None if pi_path is None else str(pi_path),
            "binary_executable": pi_executable,
            "extension": str(extension),
            "extension_exists": extension.is_file(),
            "auditor_model_configured": auditor_configured,
            "provider": args.auditor_provider,
            "model": args.auditor_model,
            **({} if pi_executable else {"error": _PI_MISSING if not pi_bin else f"Pi binary is not executable: {pi_bin}"}),
        }
    }
    stage_ready = False
    if args.stage == "science":
        project_root = _project_root()
        sciencebench = args.sciencebench_repo or (project_root / "ScienceAgentBench")
        benchmark = args.science_benchmark_path or (sciencebench / "benchmark")
        runner = args.science_runner or (project_root / "run_sciencebench_replay.py")
        eval_env = args.science_eval_env_name
        checks["science"] = {
            "runner": str(runner),
            "runner_exists": runner.is_file(),
            "sciencebench_repo": str(sciencebench),
            "sciencebench_repo_exists": sciencebench.is_dir(),
            "benchmark_path": str(benchmark),
            "benchmark_path_exists": benchmark.is_dir(),
            "evaluator_environment": eval_env,
            "evaluator_environment_exists": bool(eval_env) and Path(eval_env).exists(),
            **({} if eval_env else {"error": _SCIENCE_ENV_MISSING}),
        }
        stage_ready = all(
            checks["science"][name]
            for name in (
                "runner_exists",
                "sciencebench_repo_exists",
                "benchmark_path_exists",
                "evaluator_environment_exists",
            )
        )
        if not stage_ready and "error" not in checks["science"]:
            absent = [
                name
                for name in (
                    "runner_exists",
                    "sciencebench_repo_exists",
                    "benchmark_path_exists",
                    "evaluator_environment_exists",
                )
                if not checks["science"][name]
            ]
            checks["science"]["error"] = "science replay is missing: " + ", ".join(absent)
    elif args.stage == "mini-swe" and args.agentcompass_root is None:
        checks["mini_swe"] = {
            "schema_version": "mini-swe-replay-preflight/v1",
            "agentcompass_root": None,
            "root_exists": False,
            "error": _AGENTCOMPASS_MISSING,
            "rjob_ready": False,
            "local_docker_ready": False,
        }
        stage_ready = False
    elif args.stage == "mini-swe":
        from .replay.mini_swe_replay import MiniSweReplayConfig, preflight_mini_swe_replay

        mini_model_name = args.mini_swe_model_name or args.replay_model
        mini_model_base_url = args.mini_swe_model_base_url or args.replay_base_url
        mini_model_api_key = args.mini_swe_model_api_key
        if mini_model_api_key is None and (mini_model_name or mini_model_base_url):
            mini_model_api_key = "EMPTY"

        mini_config = MiniSweReplayConfig(
            agentcompass_root=args.agentcompass_root.resolve(),
            environment_type=getattr(args, "_config_environment_type", "rjob_opensandbox"),
            launcher_path=args.mini_swe_launcher.resolve() if args.mini_swe_launcher else None,
            results_root=args.mini_swe_results_root.resolve() if args.mini_swe_results_root else None,
            process_timeout_seconds=args.mini_swe_process_timeout,
            agent_timeout_seconds=args.mini_swe_agent_timeout,
            command_timeout_seconds=args.mini_swe_command_timeout,
            watchdog_timeout_seconds=args.mini_swe_watchdog_timeout,
            max_steps=args.mini_swe_max_steps,
            open_qps=args.mini_swe_open_qps,
            model_name=mini_model_name,
            model_base_url=mini_model_base_url,
            model_api_key=mini_model_api_key,
            dependency_cache=(
                args.mini_swe_dependency_cache.resolve() if args.mini_swe_dependency_cache else None
            ),
            rjob_domain_env=getattr(args, "_rjob_domain_env", "OPEN_SANDBOX_DOMAIN"),
            rjob_api_key_env=getattr(args, "_rjob_api_key_env", "OPEN_SANDBOX_API_KEY"),
            docker_socket=args.mini_swe_docker_socket.resolve(),
        )
        checks["mini_swe"] = preflight_mini_swe_replay(mini_config)
        stage_ready = bool(
            checks["mini_swe"]["rjob_ready"] or checks["mini_swe"]["local_docker_ready"]
        )
    else:
        runner_ready = bool(args.openhands_runner_arg)
        runner_error = None
        runner_executable_available = False
        if runner_ready:
            try:
                from .replay.openhands_replay import OpenHandsReplayConfig

                OpenHandsReplayConfig(
                    runner_argv_template=tuple(args.openhands_runner_arg),
                    working_directory=(
                        args.openhands_runner_cwd.resolve() if args.openhands_runner_cwd else None
                    ),
                    process_timeout_seconds=args.openhands_process_timeout,
                    native_format=args.openhands_native_format,
                )
                runner_executable = str(args.openhands_runner_arg[0])
                runner_executable_available = bool(
                    shutil.which(runner_executable)
                    if not Path(runner_executable).is_absolute()
                    else Path(runner_executable).is_file()
                    and os.access(runner_executable, os.X_OK)
                )
                if not runner_executable_available:
                    runner_error = f"runner executable is unavailable: {runner_executable}"
            except (OSError, ValueError) as exc:
                runner_ready = False
                runner_error = str(exc)
        database = None
        if args.db_config:
            database = preflight_database_source(load_db_source_config(args.db_config))
        checks["openhands"] = {
            "runner_configured": runner_ready,
            "runner_executable": (
                str(args.openhands_runner_arg[0]) if args.openhands_runner_arg else None
            ),
            "runner_executable_available": runner_executable_available,
            "runner_error": runner_error,
            "runner_argv_count": len(args.openhands_runner_arg),
            "runner_argv_sha256": (
                canonical_sha256(args.openhands_runner_arg) if args.openhands_runner_arg else None
            ),
            "database": database,
        }
        stage_ready = runner_ready and runner_executable_available and bool(database and database["ok"])
        if not args.openhands_runner_arg:
            openhands_error = "set replay.openhands.runner or --openhands-runner-arg"
        elif runner_error:
            openhands_error = runner_error
        elif database is None or not database["ok"]:
            openhands_error = "set replay.openhands.db_config or --db-config to a readable database source"
        else:
            openhands_error = None
        if openhands_error:
            checks["openhands"]["error"] = openhands_error
    pi_ready = bool(
        checks["pi"]["binary_executable"]
        and checks["pi"]["extension_exists"]
        and checks["pi"]["auditor_model_configured"]
    )
    missing: list[str] = []
    if not pi_executable:
        missing.append(str(checks["pi"].get("error") or _PI_MISSING))
    if not checks["pi"]["extension_exists"]:
        missing.append(f"Pi audit extension is missing: {extension}")
    if not checks["pi"]["auditor_model_configured"]:
        missing.append("set auditor.model.base_url or --auditor-base-url")
    if args.stage == "science":
        stage_checks = checks["science"]
    elif args.stage == "mini-swe":
        stage_checks = checks["mini_swe"]
    else:
        stage_checks = checks["openhands"]
    stage_error = stage_checks.get("error") if isinstance(stage_checks, dict) else None
    if not stage_ready and stage_error:
        missing.append(str(stage_error))
    elif not stage_ready:
        missing.append(f"{args.stage} replay backend is not ready")
    return {
        "schema_version": "trajectory-audit-preflight/v1",
        "stage": args.stage,
        "ok": pi_ready and stage_ready,
        "pi_ready": pi_ready,
        "stage_ready": stage_ready,
        "missing": missing,
        "checks": checks,
    }


def _selected_cases(store: AuditStore, args: argparse.Namespace) -> list[dict[str, Any]]:
    requested = set(args.audit_id or [])
    selected: list[dict[str, Any]] = []
    for case in store.list_cases():
        if requested and case["audit_id"] not in requested:
            continue
        status = str(case["status"])
        if status in TERMINAL_AUDIT_STATUSES:
            continue
        if status == AuditStatus.ERROR.value and not args.retry_errors:
            continue
        selected.append(case)
        if args.max_cases is not None and len(selected) >= args.max_cases:
            break
    missing = requested - {case["audit_id"] for case in store.list_cases()}
    if missing:
        raise KeyError(f"unknown audit ids: {sorted(missing)}")
    return selected


def _validate_schedule_args(args: argparse.Namespace) -> None:
    concurrency = getattr(args, "audit_concurrency", 1)
    replay_slots = getattr(args, "replay_concurrency", 2)
    open_qps = getattr(args, "replay_open_qps", 2.0)
    if not isinstance(concurrency, int) or isinstance(concurrency, bool) or concurrency < 1:
        raise ValueError("--audit-concurrency must be a positive integer")
    if not isinstance(replay_slots, int) or isinstance(replay_slots, bool) or replay_slots < 2:
        raise ValueError("--replay-concurrency must be an integer >= 2 so matched pairs can run together")
    if isinstance(open_qps, bool) or not isinstance(open_qps, (int, float)) or open_qps <= 0:
        raise ValueError("--replay-open-qps must be a positive number")


def run_audits(store: AuditStore, args: argparse.Namespace, paths: dict[str, Path]) -> dict[str, Any]:
    _validate_schedule_args(args)
    registry = _registry(args, paths)
    replay_gate = ReplayGate(args.replay_concurrency, open_qps=args.replay_open_qps)
    service = AuditToolService(
        store,
        registry,
        paths["artifacts"],
        progress=lambda event, details: _emit_progress(args, event, **details),
        replay_gate=replay_gate,
    )
    supervisor = PiAuditSupervisor(
        store=store,
        service=service,
        session_root=paths["sessions"],
        extension_path=Path(__file__).with_name("runtime") / "pi_extension.ts",
        config=PiAuditConfig(
            pi_bin=args.pi_bin or PiAuditConfig.__dataclass_fields__["pi_bin"].default,
            provider=args.auditor_provider,
            model=args.auditor_model,
            thinking=args.auditor_thinking,
            pi_config_dir=_resolve_pi_config_dir(args, paths),
            startup_timeout_seconds=args.auditor_startup_timeout,
            command_timeout_seconds=args.auditor_command_timeout,
            audit_timeout_seconds=args.auditor_wall_timeout,
            protocol_repair_attempts=args.protocol_repair_attempts,
        ),
    )
    selected = _selected_cases(store, args)
    summary: dict[str, Any] = {
        "selected": len(selected),
        "completed": 0,
        "errors": 0,
        "skipped": 0,
        "results": [],
    }
    error_records: list[dict[str, Any]] = []
    _emit_progress(
        args,
        "audit_batch_started",
        selected=len(selected),
        audit_concurrency=args.audit_concurrency,
        replay_concurrency=args.replay_concurrency,
        replay_open_qps=args.replay_open_qps,
    )
    cancel = threading.Event()
    result_lock = threading.Lock()

    def run_one(case_index: int, case: dict[str, Any]) -> dict[str, Any]:
        audit_id = str(case["audit_id"])
        task = (case.get("normalized") or {}).get("task") or {}
        if cancel.is_set():
            skipped = {
                "schema_version": "audit-runtime-skip/v1",
                "recorded_at": datetime.now(timezone.utc).isoformat(),
                "audit_id": audit_id,
                "status": "skipped",
            }
            with result_lock:
                summary["skipped"] += 1
                summary["results"].append(skipped)
            _emit_progress(
                args,
                "audit_case_skipped",
                audit_id=audit_id,
                case_index=case_index,
                case_total=len(selected),
                prior_status=str(case["status"]),
                task_id=task.get("task_id"),
            )
            return skipped
        _emit_progress(
            args,
            "audit_case_started",
            audit_id=audit_id,
            case_index=case_index,
            case_total=len(selected),
            prior_status=str(case["status"]),
            task_id=task.get("task_id"),
        )
        try:
            result = supervisor.run_case(audit_id)
            final = result.get("final") if isinstance(result.get("final"), dict) else {}
            with result_lock:
                summary["results"].append(result)
                summary["completed"] += 1
            _emit_progress(
                args,
                "audit_case_completed",
                audit_id=audit_id,
                case_index=case_index,
                case_total=len(selected),
                status=result.get("status"),
                causal_status=final.get("causal_status"),
                elapsed_seconds=result.get("elapsed_seconds"),
                cached=bool(result.get("cached")),
            )
            return result
        except Exception as exc:
            error = {
                "schema_version": "audit-runtime-error/v1",
                "recorded_at": datetime.now(timezone.utc).isoformat(),
                "audit_id": audit_id,
                "error": {"type": type(exc).__name__, "message": str(exc)},
                "traceback": traceback.format_exc(),
            }
            with result_lock:
                summary["errors"] += 1
                error_records.append(error)
                summary["results"].append(error)
            _emit_progress(
                args,
                "audit_case_failed",
                audit_id=audit_id,
                case_index=case_index,
                case_total=len(selected),
                error_type=type(exc).__name__,
            )
            if args.stop_on_error:
                cancel.set()
            return error

    workers = min(args.audit_concurrency, max(1, len(selected)))
    if workers <= 1:
        for case_index, case in enumerate(selected, start=1):
            run_one(case_index, case)
            if cancel.is_set():
                break
    else:
        pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="audit-case")
        try:
            futures = {
                pool.submit(run_one, case_index, case): case
                for case_index, case in enumerate(selected, start=1)
            }
            for future in as_completed(futures):
                future.result()
        finally:
            pool.shutdown(wait=True, cancel_futures=False)
    order = {str(case["audit_id"]): index for index, case in enumerate(selected)}
    summary["results"].sort(key=lambda item: order.get(str(item.get("audit_id")), len(selected)))
    _emit_progress(
        args,
        "audit_batch_completed",
        selected=summary["selected"],
        completed=summary["completed"],
        errors=summary["errors"],
        skipped=summary["skipped"],
    )
    return summary


def _publish_configured_output(args: argparse.Namespace, paths: dict[str, Path]) -> str | None:
    """Publish the canonical refined trajectory stream at ``storage.output_jsonl``."""

    target = getattr(args, "_config_output_jsonl", None)
    source = paths["exports"] / "refined_trajectories.jsonl"
    if target is None or not source.is_file():
        return None
    target = Path(target).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.tmp")
    shutil.copyfile(source, temporary)
    os.replace(temporary, target)
    return str(target)


def _run_stack_check(args: argparse.Namespace) -> int:
    from .stack_check import check_replay_stack

    stack_root = (args.stack_root or (_project_root() / "third_party")).resolve()
    lock = (args.lock or (stack_root / "UPSTREAM.lock.json")).resolve()
    result = check_replay_stack(lock, stack_root)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["source_ok"] else 2


def _run_command(args: argparse.Namespace, raw_argv: list[str]) -> int:
    if args.command == "stack":
        return _run_stack_check(args)
    _emit_progress(args, "command_started", command=args.command)
    if args.command == "db-export":
        _emit_progress(args, "db_export_started")
        config = load_db_source_config(args.config)
        preflight = preflight_database_source(config)
        if args.preflight_only or not preflight["ok"]:
            print(json.dumps(preflight, ensure_ascii=False, sort_keys=True))
            exit_code = 0 if preflight["ok"] else 3
            _emit_progress(
                args,
                "db_export_completed",
                ok=bool(preflight["ok"]),
                exit_code=exit_code,
            )
            return exit_code
        if args.output is None:
            raise ValueError("--output is required unless --preflight-only is used")
        summary = export_database_to_jsonl(config, args.output, overwrite=args.overwrite)
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
        _emit_progress(args, "db_export_completed", ok=True, rows=summary.get("row_count"))
        return 0
    _apply_public_config(args, raw_argv)
    _validate_storage_args(args)
    paths = _paths(args.output_dir, getattr(args, "_config_sqlite_path", None))
    if args.command == "preflight":
        _emit_progress(args, "preflight_started", stage=args.stage)
        result = _preflight(args, paths)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        exit_code = 0 if result["ok"] else 4
        _emit_progress(
            args,
            "preflight_completed",
            stage=args.stage,
            ok=bool(result["ok"]),
            exit_code=exit_code,
        )
        return exit_code
    paths["root"].mkdir(parents=True, exist_ok=True)
    paths["root"].chmod(0o700)
    store = AuditStore(paths["store"])
    ingest_summary: dict[str, Any] | None = None
    run_summary: dict[str, Any] | None = None
    invocation_errors: list[dict[str, Any]] = []

    if args.command in {"ingest", "all"}:
        _emit_progress(args, "ingest_started", input_path=str(args.input.resolve()))
        ingest_summary = ingest_jsonl(
            store,
            args.input,
            budget=_budget(args),
            max_records=args.max_records,
        )
        invocation_errors.extend(ingest_summary["errors"])
        _emit_progress(args, "ingest_completed", **ingest_summary["counts"])
    if args.command in {"run", "all"}:
        run_summary = run_audits(store, args, paths)
        invocation_errors.extend(
            item
            for item in run_summary["results"]
            if isinstance(item, dict) and str(item.get("schema_version") or "").endswith("error/v1")
        )
    prior_errors = _read_jsonl(paths["errors"])
    persisted_errors = _deduplicate([*prior_errors, *invocation_errors])
    if persisted_errors or paths["errors"].exists():
        write_errors_jsonl(paths["errors"], persisted_errors)
    metadata = None
    if args.command in {"export", "all"}:
        _emit_progress(args, "export_started", output_dir=str(paths["exports"]))
        metadata = export_store(
            store,
            paths["exports"],
            run_meta={**_run_meta(args, ingest_summary=ingest_summary), "audit_run": run_summary},
            ingest_errors=persisted_errors,
        )
        _emit_progress(args, "export_completed", counts=metadata.get("counts", {}))
    published_output = _publish_configured_output(args, paths)
    result = {
        "store": str(paths["store"]),
        "ingest": ingest_summary,
        "audit_run": run_summary,
        "export": metadata,
    }
    if published_output is not None:
        result["output_jsonl"] = published_output
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    if run_summary and run_summary["errors"]:
        return 1
    if ingest_summary and ingest_summary["counts"]["errors"]:
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = parse_args(raw_argv)
    started = time.monotonic()
    try:
        exit_code = _run_command(args, raw_argv)
    except Exception as exc:
        _emit_progress(
            args,
            "command_failed",
            command=args.command,
            error_type=type(exc).__name__,
            elapsed_seconds=round(time.monotonic() - started, 3),
        )
        raise
    _emit_progress(
        args,
        "command_completed",
        command=args.command,
        exit_code=exit_code,
        elapsed_seconds=round(time.monotonic() - started, 3),
    )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
