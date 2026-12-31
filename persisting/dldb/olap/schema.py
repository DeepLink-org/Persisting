from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

import pyarrow as pa

from dldb.olap.client import quote_ident
from dldb.olap.dialects import DORIS_DIALECT, EngineDialect

HIDDEN_BUCKET_COL = "__dldb_bucket"
CATALOG_TABLE_NAME = "__dldb_information_schema"
DEFAULT_KEY_VARCHAR_LEN = 1024
DEFAULT_PHYSICAL_BUCKETS = 8
DEFAULT_NON_HASH_PHYSICAL_BUCKETS = 4
MAX_INFERRED_PHYSICAL_BUCKETS = 64

# Doris CREATE TABLE key models: UNIQUE KEY / DUPLICATE KEY / AGGREGATE KEY
DEFAULT_KEYS_TYPE = "UNIQUE"
SUPPORTED_KEYS_TYPES = frozenset({"UNIQUE", "DUPLICATE", "AGGREGATE"})

DEFAULT_TABLE_PROPERTIES: Dict[str, str] = {
    "compression": "ZSTD",
    "inverted_index_storage_format": "V2",
    "group_commit_interval_ms": "100",
    "group_commit_data_bytes": "67108864",
}

# Applied only for UNIQUE KEY tables unless overridden via ``properties``.
DEFAULT_UNIQUE_MOW_PROPERTY: Dict[str, str] = {
    "enable_unique_key_merge_on_write": "true",
}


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
    keys_type: str = DEFAULT_KEYS_TYPE


def arrow_type_to_sql(pa_type: pa.DataType, *, is_key: bool = False) -> str:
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
        elem_sql = arrow_type_to_sql(pa_type.value_type, is_key=False)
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


def _validate_key_columns(
    table_name: str,
    schema: pa.Schema,
    columns: Sequence[str],
    *,
    kind: str,
) -> Tuple[str, ...]:
    if not columns:
        raise ValueError(f"{kind} must contain at least one column for table {table_name!r}")
    field_names = set(schema.names)
    resolved: List[str] = []
    seen: set[str] = set()
    for col in columns:
        if not isinstance(col, str) or not col.strip():
            raise ValueError(f"Invalid {kind} column {col!r} for table {table_name!r}")
        name = col.strip()
        if name not in field_names:
            raise ValueError(f"{kind} column {name!r} not in schema of {table_name!r}")
        if name in seen:
            raise ValueError(f"Duplicate {kind} column {name!r} for table {table_name!r}")
        field = schema.field(name)
        if not _is_valid_key_arrow_type(field.type):
            raise ValueError(
                f"{kind} column {name!r} has unsupported Arrow type {field.type} "
                f"for Doris UNIQUE KEY / distribution on table {table_name!r}"
            )
        seen.add(name)
        resolved.append(name)
    return tuple(resolved)


def infer_table_keys_and_buckets(
    table_name: str,
    schema: pa.Schema,
    *,
    partition_column: Optional[str] = None,
    partition_type: Optional[str] = "VALUE",
    partitions: Optional[int] = -1,
    unique_keys: Optional[Sequence[str]] = None,
    distribution_keys: Optional[Sequence[str]] = None,
    buckets: Optional[int] = None,
) -> Tuple[Tuple[str, ...], Tuple[str, ...], int]:
    """Resolve UNIQUE KEY, distribution keys, and physical Doris buckets.

    Explicit ``buckets`` always wins and stays independent of logical
    ``partitions`` (HASH routing via ``stable_hash % partitions``).

    When ``buckets`` is omitted and no table profile applies, fall back to the
    original dldb HASH partition default:
    ``max(1, min(64, partitions))`` for HASH tables, otherwise 4 / 8.
    """
    field_names = set(schema.names)
    profile = KNOWN_TABLE_PROFILES.get(table_name)
    profile_usable = profile is not None and all(k in field_names for k in profile.unique_keys)
    part_col = (partition_column or "").strip() or None
    part_kind = (partition_type or "").strip().upper()

    if unique_keys is not None:
        uk = _validate_key_columns(table_name, schema, unique_keys, kind="unique_keys")
    elif profile_usable:
        uk = profile.unique_keys
    else:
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

    if distribution_keys is not None:
        dist_keys = _validate_key_columns(
            table_name, schema, distribution_keys, kind="distribution_keys"
        )
    elif unique_keys is None and profile_usable:
        dist_keys = profile.distribution_keys
    else:
        dist_keys = uk

    uk_set = set(uk)
    missing_dist = [c for c in dist_keys if c not in uk_set]
    if missing_dist:
        raise ValueError(
            f"distribution_keys {missing_dist!r} must be a subset of unique_keys {list(uk)!r} "
            f"for table {table_name!r}"
        )

    if buckets is not None:
        physical_buckets = int(buckets)
        if physical_buckets <= 0:
            raise ValueError(f"buckets must be > 0, got {buckets!r}")
    elif unique_keys is None and profile_usable:
        physical_buckets = profile.buckets
    elif (
        (unique_keys is not None or part_kind == "HASH")
        and partitions is not None
        and int(partitions) > 0
    ):
        # Original dldb HASH partition strategy: physical tablets follow
        # logical partition cardinality, clamped to Doris practical max.
        physical_buckets = max(1, min(MAX_INFERRED_PHYSICAL_BUCKETS, int(partitions)))
    elif unique_keys is not None:
        physical_buckets = DEFAULT_PHYSICAL_BUCKETS
    else:
        physical_buckets = DEFAULT_NON_HASH_PHYSICAL_BUCKETS

    return uk, dist_keys, physical_buckets


def index_identifier_for_column(column: str) -> str:
    return f"{column}_idx"


def normalize_keys_type(keys_type: Optional[str], dialect: EngineDialect = DORIS_DIALECT) -> str:
    """Normalize engine key-model name to UNIQUE/PRIMARY / DUPLICATE / AGGREGATE."""
    if keys_type is None or str(keys_type).strip() == "":
        return dialect.default_keys_type
    raw = str(keys_type).strip().upper().replace("-", " ").replace("_", " ")
    raw = " ".join(raw.split())
    if raw.endswith(" KEY"):
        raw = raw[: -len(" KEY")].strip()
    if dialect.unique_alias and raw == "UNIQUE":
        raw = dialect.unique_alias
    if raw not in dialect.supported_keys_types:
        raise ValueError(
            f"Unsupported keys_type={keys_type!r}; expected one of "
            f"{sorted(dialect.supported_keys_types)}"
        )
    return raw


def _merge_table_properties(
    properties: Optional[Dict[str, str]],
    *,
    keys_type: str = DEFAULT_KEYS_TYPE,
    dialect: EngineDialect = DORIS_DIALECT,
) -> Dict[str, str]:
    merged = dict(dialect.table_properties)
    if keys_type in {"UNIQUE", "PRIMARY"}:
        merged.update(dialect.key_table_properties)
    if not properties:
        return merged
    for key, value in properties.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"Invalid table property key: {key!r}")
        if value is None:
            raise ValueError(f"Table property {key!r} value cannot be None")
        merged[key.strip()] = str(value)
    return merged


def compile_create_table_plan(
    table_name: str,
    schema: pa.Schema,
    *,
    partition_column: Optional[str] = None,
    partition_type: Optional[str] = "VALUE",
    partitions: Optional[int] = -1,
    unique_keys: Optional[Sequence[str]] = None,
    distribution_keys: Optional[Sequence[str]] = None,
    buckets: Optional[int] = None,
    properties: Optional[Dict[str, str]] = None,
    keys_type: Optional[str] = None,
    dialect: EngineDialect = DORIS_DIALECT,
) -> CreateTablePlan:
    if not table_name:
        raise ValueError("table_name cannot be empty")
    if schema is None or len(schema) == 0:
        raise ValueError("schema cannot be empty")

    resolved_keys_type = normalize_keys_type(keys_type, dialect=dialect)

    part_col = (partition_column or "").strip() or None
    part_kind = (partition_type or "").strip().upper() if part_col else ""
    has_dldb_bucket = bool(part_col and part_kind == "HASH")
    if has_dldb_bucket:
        if partitions is None or int(partitions) <= 0:
            raise ValueError("HASH partition table requires partitions > 0")
        if part_col not in schema.names:
            raise ValueError(f"Partition column {part_col!r} missing from schema of {table_name!r}")

    uk, dist_keys, physical_buckets = infer_table_keys_and_buckets(
        table_name,
        schema,
        partition_column=part_col,
        partition_type=part_kind,
        partitions=partitions,
        unique_keys=unique_keys,
        distribution_keys=distribution_keys,
        buckets=buckets,
    )

    # Doris key columns must be the exact prefix of physical table columns.
    key_set = set(uk)
    ordered_fields: List[pa.Field] = [schema.field(k) for k in uk]
    ordered_fields.extend(f for f in schema if f.name not in key_set)

    col_defs: List[str] = []
    physical_cols: List[str] = []
    for field in ordered_fields:
        is_key = field.name in key_set
        doris_type = arrow_type_to_sql(field.type, is_key=is_key)
        if resolved_keys_type in {"UNIQUE", "PRIMARY"} and is_key:
            # Key columns must be NOT NULL even when Arrow marks them nullable.
            null_sql = "NOT NULL"
        else:
            null_sql = "NULL" if field.nullable else "NOT NULL"
        # AGGREGATE KEY value columns need an aggregation function; default REPLACE.
        agg_sql = ""
        if resolved_keys_type == "AGGREGATE" and not is_key:
            agg_sql = " REPLACE"
        col_defs.append(f"    {quote_ident(field.name)} {doris_type}{agg_sql} {null_sql}")
        physical_cols.append(field.name)

    if has_dldb_bucket:
        bucket_agg = " REPLACE" if resolved_keys_type == "AGGREGATE" else ""
        col_defs.append(
            f'    {quote_ident(HIDDEN_BUCKET_COL)} SMALLINT{bucket_agg} NOT NULL DEFAULT "0"'
        )
        physical_cols.append(HIDDEN_BUCKET_COL)

    idx_defs: List[str] = []
    indexed_cols: set[str] = set()
    if dialect.emit_create_table_indexes:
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
    props = _merge_table_properties(properties, keys_type=resolved_keys_type, dialect=dialect)
    prop_lines = ",\n".join(f'    "{key}" = "{value}"' for key, value in props.items())
    key_clause = f"{resolved_keys_type} KEY({uk_sql})"

    ddl_sql = (
        f"CREATE TABLE {quote_ident(table_name)} (\n"
        f"{body_lines}\n"
        f") {key_clause}\n"
        f"DISTRIBUTED BY HASH({dist_sql}) BUCKETS {physical_buckets}\n"
        f"PROPERTIES (\n"
        f"{prop_lines}\n"
        f")"
    )

    return CreateTablePlan(
        table_name=table_name,
        logical_schema=schema,
        physical_columns=tuple(physical_cols),
        unique_keys=uk,
        distribution_keys=dist_keys,
        buckets=physical_buckets,
        has_dldb_bucket=has_dldb_bucket,
        ddl_sql=ddl_sql,
        keys_type=resolved_keys_type,
    )
