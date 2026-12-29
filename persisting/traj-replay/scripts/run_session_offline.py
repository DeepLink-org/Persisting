"""Convert one exported session, ingest it, check preservation, and export.

Only runs local Python data processing. Never executes recorded tool commands,
calls a model, starts a benchmark environment, or marks a case as audited.
"""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from convert_safactory import convert


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def main():
    if sys.version_info < (3, 10):
        raise SystemExit("Python 3.10 or newer is required by trajectory_audit")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    source = args.input.resolve()
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    raw = json.loads(source.read_text())
    converted = convert(raw)
    write_json(output / "conversion.json", converted)
    input_path = output / "audit-input.jsonl"
    input_path.write_text(json.dumps(converted["audit_input"], ensure_ascii=False) + "\n")
    package = Path(__file__).resolve().parents[1] / "trajectory_audit"
    env = dict(os.environ, PYTHONPATH=str(package), PYTHONDONTWRITEBYTECODE="1")
    state_dir = output / "audit"

    def cli(command, *extra):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "trajectory_audit", command,
             "--output-dir", str(state_dir), *extra],
            cwd=package, env=env, text=True, capture_output=True,
        )
        (output / f"{command}.stdout.json").write_text(result.stdout)
        (output / f"{command}.stderr.jsonl").write_text(result.stderr)
        if result.returncode:
            raise RuntimeError(f"{command} exited {result.returncode}: {result.stderr[-2000:]}")
        return json.loads(result.stdout)

    cli("ingest", "--input", str(input_path))
    with sqlite3.connect(f"file:{state_dir / 'audit_state.sqlite'}?mode=ro", uri=True) as conn:
        rows = conn.execute("SELECT audit_id, status, normalized_json FROM audit_cases").fetchall()
    if len(rows) != 1:
        raise RuntimeError(f"Expected exactly one case; found {len(rows)}")
    audit_id, status, payload = rows[0]
    normalized = json.loads(payload)
    steps = normalized["trajectory"]["steps"]
    calls = [c for s in steps for c in s["assistant_content"]["tool_calls"]]
    observations = [o for s in steps for o in s["observation"]]
    expected = Counter(x["tool_call_id"] for x in converted["action_map"])
    if Counter(c["id"] for c in calls) != expected:
        raise RuntimeError("Tool call IDs changed during ingestion")
    if len(steps) != converted["coverage"]["audit_steps"]:
        raise RuntimeError("Assistant steps lost during ingestion")
    if len(observations) != converted["coverage"]["matched_observations"]:
        raise RuntimeError("Matched observations lost during ingestion")
    if normalized["capabilities"]["replay_tier"] != "R4_offline_only":
        raise RuntimeError("Unexpected replay capability for exported ACTF")
    if any(b["replayable"] for b in normalized["boundaries"]):
        raise RuntimeError("Offline input unexpectedly has replayable boundaries")
    write_json(output / "normalized.json", normalized)
    cli("export")
    summary = {
        "mode": "offline_ingest_check_export", "session_id": raw["session_id"],
        "source_file_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "task_ids": sorted({s.get("meta_json", {}).get("dataset", {}).get("bundle_task")
                            for s in raw["steps"]} - {None}),
        "coverage": converted["coverage"], "audit_id": audit_id, "audit_status": status,
        "replay_tier": normalized["capabilities"]["replay_tier"],
        "boundary_count": len(normalized["boundaries"]),
        "missing_observations": [x for x in converted["action_map"]
                                 if x["observation_status"] != "present"],
        "source_outcome": converted["source_outcome"],
        "model_audit_run": False, "environment_replay_run": False,
        "exports": {p.name: sum(1 for line in p.open() if line.strip())
                    for p in sorted((state_dir / "exports").glob("*.jsonl"))},
        "blockers": converted["blockers"],
    }
    write_json(output / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
