from __future__ import annotations

import json
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd
import pyarrow as pa

from dldb.olap.catalog import OlapCatalog, OlapSchemaRecord
from dldb.olap.client import OlapClient, quote_ident
from dldb.olap.dialect import build_where_clause
from dldb.olap.dialects import DORIS_DIALECT, dialect_of, use_stream_load
from dldb.olap.partitioning import (
    compute_hash_buckets_arrow,
    compute_hash_buckets_df,
    validate_explicit_partition,
    validate_hash_partition_id,
)
from dldb.olap.schema import HIDDEN_BUCKET_COL, arrow_type_to_sql
from dldb.olap.stream_load import (
    OlapStreamLoader,
    columns_dict_to_jsonl_bytes,
    dataframe_to_jsonl_bytes,
    try_datas_to_arrow_ipc_bytes,
)

STRONG_READ_HINT = (
    "/*+ SET_VAR(cloud_partition_version_cache_ttl_ms=0, "
    "cloud_table_version_cache_ttl_ms=0, enable_strong_consistency_read=true) */ "
)


def _strong_read_hint(client: OlapClient) -> str:
    return dialect_of(client).strong_read_hint


def _sql_insert_columns(
    client: OlapClient,
    rec: OlapSchemaRecord,
    col_map: Dict[str, List[Any]],
    load_cols: Sequence[str],
    n_rows: int,
) -> None:
    if n_rows <= 0 or not load_cols:
        return
    schema = rec.schema
    col_sql = ", ".join(quote_ident(c) for c in load_cols)
    placeholders = ", ".join(["%s"] * len(load_cols))
    sql = f"INSERT INTO {quote_ident(rec.table_name)} ({col_sql}) VALUES ({placeholders})"
    batch: List[tuple] = []
    for idx in range(n_rows):
        row = []
        for col in load_cols:
            if col == HIDDEN_BUCKET_COL:
                row.append(int(col_map[col][idx]))
            else:
                field = schema.field(col)
                row.append(_sql_param_value(col_map[col][idx], field.type))
        batch.append(tuple(row))
        if len(batch) >= 200:
            client.executemany(sql, batch)
            batch.clear()
    if batch:
        client.executemany(sql, batch)


def _write_loaded_rows(
    *,
    client: OlapClient,
    stream_loader: OlapStreamLoader,
    rec: OlapSchemaRecord,
    datas: Union[pd.DataFrame, pa.Table, None] = None,
    col_map: Optional[Dict[str, List[Any]]] = None,
    load_cols: Sequence[str],
    extra_bucket_col: Optional[tuple] = None,
    partial_columns: bool = False,
    use_group_commit: bool = True,
    prefer_arrow: bool = False,
) -> None:
    dialect = dialect_of(stream_loader)
    if use_stream_load(stream_loader.config, dialect):
        if prefer_arrow and datas is not None and not partial_columns:
            arrow_payload = try_datas_to_arrow_ipc_bytes(
                datas,
                rec.schema,
                rec.physical_columns,
                extra_col=extra_bucket_col,
            )
            if arrow_payload is not None:
                stream_loader.load_arrow_bytes(
                    table_name=rec.table_name,
                    payload=arrow_payload,
                    use_group_commit=True,
                )
                return
        if datas is not None and isinstance(datas, pd.DataFrame):
            payload = dataframe_to_jsonl_bytes(datas, load_cols, extra_col=extra_bucket_col)
        else:
            payload_map = dict(col_map or {})
            if extra_bucket_col is not None:
                payload_map[extra_bucket_col[0]] = list(extra_bucket_col[1])
            elif datas is not None and col_map is None:
                _, payload_map, _ = _extract_columns_dict(datas)
                if extra_bucket_col is not None:
                    payload_map[extra_bucket_col[0]] = list(extra_bucket_col[1])
            payload = columns_dict_to_jsonl_bytes(payload_map, load_cols)
        stream_loader.load_json_bytes(
            table_name=rec.table_name,
            payload=payload,
            columns=load_cols,
            partial_columns=partial_columns,
            use_group_commit=use_group_commit and not partial_columns,
        )
        return

    if col_map is None:
        if datas is None:
            return
        _, col_map, n_rows = _extract_columns_dict(datas)
    else:
        n_rows = len(col_map[load_cols[0]]) if load_cols else 0
    write_map = dict(col_map)
    if extra_bucket_col is not None:
        write_map[extra_bucket_col[0]] = list(extra_bucket_col[1])
    _sql_insert_columns(client, rec, write_map, load_cols, n_rows)
    _ = DORIS_DIALECT


def _extract_columns_dict(
    datas: Union[pd.DataFrame, pa.Table],
) -> Tuple[List[str], Dict[str, List[Any]], int]:
    if isinstance(datas, pd.DataFrame):
        cols = list(datas.columns)
        n_rows = len(datas)
        col_map = {c: datas[c].tolist() for c in cols}
        return cols, col_map, n_rows
    if isinstance(datas, pa.Table):
        cols = list(datas.column_names)
        n_rows = datas.num_rows
        col_map = {c: datas[c].to_pylist() for c in cols}
        return cols, col_map, n_rows
    raise TypeError(f"datas must be pandas.DataFrame or pyarrow.Table, got {type(datas)}")


def _hash_routing_required_error(rec: OlapSchemaRecord) -> ValueError:
    return ValueError(
        f"HASH table {rec.table_name!r} requires column {rec.partition_column!r} "
        "or explicit partition"
    )


def _require_hash_buckets(
    rec: OlapSchemaRecord, buckets: Optional[List[int]]
) -> List[int]:
    if not rec.has_dldb_bucket:
        return [] if buckets is None else buckets
    if buckets is None:
        raise _hash_routing_required_error(rec)
    return buckets


def _compute_and_check_buckets(
    datas: Union[pd.DataFrame, pa.Table],
    rec: OlapSchemaRecord,
    partition: Any,
    *,
    error_cls: type[Exception] = AssertionError,
) -> Optional[List[int]]:
    if not rec.has_dldb_bucket:
        if partition is not None and rec.partition_column:
            if isinstance(datas, pd.DataFrame) and rec.partition_column in datas.columns:
                vals = set(datas[rec.partition_column].tolist())
            elif isinstance(datas, pa.Table) and rec.partition_column in datas.column_names:
                vals = set(datas[rec.partition_column].to_pylist())
            else:
                vals = set()
            if vals and vals != {partition}:
                raise error_cls(f"datas must belong partition {partition}, got {sorted(vals)}")
        return None

    has_part_col = (
        rec.partition_column in datas.columns
        if isinstance(datas, pd.DataFrame)
        else rec.partition_column in datas.column_names
    )
    if has_part_col:
        if isinstance(datas, pd.DataFrame):
            series = compute_hash_buckets_df(datas, rec.partition_column, rec.partitions)
            if partition is not None:
                validate_explicit_partition(
                    series,
                    expected_partition=int(partition),
                    partitions=rec.partitions,
                    error_cls=error_cls,
                )
            return [int(x) for x in series.tolist()]
        arr = compute_hash_buckets_arrow(datas, rec.partition_column, rec.partitions)
        if partition is not None:
            validate_explicit_partition(
                arr,
                expected_partition=int(partition),
                partitions=rec.partitions,
                error_cls=error_cls,
            )
        return [int(x) for x in arr.to_pylist()]

    if partition is not None:
        p = validate_hash_partition_id(int(partition), rec.partitions, error_cls=error_cls)
        n_rows = len(datas) if isinstance(datas, pd.DataFrame) else datas.num_rows
        return [p] * n_rows
    return None


def _sql_param_value(val: Any, pa_type: pa.DataType) -> Any:
    if val is None or val is pd.NA:
        return None
    if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
        return None
    if isinstance(val, np.floating):
        f = float(val)
        return None if (math.isnan(f) or math.isinf(f)) else f
    if isinstance(val, np.integer):
        return int(val)
    if isinstance(val, np.bool_):
        return bool(val)
    if pa.types.is_list(pa_type) or pa.types.is_large_list(pa_type):
        if isinstance(val, np.ndarray):
            val = val.tolist()
        return json.dumps(list(val), ensure_ascii=False)
    return val


def execute_add(
    *,
    client: OlapClient,
    catalog: OlapCatalog,
    stream_loader: OlapStreamLoader,
    rec: OlapSchemaRecord,
    datas: Union[pd.DataFrame, pa.Table],
    partition: Any = None,
) -> None:
    if partition is not None and not rec.partition_column:
        raise AssertionError("Partitioning not supported for SimpleTable")

    n_rows = len(datas) if isinstance(datas, pd.DataFrame) else datas.num_rows
    if n_rows == 0:
        return

    buckets = _compute_and_check_buckets(datas, rec, partition, error_cls=AssertionError)
    logical_names = list(rec.schema.names)
    in_cols = set(datas.columns) if isinstance(datas, pd.DataFrame) else set(datas.column_names)
    load_cols: List[str] = [c for c in logical_names if c in in_cols]
    extra_bucket_col = None
    if rec.has_dldb_bucket:
        buckets = _require_hash_buckets(rec, buckets)
        load_cols.append(HIDDEN_BUCKET_COL)
        extra_bucket_col = (HIDDEN_BUCKET_COL, buckets)

    is_partial = len(load_cols) < len(rec.physical_columns)
    _write_loaded_rows(
        client=client,
        stream_loader=stream_loader,
        rec=rec,
        datas=datas,
        load_cols=load_cols,
        extra_bucket_col=extra_bucket_col,
        partial_columns=is_partial,
        use_group_commit=not is_partial,
        prefer_arrow=not is_partial and stream_loader.config.stream_load_format == "arrow",
    )
    if buckets:
        catalog.mark_buckets_materialized(rec.table_name, buckets)


def execute_add_from_table(
    *,
    client: OlapClient,
    catalog: OlapCatalog,
    stream_loader: OlapStreamLoader,
    dest_rec: OlapSchemaRecord,
    source_rec: OlapSchemaRecord,
    partition: int,
) -> None:
    if source_rec.partition_column:
        raise ValueError("source table must be a Simple table")
    if not dest_rec.has_dldb_bucket:
        raise ValueError("destination table must be a HASH table")

    stream_loader.flush_pending(source_rec.table_name)
    logical_cols_sql = ", ".join(quote_ident(c) for c in source_rec.schema.names)
    sql = f"SELECT {_strong_read_hint(client)}{logical_cols_sql} FROM {quote_ident(source_rec.table_name)}"
    arrow_tbl = client.query_arrow(sql)
    if arrow_tbl is not None:
        if arrow_tbl.num_rows == 0:
            return
        buckets = _compute_and_check_buckets(
            arrow_tbl, dest_rec, partition, error_cls=ValueError
        )
        _, col_map, _ = _extract_columns_dict(arrow_tbl)
    else:
        rows = client.query_dicts(sql)
        if not rows:
            return
        df = pd.DataFrame(rows)
        buckets = _compute_and_check_buckets(df, dest_rec, partition, error_cls=ValueError)
        _, col_map, _ = _extract_columns_dict(df)

    load_cols = [c for c in dest_rec.schema.names if c in col_map]
    col_map[HIDDEN_BUCKET_COL] = buckets or [int(partition)] * len(col_map[load_cols[0]])
    load_cols.append(HIDDEN_BUCKET_COL)
    _write_loaded_rows(
        client=client,
        stream_loader=stream_loader,
        rec=dest_rec,
        col_map=col_map,
        load_cols=load_cols,
        partial_columns=False,
        use_group_commit=True,
    )
    catalog.mark_buckets_materialized(dest_rec.table_name, [int(partition)])


def _validate_upsert_keys(
    columns: Sequence[str], rec: OlapSchemaRecord, datas_cols: Sequence[str]
) -> None:
    col_set = set(columns)
    uk_set = set(rec.unique_keys)
    datas_col_set = set(datas_cols)
    if col_set != uk_set:
        if not (
            rec.partition_column
            and (col_set | {rec.partition_column}) == uk_set
            and rec.partition_column in datas_col_set
        ):
            raise ValueError(
                f"upsert match columns {list(columns)!r} must match table unique keys {list(rec.unique_keys)!r}"
            )
    missing_uk = [k for k in rec.unique_keys if k not in datas_col_set]
    if missing_uk:
        raise ValueError(
            f"upsert datas missing required unique key columns {missing_uk!r} for table {rec.table_name!r}"
        )


def _upsert_partial_semi_join(
    *,
    client: OlapClient,
    rec: OlapSchemaRecord,
    col_map: Dict[str, List[Any]],
    update_cols: Sequence[str],
    n_rows: int,
    partition: Any,
    buckets: Optional[Sequence[int]] = None,
) -> None:
    schema = rec.schema
    key_set = set(rec.unique_keys)
    write_cols = list(update_cols)
    include_bucket = bool(
        rec.has_dldb_bucket
        and buckets is not None
        and (
            rec.partition_column in write_cols
            or HIDDEN_BUCKET_COL in col_map
        )
    )
    if include_bucket and HIDDEN_BUCKET_COL not in write_cols:
        write_cols.append(HIDDEN_BUCKET_COL)

    union_branches: List[str] = []
    params: List[Any] = []
    for row_idx in range(n_rows):
        select_exprs: List[str] = []
        for col in write_cols:
            if col == HIDDEN_BUCKET_COL:
                doris_type = "SMALLINT"
                value = int(buckets[row_idx])  # type: ignore[index]
            else:
                field = schema.field(col)
                doris_type = arrow_type_to_sql(field.type, is_key=(col in key_set))
                value = _sql_param_value(col_map[col][row_idx], field.type)
            if row_idx == 0:
                select_exprs.append(f"CAST(%s AS {doris_type}) AS {quote_ident(col)}")
            else:
                select_exprs.append(f"%s AS {quote_ident(col)}")
            params.append(value)
        union_branches.append("SELECT " + ", ".join(select_exprs))

    subquery_sql = "\nUNION ALL\n".join(union_branches)
    target_cols_sql = ", ".join(quote_ident(c) for c in write_cols)
    proj_cols_sql = ", ".join(f"s.{quote_ident(c)}" for c in write_cols)
    join_conds = [f"s.{quote_ident(k)} <=> t.{quote_ident(k)}" for k in rec.unique_keys]
    if partition is not None and rec.has_dldb_bucket:
        join_conds.append(f"t.{quote_ident(HIDDEN_BUCKET_COL)} = %s")
        params.append(int(partition))
    elif partition is not None and rec.partition_column:
        join_conds.append(f"t.{quote_ident(rec.partition_column)} = %s")
        params.append(partition)

    insert_sql = (
        f"INSERT INTO {quote_ident(rec.table_name)} ({target_cols_sql})\n"
        f"SELECT {proj_cols_sql}\n"
        f"FROM (\n{subquery_sql}\n) s\n"
        f"LEFT SEMI JOIN {quote_ident(rec.table_name)} t\n"
        f"ON {' AND '.join(join_conds)}"
    )

    session_var = dialect_of(client).partial_update_session_var
    with client.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"SET {session_var} = true")
            try:
                cur.execute(insert_sql, params)
            finally:
                cur.execute(f"SET {session_var} = false")


def _probe_existing_key_tuples(
    *,
    client: OlapClient,
    rec: OlapSchemaRecord,
    col_map: Dict[str, List[Any]],
    n_rows: int,
    partition: Any,
    chunk_size: int = 800,
) -> set[tuple]:
    uk = rec.unique_keys
    schema = rec.schema
    uk_types = [schema.field(k).type for k in uk]

    candidate_tuples: List[tuple] = []
    for idx in range(n_rows):
        candidate_tuples.append(
            tuple(_sql_param_value(col_map[k][idx], uk_types[k_i]) for k_i, k in enumerate(uk))
        )
    unique_candidates = list(dict.fromkeys(candidate_tuples))
    if not unique_candidates:
        return set()

    found: set[tuple] = set()
    uk_select_sql = ", ".join(quote_ident(k) for k in uk)

    for start in range(0, len(unique_candidates), chunk_size):
        batch = unique_candidates[start : start + chunk_size]
        params: List[Any] = []
        where_parts: List[str] = []

        if len(uk) == 1:
            placeholders = ", ".join(["%s"] * len(batch))
            where_parts.append(f"{quote_ident(uk[0])} IN ({placeholders})")
            params.extend(t[0] for t in batch)
        else:
            # First-key IN list hits Doris prefix index directly, combined with exact tuple match
            first_vals = list({t[0] for t in batch if t[0] is not None})
            if first_vals:
                p_first = ", ".join(["%s"] * len(first_vals))
                where_parts.append(f"{quote_ident(uk[0])} IN ({p_first})")
                params.extend(first_vals)
            row_eqs: List[str] = []
            for tup in batch:
                conj = [f"{quote_ident(uk[i])} <=> %s" for i in range(len(uk))]
                row_eqs.append("(" + " AND ".join(conj) + ")")
                params.extend(tup)
            where_parts.append("(" + " OR ".join(row_eqs) + ")")

        if partition is not None and rec.has_dldb_bucket:
            where_parts.append(f"{quote_ident(HIDDEN_BUCKET_COL)} = %s")
            params.append(int(partition))
        elif partition is not None and rec.partition_column:
            where_parts.append(f"{quote_ident(rec.partition_column)} = %s")
            params.append(partition)

        probe_sql = (
            f"SELECT {_strong_read_hint(client)}{uk_select_sql} "
            f"FROM {quote_ident(rec.table_name)} "
            f"WHERE {' AND '.join(where_parts)}"
        )
        rows, _ = client.query_tuples(probe_sql, params)
        found.update(rows)

    return found


def execute_upsert(
    *,
    client: OlapClient,
    catalog: OlapCatalog,
    stream_loader: OlapStreamLoader,
    rec: OlapSchemaRecord,
    columns: Sequence[str],
    datas: Union[pd.DataFrame, pa.Table],
    partition: Any = None,
    insert_missing: bool = True,
) -> None:
    n_rows = len(datas) if isinstance(datas, pd.DataFrame) else datas.num_rows
    if n_rows == 0:
        return

    datas_cols = list(datas.columns) if isinstance(datas, pd.DataFrame) else list(datas.column_names)
    _validate_upsert_keys(columns, rec, datas_cols)

    if insert_missing and isinstance(datas, pd.DataFrame):
        uk_list = list(rec.unique_keys)
        if datas.duplicated(subset=uk_list).any():
            datas = datas.drop_duplicates(subset=uk_list, keep="last")
        buckets = _compute_and_check_buckets(datas, rec, partition, error_cls=AssertionError)
        if rec.has_dldb_bucket:
            buckets = _require_hash_buckets(rec, buckets)
        logical_names = list(rec.schema.names)
        in_cols = set(datas.columns)
        provided_logical_cols = [c for c in logical_names if c in in_cols]
        is_full_logical = len(provided_logical_cols) == len(logical_names)
        load_cols = list(provided_logical_cols)
        extra_bucket_col = None
        if rec.has_dldb_bucket:
            load_cols.append(HIDDEN_BUCKET_COL)
            extra_bucket_col = (HIDDEN_BUCKET_COL, buckets)
        is_partial = not is_full_logical
        _write_loaded_rows(
            client=client,
            stream_loader=stream_loader,
            rec=rec,
            datas=datas,
            load_cols=load_cols,
            extra_bucket_col=extra_bucket_col,
            partial_columns=is_partial,
            use_group_commit=not is_partial,
            prefer_arrow=not is_partial and stream_loader.config.stream_load_format == "arrow",
        )
        if buckets:
            catalog.mark_buckets_materialized(rec.table_name, buckets)
        return

    datas_cols, col_map, n_rows = _extract_columns_dict(datas)
    buckets = _compute_and_check_buckets(datas, rec, partition, error_cls=AssertionError)

    logical_names = list(rec.schema.names)
    provided_logical_cols = [c for c in logical_names if c in col_map]
    is_full_logical = len(provided_logical_cols) == len(logical_names)
    touches_partition_col = bool(
        rec.has_dldb_bucket and rec.partition_column in provided_logical_cols
    )
    if insert_missing and rec.has_dldb_bucket:
        buckets = _require_hash_buckets(rec, buckets)
    elif touches_partition_col:
        buckets = _require_hash_buckets(rec, buckets)

    # Deduplicate duplicate keys inside the same batch keeping the last row (matching Lance upsert)
    uk = rec.unique_keys
    uk_types = [rec.schema.field(k).type for k in uk]
    last_idx_by_key: Dict[tuple, int] = {}
    for idx in range(n_rows):
        kt = tuple(_sql_param_value(col_map[k][idx], uk_types[i]) for i, k in enumerate(uk))
        last_idx_by_key[kt] = idx
    if len(last_idx_by_key) < n_rows:
        keep_indices = sorted(last_idx_by_key.values())
        col_map = {c: [vals[i] for i in keep_indices] for c, vals in col_map.items()}
        if buckets is not None:
            buckets = [buckets[i] for i in keep_indices]
        n_rows = len(keep_indices)

    if insert_missing:
        load_cols = list(provided_logical_cols)
        if rec.has_dldb_bucket:
            col_map[HIDDEN_BUCKET_COL] = buckets  # type: ignore[assignment]
            load_cols.append(HIDDEN_BUCKET_COL)
        is_partial = not is_full_logical
        _write_loaded_rows(
            client=client,
            stream_loader=stream_loader,
            rec=rec,
            col_map=col_map,
            load_cols=load_cols,
            partial_columns=is_partial,
            use_group_commit=not is_partial,
        )
        if buckets:
            catalog.mark_buckets_materialized(rec.table_name, buckets)
        return

    stream_loader.flush_pending(rec.table_name)
    # insert_missing=False: fast skip when explicit HASH bucket is not even materialized
    if partition is not None and rec.has_dldb_bucket:
        validate_hash_partition_id(int(partition), rec.partitions, error_cls=AssertionError)
        if not catalog.is_bucket_materialized(rec.table_name, int(partition)):
            return

    if n_rows <= client.config.partial_semi_join_max_rows:
        _upsert_partial_semi_join(
            client=client,
            rec=rec,
            col_map=col_map,
            update_cols=provided_logical_cols,
            n_rows=n_rows,
            partition=partition,
            buckets=buckets,
        )
        return

    existing_keys = _probe_existing_key_tuples(
        client=client,
        rec=rec,
        col_map=col_map,
        n_rows=n_rows,
        partition=partition,
    )
    if not existing_keys:
        return

    matched_indices = [
        idx
        for idx in range(n_rows)
        if tuple(_sql_param_value(col_map[k][idx], uk_types[i]) for i, k in enumerate(uk))
        in existing_keys
    ]
    if not matched_indices:
        return

    filtered_map = {c: [col_map[c][i] for i in matched_indices] for c in provided_logical_cols}
    load_cols = list(provided_logical_cols)
    if rec.has_dldb_bucket and buckets is not None:
        filtered_map[HIDDEN_BUCKET_COL] = [buckets[i] for i in matched_indices]
        load_cols.append(HIDDEN_BUCKET_COL)
    _write_loaded_rows(
        client=client,
        stream_loader=stream_loader,
        rec=rec,
        col_map=filtered_map,
        load_cols=load_cols,
        partial_columns=True,
        use_group_commit=False,
    )


def execute_update(
    *,
    client: OlapClient,
    rec: OlapSchemaRecord,
    where: str,
    values: Dict[str, Any],
    partition: Any = None,
) -> None:
    schema = rec.schema
    set_clauses: List[str] = []
    params: List[Any] = []
    for col, raw_val in values.items():
        if col not in schema.names:
            raise ValueError(f"Column {col!r} does not exist in table {rec.table_name!r}")
        if col in rec.unique_keys:
            raise ValueError(f"Cannot UPDATE primary key column {col!r} in Doris UNIQUE KEY table")
        if rec.has_dldb_bucket and col == rec.partition_column:
            raise ValueError(
                f"Cannot UPDATE HASH partition column {col!r}; "
                "recompute/routing of __dldb_bucket is not supported via update()"
            )
        field = schema.field(col)
        set_clauses.append(f"{quote_ident(col)} = %s")
        params.append(_sql_param_value(raw_val, field.type))

    where_sql = build_where_clause(
        where,
        hash_buckets=[int(partition)] if (partition is not None and rec.has_dldb_bucket) else None,
        value_partition_col=rec.partition_column if (partition is not None and not rec.has_dldb_bucket and rec.partition_column) else None,
        value_partitions=[partition] if (partition is not None and not rec.has_dldb_bucket and rec.partition_column) else None,
    )
    sql = f"UPDATE {quote_ident(rec.table_name)} SET {', '.join(set_clauses)} WHERE {where_sql}"
    client.execute(sql, params)


def execute_delete(
    *,
    client: OlapClient,
    rec: OlapSchemaRecord,
    where: str,
    partition: Any = None,
) -> None:
    where_sql = build_where_clause(
        where,
        hash_buckets=[int(partition)] if (partition is not None and rec.has_dldb_bucket) else None,
        value_partition_col=rec.partition_column if (partition is not None and not rec.has_dldb_bucket and rec.partition_column) else None,
        value_partitions=[partition] if (partition is not None and not rec.has_dldb_bucket and rec.partition_column) else None,
    )
    sql = f"DELETE FROM {quote_ident(rec.table_name)} WHERE {where_sql}"
    client.execute(sql)
