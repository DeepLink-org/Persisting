from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, FrozenSet, Optional, Tuple


DORIS_STRONG_META_HINT = (
    "/*+ SET_VAR(cloud_partition_version_cache_ttl_ms=0, "
    "cloud_table_version_cache_ttl_ms=0, enable_strong_consistency_read=true) */ "
)
DORIS_STRONG_READ_TOPN_HINT = (
    "/*+ SET_VAR("
    "cloud_partition_version_cache_ttl_ms=0, "
    "cloud_table_version_cache_ttl_ms=0, "
    "enable_strong_consistency_read=true, "
    "topn_opt_limit_threshold=16384, "
    "topn_lazy_materialization_threshold=16384"
    ") */ "
)
DORIS_DEFAULT_TOPN_HINT = (
    "/*+ SET_VAR("
    "topn_opt_limit_threshold=16384, "
    "topn_lazy_materialization_threshold=16384"
    ") */ "
)


@dataclass(frozen=True)
class EngineDialect:
    name: str
    sqlglot_name: str
    default_keys_type: str
    supported_keys_types: FrozenSet[str]
    unique_alias: Optional[str]
    table_properties: Dict[str, str]
    key_table_properties: Dict[str, str]
    emit_create_table_indexes: bool
    catalog_key_model: str
    catalog_properties_sql: str
    strong_meta_hint: str
    strong_read_hint: str
    strong_read_topn_hint: str
    default_topn_hint: str
    scalar_index_using: str
    scalar_index_if_not_exists: bool
    default_index_type: str
    fts_enabled: bool
    fts_unsupported_message: str
    show_alter_include_db: bool
    stream_partial_header: str
    load_state_keys: Tuple[str, ...]
    allow_group_commit: bool
    rewrite_cn_http_port: bool
    sql_write_fallback: bool
    partial_update_session_var: str
    export_style: str
    drop_force: bool


DORIS_DIALECT = EngineDialect(
    name="doris",
    sqlglot_name="doris",
    default_keys_type="UNIQUE",
    supported_keys_types=frozenset({"UNIQUE", "DUPLICATE", "AGGREGATE"}),
    unique_alias=None,
    table_properties={
        "compression": "ZSTD",
        "inverted_index_storage_format": "V2",
        "group_commit_interval_ms": "100",
        "group_commit_data_bytes": "67108864",
    },
    key_table_properties={"enable_unique_key_merge_on_write": "true"},
    emit_create_table_indexes=True,
    catalog_key_model="UNIQUE",
    catalog_properties_sql='"enable_unique_key_merge_on_write" = "true"',
    strong_meta_hint=DORIS_STRONG_META_HINT,
    strong_read_hint=DORIS_STRONG_META_HINT,
    strong_read_topn_hint=DORIS_STRONG_READ_TOPN_HINT,
    default_topn_hint=DORIS_DEFAULT_TOPN_HINT,
    scalar_index_using="INVERTED",
    scalar_index_if_not_exists=True,
    default_index_type="INVERTED",
    fts_enabled=True,
    fts_unsupported_message="",
    show_alter_include_db=False,
    stream_partial_header="partial_columns",
    load_state_keys=("data",),
    allow_group_commit=True,
    rewrite_cn_http_port=False,
    sql_write_fallback=False,
    partial_update_session_var="enable_unique_key_partial_update",
    export_style="outfile",
    drop_force=True,
)

STARROCKS_DIALECT = EngineDialect(
    name="starrocks",
    sqlglot_name="starrocks",
    default_keys_type="PRIMARY",
    supported_keys_types=frozenset({"PRIMARY", "UNIQUE", "DUPLICATE", "AGGREGATE"}),
    unique_alias="PRIMARY",
    table_properties={
        "compression": "LZ4",
        "replication_num": "1",
    },
    key_table_properties={
        "enable_persistent_index": "true",
        "persistent_index_type": "CLOUD_NATIVE",
    },
    emit_create_table_indexes=False,
    catalog_key_model="PRIMARY",
    catalog_properties_sql=(
        '"replication_num" = "1",\n'
        '                    "enable_persistent_index" = "true",\n'
        '                    "persistent_index_type" = "CLOUD_NATIVE"'
    ),
    strong_meta_hint="",
    strong_read_hint="",
    strong_read_topn_hint="",
    default_topn_hint="",
    scalar_index_using="BITMAP",
    scalar_index_if_not_exists=False,
    default_index_type="BITMAP",
    fts_enabled=False,
    fts_unsupported_message=(
        "StarRocks shared-data clusters do not support inverted/GIN full-text indexes"
    ),
    show_alter_include_db=True,
    stream_partial_header="partial_update",
    load_state_keys=("state", "State", "data"),
    allow_group_commit=False,
    rewrite_cn_http_port=True,
    sql_write_fallback=True,
    partial_update_session_var="enable_insert_partial_update",
    export_style="files",
    drop_force=True,
)


def dialect_of(obj) -> EngineDialect:
    dialect = getattr(obj, "dialect", None)
    if dialect is not None:
        return dialect
    config = getattr(obj, "config", None)
    dialect = getattr(config, "dialect", None)
    if dialect is not None:
        return dialect
    return DORIS_DIALECT


def use_stream_load(config, dialect: EngineDialect) -> bool:
    if not dialect.sql_write_fallback:
        return True
    return bool(getattr(config, "use_stream_load", False))
