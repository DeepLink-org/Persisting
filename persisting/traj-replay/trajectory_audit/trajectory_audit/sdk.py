"""Stable Python SDK facade for the trajectory-audit/v1 workflow."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import shutil
from typing import Any, Mapping

from .config import REPLAY_BACKEND_STAGES, AuditRunConfig, config_to_dict, load_audit_config


class AuditAgent:
    """Run durable active audits through the public configuration contract.

    The implementation delegates to the CLI orchestration layer so the Python
    and command-line interfaces share the same SQLite, replay, and export
    semantics.  The generated config snapshot contains environment-variable
    names only, never credential values.
    """

    def __init__(self, config: AuditRunConfig | Mapping[str, Any] | str | Path) -> None:
        if isinstance(config, (str, Path)):
            config_path = Path(config).resolve()
            self.config = load_audit_config(config_path)
            self._config_base_dir = config_path.parent
        elif isinstance(config, AuditRunConfig):
            self.config = config
            self._config_base_dir = Path.cwd()
        else:
            self.config = AuditRunConfig.from_mapping(config)
            self._config_base_dir = Path.cwd()

    def _storage_path(self, value: str | Path) -> Path:
        path = Path(value)
        return path.resolve() if path.is_absolute() else (self._config_base_dir / path).resolve()

    def _run_cli(self, argv: list[str], *, allow_nonzero: bool = False) -> dict[str, Any]:
        from .cli import main

        captured = io.StringIO()
        with redirect_stdout(captured):
            code = main(argv)
        lines = [line for line in captured.getvalue().splitlines() if line.strip()]
        if not lines:
            raise RuntimeError(f"trajectory audit CLI returned no JSON (exit={code})")
        try:
            result = json.loads(lines[-1])
        except json.JSONDecodeError as exc:
            raise RuntimeError("trajectory audit CLI returned invalid JSON") from exc
        if code != 0 and not allow_nonzero:
            error = result.get("audit_run") if isinstance(result, dict) else result
            raise RuntimeError(f"trajectory audit failed with exit={code}: {error}")
        return result

    def run_jsonl(
        self,
        input_path: str | Path,
        *,
        output_path: str | Path | None = None,
        output_dir: str | Path | None = None,
        max_records: int | None = None,
        max_cases: int | None = None,
        audit_ids: list[str] | None = None,
        retry_errors: bool = True,
        stop_on_error: bool = False,
        audit_concurrency: int | None = None,
        replay_concurrency: int | None = None,
        replay_open_qps: float | None = None,
    ) -> dict[str, Any]:
        """Ingest, audit, and export one JSONL source.

        ``output_dir`` is the durable private run directory.  When
        ``output_path`` is supplied, it is a copy of the public
        ``refined_trajectories.jsonl`` stream emitted by the exporter.
        """

        input_file = Path(input_path).resolve()
        if not input_file.is_file():
            raise FileNotFoundError(input_file)
        root = (
            Path(output_dir).resolve()
            if output_dir is not None
            else self._storage_path(self.config.storage.metadata_dir)
        )
        root.mkdir(parents=True, exist_ok=True)
        config_snapshot = root / "config.public.json"
        config_snapshot.write_text(
            json.dumps(config_to_dict(self.config), ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        config_snapshot.chmod(0o600)

        argv = [
            "all",
            "--no-progress",
            "--input",
            str(input_file),
            "--output-dir",
            str(root),
            "--config",
            str(config_snapshot),
        ]
        if max_records is not None:
            argv.extend(("--max-records", str(max_records)))
        if max_cases is not None:
            argv.extend(("--max-cases", str(max_cases)))
        for audit_id in audit_ids or []:
            argv.extend(("--audit-id", str(audit_id)))
        argv.append("--retry-errors" if retry_errors else "--no-retry-errors")
        if stop_on_error:
            argv.append("--stop-on-error")
        if audit_concurrency is not None:
            argv.extend(("--audit-concurrency", str(audit_concurrency)))
        if replay_concurrency is not None:
            argv.extend(("--replay-concurrency", str(replay_concurrency)))
        if replay_open_qps is not None:
            argv.extend(("--replay-open-qps", str(replay_open_qps)))

        result = self._run_cli(argv)
        if output_path is not None:
            target = Path(output_path).resolve()
            source = root / "exports" / "refined_trajectories.jsonl"
            if not source.is_file():
                raise RuntimeError(f"audit exporter did not produce {source}")
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_name(f".{target.name}.tmp")
            shutil.copyfile(source, temporary)
            temporary.replace(target)
            result["output_jsonl"] = str(target)
        return result

    def preflight(self, *, output_dir: str | Path | None = None) -> dict[str, Any]:
        """Check the configured backend without starting an audit case."""

        root = (
            Path(output_dir).resolve()
            if output_dir is not None
            else self._storage_path(self.config.storage.metadata_dir)
        )
        root.mkdir(parents=True, exist_ok=True)
        config_snapshot = root / "config.public.json"
        config_snapshot.write_text(
            json.dumps(config_to_dict(self.config), ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        config_snapshot.chmod(0o600)
        stage = REPLAY_BACKEND_STAGES[self.config.replay.backend]
        return self._run_cli(
            [
                "preflight",
                "--no-progress",
                "--stage",
                stage,
                "--output-dir",
                str(root),
                "--config",
                str(config_snapshot),
            ],
            allow_nonzero=True,
        )


__all__ = ["AuditAgent"]
