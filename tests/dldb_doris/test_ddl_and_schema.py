from __future__ import annotations

import pyarrow as pa
import pytest


JSON_STRING_TYPE = pa.large_string()

WT_LANDING_SCHEMA = pa.schema(
    [
        pa.field("dataset_type", pa.string(), nullable=False),
        pa.field("dt", pa.string(), nullable=False),
        pa.field("id", pa.string(), nullable=False),
        pa.field("session_id", pa.string(), nullable=True),
        pa.field("created_at", pa.int64(), nullable=False),
        pa.field("source_updated_at", pa.int64(), nullable=False),
        pa.field("serving_updated_at", pa.int64(), nullable=True),
        pa.field("step_id", pa.int32()),
        pa.field("is_terminal", pa.bool_()),
        pa.field("env_id", pa.string(), nullable=True),
        pa.field("job_id", pa.string(), nullable=True),
        pa.field("sub_job_id", pa.string(), nullable=True),
        pa.field("is_truncated", pa.bool_(), nullable=True),
        pa.field("step_reward", pa.float32()),
        pa.field("reward", pa.float32()),
        pa.field("messages", JSON_STRING_TYPE),
        pa.field("response", JSON_STRING_TYPE),
        pa.field("search_text", pa.string()),
        pa.field("tags", pa.list_(pa.string())),
        pa.field("blob_manifest", pa.list_(pa.string())),
        pa.field("role", pa.string(), nullable=True),
        pa.field("weight_version", pa.int64(), nullable=True),
    ]
)

WT_ENV_CONFIG_SCHEMA = pa.schema(
    [
        pa.field("id", pa.int64(), nullable=False),
        pa.field("env_id", pa.string(), nullable=False),
        pa.field("job_id", pa.string(), nullable=False),
        pa.field("finished", pa.bool_(), nullable=False),
        pa.field("env_name", pa.string(), nullable=False),
        pa.field("created_at", pa.int64(), nullable=False),
    ]
)

ETL_STATE_SCHEMA = pa.schema(
    [
        pa.field("status", pa.string(), nullable=False),
        pa.field("id", pa.string(), nullable=False),
        pa.field("watermark_ms", pa.int64(), nullable=False),
    ]
)


def test_compile_ddl_wt_landing_fixes_key_order_and_distribution():
    from dldb.doris.schema import compile_create_table_plan

    plan = compile_create_table_plan(
        table_name="wt_landing",
        schema=WT_LANDING_SCHEMA,
        partition_column="sub_job_id",
        partition_type="HASH",
        partitions=128,
    )
    assert plan.unique_keys == ("job_id", "id")
    assert plan.distribution_keys == ("job_id", "id")
    assert plan.has_dldb_bucket is True
    # Key columns must come first in physical DDL and use VARCHAR(1024), never STRING
    assert "`job_id` VARCHAR(1024) NULL" in plan.ddl_sql
    assert "`id` VARCHAR(1024) NOT NULL" in plan.ddl_sql
    assert plan.ddl_sql.index("`job_id` VARCHAR(1024)") < plan.ddl_sql.index("`dataset_type` STRING")
    assert "`__dldb_bucket` SMALLINT NOT NULL" in plan.ddl_sql
    assert "`messages` STRING" in plan.ddl_sql
    assert "`tags` ARRAY<STRING>" in plan.ddl_sql
    assert "UNIQUE KEY(`job_id`, `id`)" in plan.ddl_sql
    assert "DISTRIBUTED BY HASH(`job_id`, `id`)" in plan.ddl_sql
    assert '"enable_unique_key_merge_on_write" = "true"' in plan.ddl_sql
    assert '"compression" = "ZSTD"' in plan.ddl_sql
    assert '"inverted_index_storage_format" = "V2"' in plan.ddl_sql
    assert '"group_commit_data_bytes" = "67108864"' in plan.ddl_sql
    assert "NGRAM_BF" not in plan.ddl_sql


def test_compile_ddl_wt_env_config_uses_env_id_distribution_and_job_id_index():
    from dldb.doris.schema import compile_create_table_plan

    plan = compile_create_table_plan(
        table_name="wt_env_config",
        schema=WT_ENV_CONFIG_SCHEMA,
        partition_column="job_id",
        partition_type="HASH",
        partitions=128,
    )
    assert plan.unique_keys == ("env_id",)
    assert plan.distribution_keys == ("env_id",)
    assert "UNIQUE KEY(`env_id`)" in plan.ddl_sql
    assert "DISTRIBUTED BY HASH(`env_id`)" in plan.ddl_sql
    assert "(`job_id`) USING INVERTED" in plan.ddl_sql


def test_compile_ddl_etl_state_infers_id_unique_key_when_omitted():
    from dldb.doris.schema import compile_create_table_plan

    plan = compile_create_table_plan(
        table_name="wt_etl_watermark_state",
        schema=ETL_STATE_SCHEMA,
        partition_column=None,
        partition_type="VALUE",
        partitions=-1,
    )
    assert plan.unique_keys == ("id",)
    assert plan.distribution_keys == ("id",)
    assert plan.has_dldb_bucket is False
    assert plan.ddl_sql.index("`id` VARCHAR(1024)") < plan.ddl_sql.index("`status` STRING")


@pytest.mark.doris_e2e
def test_e2e_create_table_strict_schema_roundtrip_and_modes(doris_session):
    doris_session.create_table(
        "wt_landing",
        WT_LANDING_SCHEMA,
        partition_column="sub_job_id",
        partition_type="HASH",
        partitions=128,
    )
    assert doris_session.table_exists("wt_landing") is True
    assert "wt_landing" in doris_session.list_tables()
    assert "__dldb_information_schema" not in doris_session.list_tables()

    # Strict pa.Schema equality check (exact column order, large_string, nullable)
    actual_schema = doris_session.get_schema("wt_landing")
    assert actual_schema == WT_LANDING_SCHEMA

    # Duplicate create in mode='create' must raise ValueError
    with pytest.raises(ValueError, match="already exists"):
        doris_session.create_table(
            "wt_landing",
            WT_LANDING_SCHEMA,
            mode="create",
            partition_column="sub_job_id",
            partition_type="HASH",
            partitions=128,
        )

    # Overwrite mode succeeds
    doris_session.create_table("etl_state", ETL_STATE_SCHEMA)
    assert doris_session.get_schema("etl_state") == ETL_STATE_SCHEMA
    doris_session.create_table("etl_state", ETL_STATE_SCHEMA, mode="overwrite")
    assert doris_session.get_schema("etl_state") == ETL_STATE_SCHEMA

    # add_columns updates both physical Doris table and stored Arrow schema
    doris_session.add_columns("etl_state", [pa.field("extra_note", pa.large_string())])
    updated = doris_session.get_schema("etl_state")
    assert updated.field("extra_note").type == pa.large_string()

    doris_session.drop_table("etl_state")
    assert doris_session.table_exists("etl_state") is False
