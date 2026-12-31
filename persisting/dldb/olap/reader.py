from __future__ import annotations

import json
from typing import Any, List, Optional, Sequence, Tuple

import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import sqlglot
from sqlglot import exp

from dldb.olap.catalog import OlapCatalog, OlapSchemaRecord
from dldb.olap.client import OlapClient, quote_ident
from dldb.olap.dialect import build_where_clause, transpile_predicate
from dldb.olap.dialects import dialect_of
from dldb.olap.schema import HIDDEN_BUCKET_COL
from dldb.olap.snapshot import SessionSnapshotCache, SnapshotSignature
from dldb.utils import filter_values

STRONG_READ_WITH_TOPN_HINT = (
    "/*+ SET_VAR("
    "cloud_partition_version_cache_ttl_ms=0, "
    "cloud_table_version_cache_ttl_ms=0, "
    "enable_strong_consistency_read=true, "
    "topn_opt_limit_threshold=16384, "
    "topn_lazy_materialization_threshold=16384"
    ") */ "
)
DEFAULT_TOPN_HINT = (
    "/*+ SET_VAR("
    "topn_opt_limit_threshold=16384, "
    "topn_lazy_materialization_threshold=16384"
    ") */ "
)
MAX_SNAPSHOT_PREFETCH_ROWS = 50_000


def _topn_hint(client, *, checkout_latest: bool) -> str:
    dialect = dialect_of(client)
    return dialect.strong_read_topn_hint if checkout_latest else dialect.default_topn_hint


def _strong_topn_hint(client) -> str:
    return dialect_of(client).strong_read_topn_hint


def _projected_schema(full_schema: pa.Schema, columns: Optional[Sequence[str]]) -> pa.Schema:
    if not columns:
        return full_schema
    fields = []
    for col in columns:
        if col == HIDDEN_BUCKET_COL:
            continue
        fields.append(full_schema.field(col))
    return pa.schema(fields)


def _align_arrow_table_to_schema(table: pa.Table, target_schema: pa.Schema) -> pa.Table:
    if table.num_rows == 0:
        empty_arrays = [pa.array([], type=f.type) for f in target_schema]
        return pa.Table.from_arrays(empty_arrays, schema=target_schema)

    arrays = []
    for field in target_schema:
        col_arr = table[field.name]
        if col_arr.type != field.type:
            col_arr = col_arr.cast(field.type)
        arrays.append(col_arr)
    return pa.Table.from_arrays(arrays, schema=target_schema)


def _mysql_tuples_to_arrow(
    rows: Sequence[tuple], col_names: Sequence[str], target_schema: pa.Schema
) -> pa.Table:
    if not rows:
        empty_arrays = [pa.array([], type=f.type) for f in target_schema]
        return pa.Table.from_arrays(empty_arrays, schema=target_schema)

    pos_by_name = {name: idx for idx, name in enumerate(col_names)}
    arrays = []
    for field in target_schema:
        col_idx = pos_by_name[field.name]
        raw_col = [row[col_idx] for row in rows]
        if pa.types.is_list(field.type) or pa.types.is_large_list(field.type):
            parsed_col = [
                json.loads(v) if isinstance(v, str) else v
                for v in raw_col
            ]
            arrays.append(pa.array(parsed_col, type=field.type))
        elif pa.types.is_boolean(field.type):
            parsed_bool = [None if v is None else bool(v) for v in raw_col]
            arrays.append(pa.array(parsed_bool, type=field.type))
        else:
            arrays.append(pa.array(raw_col, type=field.type))
    return pa.Table.from_arrays(arrays, schema=target_schema)


def _run_select_arrow(
    client: OlapClient,
    sql: str,
    target_schema: pa.Schema,
) -> pa.Table:
    arrow_tbl = client.query_arrow(sql)
    if arrow_tbl is not None:
        return _align_arrow_table_to_schema(arrow_tbl, target_schema)
    rows, col_names = client.query_tuples(sql)
    return _mysql_tuples_to_arrow(rows, col_names, target_schema)


def _try_split_cursor_predicate(
    query: str, order_by: str, ascending: bool
) -> Optional[Tuple[str, Any]]:
    """Detect `(<base_query>) AND <order_by> > <cursor>` (or `<` when descending)."""
    try:
        parsed = sqlglot.parse_one(query)
    except Exception:
        return None
    if not isinstance(parsed, exp.And):
        return None

    target_op = exp.GT if ascending else exp.LT
    for cond_side, base_side in ((parsed.expression, parsed.this), (parsed.this, parsed.expression)):
        unwrapped = cond_side.this if isinstance(cond_side, exp.Paren) else cond_side
        if isinstance(unwrapped, target_op) and isinstance(unwrapped.this, exp.Column):
            if unwrapped.this.name == order_by and isinstance(unwrapped.expression, exp.Literal):
                lit = unwrapped.expression
                cursor_val: Any = lit.this if lit.is_string else (
                    int(lit.this) if str(lit.this).lstrip("-").isdigit() else float(lit.this)
                )
                return base_side.sql(), cursor_val
    return None


class _TableStatsShim:
    """Compatibility shim for `session._get_table(tbl).table.stats()` health inspection."""

    def __init__(self, logical_table: "OlapLogicalTable") -> None:
        self._lt = logical_table

    def stats(self) -> dict:
        row_cnt = self._lt.count_rows()
        indices = self._lt.session.list_indices(self._lt.raw_table_name)
        return {
            "total_bytes": 0,
            "num_rows": row_cnt,
            "num_indices": len(indices),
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


class OlapLogicalTable:
    """Compatibility logical table handle returned by session._get_table(table_name)."""

    def __init__(
        self,
        session: Any,
        record: OlapSchemaRecord,
    ) -> None:
        self.session = session
        self.record = record
        self.raw_table_name = record.table_name
        self.partition_column = record.partition_column
        self.partition_type = record.partition_type
        self.partitions = record.partitions
        self.tables: dict[Any, Any] = {}
        self.table = _TableStatsShim(self)

    @property
    def schema(self) -> pa.Schema:
        fresh = self.session.schema_table.get(self.raw_table_name)
        return fresh.schema if fresh is not None else self.record.schema

    def list_partitions(self) -> List[Any]:
        self.session.stream_loader.flush_pending(self.raw_table_name)
        rec = self.session.schema_table.get(self.raw_table_name, refresh=True) or self.record
        if rec.has_dldb_bucket:
            rows, _ = self.session.client.query_tuples(
                f"SELECT {_strong_topn_hint(self.session.client)}DISTINCT {quote_ident(HIDDEN_BUCKET_COL)} "
                f"FROM {quote_ident(rec.table_name)}"
            )
            live_buckets = {int(r[0]) for r in rows if r[0] is not None}
            merged = sorted(rec.materialized_buckets | live_buckets)
            if live_buckets - rec.materialized_buckets:
                self.session.schema_table.mark_buckets_materialized(rec.table_name, live_buckets)
            return merged
        if rec.partition_column:
            rows, _ = self.session.client.query_tuples(
                f"SELECT {_strong_topn_hint(self.session.client)}DISTINCT {quote_ident(rec.partition_column)} "
                f"FROM {quote_ident(rec.table_name)} "
                f"ORDER BY {quote_ident(rec.partition_column)}"
            )
            return [r[0] for r in rows if r[0] is not None]
        return []

    def count_rows(self, partition: Any = None) -> int:
        self.session.stream_loader.flush_pending(self.raw_table_name)
        return execute_count_rows(
            client=self.session.client,
            catalog=self.session.schema_table,
            rec=self.session.schema_table.get(self.raw_table_name) or self.record,
            partition=partition,
        )


def execute_count_rows(
    *,
    client: OlapClient,
    catalog: OlapCatalog,
    rec: OlapSchemaRecord,
    partition: Any = None,
) -> int:
    if partition is None:
        rows, _ = client.query_tuples(
            f"SELECT {_strong_topn_hint(client)}COUNT(*) FROM {quote_ident(rec.table_name)}"
        )
        return int(rows[0][0]) if rows else 0

    if rec.has_dldb_bucket:
        b = int(partition)
        fresh = catalog.get(rec.table_name, refresh=True) or rec
        rows, _ = client.query_tuples(
            f"SELECT {_strong_topn_hint(client)}COUNT(*) "
            f"FROM {quote_ident(rec.table_name)} WHERE {quote_ident(HIDDEN_BUCKET_COL)} = %s",
            (b,),
        )
        cnt = int(rows[0][0]) if rows else 0
        if cnt == 0 and b not in fresh.materialized_buckets:
            raise ValueError(f"Table {rec.table_name} partition {partition} does not exist")
        return cnt

    if rec.partition_column:
        rows, _ = client.query_tuples(
            f"SELECT {_strong_topn_hint(client)}COUNT(*) "
            f"FROM {quote_ident(rec.table_name)} WHERE {quote_ident(rec.partition_column)} = %s",
            (partition,),
        )
        cnt = int(rows[0][0]) if rows else 0
        if cnt == 0:
            raise ValueError(f"Table {rec.table_name} partition {partition} does not exist")
        return cnt

    raise AssertionError("Partitioning not supported for SimpleTable")


def execute_filter(
    *,
    client: OlapClient,
    catalog: OlapCatalog,
    snapshot_cache: SessionSnapshotCache,
    rec: OlapSchemaRecord,
    query: str,
    limit: Optional[int] = None,
    columns: Optional[Sequence[str]] = None,
    offset: Optional[int] = None,
    partitions: Optional[Sequence[Any]] = None,
    partition_cond: Optional[str] = None,
    order_by: Optional[str] = None,
    ascending: bool = True,
    checkout_latest: bool = False,
    stream_loader: Any = None,
) -> pd.DataFrame:
    if partitions is not None and len(partitions) > 0:
        assert partition_cond is None, "partition_cond is not supported with partitions"

    target_schema = _projected_schema(rec.schema, columns)
    if len(target_schema) == 0:
        return pd.DataFrame()

    hash_buckets: Optional[Sequence[int]] = None
    val_col: Optional[str] = None
    val_parts: Optional[Sequence[Any]] = None

    if partitions is not None:
        if rec.has_dldb_bucket:
            hash_buckets = [int(p) for p in partitions]
        elif rec.partition_column:
            val_col = rec.partition_column
            val_parts = list(partitions)

    resolved_part_cond: Optional[str] = None
    if partition_cond:
        if resolved_part_cond is None and stream_loader is not None:
            stream_loader.flush_pending(rec.table_name)
        if rec.partition_column and not rec.has_dldb_bucket:
            if "partition" in partition_cond and rec.partition_column != "partition":
                all_vals = [
                    str(r[0])
                    for r in client.query_tuples(
                        f"SELECT DISTINCT {quote_ident(rec.partition_column)} FROM {quote_ident(rec.table_name)}"
                    )[0]
                    if r[0] is not None
                ]
                matched = filter_values(all_vals, partition_cond, column_name="partition")
                val_col = rec.partition_column
                val_parts = matched
            else:
                resolved_part_cond = partition_cond
        else:
            resolved_part_cond = partition_cond

    where_sql = build_where_clause(
        query,
        hash_buckets=hash_buckets,
        value_partition_col=val_col,
        value_partitions=val_parts,
        partition_cond=resolved_part_cond,
    )

    select_cols_sql = ", ".join(quote_ident(f.name) for f in target_schema)
    order_clause = ""
    if order_by:
        order_expr_sql = transpile_predicate(order_by)
        direction = "ASC" if ascending else "DESC"
        uk_tie = ", ".join(f"{quote_ident(k)} {direction}" for k in rec.unique_keys if k != order_by)
        order_clause = f" ORDER BY {order_expr_sql} {direction}" + (f", {uk_tie}" if uk_tie else "")

    proj_cols_tuple = tuple(f.name for f in target_schema)
    sig = SnapshotSignature(
        table_name=rec.table_name,
        where_sql=where_sql,
        columns=proj_cols_tuple,
        order_by=order_by,
        ascending=bool(ascending),
    )

    norm_offset = int(offset or 0)

    # 1. Offset-based subsequent page served from frozen snapshot
    if not checkout_latest and limit is not None and norm_offset > 0:
        cached_snap = snapshot_cache.get(sig)
        if cached_snap is not None and norm_offset <= cached_snap.num_rows:
            return cached_snap.slice(norm_offset, int(limit)).to_pandas()

    # 2. Keyset cursor-based subsequent page (`<base_query> AND id > '<cursor>'`, checkout_latest=False)
    if not checkout_latest and limit is not None and norm_offset == 0 and order_by:
        split = _try_split_cursor_predicate(query, order_by, bool(ascending))
        if split is not None:
            base_query_str, cursor_val = split
            base_where_sql = build_where_clause(
                base_query_str,
                hash_buckets=hash_buckets,
                value_partition_col=val_col,
                value_partitions=val_parts,
                partition_cond=resolved_part_cond,
            )
            base_sig = SnapshotSignature(
                table_name=rec.table_name,
                where_sql=base_where_sql,
                columns=proj_cols_tuple,
                order_by=order_by,
                ascending=bool(ascending),
            )
            cached_snap = snapshot_cache.get(base_sig)
            if cached_snap is not None and order_by in cached_snap.column_names:
                mask = (
                    pc.greater(cached_snap[order_by], cursor_val)
                    if ascending
                    else pc.less(cached_snap[order_by], cursor_val)
                )
                filtered_snap = cached_snap.filter(mask)
                return filtered_snap.slice(0, int(limit)).to_pandas()

    # 3. Any SQL execution below touches Doris directly; ensure this session's async_mode writes are visible
    if stream_loader is not None:
        stream_loader.flush_pending(rec.table_name)

    # 4. Open fresh snapshot window when checkout_latest=True starts an ordered paginated scan
    should_prefetch_snapshot = (
        checkout_latest
        and limit is not None
        and norm_offset == 0
        and bool(order_by)
        and (offset is not None or int(limit) <= 50)
    )
    if should_prefetch_snapshot:
        prefetch_n = (
            min(max(int(limit) * 32, 2_000), MAX_SNAPSHOT_PREFETCH_ROWS)
            if offset is not None
            else min(int(limit) * 32, 1_000)
        )
        snap_sql = (
            f"SELECT {_strong_topn_hint(client)}{select_cols_sql} "
            f"FROM {quote_ident(rec.table_name)} "
            f"WHERE {where_sql}{order_clause} "
            f"LIMIT {prefetch_n}"
        )
        snap_tbl = _run_select_arrow(client, snap_sql, target_schema)
        if snap_tbl.num_rows >= int(limit):
            snapshot_cache.put(sig, snap_tbl)
        else:
            snapshot_cache.invalidate_table(rec.table_name)
        return snap_tbl.slice(0, int(limit)).to_pandas()

    if checkout_latest:
        snapshot_cache.invalidate_table(rec.table_name)

    hint = _topn_hint(client, checkout_latest=checkout_latest)
    limit_clause = ""
    if limit is not None:
        limit_clause = f" LIMIT {int(limit)}"
        if norm_offset > 0:
            limit_clause += f" OFFSET {norm_offset}"
    elif norm_offset > 0:
        limit_clause = f" LIMIT 2147483647 OFFSET {norm_offset}"

    sql = (
        f"SELECT {hint}{select_cols_sql} "
        f"FROM {quote_ident(rec.table_name)} "
        f"WHERE {where_sql}{order_clause}{limit_clause}"
    )
    res_tbl = _run_select_arrow(client, sql, target_schema)
    return res_tbl.to_pandas()
