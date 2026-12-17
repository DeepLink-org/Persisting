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
    assert plan.buckets == 64
    assert plan.keys_type == "UNIQUE"
    assert plan.has_dldb_bucket is True
    # Key columns must come first, use VARCHAR(1024), and are forced NOT NULL
    assert "`job_id` VARCHAR(1024) NOT NULL" in plan.ddl_sql
    assert "`id` VARCHAR(1024) NOT NULL" in plan.ddl_sql
    assert plan.ddl_sql.index("`job_id` VARCHAR(1024)") < plan.ddl_sql.index("`dataset_type` STRING")
    assert "`__dldb_bucket` SMALLINT NOT NULL" in plan.ddl_sql
    assert "`messages` STRING" in plan.ddl_sql
    assert "`tags` ARRAY<STRING>" in plan.ddl_sql
    assert "UNIQUE KEY(`job_id`, `id`)" in plan.ddl_sql
    assert "DISTRIBUTED BY HASH(`job_id`, `id`) BUCKETS 64" in plan.ddl_sql
    assert '"enable_unique_key_merge_on_write" = "true"' in plan.ddl_sql
    assert '"compression" = "ZSTD"' in plan.ddl_sql
    assert '"inverted_index_storage_format" = "V2"' in plan.ddl_sql
    assert '"group_commit_data_bytes" = "67108864"' in plan.ddl_sql
    assert "NGRAM_BF" not in plan.ddl_sql


def test_compile_ddl_default_keys_type_is_unique_mow():
    from dldb.doris.schema import compile_create_table_plan

    plan = compile_create_table_plan(
        table_name="etl_state",
        schema=ETL_STATE_SCHEMA,
        unique_keys=["id"],
    )
    assert plan.keys_type == "UNIQUE"
    assert "UNIQUE KEY(`id`)" in plan.ddl_sql
    assert '"enable_unique_key_merge_on_write" = "true"' in plan.ddl_sql


def test_compile_ddl_keys_type_duplicate_matches_doris_clause():
    from dldb.doris.schema import compile_create_table_plan

    plan = compile_create_table_plan(
        table_name="dup_events",
        schema=ETL_STATE_SCHEMA,
        keys_type="DUPLICATE KEY",
        unique_keys=["id"],
    )
    assert plan.keys_type == "DUPLICATE"
    assert "DUPLICATE KEY(`id`)" in plan.ddl_sql
    assert "UNIQUE KEY" not in plan.ddl_sql
    assert "enable_unique_key_merge_on_write" not in plan.ddl_sql


def test_compile_ddl_keys_type_aggregate_defaults_value_replace():
    from dldb.doris.schema import compile_create_table_plan

    plan = compile_create_table_plan(
        table_name="agg_state",
        schema=ETL_STATE_SCHEMA,
        keys_type="AGGREGATE",
        unique_keys=["id"],
    )
    assert plan.keys_type == "AGGREGATE"
    assert "AGGREGATE KEY(`id`)" in plan.ddl_sql
    assert "`status` STRING REPLACE" in plan.ddl_sql
    assert "`watermark_ms` BIGINT REPLACE" in plan.ddl_sql
    assert "enable_unique_key_merge_on_write" not in plan.ddl_sql


def test_compile_ddl_rejects_unsupported_keys_type():
    from dldb.doris.schema import compile_create_table_plan

    with pytest.raises(ValueError, match="Unsupported keys_type"):
        compile_create_table_plan(
            table_name="bad",
            schema=ETL_STATE_SCHEMA,
            keys_type="PRIMARY",
            unique_keys=["id"],
        )


def test_compile_ddl_explicit_keys_keep_logical_partitions_and_physical_buckets_apart():
    from dldb.doris.schema import compile_create_table_plan

    plan = compile_create_table_plan(
        table_name="custom_landing",
        schema=WT_LANDING_SCHEMA,
        unique_keys=["job_id", "id"],
        distribution_keys=["job_id", "id"],
        buckets=64,
        partition_column="sub_job_id",
        partition_type="HASH",
        partitions=128,
        properties={"compression": "LZ4"},
    )
    assert plan.unique_keys == ("job_id", "id")
    assert plan.distribution_keys == ("job_id", "id")
    assert plan.buckets == 64
    assert plan.has_dldb_bucket is True
    assert "DISTRIBUTED BY HASH(`job_id`, `id`) BUCKETS 64" in plan.ddl_sql
    assert "BUCKETS 128" not in plan.ddl_sql
    assert "`job_id` VARCHAR(1024) NOT NULL" in plan.ddl_sql
    assert '"compression" = "LZ4"' in plan.ddl_sql
    assert '"enable_unique_key_merge_on_write" = "true"' in plan.ddl_sql


def test_compile_ddl_rejects_distribution_keys_outside_unique_keys():
    from dldb.doris.schema import compile_create_table_plan

    with pytest.raises(ValueError, match="subset of unique_keys"):
        compile_create_table_plan(
            table_name="custom_landing",
            schema=WT_LANDING_SCHEMA,
            unique_keys=["id"],
            distribution_keys=["job_id"],
            buckets=8,
        )


def test_compile_ddl_infers_physical_buckets_from_hash_partitions_when_omitted():
    from dldb.doris.schema import compile_create_table_plan

    # Original dldb HASH strategy: max(1, min(64, partitions)) when buckets omitted.
    plan = compile_create_table_plan(
        table_name="anonymous_hash_table",
        schema=WT_LANDING_SCHEMA,
        unique_keys=["job_id", "id"],
        partition_column="sub_job_id",
        partition_type="HASH",
        partitions=128,
    )
    assert plan.buckets == 64
    assert "DISTRIBUTED BY HASH(`job_id`, `id`) BUCKETS 64" in plan.ddl_sql
    assert "BUCKETS 128" not in plan.ddl_sql


def test_compile_ddl_explicit_buckets_override_hash_partition_inference():
    from dldb.doris.schema import compile_create_table_plan

    plan = compile_create_table_plan(
        table_name="anonymous_hash_table",
        schema=WT_LANDING_SCHEMA,
        unique_keys=["job_id", "id"],
        buckets=32,
        partition_column="sub_job_id",
        partition_type="HASH",
        partitions=128,
    )
    assert plan.buckets == 32
    assert "BUCKETS 32" in plan.ddl_sql
    assert "BUCKETS 64" not in plan.ddl_sql
    assert "BUCKETS 128" not in plan.ddl_sql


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
        unique_keys=["job_id", "id"],
        distribution_keys=["job_id", "id"],
        buckets=64,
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

    rec = doris_session.schema_table.get("wt_landing")
    assert rec.unique_keys == ("job_id", "id")
    assert rec.partitions == 128

    rows, _ = doris_session.client.query_tuples("SHOW CREATE TABLE `wt_landing`")
    ddl = " ".join(str(rows[0][1]).lower().split())
    assert "unique key(`job_id`, `id`)" in ddl
    assert "distributed by hash(`job_id`, `id`) buckets 64" in ddl
    assert "`job_id` varchar(1024) not null" in ddl

    # Duplicate create in mode='create' must raise ValueError
    with pytest.raises(ValueError, match="already exists"):
        doris_session.create_table(
            "wt_landing",
            WT_LANDING_SCHEMA,
            mode="create",
            unique_keys=["job_id", "id"],
            buckets=64,
            partition_column="sub_job_id",
            partition_type="HASH",
            partitions=128,
        )

    # Overwrite mode succeeds
    doris_session.create_table("etl_state", ETL_STATE_SCHEMA, unique_keys=["id"])
    assert doris_session.get_schema("etl_state") == ETL_STATE_SCHEMA
    doris_session.create_table(
        "etl_state", ETL_STATE_SCHEMA, mode="overwrite", unique_keys=["id"]
    )
    assert doris_session.get_schema("etl_state") == ETL_STATE_SCHEMA

    # add_columns updates both physical Doris table and stored Arrow schema
    doris_session.add_columns("etl_state", [pa.field("extra_note", pa.large_string())])
    updated = doris_session.get_schema("etl_state")
    assert updated.field("extra_note").type == pa.large_string()

    doris_session.drop_table("etl_state")
    assert doris_session.table_exists("etl_state") is False


@pytest.mark.doris_e2e
def test_e2e_create_mode_does_not_drop_orphan_physical_table(doris_session):
    """Catalog miss + physical table present must not FORCE-drop on mode=create."""
    from dldb.doris.client import quote_ident

    orphan = "orphan_physical_only"
    doris_session.client.execute(
        f"""
        CREATE TABLE {quote_ident(orphan)} (
            `id` VARCHAR(64) NOT NULL,
            `msg` VARCHAR(64) NULL
        ) UNIQUE KEY(`id`)
        DISTRIBUTED BY HASH(`id`) BUCKETS 1
        PROPERTIES ("enable_unique_key_merge_on_write" = "true")
        """
    )
    doris_session.client.execute(
        f"INSERT INTO {quote_ident(orphan)} (`id`, `msg`) VALUES ('keep-me', 'alive')"
    )
    assert doris_session.schema_table.exist(orphan) is False
    assert doris_session._physical_table_exists(orphan) is True

    with pytest.raises(ValueError, match="already exists"):
        doris_session.create_table(
            orphan,
            ETL_STATE_SCHEMA,
            mode="create",
            unique_keys=["id"],
        )

    # Orphan physical table and its rows must still be intact
    assert doris_session._physical_table_exists(orphan) is True
    rows, _ = doris_session.client.query_tuples(
        f"SELECT `id`, `msg` FROM {quote_ident(orphan)}"
    )
    assert rows == [("keep-me", "alive")]

    # Explicit overwrite is allowed to replace it
    doris_session.create_table(
        orphan,
        ETL_STATE_SCHEMA,
        mode="overwrite",
        unique_keys=["id"],
    )
    assert doris_session.table_exists(orphan) is True
    assert doris_session.get_schema(orphan) == ETL_STATE_SCHEMA
