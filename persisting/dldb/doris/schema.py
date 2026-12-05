from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

import pyarrow as pa

from dldb.doris.client import quote_ident

HIDDEN_BUCKET_COL = "__dldb_bucket"
CATALOG_TABLE_NAME = "__dldb_information_schema"
DEFAULT_KEY_VARCHAR_LEN = 1024


@dataclass(frozen=True)
class TableProfile:
    unique_keys: Tuple[str, ...]
    distribution_keys: Tuple[str, ...]
    buckets: int
    inverted_index_cols: Tuple[str, ...] = ()
    ngram_bf_cols: Tuple[str, ...] = ()


KNOWN_TABLE_PROFILES: Dict[str, TableProfile] = {
    "wt_landing": TableProfile(
        unique_keys=("job_id", "id"),
        distribution_keys=("job_id", "id"),
        buckets=64,
        inverted_index_cols=(
            "id",
            "sub_job_id",
            "session_id",
            "created_at",
        ),
    ),
    "wt_serving": TableProfile(
        unique_keys=("job_id", "id"),
        distribution_keys=("job_id", "id"),
        buckets=64,
        inverted_index_cols=(
            "id",
            "session_id",
            "created_at",
            "serving_updated_at",
            "tags",
        ),
    ),
    "wt_env_config": TableProfile(
        unique_keys=("env_id",),
        distribution_keys=("env_id",),
        buckets=16,
        inverted_index_cols=(
            "env_name",
            "env_id",
            "job_id",
            "group_id",
            "finished",
            "is_successed",
        ),
    ),
    "wt_session_trajectory_metrics": TableProfile(
        unique_keys=("job_id", "session_id"),
        distribution_keys=("job_id", "session_id"),
        buckets=32,
        inverted_index_cols=("job_id", "session_id"),
    ),
    "wt_category_trajectory_stats": TableProfile(
        unique_keys=("dataset", "harness", "model", "task_type", "level"),
        distribution_keys=("dataset", "harness", "model", "task_type", "level"),
        buckets=8,
        inverted_index_cols=("dataset", "harness", "model", "task_type", "level"),
    ),
}


@dataclass(frozen=True)
class CreateTablePlan:
    table_name: str
    logical_schema: pa.Schema
    physical_columns: Tuple[str, ...]
    unique_keys: Tuple[str, ...]
    distribution_keys: Tuple[str, ...]
    buckets: int
    has_dldb_bucket: bool
    ddl_sql: str


def arrow_type_to_doris_sql(pa_type: pa.DataType, *, is_key: bool = False) -> str:
    if pa.types.is_string(pa_type) or pa.types.is_large_string(pa_type):
        if is_key:
            return f"VARCHAR({DEFAULT_KEY_VARCHAR_LEN})"
        return "STRING"
    if pa.types.is_boolean(pa_type):
        return "BOOLEAN"
    if pa.types.is_int8(pa_type):
        return "TINYINT"
    if pa.types.is_int16(pa_type):
        return "SMALLINT"
    if pa.types.is_int32(pa_type) or pa.types.is_uint16(pa_type) or pa.types.is_uint8(pa_type):
        return "INT"
    if pa.types.is_int64(pa_type) or pa.types.is_uint32(pa_type):
        return "BIGINT"
    if pa.types.is_uint64(pa_type):
        return "LARGEINT"
    if pa.types.is_float16(pa_type) or pa.types.is_float32(pa_type):
        return "FLOAT"
    if pa.types.is_float64(pa_type):
        return "DOUBLE"
    if pa.types.is_date(pa_type):
        return "DATE"
    if pa.types.is_timestamp(pa_type):
        return "DATETIME(6)"
    if pa.types.is_binary(pa_type) or pa.types.is_large_binary(pa_type):
        if is_key:
            return f"VARCHAR({DEFAULT_KEY_VARCHAR_LEN})"
        return "STRING"
    if pa.types.is_list(pa_type) or pa.types.is_large_list(pa_type) or pa.types.is_fixed_size_list(pa_type):
        if is_key:
            raise ValueError(f"List column cannot be a Doris UNIQUE KEY: {pa_type}")
        elem_sql = arrow_type_to_doris_sql(pa_type.value_type, is_key=False)
        return f"ARRAY<{elem_sql}>"
    raise ValueError(f"Unsupported PyArrow type for Doris DDL: {pa_type}")


def _is_valid_key_arrow_type(pa_type: pa.DataType) -> bool:
    return not (
        pa.types.is_list(pa_type)
        or pa.types.is_large_list(pa_type)
        or pa.types.is_fixed_size_list(pa_type)
        or pa.types.is_float32(pa_type)
        or pa.types.is_float64(pa_type)
        or pa.types.is_struct(pa_type)
        or pa.types.is_map(pa_type)
    )


def infer_table_keys_and_buckets(
    table_name: str,
    schema: pa.Schema,
    *,
    partition_column: Optional[str] = None,
    partition_type: Optional[str] = "VALUE",
    partitions: Optional[int] = -1,
    unique_keys: Optional[Sequence[str]] = None,
) -> Tuple[Tuple[str, ...], Tuple[str, ...], int]:
    field_names = set(schema.names)

    if unique_keys:
        uk = tuple(unique_keys)
        for col in uk:
            if col not in field_names:
                raise ValueError(f"Unique key column {col!r} not in schema of {table_name!r}")
        buckets = max(1, min(64, int(partitions))) if (partitions and partitions > 0) else 8
        return uk, uk, buckets

    profile = KNOWN_TABLE_PROFILES.get(table_name)
    if profile is not None and all(k in field_names for k in profile.unique_keys):
        return profile.unique_keys, profile.distribution_keys, profile.buckets

    part_col = (partition_column or "").strip() or None
    part_kind = (partition_type or "").strip().upper()

    if part_col and part_col in field_names and "id" in field_names and part_col != "id":
        uk = (part_col, "id")
    elif "id" in field_names:
        uk = ("id",)
    elif part_col and part_col in field_names:
        uk = (part_col,)
    else:
        candidates = [f.name for f in schema if _is_valid_key_arrow_type(f.type)]
        if not candidates:
            raise ValueError(f"Cannot infer a valid Doris key column from schema: {schema}")
        uk = (candidates[0],)

    if part_kind == "HASH" and partitions and partitions > 0:
        buckets = max(1, min(64, int(partitions)))
    else:
        buckets = 4
    return uk, uk, buckets


def index_identifier_for_column(column: str) -> str:
    return f"{column}_idx"


def compile_create_table_plan(
    table_name: str,
    schema: pa.Schema,
    *,
    partition_column: Optional[str] = None,
    partition_type: Optional[str] = "VALUE",
    partitions: Optional[int] = -1,
    unique_keys: Optional[Sequence[str]] = None,
) -> CreateTablePlan:
    if not table_name:
        raise ValueError("table_name cannot be empty")
    if schema is None or len(schema) == 0:
        raise ValueError("schema cannot be empty")

    part_col = (partition_column or "").strip() or None
    part_kind = (partition_type or "").strip().upper() if part_col else ""
    has_dldb_bucket = bool(part_col and part_kind == "HASH")
    if has_dldb_bucket:
        if partitions is None or int(partitions) <= 0:
            raise ValueError("HASH partition table requires partitions > 0")
        if part_col not in schema.names:
            raise ValueError(f"Partition column {part_col!r} missing from schema of {table_name!r}")

    uk, dist_keys, buckets = infer_table_keys_and_buckets(
        table_name,
        schema,
        partition_column=part_col,
        partition_type=part_kind,
        partitions=partitions,
        unique_keys=unique_keys,
    )

    # Doris UNIQUE KEY requires key columns to be the exact prefix of physical table columns.
    key_set = set(uk)
    ordered_fields: List[pa.Field] = [schema.field(k) for k in uk]
    ordered_fields.extend(f for f in schema if f.name not in key_set)

    col_defs: List[str] = []
    physical_cols: List[str] = []
    for field in ordered_fields:
        is_key = field.name in key_set
        doris_type = arrow_type_to_doris_sql(field.type, is_key=is_key)
        null_sql = "NULL" if field.nullable else "NOT NULL"
        col_defs.append(f"    {quote_ident(field.name)} {doris_type} {null_sql}")
        physical_cols.append(field.name)

    if has_dldb_bucket:
        col_defs.append(f'    {quote_ident(HIDDEN_BUCKET_COL)} SMALLINT NOT NULL DEFAULT "0"')
        physical_cols.append(HIDDEN_BUCKET_COL)

    idx_defs: List[str] = []
    indexed_cols: set[str] = set()
    profile = KNOWN_TABLE_PROFILES.get(table_name)
    if profile is not None:
        for col in profile.inverted_index_cols:
            if col in schema.names and col not in indexed_cols:
                idx_name = quote_ident(index_identifier_for_column(col))
                idx_defs.append(f"    INDEX {idx_name} ({quote_ident(col)}) USING INVERTED")
                indexed_cols.add(col)
        for col in profile.ngram_bf_cols:
            if col in schema.names:
                idx_name = quote_ident(f"idx_ngram_{col}")
                idx_defs.append(
                    f'    INDEX {idx_name} ({quote_ident(col)}) USING NGRAM_BF PROPERTIES("gram_size" = "3", "bf_size" = "256")'
                )

    if part_col and part_col in schema.names and part_col not in indexed_cols:
        idx_name = quote_ident(index_identifier_for_column(part_col))
        idx_defs.append(f"    INDEX {idx_name} ({quote_ident(part_col)}) USING INVERTED")
        indexed_cols.add(part_col)

    if has_dldb_bucket:
        idx_defs.append(
            f"    INDEX {quote_ident('idx___dldb_bucket')} ({quote_ident(HIDDEN_BUCKET_COL)}) USING INVERTED"
        )

    body_lines = ",\n".join(col_defs + idx_defs)
    uk_sql = ", ".join(quote_ident(k) for k in uk)
    dist_sql = ", ".join(quote_ident(k) for k in dist_keys)

    ddl_sql = (
        f"CREATE TABLE {quote_ident(table_name)} (\n"
        f"{body_lines}\n"
        f") UNIQUE KEY({uk_sql})\n"
        f"DISTRIBUTED BY HASH({dist_sql}) BUCKETS {buckets}\n"
        f"PROPERTIES (\n"
        f'    "enable_unique_key_merge_on_write" = "true",\n'
        f'    "compression" = "ZSTD",\n'
        f'    "inverted_index_storage_format" = "V2",\n'
        f'    "group_commit_interval_ms" = "100",\n'
        f'    "group_commit_data_bytes" = "67108864"\n'
        f")"
    )

    return CreateTablePlan(
        table_name=table_name,
        logical_schema=schema,
        physical_columns=tuple(physical_cols),
        unique_keys=uk,
        distribution_keys=dist_keys,
        buckets=buckets,
        has_dldb_bucket=has_dldb_bucket,
        ddl_sql=ddl_sql,
    )
