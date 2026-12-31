from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import time
from typing import Any, List, Optional, Tuple

import pandas as pd
import pyarrow as pa

from dldb.olap.catalog import OlapCatalog, OlapSchemaRecord
from dldb.olap.client import OlapClient, quote_ident
from dldb.olap.dialect import transpile_predicate
from dldb.olap.reader import (
    _projected_schema,
    _run_select_arrow,
    execute_count_rows,
)
from dldb.olap.dialects import dialect_of
from dldb.olap.schema import index_identifier_for_column
from dldb.instrumentation import run_debug_step
from dldb.table import (
    IndexCoverage,
    PartitionStatus,
    _coerce_table_statistics,
    _reject_fts_partition,
)

INTERNAL_INDEX_NAMES = {"idx___dldb_bucket"}


@dataclass(frozen=True)
class OlapIndexConfig:
    name: str
    index_type: str
    columns: List[str]


@dataclass(frozen=True)
class OlapCleanupStats:
    old_versions: int = 0
    bytes_removed: int = 0


def _wait_for_schema_change(
    client: OlapClient,
    table_name: str,
    *,
    timeout_s: float = 60.0,
) -> None:
    deadline = time.monotonic() + max(1.0, timeout_s)
    escaped_tbl = table_name.replace("'", "''")
    dialect = dialect_of(client)
    db_name = getattr(client.config, "database", "")
    from_sql = f" FROM {quote_ident(db_name)}" if dialect.show_alter_include_db and db_name else ""
    sql = (
        f"SHOW ALTER TABLE COLUMN{from_sql} WHERE TableName = '{escaped_tbl}' "
        f"ORDER BY CreateTime DESC LIMIT 1"
    )
    while time.monotonic() < deadline:
        rows = client.query_dicts(sql)
        if not rows:
            return
        state = str(rows[0].get("State", "")).upper()
        if state == "FINISHED":
            return
        if state == "CANCELLED":
            raise RuntimeError(
                f"Doris SCHEMA_CHANGE cancelled on {table_name}: {rows[0].get('Msg')}"
            )
        time.sleep(0.05)
    raise TimeoutError(f"Timed out waiting for Doris SCHEMA_CHANGE on {table_name}")


def list_user_indices(client: OlapClient, table_name: str) -> List[OlapIndexConfig]:
    rows = client.query_dicts(f"SHOW INDEX FROM {quote_ident(table_name)}")
    out: List[OlapIndexConfig] = []
    seen: set[str] = set()
    for row in rows:
        key_name = row.get("Key_name") or row.get("key_name") or ""
        col_name = row.get("Column_name") or row.get("column_name") or ""
        idx_type = row.get("Index_type") or row.get("index_type") or dialect_of(client).default_index_type
        if not key_name or key_name in INTERNAL_INDEX_NAMES or key_name in seen:
            continue
        if key_name.startswith("idx_ngram_"):
            continue
        seen.add(key_name)
        out.append(OlapIndexConfig(name=key_name, index_type=idx_type, columns=[col_name]))
    return out


def execute_create_scalar_index(
    *,
    client: OlapClient,
    rec: OlapSchemaRecord,
    column: str,
    partition: Any = None,
    index_type: str = "BTREE",
    wait_timeout: Optional[timedelta] = None,
) -> None:
    _ = (partition, index_type)
    if column not in rec.schema.names:
        raise ValueError(f"Column {column!r} not in schema of {rec.table_name!r}")

    idx_name = index_identifier_for_column(column)
    timeout_s = wait_timeout.total_seconds() if wait_timeout is not None else 60.0
    cached_cols: Optional[set[str]] = getattr(rec, "_indexed_cols_cache", None)
    if cached_cols is None:
        cached_cols = {
            (i.columns[0] if i.columns else "")
            for i in list_user_indices(client, rec.table_name)
        }
        setattr(rec, "_indexed_cols_cache", cached_cols)
    already_indexed = column in cached_cols

    def _step_compact():
        if already_indexed:
            return
        _wait_for_schema_change(client, rec.table_name, timeout_s=timeout_s)

    def _step_create():
        if already_indexed:
            return
        dialect = dialect_of(client)
        if_not_exists = "IF NOT EXISTS " if dialect.scalar_index_if_not_exists else ""
        client.execute(
            f"CREATE INDEX {if_not_exists}{quote_ident(idx_name)} "
            f"ON {quote_ident(rec.table_name)} ({quote_ident(column)}) "
            f"USING {dialect.scalar_index_using}"
        )
        _wait_for_schema_change(client, rec.table_name, timeout_s=timeout_s)
        cached_cols.add(column)

    run_debug_step("compact_files", _step_compact)
    run_debug_step("create_index", _step_create)


def execute_create_fts_index(
    *,
    client: OlapClient,
    rec: OlapSchemaRecord,
    column: str,
    partition: Any = None,
    wait: bool = True,
    **kwargs,
) -> None:
    dialect = dialect_of(client)
    if not dialect.fts_enabled:
        raise NotImplementedError(dialect.fts_unsupported_message)
    _reject_fts_partition(partition)
    if rec.partition_column:
        raise NotImplementedError(
            "FTS is only supported on non-partitioned (Simple) tables; "
            "VALUE/HASH partition FTS is not implemented yet"
        )
    if column not in rec.schema.names:
        raise ValueError(f"Column {column!r} not in schema of {rec.table_name!r}")

    idx_name = index_identifier_for_column(column)
    replace_idx = bool(kwargs.get("replace", False))
    existing_names = {i.name for i in list_user_indices(client, rec.table_name)}

    _wait_for_schema_change(client, rec.table_name)
    if idx_name in existing_names:
        if not replace_idx:
            return
        client.execute(f"DROP INDEX {quote_ident(idx_name)} ON {quote_ident(rec.table_name)}")
        _wait_for_schema_change(client, rec.table_name)

    client.execute(
        f"CREATE INDEX IF NOT EXISTS {quote_ident(idx_name)} "
        f"ON {quote_ident(rec.table_name)} ({quote_ident(column)}) "
        f'USING INVERTED PROPERTIES("parser" = "unicode", "support_phrase" = "true")'
    )
    if wait or True:
        _wait_for_schema_change(client, rec.table_name)


def execute_fts_search(
    *,
    client: OlapClient,
    rec: OlapSchemaRecord,
    query: str,
    where: Optional[str] = None,
    limit: Optional[int] = None,
    columns: Optional[List[str]] = None,
    partition: Any = None,
    checkout_latest: bool = False,
) -> pd.DataFrame:
    dialect = dialect_of(client)
    if not dialect.fts_enabled:
        raise NotImplementedError(dialect.fts_unsupported_message)
    _reject_fts_partition(partition)
    if rec.partition_column:
        raise NotImplementedError(
            "FTS is only supported on non-partitioned (Simple) tables; "
            "VALUE/HASH partition FTS is not implemented yet"
        )
    if not query or not query.strip():
        raise ValueError("fts_search query cannot be empty")

    # Locate FTS-indexed string columns (fallback to all string columns)
    rows = client.query_dicts(f"SHOW INDEX FROM {quote_ident(rec.table_name)}")
    fts_cols: List[str] = []
    for row in rows:
        comment = str(row.get("Comment") or "")
        col = row.get("Column_name") or ""
        if col and ("parser" in comment.lower() or row.get("Key_name", "").endswith("_idx")):
            if col in rec.schema.names and col not in fts_cols:
                fts_cols.append(col)
    if not fts_cols:
        fts_cols = [
            f.name
            for f in rec.schema
            if pa.types.is_string(f.type) or pa.types.is_large_string(f.type)
        ]

    escaped_q = query.replace("\\", "\\\\").replace("'", "''")
    match_terms = [f"{quote_ident(c)} MATCH_ANY '{escaped_q}'" for c in fts_cols]
    fts_pred = "(" + " OR ".join(match_terms) + ")"
    if where:
        where_doris = transpile_predicate(where)
        full_where = f"{fts_pred} AND ({where_doris})"
    else:
        full_where = fts_pred

    target_schema = _projected_schema(rec.schema, columns)
    select_cols = ", ".join(quote_ident(f.name) for f in target_schema)
    hint = dialect_of(client).strong_read_topn_hint if checkout_latest else ""
    limit_sql = f" LIMIT {int(limit)}" if limit is not None else ""
    sql = f"SELECT {hint}{select_cols} FROM {quote_ident(rec.table_name)} WHERE {full_where}{limit_sql}"
    return _run_select_arrow(client, sql, target_schema).to_pandas()


def execute_list_index_coverage(
    *,
    client: OlapClient,
    catalog: OlapCatalog,
    rec: OlapSchemaRecord,
    partition: Any = None,
    index_name: Optional[str] = None,
) -> List[IndexCoverage]:
    if rec.partition_column:
        assert partition is not None, "partition is required for partitioned table"

    indices = list_user_indices(client, rec.table_name)
    if index_name is not None:
        indices = [i for i in indices if i.name == index_name]
    if not indices:
        return []

    try:
        row_cnt = execute_count_rows(
            client=client, catalog=catalog, rec=rec, partition=partition
        )
    except ValueError:
        row_cnt = 0

    return [
        IndexCoverage(
            table_name=rec.table_name,
            partition=partition,
            index_name=idx.name,
            num_indexed_rows=row_cnt,
            num_unindexed_rows=0,
            fully_indexed=True,
        )
        for idx in indices
    ]


def query_table_visible_version(client: OlapClient, table_name: str) -> int:
    rows = client.query_dicts(f"SHOW PARTITIONS FROM {quote_ident(table_name)}")
    if not rows:
        return 1
    return max(int(r.get("VisibleVersion", 1) or 1) for r in rows)


def execute_partition_status(
    *,
    client: OlapClient,
    catalog: OlapCatalog,
    rec: OlapSchemaRecord,
    partition: Any,
) -> PartitionStatus:
    if rec.partition_type.upper() != "HASH":
        raise TypeError(
            f"partition_status is only supported for HASH tables, got {rec.partition_type!r}"
        )
    if partition is None:
        raise ValueError("partition is required for partition_status")

    b = int(partition)
    fresh = catalog.get(rec.table_name, refresh=True) or rec
    try:
        row_cnt = execute_count_rows(client=client, catalog=catalog, rec=fresh, partition=b)
        is_mat = (b in fresh.materialized_buckets) or (row_cnt > 0)
    except ValueError:
        row_cnt = 0
        is_mat = False

    if not is_mat:
        return PartitionStatus(
            table_name=rec.table_name,
            partition=b,
            partitions=rec.partitions,
            materialized=False,
            version=None,
            stats=None,
            coverage=[],
        )

    ver = query_table_visible_version(client, rec.table_name)
    cov = execute_list_index_coverage(
        client=client, catalog=catalog, rec=fresh, partition=b
    )
    stats = _coerce_table_statistics(
        {
            "total_bytes": 0,
            "num_rows": row_cnt,
            "num_indices": len(cov),
            "fragment_stats": {
                "num_fragments": 1,
                "num_small_fragments": 0,
                "lengths": {
                    "min": row_cnt,
                    "max": row_cnt,
                    "mean": float(row_cnt),
                    "p25": row_cnt,
                    "p50": row_cnt,
                    "p75": row_cnt,
                    "p99": row_cnt,
                },
            },
        }
    )
    return PartitionStatus(
        table_name=rec.table_name,
        partition=b,
        partitions=rec.partitions,
        materialized=True,
        version=ver,
        stats=stats,
        coverage=cov,
    )


def build_debug_snapshot(
    *,
    client: OlapClient,
    catalog: OlapCatalog,
    rec: OlapSchemaRecord,
    partition: Any = None,
) -> Tuple[Optional[int], Optional[dict]]:
    ver = query_table_visible_version(client, rec.table_name)
    try:
        rows = execute_count_rows(
            client=client,
            catalog=catalog,
            rec=rec,
            partition=partition if rec.partition_column else None,
        )
    except ValueError:
        rows = 0

    if rec.partition_column and partition is None:
        cov: List[IndexCoverage] = []
    else:
        cov = execute_list_index_coverage(
            client=client, catalog=catalog, rec=rec, partition=partition
        )

    state = {
        "rows": rows,
        "fragments": 1,
        "num_indices": len(cov),
        "coverage": [
            {
                "index_name": c.index_name,
                "num_indexed_rows": c.num_indexed_rows,
                "num_unindexed_rows": c.num_unindexed_rows,
                "fully_indexed": c.fully_indexed,
            }
            for c in cov
        ],
    }
    return ver, state
