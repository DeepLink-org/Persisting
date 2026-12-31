from __future__ import annotations

import pyarrow as pa
import pytest

from dldb.olap.dialects import DORIS_DIALECT, STARROCKS_DIALECT
from dldb.olap.schema import compile_create_table_plan


SCHEMA = pa.schema(
    [
        pa.field("id", pa.string(), nullable=False),
        pa.field("msg", pa.string(), nullable=True),
    ]
)


def test_doris_ddl_keeps_unique_mow_and_inverted_index():
    plan = compile_create_table_plan(
        table_name="etl_state",
        schema=SCHEMA,
        unique_keys=["id"],
        partition_column="id",
        partition_type="HASH",
        partitions=4,
        dialect=DORIS_DIALECT,
    )
    assert plan.keys_type == "UNIQUE"
    assert "UNIQUE KEY(`id`)" in plan.ddl_sql
    assert '"enable_unique_key_merge_on_write" = "true"' in plan.ddl_sql
    assert "USING INVERTED" in plan.ddl_sql


def test_starrocks_ddl_uses_primary_key_without_create_table_indexes():
    plan = compile_create_table_plan(
        table_name="etl_state",
        schema=SCHEMA,
        unique_keys=["id"],
        partition_column="id",
        partition_type="HASH",
        partitions=4,
        dialect=STARROCKS_DIALECT,
    )
    assert plan.keys_type == "PRIMARY"
    assert "PRIMARY KEY(`id`)" in plan.ddl_sql
    assert "UNIQUE KEY" not in plan.ddl_sql
    assert '"enable_persistent_index" = "true"' in plan.ddl_sql
    assert "USING INVERTED" not in plan.ddl_sql


def test_starrocks_unique_alias_maps_to_primary():
    plan = compile_create_table_plan(
        table_name="etl_state",
        schema=SCHEMA,
        unique_keys=["id"],
        keys_type="UNIQUE",
        dialect=STARROCKS_DIALECT,
    )
    assert plan.keys_type == "PRIMARY"
    assert "PRIMARY KEY(`id`)" in plan.ddl_sql


def test_wrappers_keep_engine_specific_compile_defaults():
    from dldb.doris.schema import compile_create_table_plan as doris_plan
    from dldb.starrocks.schema import compile_create_table_plan as sr_plan

    d = doris_plan(table_name="t", schema=SCHEMA, unique_keys=["id"])
    s = sr_plan(table_name="t", schema=SCHEMA, unique_keys=["id"])
    assert "UNIQUE KEY(`id`)" in d.ddl_sql
    assert "PRIMARY KEY(`id`)" in s.ddl_sql


def test_starrocks_fts_is_rejected_offline():
    from dldb.starrocks.maintenance import execute_create_fts_index, execute_fts_search

    class _Client:
        dialect = STARROCKS_DIALECT
        config = type("cfg", (), {"database": "x"})()

    rec = type("rec", (), {"partition_column": None, "schema": SCHEMA, "table_name": "t"})()
    with pytest.raises(NotImplementedError, match="full-text"):
        execute_create_fts_index(client=_Client(), rec=rec, column="msg")
    with pytest.raises(NotImplementedError, match="full-text"):
        execute_fts_search(client=_Client(), rec=rec, query="hello")


def test_partial_update_session_variables():
    assert DORIS_DIALECT.partial_update_session_var == "enable_unique_key_partial_update"
    assert STARROCKS_DIALECT.partial_update_session_var == "enable_insert_partial_update"
    assert STARROCKS_DIALECT.sql_write_fallback is True
    assert DORIS_DIALECT.sql_write_fallback is False
