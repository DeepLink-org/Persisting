from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace
from typing import Optional
from urllib.parse import parse_qs, unquote, urlparse


STARROCKS_SCHEMES = {"starrocks", "starrocks+mysql"}
DEFAULT_QUERY_PORT = 9030
DEFAULT_HTTP_PORT = 8030
DEFAULT_CN_HTTP_PORT = 8040
DEFAULT_FLIGHT_PORT = None
DEFAULT_BE_FLIGHT_PORT = 9419
DEFAULT_PARTIAL_SEMI_JOIN_MAX_ROWS = 500
DEFAULT_GROUP_COMMIT_MAX_BYTES = 8 * 1024 * 1024


def is_starrocks_uri(uri: str) -> bool:
    if not isinstance(uri, str) or "://" not in uri:
        return False
    scheme = uri.split("://", 1)[0].lower()
    return scheme in STARROCKS_SCHEMES


def derive_database_name(legacy_uri: str, prefix: str = "dldb") -> str:
    """Derive a valid, deterministic StarRocks database identifier from any legacy path or S3 URI."""
    cleaned = legacy_uri.strip().rstrip("/")
    if "://" in cleaned:
        parsed = urlparse(cleaned)
        tail = parsed.path.strip("/") or parsed.netloc
    else:
        tail = cleaned
    leaf = tail.split("/")[-1] if tail else "default"
    slug = re.sub(r"[^a-zA-Z0-9_]+", "_", leaf).strip("_").lower()
    if not slug:
        slug = "db"
    slug = slug[:32]
    digest = hashlib.blake2b(cleaned.encode("utf-8"), digest_size=4).hexdigest()
    return f"{prefix}_{slug}_{digest}"


@dataclass(frozen=True)
class StarRocksConnectionConfig:
    host: str
    query_port: int = DEFAULT_QUERY_PORT
    http_port: int = DEFAULT_HTTP_PORT
    cn_http_port: Optional[int] = None
    flight_port: Optional[int] = DEFAULT_FLIGHT_PORT
    be_flight_port: int = DEFAULT_BE_FLIGHT_PORT
    user: str = "root"
    password: str = ""
    database: str = "dldb_default"
    connect_timeout_s: float = 10.0
    read_timeout_s: float = 300.0
    group_commit_mode: str = "off_mode"
    group_commit_max_bytes: int = DEFAULT_GROUP_COMMIT_MAX_BYTES
    stream_load_format: str = "json"
    partial_semi_join_max_rows: int = DEFAULT_PARTIAL_SEMI_JOIN_MAX_ROWS
    enable_flight_sql: bool = False
    pin_db: bool = False

    @property
    def use_stream_load(self) -> bool:
        return self.cn_http_port is not None and int(self.cn_http_port) > 0

    @classmethod
    def from_uri(cls, uri: str, *, fallback_db_source: Optional[str] = None) -> "StarRocksConnectionConfig":
        if not is_starrocks_uri(uri):
            raise ValueError(f"Expected starrocks:// URI, got {uri!r}")
        parsed = urlparse(uri)
        if not parsed.hostname:
            raise ValueError(f"Missing host in StarRocks URI: {uri!r}")

        user = unquote(parsed.username) if parsed.username is not None else "root"
        password = unquote(parsed.password) if parsed.password is not None else ""
        query_port = int(parsed.port) if parsed.port else DEFAULT_QUERY_PORT

        qs = parse_qs(parsed.query, keep_blank_values=True)

        def _q_int(name: str, default: Optional[int]) -> Optional[int]:
            vals = qs.get(name)
            if not vals or vals[-1] == "":
                return default
            val = int(vals[-1])
            return None if val <= 0 else val

        def _q_bool(name: str, default: bool) -> bool:
            vals = qs.get(name)
            if not vals or vals[-1] == "":
                return default
            return vals[-1].strip().lower() in {"1", "true", "yes", "on"}

        def _q_str(name: str, default: str) -> str:
            vals = qs.get(name)
            if not vals or vals[-1] == "":
                return default
            return vals[-1]

        def _q_nonneg_int(name: str, default: int) -> int:
            vals = qs.get(name)
            if not vals or vals[-1] == "":
                return default
            return max(0, int(vals[-1]))

        http_port = _q_int("http_port", DEFAULT_HTTP_PORT) or DEFAULT_HTTP_PORT
        cn_http_port = _q_int("cn_http_port", None)
        flight_port = _q_int("flight_port", DEFAULT_FLIGHT_PORT)
        be_flight_port = _q_int("be_flight_port", DEFAULT_BE_FLIGHT_PORT) or DEFAULT_BE_FLIGHT_PORT
        enable_flight_sql = _q_bool("enable_flight_sql", False)
        pin_db = _q_bool("pin_db", False)
        group_commit_mode = _q_str("group_commit", "off_mode")
        group_commit_max_bytes = _q_nonneg_int(
            "group_commit_max_bytes", DEFAULT_GROUP_COMMIT_MAX_BYTES
        )
        stream_load_format = _q_str("stream_load_format", "json").strip().lower()
        if stream_load_format not in {"arrow", "json"}:
            raise ValueError(f"Unsupported stream_load_format: {stream_load_format!r}")
        partial_semi_join_max_rows = (
            _q_int("partial_semi_join_max_rows", DEFAULT_PARTIAL_SEMI_JOIN_MAX_ROWS)
            or DEFAULT_PARTIAL_SEMI_JOIN_MAX_ROWS
        )

        raw_db = parsed.path.strip("/")
        if raw_db:
            database = raw_db
        elif fallback_db_source:
            database = derive_database_name(fallback_db_source)
        else:
            database = "dldb_default"

        if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", database):
            raise ValueError(f"Invalid StarRocks database identifier: {database!r}")

        return cls(
            host=parsed.hostname,
            query_port=query_port,
            http_port=http_port,
            cn_http_port=cn_http_port,
            flight_port=flight_port,
            be_flight_port=be_flight_port,
            user=user,
            password=password,
            database=database,
            group_commit_mode=group_commit_mode,
            group_commit_max_bytes=group_commit_max_bytes,
            stream_load_format=stream_load_format,
            partial_semi_join_max_rows=partial_semi_join_max_rows,
            enable_flight_sql=enable_flight_sql,
            pin_db=pin_db,
        )

    @classmethod
    def from_env_override(cls, env_starrocks_uri: str, legacy_db_uri: str) -> "StarRocksConnectionConfig":
        base = cls.from_uri(env_starrocks_uri, fallback_db_source=legacy_db_uri)
        parsed = urlparse(env_starrocks_uri)
        explicit_db = parsed.path.strip("/")
        if explicit_db and base.pin_db:
            return base
        return replace(base, database=derive_database_name(legacy_db_uri))
