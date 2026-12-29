"""SQLite-backed durable state for active audits and replay jobs."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterator

from .contracts import AuditStatus, Budget, ExperimentSpec, ExperimentStatus, Usage
from .ids import canonical_json, stable_id


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class AuditStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()
        self.path.chmod(0o600)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=30.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self.connect() as connection:
            connection.executescript(
                """
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS audit_cases (
                    audit_id TEXT PRIMARY KEY,
                    trajectory_id TEXT NOT NULL,
                    source_json TEXT NOT NULL,
                    normalized_json TEXT NOT NULL,
                    replay_tier TEXT NOT NULL,
                    status TEXT NOT NULL,
                    pi_session_path TEXT,
                    budget_json TEXT NOT NULL,
                    usage_json TEXT NOT NULL,
                    final_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS hypotheses (
                    hypothesis_id TEXT NOT NULL,
                    audit_id TEXT NOT NULL REFERENCES audit_cases(audit_id),
                    revision INTEGER NOT NULL,
                    active INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(audit_id, hypothesis_id, revision)
                );
                CREATE TABLE IF NOT EXISTS experiments (
                    experiment_id TEXT PRIMARY KEY,
                    audit_id TEXT NOT NULL REFERENCES audit_cases(audit_id),
                    matched_group_id TEXT NOT NULL,
                    arm TEXT NOT NULL,
                    spec_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    worker_id TEXT,
                    lease_until TEXT,
                    result_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS experiments_status_idx
                    ON experiments(status, created_at);
                CREATE TABLE IF NOT EXISTS audit_events (
                    event_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    audit_id TEXT NOT NULL REFERENCES audit_cases(audit_id),
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )

    def create_case(
        self,
        *,
        audit_id: str,
        trajectory_id: str,
        source: dict[str, Any],
        normalized: dict[str, Any],
        replay_tier: str,
        budget: Budget,
    ) -> bool:
        now = utc_now()
        with self.connect() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO audit_cases(
                    audit_id, trajectory_id, source_json, normalized_json,
                    replay_tier, status, budget_json, usage_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    audit_id,
                    trajectory_id,
                    canonical_json(source),
                    canonical_json(normalized),
                    replay_tier,
                    AuditStatus.READY.value,
                    canonical_json(budget.to_dict()),
                    canonical_json(Usage().to_dict()),
                    now,
                    now,
                ),
            )
            created = cursor.rowcount == 1
            if created:
                self._append_event(connection, audit_id, "case_created", {"replay_tier": replay_tier})
            return created

    def get_case(self, audit_id: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM audit_cases WHERE audit_id = ?", (audit_id,)
            ).fetchone()
        return self._case_row(row) if row else None

    def list_cases(self) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM audit_cases ORDER BY created_at, audit_id"
            ).fetchall()
        return [self._case_row(row) for row in rows]

    def set_case_status(
        self,
        audit_id: str,
        status: AuditStatus | str,
        *,
        payload: dict[str, Any] | None = None,
    ) -> None:
        status_value = status.value if isinstance(status, AuditStatus) else str(status)
        with self.connect() as connection:
            changed = connection.execute(
                """UPDATE audit_cases SET status = ?, updated_at = ?
                   WHERE audit_id = ? AND final_json IS NULL""",
                (status_value, utc_now(), audit_id),
            ).rowcount
            if changed != 1:
                row = connection.execute(
                    "SELECT final_json FROM audit_cases WHERE audit_id = ?", (audit_id,)
                ).fetchone()
                if row is None:
                    raise KeyError(f"unknown audit id: {audit_id}")
                if row["final_json"] is not None:
                    return
                raise RuntimeError(f"failed to update audit status: {audit_id}")
            self._append_event(
                connection,
                audit_id,
                "status_changed",
                {"status": status_value, **(payload or {})},
            )

    def set_pi_session(self, audit_id: str, session_path: str) -> None:
        with self.connect() as connection:
            changed = connection.execute(
                "UPDATE audit_cases SET pi_session_path = ?, updated_at = ? WHERE audit_id = ?",
                (session_path, utc_now(), audit_id),
            ).rowcount
            if changed != 1:
                raise KeyError(f"unknown audit id: {audit_id}")

    def set_final(self, audit_id: str, result: dict[str, Any], status: AuditStatus | str) -> None:
        from .report import compile_report

        case = self.get_case(audit_id)
        if case is None:
            raise KeyError(audit_id)
        result = compile_report(case, result, self.list_experiments(audit_id))
        status_value = status.value if isinstance(status, AuditStatus) else str(status)
        with self.connect() as connection:
            changed = connection.execute(
                """UPDATE audit_cases
                   SET final_json = ?, status = ?, updated_at = ? WHERE audit_id = ?""",
                (canonical_json(result), status_value, utc_now(), audit_id),
            ).rowcount
            if changed != 1:
                raise KeyError(f"unknown audit id: {audit_id}")
            self._append_event(connection, audit_id, "audit_finished", {"status": status_value})

    def update_usage(self, audit_id: str, delta: dict[str, int | float]) -> Usage:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT usage_json FROM audit_cases WHERE audit_id = ?", (audit_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown audit id: {audit_id}")
            usage = Usage.from_dict(json.loads(row["usage_json"]))
            for name, amount in delta.items():
                if name not in Usage.__dataclass_fields__:
                    raise ValueError(f"unknown usage field: {name}")
                if amount < 0:
                    raise ValueError("usage deltas must be non-negative")
                setattr(usage, name, getattr(usage, name) + amount)
            connection.execute(
                "UPDATE audit_cases SET usage_json = ?, updated_at = ? WHERE audit_id = ?",
                (canonical_json(usage.to_dict()), utc_now(), audit_id),
            )
            self._append_event(connection, audit_id, "usage_updated", {"delta": delta, "usage": usage.to_dict()})
            return usage

    def replace_hypotheses(self, audit_id: str, hypotheses: list[dict[str, Any]]) -> list[str]:
        now = utc_now()
        identifiers: list[str] = []
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("UPDATE hypotheses SET active = 0 WHERE audit_id = ?", (audit_id,))
            for item in hypotheses:
                hypothesis_id = str(item.get("hypothesis_id") or stable_id("hyp", audit_id, item))
                latest = connection.execute(
                    "SELECT MAX(revision) AS revision FROM hypotheses WHERE audit_id = ? AND hypothesis_id = ?",
                    (audit_id, hypothesis_id),
                ).fetchone()
                latest_revision = int(latest["revision"] or 0)
                revision = latest_revision + 1 if latest_revision else int(item.get("revision") or 1)
                payload = {**item, "hypothesis_id": hypothesis_id, "revision": revision}
                connection.execute(
                    """INSERT INTO hypotheses(
                           hypothesis_id, audit_id, revision, active, payload_json, created_at
                       ) VALUES (?, ?, ?, 1, ?, ?)""",
                    (hypothesis_id, audit_id, revision, canonical_json(payload), now),
                )
                identifiers.append(hypothesis_id)
            self._append_event(connection, audit_id, "hypotheses_replaced", {"hypothesis_ids": identifiers})
        return identifiers

    def active_hypotheses(self, audit_id: str) -> list[dict[str, Any]]:
        values = self.list_hypotheses(audit_id, active_only=True)
        for value in values:
            value.pop("active", None)
            value.pop("created_at", None)
        return values

    def list_hypotheses(
        self,
        audit_id: str,
        *,
        active_only: bool = False,
    ) -> list[dict[str, Any]]:
        where_active = " AND active = 1" if active_only else ""
        with self.connect() as connection:
            rows = connection.execute(
                f"""SELECT hypothesis_id, revision, active, payload_json, created_at
                    FROM hypotheses
                    WHERE audit_id = ?{where_active}
                    ORDER BY hypothesis_id, revision""",
                (audit_id,),
            ).fetchall()
        values: list[dict[str, Any]] = []
        for row in rows:
            payload = json.loads(row["payload_json"])
            payload.update(
                active=bool(row["active"]),
                created_at=str(row["created_at"]),
            )
            values.append(payload)
        return values

    def submit_experiments(self, specs: list[ExperimentSpec]) -> list[str]:
        if not specs:
            raise ValueError("at least one experiment is required")
        audit_ids = {spec.audit_id for spec in specs}
        if len(audit_ids) != 1:
            raise ValueError("a batch cannot span audit cases")
        now = utc_now()
        experiment_ids: list[str] = []
        with self.connect() as connection:
            for spec in specs:
                payload = spec.to_dict()
                experiment_id = stable_id("exp", payload)
                connection.execute(
                    """INSERT OR IGNORE INTO experiments(
                           experiment_id, audit_id, matched_group_id, arm, spec_json,
                           status, created_at, updated_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        experiment_id,
                        spec.audit_id,
                        spec.matched_group_id,
                        spec.arm,
                        canonical_json(payload),
                        ExperimentStatus.QUEUED.value,
                        now,
                        now,
                    ),
                )
                experiment_ids.append(experiment_id)
            self._append_event(connection, specs[0].audit_id, "experiments_submitted", {"experiment_ids": experiment_ids})
        return experiment_ids

    def list_experiments(self, audit_id: str) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM experiments WHERE audit_id = ? ORDER BY created_at, experiment_id",
                (audit_id,),
            ).fetchall()
        return [self._experiment_row(row) for row in rows]

    def get_experiments(self, experiment_ids: list[str]) -> list[dict[str, Any]]:
        if not experiment_ids:
            return []
        placeholders = ",".join("?" for _ in experiment_ids)
        with self.connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM experiments WHERE experiment_id IN ({placeholders})",
                tuple(experiment_ids),
            ).fetchall()
        by_id = {str(row["experiment_id"]): self._experiment_row(row) for row in rows}
        return [by_id[item] for item in experiment_ids if item in by_id]

    def claim_next_experiment(self, worker_id: str, lease_seconds: float) -> dict[str, Any] | None:
        if not worker_id:
            raise ValueError("worker_id is required")
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        now = datetime.now(timezone.utc)
        lease_until = (now + timedelta(seconds=lease_seconds)).isoformat()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """SELECT * FROM experiments
                   WHERE status = ? OR (
                       status IN (?, ?, ?) AND lease_until IS NOT NULL AND lease_until < ?
                   )
                   ORDER BY created_at, experiment_id LIMIT 1""",
                (
                    ExperimentStatus.QUEUED.value,
                    ExperimentStatus.PREPARING.value,
                    ExperimentStatus.RUNNING.value,
                    ExperimentStatus.VERIFYING.value,
                    now.isoformat(),
                ),
            ).fetchone()
            if row is None:
                return None
            experiment_id = str(row["experiment_id"])
            changed = connection.execute(
                """UPDATE experiments SET status = ?, worker_id = ?, lease_until = ?, updated_at = ?
                   WHERE experiment_id = ?""",
                (
                    ExperimentStatus.PREPARING.value,
                    worker_id,
                    lease_until,
                    now.isoformat(),
                    experiment_id,
                ),
            ).rowcount
            if changed != 1:
                return None
            claimed = dict(row)
            claimed.update(
                status=ExperimentStatus.PREPARING.value,
                worker_id=worker_id,
                lease_until=lease_until,
                updated_at=now.isoformat(),
            )
            self._append_event(
                connection,
                str(row["audit_id"]),
                "experiment_claimed",
                {"experiment_id": experiment_id, "worker_id": worker_id},
            )
        return self._experiment_row(claimed)

    def claim_experiment(
        self,
        experiment_id: str,
        worker_id: str,
        lease_seconds: float,
    ) -> dict[str, Any] | None:
        if not worker_id or lease_seconds <= 0:
            raise ValueError("worker_id and a positive lease are required")
        now = datetime.now(timezone.utc)
        lease_until = (now + timedelta(seconds=lease_seconds)).isoformat()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM experiments WHERE experiment_id = ?", (experiment_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown experiment id: {experiment_id}")
            claimable = row["status"] == ExperimentStatus.QUEUED.value or (
                row["status"]
                in {
                    ExperimentStatus.PREPARING.value,
                    ExperimentStatus.RUNNING.value,
                    ExperimentStatus.VERIFYING.value,
                }
                and row["lease_until"] is not None
                and str(row["lease_until"]) < now.isoformat()
            )
            if not claimable:
                return None
            connection.execute(
                """UPDATE experiments SET status = ?, worker_id = ?, lease_until = ?, updated_at = ?
                   WHERE experiment_id = ?""",
                (
                    ExperimentStatus.PREPARING.value,
                    worker_id,
                    lease_until,
                    now.isoformat(),
                    experiment_id,
                ),
            )
            claimed = dict(row)
            claimed.update(
                status=ExperimentStatus.PREPARING.value,
                worker_id=worker_id,
                lease_until=lease_until,
                updated_at=now.isoformat(),
            )
            self._append_event(
                connection,
                str(row["audit_id"]),
                "experiment_claimed",
                {"experiment_id": experiment_id, "worker_id": worker_id},
            )
        return self._experiment_row(claimed)

    def update_experiment(
        self,
        experiment_id: str,
        status: ExperimentStatus | str,
        *,
        worker_id: str | None = None,
        lease_seconds: float | None = None,
        result: dict[str, Any] | None = None,
    ) -> None:
        status_value = status.value if isinstance(status, ExperimentStatus) else str(status)
        now = datetime.now(timezone.utc)
        lease_until = (
            (now + timedelta(seconds=lease_seconds)).isoformat()
            if lease_seconds is not None
            else None
        )
        with self.connect() as connection:
            row = connection.execute(
                "SELECT audit_id, worker_id FROM experiments WHERE experiment_id = ?",
                (experiment_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown experiment id: {experiment_id}")
            if worker_id is not None and row["worker_id"] not in {None, worker_id}:
                raise RuntimeError(f"experiment {experiment_id} is leased by another worker")
            connection.execute(
                """UPDATE experiments
                   SET status = ?, worker_id = COALESCE(?, worker_id), lease_until = ?,
                       result_json = COALESCE(?, result_json), updated_at = ?
                   WHERE experiment_id = ?""",
                (
                    status_value,
                    worker_id,
                    lease_until,
                    canonical_json(result) if result is not None else None,
                    now.isoformat(),
                    experiment_id,
                ),
            )
            self._append_event(
                connection,
                str(row["audit_id"]),
                "experiment_status_changed",
                {"experiment_id": experiment_id, "status": status_value},
            )

    def list_events(self, audit_id: str, after_seq: int = 0) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT * FROM audit_events
                   WHERE audit_id = ? AND event_seq > ? ORDER BY event_seq""",
                (audit_id, after_seq),
            ).fetchall()
        values = []
        for row in rows:
            value = dict(row)
            value["payload"] = json.loads(value.pop("payload_json"))
            values.append(value)
        return values

    def append_event(self, audit_id: str, event_type: str, payload: dict[str, Any]) -> int:
        with self.connect() as connection:
            return self._append_event(connection, audit_id, event_type, payload)

    @staticmethod
    def _append_event(
        connection: sqlite3.Connection,
        audit_id: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> int:
        cursor = connection.execute(
            "INSERT INTO audit_events(audit_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
            (audit_id, event_type, canonical_json(payload), utc_now()),
        )
        return int(cursor.lastrowid)

    @staticmethod
    def _case_row(row: sqlite3.Row) -> dict[str, Any]:
        value = dict(row)
        for name in ("source_json", "normalized_json", "budget_json", "usage_json", "final_json"):
            value[name.removesuffix("_json")] = json.loads(value.pop(name)) if value[name] else None
        value["usage"] = Usage.from_dict(value["usage"]).to_dict()
        return value

    @staticmethod
    def _experiment_row(row: sqlite3.Row) -> dict[str, Any]:
        value = dict(row)
        value["spec"] = json.loads(value.pop("spec_json"))
        value["result"] = json.loads(value.pop("result_json")) if value["result_json"] else None
        return value
