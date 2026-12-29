"""Read SQLite snapshots without initializing or mutating an AuditStore.

Classification deliberately uses the same evidence functions as the exporter.
An experiment completing, a positive verifier, and causal recovery are distinct.
"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterator

from ..core.evidence import baseline_evidence, causal_status, verified, strict_fidelity
from ..export.exporter import sanitize_for_export

DEFAULT_ROOT = Path(__file__).resolve().parents[2] / "outputs"
TERMINAL = {"completed", "budget_exhausted", "not_failed", "not_replayable"}
REPORT_KEYS = (
    "summary", "root_cause", "failure_type", "causal_status", "confidence",
    "responsible_step_id", "onset_step_id", "manifestation_step_id",
    "first_detectable_step_id", "last_recoverable_boundary_id",
    "supporting_step_ids", "supporting_experiment_ids", "uncertainty",
    "remaining_uncertainty", "localization", "protocol_version",
)


def decode(value: str | None, default: Any = None) -> Any:
    return json.loads(value) if value else ({} if default is None else default)


def outcome_label(evidence: dict[str, Any]) -> str:
    if evidence.get("valid") is not True:
        return "unverified"
    if evidence.get("is_correct") is True:
        return "passed"
    if evidence.get("is_correct") is False:
        return "failed"
    return "unverified"


def experiment_label(experiment: dict[str, Any]) -> str:
    if verified(experiment, True):
        return "passed"
    if verified(experiment, False):
        return "failed"
    if experiment["status"] in {"completed", "censored", "failed", "cancelled"}:
        return "unverified"
    return "pending"


@contextmanager
def connect(path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only = ON")
        connection.execute("BEGIN")
        yield connection
    finally:
        connection.close()


def experiments(connection: sqlite3.Connection, audit_id: str | None = None) -> list[dict[str, Any]]:
    # Keep potentially megabyte-sized replay traces out of overview responses.
    keys = ("verification", "fidelity", "intervention_requested", "intervention_transported",
            "intervention_applied", "intervention_effective", "intervention_evidence",
            "matching", "error", "cost", "elapsed_seconds", "submission", "attempt_status")
    projections = ",".join(f"json_extract(result_json, '$.{key}') AS r_{key}" for key in keys)
    query = ("SELECT experiment_id,audit_id,matched_group_id,arm,status,spec_json,"
             f"created_at,updated_at,{projections},"
             "json_array_length(result_json,'$.replay_trajectory.steps') AS step_count FROM experiments")
    rows = connection.execute(query + (" WHERE audit_id=?" if audit_id else "") +
                              " ORDER BY created_at,experiment_id", (audit_id,) if audit_id else ())
    output = []
    booleans = {"intervention_requested", "intervention_transported", "intervention_applied", "intervention_effective"}
    for row in rows:
        item = {key: row[key] for key in ("experiment_id", "audit_id", "matched_group_id", "arm", "status", "created_at", "updated_at", "step_count")}
        item["spec"] = decode(row["spec_json"])
        result = {}
        for key in keys:
            value = row[f"r_{key}"]
            if key in booleans and value in (0, 1):
                value = bool(value)
            elif isinstance(value, str) and value.startswith(("{", "[")):
                try:
                    value = json.loads(value)
                except ValueError:
                    pass
            result[key] = value
        item["result"] = result
        item["verdict"] = experiment_label(item)
        item["strict_fidelity"] = strict_fidelity(result.get("fidelity") or {})
        output.append(item)
    return output


def case_summaries(connection: sqlite3.Connection, replay_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = connection.execute("""
        SELECT audit_id,trajectory_id,status,created_at,updated_at,replay_tier,
          json_extract(normalized_json,'$.task') AS task,
          json_extract(normalized_json,'$.outcome') AS outcome,
          json_array_length(normalized_json,'$.trajectory.steps') AS step_count,
          json_extract(normalized_json,'$.boundaries') AS boundaries,
          json_extract(final_json,'$.causal_status') AS reported_causal_status,
          json_extract(final_json,'$.summary') AS summary,
          json_extract(final_json,'$.root_cause.statement') AS statement,
          json_extract(final_json,'$.failure_type') AS failure_type,
          usage_json,budget_json FROM audit_cases ORDER BY created_at,audit_id
    """)
    output = []
    for row in rows:
        case = {key: row[key] for key in ("audit_id", "trajectory_id", "status", "created_at", "updated_at", "replay_tier", "step_count", "reported_causal_status", "summary", "statement", "failure_type")}
        outcome = decode(row["outcome"])
        baseline = baseline_evidence(outcome)
        jobs = [item for item in replay_rows if item["audit_id"] == case["audit_id"]]
        case.update(task=decode(row["task"]), baseline=outcome_label(baseline),
                    baseline_invalid_reasons=baseline.get("invalid_reasons", []),
                    usage=decode(row["usage_json"]), budget=decode(row["budget_json"]))
        case["causal_status"] = causal_status(outcome, jobs, testable=any(
            b.get("replayable") is True for b in decode(row["boundaries"], [])))
        case["replays"] = dict(Counter(item["verdict"] for item in jobs))
        case["replay_count"] = len(jobs)
        case["has_report"] = row["reported_causal_status"] is not None or row["summary"] is not None
        output.append(case)
    return output


def compact_experiment(item: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in item.items() if key != "result"} | {
        "intervention": item["spec"].get("intervention", {}).get("type"),
        "error": str((item.get("result") or {}).get("error") or "")[:600],
    }


class DashboardData:
    def __init__(self, roots: list[Path] | None = None, run_dirs: list[Path] | None = None):
        self.roots = [p.expanduser().resolve() for p in (roots if roots is not None else [DEFAULT_ROOT])]
        self.run_dirs = [p.expanduser().resolve() for p in (run_dirs or [])]

    def discover(self) -> dict[str, Path]:
        paths = set()
        for root in [*self.roots, *self.run_dirs]:
            if (root / "audit_state.sqlite").is_file():
                paths.add(root / "audit_state.sqlite")
        # Scan immediate run directories only; never recurse into replay workspaces.
        for root in self.roots:
            if root.is_dir():
                paths.update(root.glob("*/audit_state.sqlite"))
        return {hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:16]: path.resolve()
                for path in paths}

    def path(self, run_id: str) -> Path:
        try:
            return self.discover()[run_id]
        except KeyError:
            raise KeyError("Run 不存在，请刷新运行列表") from None

    def run(self, run_id: str) -> dict[str, Any]:
        path = self.path(run_id)
        with connect(path) as connection:
            jobs = experiments(connection)
            cases = case_summaries(connection, jobs)
        stats = {
            "cases": len(cases), "audit_completed": sum(c["status"] == "completed" for c in cases),
            "audit_terminal": sum(c["status"] in TERMINAL for c in cases),
            "budget_exhausted": sum(c["status"] == "budget_exhausted" for c in cases),
            "baseline_passed": sum(c["baseline"] == "passed" for c in cases),
            "baseline_failed": sum(c["baseline"] == "failed" for c in cases),
            "baseline_unverified": sum(c["baseline"] == "unverified" for c in cases),
            "replay_total": len(jobs), "replay_passed": sum(e["verdict"] == "passed" for e in jobs),
            "replay_failed": sum(e["verdict"] == "failed" for e in jobs),
            "replay_unverified": sum(e["verdict"] == "unverified" for e in jobs),
            "replay_pending": sum(e["verdict"] == "pending" for e in jobs),
            "confirmed_causal": sum(c["causal_status"] == "confirmed_causal" for c in cases),
        }
        stats["replay_verified"] = stats["replay_passed"] + stats["replay_failed"]
        return sanitize_for_export({
            "id": run_id, "name": path.parent.name,
            "created_at": min((c["created_at"] for c in cases), default=None),
            "updated_at": max([c["updated_at"] for c in cases] + [e["updated_at"] for e in jobs], default=None),
            "stats": stats, "cases": cases, "experiments": [compact_experiment(e) for e in jobs],
        })

    def runs(self) -> dict[str, Any]:
        runs, errors = [], []
        for run_id, path in self.discover().items():
            try:
                run = self.run(run_id)
                if run["stats"]["cases"]:
                    runs.append({k: v for k, v in run.items() if k not in {"cases", "experiments"}})
            except (sqlite3.Error, ValueError, TypeError, OSError) as error:
                errors.append({"name": path.parent.name, "error": type(error).__name__})
        # Creation time identifies the newest run; an old run being resumed does not.
        runs.sort(key=lambda run: (run["created_at"] or "", run["name"]), reverse=True)
        return {"runs": runs, "latest_id": runs[0]["id"] if runs else None,
                "errors": errors, "refreshed_at": datetime.now(timezone.utc).isoformat()}

    def case(self, run_id: str, audit_id: str) -> dict[str, Any]:
        with connect(self.path(run_id)) as connection:
            row = connection.execute(
                "SELECT audit_id,trajectory_id,status,normalized_json,final_json,budget_json,usage_json FROM audit_cases WHERE audit_id=?",
                (audit_id,)).fetchone()
            if not row:
                raise KeyError("轨迹不存在")
            normalized = decode(row["normalized_json"])
            report = decode(row["final_json"])
            hypotheses = [decode(h["payload_json"]) | {"active": bool(h["active"]), "created_at": h["created_at"]}
                          for h in connection.execute("SELECT * FROM hypotheses WHERE audit_id=? ORDER BY created_at,revision", (audit_id,))]
            jobs = experiments(connection, audit_id)
        steps = normalized.get("trajectory", {}).get("steps", [])
        return sanitize_for_export({
            "audit_id": audit_id, "trajectory_id": row["trajectory_id"], "status": row["status"],
            "task": normalized.get("task", {}), "outcome": normalized.get("outcome", {}),
            "prompt": next((step.get("user_content") for step in steps if step.get("user_content")), ""),
            "boundaries": normalized.get("boundaries", []),
            "steps": [{"step_id": step.get("step_id", index + 1),
                       "tools": [call.get("function", {}).get("name", call.get("name", "tool"))
                                 for call in (step.get("assistant_content") or {}).get("tool_calls", [])],
                       "preview": str((step.get("assistant_content") or {}).get("reasoning_content") or
                                      (step.get("assistant_content") or {}).get("content") or "")[:180]}
                      for index, step in enumerate(steps)],
            "report": {key: report[key] for key in REPORT_KEYS if key in report},
            "hypotheses": hypotheses, "experiments": jobs,
            "usage": decode(row["usage_json"]), "budget": decode(row["budget_json"]),
        })

    def trace(self, run_id: str, audit_id: str, experiment_id: str | None = None) -> dict[str, Any]:
        with connect(self.path(run_id)) as connection:
            if experiment_id:
                row = connection.execute("SELECT json_extract(result_json,'$.replay_trajectory') FROM experiments WHERE audit_id=? AND experiment_id=?", (audit_id, experiment_id)).fetchone()
            else:
                row = connection.execute("SELECT json_extract(normalized_json,'$.trajectory') FROM audit_cases WHERE audit_id=?", (audit_id,)).fetchone()
            if not row:
                raise KeyError("轨迹不存在")
            trace = decode(row[0])
        # Repeated system/user prompts and previous-context copies obscure the trace.
        keys = ("step_id", "assistant_content", "observation", "started_at", "finished_at", "metric", "raw_event_refs", "agent_id", "agent_name")
        return sanitize_for_export({"steps": [{k: step[k] for k in keys if k in step}
                                               for step in trace.get("steps", [])]})

    def events(self, run_id: str, audit_id: str) -> dict[str, Any]:
        with connect(self.path(run_id)) as connection:
            rows = connection.execute("SELECT event_seq,event_type,created_at,payload_json FROM audit_events WHERE audit_id=? ORDER BY event_seq DESC LIMIT 500", (audit_id,)).fetchall()
            total = connection.execute("SELECT count(*) FROM audit_events WHERE audit_id=?", (audit_id,)).fetchone()[0]
        return sanitize_for_export({"total": total, "events": [
            {"seq": r["event_seq"], "type": r["event_type"], "created_at": r["created_at"], "payload": decode(r["payload_json"])}
            for r in rows]})
