"""Compare a local replay stack with a trajectory-audit lock file.

The check is read-only. It does not download components or build runtimes.
Source layout and, when a component is a git checkout, its commit are the
gate. Built runtime binaries are reported separately because they are not
part of the source snapshot.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from typing import Any


LOCK_SCHEMA = "trajectory-audit-replay-stack-lock/v1"
RESULT_SCHEMA = "trajectory-audit-stack-check/v1"
COMPONENTS = {
    "agentcompass": ("AgentCompass", "PROVENANCE.trajectory-audit.md"),
    "sandbox_replay": ("SandboxReplay", "CHANGES.trajectory-audit.md"),
    "sweeval": ("SweEval", "PROVENANCE.trajectory-audit.md"),
    "rjob_opensandbox": ("RjobOpensandbox", "PROVENANCE.trajectory-audit.md"),
}
RUNTIMES = {
    "sandbox_replay": ("SandboxReplay", Path("runtime/_out/bin/sandbox-replay")),
    "mini_swe_agent": ("SweEval", Path("runtimes/_out/mini-swe-agent/bin/mini-swe-agent")),
}


def _git_head(directory: Path) -> str | None:
    if not (directory / ".git").exists():
        return None
    completed = subprocess.run(
        ["git", "-C", str(directory), "rev-parse", "HEAD"],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if completed.returncode != 0:
        return None
    return completed.stdout.strip() or None


def check_replay_stack(lock_path: Path, stack_root: Path) -> dict[str, Any]:
    """Return a JSON-ready report. ``source_ok`` ignores unbuilt runtimes."""

    lock_path = lock_path.resolve()
    stack_root = stack_root.resolve()
    components: dict[str, Any] = {}
    problems: list[str] = []
    lock: dict[str, Any] | None = None
    try:
        loaded = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        problems.append(f"cannot read lock {lock_path}: {exc}")
        loaded = None
    if not isinstance(loaded, dict):
        if loaded is not None:
            problems.append("lock root must be an object")
    else:
        lock = loaded
        if lock.get("schema_version") != LOCK_SCHEMA:
            problems.append(f"lock schema must be {LOCK_SCHEMA}")
        declared = lock.get("components")
        if not isinstance(declared, dict):
            problems.append("lock components must be an object")
            declared = {}
        unknown = sorted(set(declared) - set(COMPONENTS))
        if unknown:
            problems.append("unknown lock components: " + ", ".join(unknown))
        missing = sorted(set(COMPONENTS) - set(declared))
        if missing:
            problems.append("lock is missing components: " + ", ".join(missing))

    declared_components = lock.get("components") if isinstance(lock, dict) else {}
    if not isinstance(declared_components, dict):
        declared_components = {}
    for name, (directory_name, provenance_name) in COMPONENTS.items():
        directory = stack_root / directory_name
        provenance = directory / provenance_name
        entry: dict[str, Any] = {
            "path": str(directory),
            "exists": directory.is_dir(),
            "provenance": str(provenance),
            "provenance_exists": provenance.is_file(),
        }
        if not directory.is_dir():
            problems.append(f"{name} directory is missing: {directory}")
        elif not provenance.is_file():
            problems.append(f"{name} provenance is missing: {provenance}")
        spec = declared_components.get(name)
        expected = spec.get("integration_commit") if isinstance(spec, dict) else None
        head = _git_head(directory) if directory.is_dir() else None
        if isinstance(expected, str) and expected:
            entry["expected_commit"] = expected
            if head is None:
                entry["commit"] = "snapshot"
            elif head == expected:
                entry["commit"] = "match"
                entry["head"] = head
            else:
                entry["commit"] = "mismatch"
                entry["head"] = head
                problems.append(f"{name} commit {head} does not match lock {expected}")
        else:
            entry["commit"] = "unpinned" if head is None else "present"
            if head is not None:
                entry["head"] = head
        components[name] = entry

    runtimes: dict[str, Any] = {}
    for name, (directory_name, relative) in RUNTIMES.items():
        path = stack_root / directory_name / relative
        ready = path.is_file() and os.access(path, os.X_OK)
        runtimes[name] = {"path": str(path), "ready": ready}
    return {
        "schema_version": RESULT_SCHEMA,
        "lock": str(lock_path),
        "stack_root": str(stack_root),
        "source_ok": not problems,
        "runtime_ready": all(item["ready"] for item in runtimes.values()),
        "problems": problems,
        "components": components,
        "runtimes": runtimes,
    }


__all__ = ["LOCK_SCHEMA", "RESULT_SCHEMA", "check_replay_stack"]
