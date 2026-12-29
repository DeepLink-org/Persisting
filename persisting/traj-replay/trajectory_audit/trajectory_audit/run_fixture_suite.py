#!/usr/bin/env python
"""Run the dependency-light trajectory-audit regression suite with hard timeouts."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any


ROOT = Path(__file__).resolve().parents[2]
PACKAGE_ROOT = ROOT / "my_paper1_online_error_blocking"


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--science-input", type=Path)
    parser.add_argument("--output-json", type=Path)
    return parser.parse_args()


def _run(name: str, stage: str, command: list[str], timeout_seconds: float) -> dict[str, Any]:
    started = time.monotonic()
    try:
        completed = subprocess.run(
            command,
            cwd=ROOT,
            env={
                **os.environ,
                "PYTHONPATH": os.pathsep.join(
                    item
                    for item in (str(ROOT), str(PACKAGE_ROOT), os.environ.get("PYTHONPATH", ""))
                    if item
                ),
            },
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout_seconds,
            check=False,
        )
        status = "passed" if completed.returncode == 0 else "failed"
        returncode = completed.returncode
        output = completed.stdout[-16_000:]
    except subprocess.TimeoutExpired as exc:
        status = "timed_out"
        returncode = None
        output = str(exc.stdout or "")[-16_000:]
    return {
        "name": name,
        "stage": stage,
        "status": status,
        "returncode": returncode,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "timeout_seconds": timeout_seconds,
        "output_tail": output,
    }


def main() -> int:
    args = _arguments()
    configured_python = Path(args.python).expanduser()
    if configured_python.parent != Path(".") or configured_python.is_absolute():
        args.python = str(configured_python.absolute())
    else:
        args.python = shutil.which(args.python) or args.python
    with tempfile.TemporaryDirectory(prefix="trajectory-audit-suite-") as directory:
        temporary = Path(directory)
        science_input = args.science_input or temporary / "science_mvp.jsonl"
        results: list[dict[str, Any]] = []
        if args.science_input is None:
            results.append(
                _run(
                    "science_mvp_builder",
                    "stage1",
                    [
                        args.python,
                        str(PACKAGE_ROOT / "trajectory_audit/build_mvp_input.py"),
                        "--output",
                        str(science_input),
                        "--overwrite",
                        "--summary",
                    ],
                    120,
                )
            )
        cases = [
            ("scientific_contract", "shared", "test_trajectory_audit_scientific_contract_fixture.py", 60),
            ("config", "shared", "test_trajectory_audit_config_fixture.py", 60),
            ("replay_stack_distribution", "shared", "test_replay_stack_distribution_fixture.py", 60),
            ("rjob_config_generator", "stage2", "test_rjob_config_generator_fixture.py", 60),
            ("sdk", "shared", "test_trajectory_audit_sdk_fixture.py", 90),
            ("normalizers", "shared", "test_trajectory_audit_normalizers_fixture.py", 60),
            ("store_service", "shared", "test_trajectory_audit_store_fixture.py", 60),
            ("exporter", "shared", "test_trajectory_audit_exporter_fixture.py", 60),
            ("pi_rpc", "stage1", "test_trajectory_audit_pi_rpc_fixture.py", 60),
            ("supervisor_state", "stage1", "test_trajectory_audit_supervisor_state_fixture.py", 60),
            ("mini_swe", "stage2", "test_trajectory_audit_mini_swe_replay_fixture.py", 60),
            ("openhands_db", "stage3", "test_trajectory_audit_openhands_db_fixture.py", 60),
            ("cli", "shared", "test_trajectory_audit_cli_fixture.py", 60),
            ("replay_gate", "shared", "test_trajectory_audit_replay_gate_fixture.py", 60),
        ]
        for name, stage, filename, timeout_seconds in cases:
            results.append(
                _run(
                    name,
                    stage,
                    [args.python, str(PACKAGE_ROOT / "tests" / filename)],
                    timeout_seconds,
                )
            )
        if science_input.is_file():
            results.append(
                _run(
                    "science_prefix_restore",
                    "stage1",
                    [
                        args.python,
                        str(PACKAGE_ROOT / "tests" / "test_trajectory_audit_science_replay_fixture.py"),
                        "--input",
                        str(science_input),
                        "--artifact-root",
                        str(temporary / "science_restore"),
                    ],
                    1300,
                )
            )
        summary = {
            "schema_version": "trajectory-audit-test-suite/v1",
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "counts": {
                "total": len(results),
                "passed": sum(item["status"] == "passed" for item in results),
                "failed": sum(item["status"] != "passed" for item in results),
            },
            "results": results,
        }
        serialized = json.dumps(summary, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        if args.output_json:
            args.output_json.parent.mkdir(parents=True, exist_ok=True)
            args.output_json.write_text(serialized, encoding="utf-8")
        print(serialized, end="")
        return 0 if summary["counts"]["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
