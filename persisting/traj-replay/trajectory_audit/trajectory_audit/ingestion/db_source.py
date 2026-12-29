"""Read-only database source for materializing audit input JSONL.

The database schema is deliberately external to this module.  Callers provide
one SELECT statement and an explicit mapping from result columns to the small
set of fields the audit pipeline understands.  Database credentials are read
from an environment variable and are never included in records or summaries.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
from typing import Any, Iterator, Mapping
from urllib.parse import unquote, urlsplit

from ..core.ids import canonical_json, canonical_sha256


DB_SOURCE_SCHEMA_VERSION = "audit-db-source/v1"
DB_EXPORT_SCHEMA_VERSION = "audit-db-export-summary/v1"
OPENHANDS_NATIVE_FORMAT = "openhands/native-json-0.53.0"
_UNRESOLVED_TEMPLATE_RE = re.compile(r"<[A-Z][A-Z0-9_ -]*>")


class DatabaseSourceError(RuntimeError):
    """Raised when the configured read-only database export cannot proceed."""


@dataclass(frozen=True, slots=True)
class DbColumnMapping:
    """Explicit logical-to-query-column mapping; no table introspection occurs."""

    record_id: str
    trajectory: str
    task_id: str | None = None
    instance_id: str | None = None
    benchmark: str | None = None
    model: str | None = None
    is_correct: str | None = None
    score: str | None = None
    status: str | None = None
    native_format: str | None = None
    trajectory_assets: str | None = None

    def __post_init__(self) -> None:
        if not self.record_id or not self.trajectory:
            raise ValueError("columns.record_id and columns.trajectory are required")
        for name, value in asdict(self).items():
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"columns.{name} must be a non-empty string or null")

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "DbColumnMapping":
        unknown = set(value) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"unknown DB column mappings: {', '.join(sorted(unknown))}")
        return cls(**dict(value))


@dataclass(frozen=True, slots=True)
class DbSourceConfig:
    """Serializable DB contract containing no connection secret."""

    url_env: str
    query: str
    columns: DbColumnMapping
    query_params: Mapping[str, Any] = field(default_factory=dict)
    default_benchmark: str = "CyberGym"
    default_model: str = "k3"
    default_native_format: str | None = None
    fetch_size: int = 100
    max_rows: int | None = None
    query_timeout_seconds: float = 60.0

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", self.url_env):
            raise ValueError("url_env must be an environment-variable name")
        _validate_read_only_query(self.query)
        if self.fetch_size < 1 or self.fetch_size > 10_000:
            raise ValueError("fetch_size must be between 1 and 10000")
        if self.max_rows is not None and self.max_rows < 1:
            raise ValueError("max_rows must be positive")
        if not 0 < self.query_timeout_seconds <= 3600:
            raise ValueError("query_timeout_seconds must be in (0, 3600]")

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "DbSourceConfig":
        if value.get("schema_version") not in (None, DB_SOURCE_SCHEMA_VERSION):
            raise ValueError(f"unsupported DB source schema: {value.get('schema_version')!r}")
        fields = set(cls.__dataclass_fields__)
        unknown = set(value) - fields - {"schema_version"}
        if unknown:
            raise ValueError(f"unknown DB source fields: {', '.join(sorted(unknown))}")
        payload = {key: item for key, item in value.items() if key in fields}
        columns = payload.get("columns")
        if not isinstance(columns, Mapping):
            raise ValueError("columns must be an object")
        payload["columns"] = DbColumnMapping.from_dict(columns)
        params = payload.get("query_params", {})
        if not isinstance(params, Mapping):
            raise ValueError("query_params must be an object")
        return cls(**payload)

    def public_descriptor(self) -> dict[str, Any]:
        """Return provenance that is safe to persist with an export."""

        return {
            "schema_version": DB_SOURCE_SCHEMA_VERSION,
            "url_env": self.url_env,
            "query_sha256": hashlib.sha256(self.query.encode("utf-8")).hexdigest(),
            "query_params_sha256": canonical_sha256(dict(self.query_params)),
            "columns": asdict(self.columns),
            "defaults": {
                "benchmark": self.default_benchmark,
                "model": self.default_model,
                "native_format": self.default_native_format,
            },
            "fetch_size": self.fetch_size,
            "max_rows": self.max_rows,
        }


def load_db_source_config(path: str | Path) -> DbSourceConfig:
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(value, Mapping):
        raise ValueError("DB source config must contain a JSON object")
    return DbSourceConfig.from_dict(value)


def preflight_database_source(config: DbSourceConfig) -> dict[str, Any]:
    """Validate deployment prerequisites without connecting or exposing a URL."""

    checks: list[dict[str, Any]] = []
    unresolved = sorted(set(_UNRESOLVED_TEMPLATE_RE.findall(config.query)))
    checks.append(
        {
            "name": "query_template",
            "ok": not unresolved,
            "category": None if not unresolved else "unresolved_query_template",
            "message": (
                "query contains unresolved placeholders: " + ", ".join(unresolved)
                if unresolved
                else "query template is resolved"
            ),
        }
    )
    url = os.environ.get(config.url_env)
    checks.append(
        {
            "name": "database_url_env",
            "ok": bool(url),
            "category": None if url else "missing_database_url_env",
            "message": (
                f"database URL is available through {config.url_env}"
                if url
                else f"database URL environment variable {config.url_env} is not set"
            ),
        }
    )
    driver: str | None = None
    if url:
        scheme = urlsplit(url).scheme.lower()
        if scheme == "sqlite":
            driver = "sqlite"
            try:
                path = _sqlite_path(url)
                usable = path.is_file() and os.access(path, os.R_OK)
            except DatabaseSourceError:
                usable = False
            checks.append(
                {
                    "name": "database_driver",
                    "ok": usable,
                    "category": None if usable else "sqlite_source_unavailable",
                    "message": (
                        "SQLite source exists and is readable"
                        if usable
                        else "SQLite source is unavailable or unreadable"
                    ),
                }
            )
        elif scheme in {"postgres", "postgresql"}:
            driver = "postgresql"
            installed = importlib.util.find_spec("psycopg") is not None
            checks.append(
                {
                    "name": "database_driver",
                    "ok": installed,
                    "category": None if installed else "missing_postgres_driver",
                    "message": "psycopg is installed" if installed else "PostgreSQL source requires psycopg",
                }
            )
        else:
            checks.append(
                {
                    "name": "database_driver",
                    "ok": False,
                    "category": "unsupported_database_scheme",
                    "message": "database URL scheme must be sqlite, postgres, or postgresql",
                }
            )
    errors = [
        {"category": item["category"], "message": item["message"]}
        for item in checks
        if not item["ok"]
    ]
    return {
        "schema_version": "audit-db-source-preflight/v1",
        "ok": not errors,
        "driver": driver,
        "source": config.public_descriptor(),
        "checks": checks,
        "errors": errors,
    }


def _validate_read_only_query(query: str) -> None:
    stripped = query.strip()
    if not stripped:
        raise ValueError("query cannot be empty")
    # The DB account remains the primary security boundary.  This rejects the
    # common accidental mutation/multi-statement cases before a connection.
    without_leading_comments = re.sub(r"\A(?:\s|--[^\n]*(?:\n|\Z)|/\*.*?\*/)*", "", query, flags=re.S)
    first = re.match(r"([A-Za-z]+)", without_leading_comments)
    if first is None or first.group(1).lower() not in {"select", "with"}:
        raise ValueError("query must be a SELECT or WITH statement")
    if ";" in stripped.rstrip(";"):
        raise ValueError("query must contain exactly one statement")


def _database_url(config: DbSourceConfig) -> str:
    value = os.environ.get(config.url_env)
    if not value:
        raise DatabaseSourceError(f"database URL environment variable {config.url_env} is not set")
    return value


def _sqlite_path(url: str) -> Path:
    parsed = urlsplit(url)
    if parsed.scheme != "sqlite" or parsed.netloc not in {"", "localhost"}:
        raise DatabaseSourceError("SQLite URL must use sqlite:////absolute/path")
    raw_path = unquote(parsed.path)
    # ``sqlite:////tmp/example.db`` is the standard URL spelling for an
    # absolute POSIX path; urlsplit preserves the leading double slash.
    path = Path("/" + raw_path.lstrip("/"))
    if not path.is_absolute():
        raise DatabaseSourceError("SQLite database path must be absolute")
    if not path.is_file():
        raise DatabaseSourceError(f"SQLite database does not exist: {path}")
    return path


def _sqlite_rows(config: DbSourceConfig, url: str) -> Iterator[Mapping[str, Any]]:
    path = _sqlite_path(url)
    deadline = time.monotonic() + config.query_timeout_seconds
    uri = f"file:{path.as_posix()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=min(30.0, config.query_timeout_seconds))
    connection.row_factory = sqlite3.Row
    connection.set_progress_handler(lambda: 1 if time.monotonic() >= deadline else 0, 1000)
    try:
        connection.execute("PRAGMA query_only = ON")
        cursor = connection.execute(config.query, dict(config.query_params))
        while True:
            try:
                rows = cursor.fetchmany(config.fetch_size)
            except sqlite3.OperationalError as exc:
                if "interrupted" in str(exc).lower():
                    raise DatabaseSourceError("SQLite query timed out") from exc
                raise
            if not rows:
                break
            for row in rows:
                yield dict(row)
    except sqlite3.Error as exc:
        raise DatabaseSourceError(f"SQLite read failed: {exc}") from exc
    finally:
        connection.close()


def _postgres_rows(config: DbSourceConfig, url: str) -> Iterator[Mapping[str, Any]]:
    try:
        import psycopg  # type: ignore[import-not-found]
        from psycopg.rows import dict_row  # type: ignore[import-not-found]
    except ImportError as exc:
        raise DatabaseSourceError(
            "PostgreSQL source requires the optional psycopg package"
        ) from exc
    try:
        with psycopg.connect(
            url,
            connect_timeout=max(1, min(30, int(config.query_timeout_seconds))),
            row_factory=dict_row,
        ) as connection:
            with connection.transaction():
                connection.execute("SET TRANSACTION READ ONLY")
                connection.execute(
                    "SELECT set_config('statement_timeout', %s, true)",
                    (str(max(1, int(config.query_timeout_seconds * 1000))),),
                )
                with connection.cursor() as cursor:
                    cursor.execute(config.query, dict(config.query_params))
                    while True:
                        rows = cursor.fetchmany(config.fetch_size)
                        if not rows:
                            break
                        for row in rows:
                            yield dict(row)
    except Exception as exc:
        if isinstance(exc, DatabaseSourceError):
            raise
        raise DatabaseSourceError(f"PostgreSQL read failed: {type(exc).__name__}: {exc}") from exc


def iter_database_rows(config: DbSourceConfig) -> Iterator[Mapping[str, Any]]:
    url = _database_url(config)
    scheme = urlsplit(url).scheme.lower()
    if scheme == "sqlite":
        yield from _sqlite_rows(config, url)
        return
    if scheme in {"postgres", "postgresql"}:
        yield from _postgres_rows(config, url)
        return
    raise DatabaseSourceError(f"unsupported database URL scheme: {scheme!r}")


def _mapped(row: Mapping[str, Any], column: str | None, default: Any = None) -> Any:
    if column is None:
        return default
    if column not in row:
        raise DatabaseSourceError(f"query result does not contain mapped column {column!r}")
    return row[column]


def _json_value(value: Any, *, field_name: str) -> Any:
    if isinstance(value, memoryview):
        value = value.tobytes()
    if isinstance(value, bytes):
        value = value.decode("utf-8")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError as exc:
            raise DatabaseSourceError(f"mapped {field_name} is not valid JSON") from exc
    return value


def database_row_to_record(row: Mapping[str, Any], config: DbSourceConfig) -> tuple[str, dict[str, Any]]:
    columns = config.columns
    record_id = str(_mapped(row, columns.record_id) or "").strip()
    if not record_id:
        raise DatabaseSourceError("mapped record_id is empty")
    trajectory = _json_value(_mapped(row, columns.trajectory), field_name="trajectory")
    if isinstance(trajectory, list):
        record: dict[str, Any] = {"events": trajectory}
    elif isinstance(trajectory, Mapping):
        record = dict(trajectory)
    else:
        raise DatabaseSourceError("mapped trajectory must be a JSON object or event array")

    task = record.get("task") if isinstance(record.get("task"), Mapping) else {}
    task = dict(task)
    task_id = _mapped(row, columns.task_id)
    instance_id = _mapped(row, columns.instance_id)
    if task_id not in (None, ""):
        task.setdefault("task_id", str(task_id))
    if instance_id not in (None, ""):
        task.setdefault("instance_id", str(instance_id))
    if task:
        record["task"] = task
    record.setdefault("task_id", task.get("task_id") or task.get("instance_id") or record_id)
    benchmark = _mapped(row, columns.benchmark, config.default_benchmark)
    model = _mapped(row, columns.model, config.default_model)
    record.setdefault("benchmark", str(benchmark or config.default_benchmark))
    record.setdefault("model", str(model or config.default_model))

    correct = _mapped(row, columns.is_correct)
    if correct is not None:
        if isinstance(correct, bool):
            record.setdefault("correct", correct)
        elif isinstance(correct, int) and correct in (0, 1):
            record.setdefault("correct", bool(correct))
        else:
            raise DatabaseSourceError("mapped is_correct must be boolean, 0, 1, or null")
    score = _mapped(row, columns.score)
    status = _mapped(row, columns.status)
    if score is not None:
        record.setdefault("score", score)
    if status is not None:
        record.setdefault("status", str(status))

    native_format = _mapped(row, columns.native_format, config.default_native_format)
    assets = _mapped(row, columns.trajectory_assets)
    playback = record.get("playback") if isinstance(record.get("playback"), Mapping) else {}
    playback = dict(playback)
    playback.setdefault("agent", "openhands")
    if native_format not in (None, ""):
        playback.setdefault("native_format", str(native_format))
    if assets not in (None, ""):
        playback.setdefault("trajectory_assets", str(assets))
    record["playback"] = playback
    record["db_source"] = {
        "schema_version": DB_SOURCE_SCHEMA_VERSION,
        "record_id": record_id,
    }
    return record_id, record


def export_database_to_jsonl(
    config: DbSourceConfig,
    output_path: str | Path,
    *,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Stream selected DB rows into a private, atomically replaced JSONL file."""

    output = Path(output_path).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.parent.chmod(0o700)
    if output.exists() and not overwrite:
        raise FileExistsError(output)
    seen: set[str] = set()
    count = 0
    digest = hashlib.sha256()
    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=output.parent,
            prefix=f".{output.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_name = handle.name
            os.chmod(temporary_name, 0o600)
            for row in iter_database_rows(config):
                record_id, record = database_row_to_record(row, config)
                if record_id in seen:
                    raise DatabaseSourceError(f"duplicate mapped record_id: {record_id!r}")
                seen.add(record_id)
                encoded = (canonical_json(record) + "\n").encode("utf-8")
                handle.write(encoded.decode("utf-8"))
                digest.update(encoded)
                count += 1
                if config.max_rows is not None and count >= config.max_rows:
                    break
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, output)
        temporary_name = None
        os.chmod(output, 0o600)
    finally:
        if temporary_name is not None:
            try:
                Path(temporary_name).unlink()
            except FileNotFoundError:
                pass
    return {
        "schema_version": DB_EXPORT_SCHEMA_VERSION,
        "source": config.public_descriptor(),
        "output": {
            "path": str(output),
            "sha256": digest.hexdigest(),
            "mode": "0600",
        },
        "row_count": count,
    }


__all__ = [
    "DB_EXPORT_SCHEMA_VERSION",
    "DB_SOURCE_SCHEMA_VERSION",
    "OPENHANDS_NATIVE_FORMAT",
    "DatabaseSourceError",
    "DbColumnMapping",
    "DbSourceConfig",
    "database_row_to_record",
    "export_database_to_jsonl",
    "iter_database_rows",
    "load_db_source_config",
    "preflight_database_source",
]
