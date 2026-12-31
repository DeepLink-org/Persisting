from __future__ import annotations

from contextlib import contextmanager
import queue
import threading
from typing import Any, Iterator, List, Optional, Sequence, Tuple

import pyarrow as pa
import pymysql
import pymysql.cursors
from loguru import logger

from dldb.olap.config import OlapConnectionConfig
from dldb.olap.dialects import DORIS_DIALECT, EngineDialect


def quote_ident(name: str) -> str:
    if not name or "`" in name or "\x00" in name:
        raise ValueError(f"Invalid SQL identifier: {name!r}")
    return f"`{name}`"


class OlapClient:
    """Thread-safe dual-channel client: PyMySQL pool + pooled Arrow Flight SQL readers."""

    def __init__(
        self,
        config: OlapConnectionConfig,
        *,
        dialect: EngineDialect = DORIS_DIALECT,
        pool_size: int = 24,
        auto_create_db: bool = True,
        lazy: bool = False,
    ) -> None:
        self.config = config
        self.dialect = dialect
        self._pool_size = max(1, int(pool_size))
        self._auto_create_db = auto_create_db
        self._pool: "queue.LifoQueue[pymysql.connections.Connection]" = queue.LifoQueue(
            maxsize=self._pool_size
        )
        self._flight_pool: "queue.LifoQueue[Any]" = queue.LifoQueue(
            maxsize=self._pool_size
        )
        self._lock = threading.Lock()
        self._db_initialized = False
        self._closed = False
        self._flight_disabled = False

        if not lazy:
            self.ensure_database()

    def _new_mysql_conn(self, *, use_db: bool = True) -> pymysql.connections.Connection:
        kwargs: dict[str, Any] = {
            "host": self.config.host,
            "port": self.config.query_port,
            "user": self.config.user,
            "password": self.config.password,
            "charset": "utf8mb4",
            "autocommit": True,
            "connect_timeout": int(self.config.connect_timeout_s),
            "read_timeout": int(self.config.read_timeout_s),
            "write_timeout": int(self.config.read_timeout_s),
            "max_allowed_packet": 134217728,
        }
        if use_db:
            kwargs["database"] = self.config.database
        return pymysql.connect(**kwargs)

    def ensure_database(self) -> None:
        if self._db_initialized:
            return
        with self._lock:
            if self._db_initialized:
                return
            if self._auto_create_db:
                conn = self._new_mysql_conn(use_db=False)
                try:
                    with conn.cursor() as cur:
                        cur.execute(
                            f"CREATE DATABASE IF NOT EXISTS {quote_ident(self.config.database)}"
                        )
                finally:
                    conn.close()
            self._db_initialized = True

    @contextmanager
    def connection(self) -> Iterator[pymysql.connections.Connection]:
        self.ensure_database()
        conn: Optional[pymysql.connections.Connection] = None
        try:
            conn = self._pool.get_nowait()
            conn.ping()
        except queue.Empty:
            conn = self._new_mysql_conn(use_db=True)
        except Exception:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            conn = self._new_mysql_conn(use_db=True)

        discard = False
        try:
            yield conn
        except Exception:
            discard = True
            raise
        finally:
            if discard or self._closed:
                try:
                    conn.close()
                except Exception:
                    pass
            else:
                try:
                    self._pool.put_nowait(conn)
                except queue.Full:
                    conn.close()

    def execute(self, sql: str, params: Optional[Sequence[Any]] = None) -> int:
        with self.connection() as conn:
            with conn.cursor() as cur:
                return cur.execute(sql, params)

    def executemany(self, sql: str, params_seq: Sequence[Sequence[Any]]) -> int:
        with self.connection() as conn:
            with conn.cursor() as cur:
                return cur.executemany(sql, params_seq)

    def query_dicts(self, sql: str, params: Optional[Sequence[Any]] = None) -> List[dict]:
        with self.connection() as conn:
            with conn.cursor(pymysql.cursors.DictCursor) as cur:
                cur.execute(sql, params)
                return list(cur.fetchall())

    def query_tuples(
        self, sql: str, params: Optional[Sequence[Any]] = None
    ) -> Tuple[List[tuple], List[str]]:
        with self.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                rows = list(cur.fetchall())
                cols = [desc[0] for desc in (cur.description or [])]
                return rows, cols

    def _new_flight_conn(self) -> Any:
        import adbc_driver_flightsql.dbapi as flight_sql

        uri = f"grpc://{self.config.host}:{self.config.flight_port}"
        conn = flight_sql.connect(
            uri,
            db_kwargs={
                "username": self.config.user,
                "password": self.config.password,
            },
            autocommit=True,
        )
        with conn.cursor() as cur:
            cur.execute(f"USE {quote_ident(self.config.database)}")
        return conn

    def query_arrow(self, sql: str) -> Optional[pa.Table]:
        if not self.config.enable_flight_sql or not self.config.flight_port or self._flight_disabled:
            return None
        self.ensure_database()
        conn = None
        try:
            conn = self._flight_pool.get_nowait()
        except queue.Empty:
            try:
                conn = self._new_flight_conn()
            except Exception as exc:
                logger.debug("Arrow Flight SQL unavailable, falling back to PyMySQL: {}", exc)
                self._flight_disabled = True
                return None

        discard = False
        try:
            with conn.cursor() as cur:
                cur.execute(sql)
                return cur.fetch_arrow_table()
        except Exception as exc:
            discard = True
            logger.debug("Flight SQL query fallback to PyMySQL on error: {}", exc)
            return None
        finally:
            if conn is not None:
                if discard or self._closed:
                    try:
                        conn.close()
                    except Exception:
                        pass
                else:
                    try:
                        self._flight_pool.put_nowait(conn)
                    except queue.Full:
                        try:
                            conn.close()
                        except Exception:
                            pass

    def drop_database_for_test(self) -> None:
        conn = self._new_mysql_conn(use_db=False)
        try:
            with conn.cursor() as cur:
                cur.execute(f"DROP DATABASE IF EXISTS {quote_ident(self.config.database)} FORCE")
        finally:
            conn.close()

    def close(self) -> None:
        self._closed = True
        for pool in (self._pool, self._flight_pool):
            while True:
                try:
                    c = pool.get_nowait()
                    c.close()
                except queue.Empty:
                    break
                except Exception:
                    pass
