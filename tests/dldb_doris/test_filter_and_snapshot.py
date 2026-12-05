from __future__ import annotations

from dataclasses import replace

import pandas as pd
import pyarrow as pa
import pytest

from dldb.doris.session import DorisSession
from dldb.utils import stable_hash


READ_SCHEMA = pa.schema(
    [
        pa.field("dataset_type", pa.string(), nullable=False),
        pa.field("dt", pa.string(), nullable=False),
        pa.field("id", pa.string(), nullable=False),
        pa.field("created_at", pa.int64(), nullable=False),
        pa.field("source_updated_at", pa.int64(), nullable=False),
        pa.field("job_id", pa.string(), nullable=True),
        pa.field("sub_job_id", pa.string(), nullable=True),
        pa.field("search_text", pa.string()),
        pa.field("tags", pa.list_(pa.string())),
        pa.field("messages", pa.large_string()),
    ]
)


@pytest.mark.doris_e2e
def test_e2e_filter_flight_sql_vs_mysql_fallback_and_empty_schema(doris_session):
    doris_session.create_table(
        "wt_serving",
        READ_SCHEMA,
        partition_column="job_id",
        partition_type="HASH",
        partitions=16,
    )

    # 0-row filter must still return exact logical columns (without __dldb_bucket)
    empty_df = doris_session.filter("wt_serving", "id IS NOT NULL", checkout_latest=True)
    assert list(empty_df.columns) == list(READ_SCHEMA.names)
    assert len(empty_df) == 0

    df = pd.DataFrame(
        {
            "dataset_type": ["rl", "rl", "sft"],
            "dt": ["20261201", "20261202", "20261203"],
            "id": ["s1", "s2", "s3"],
            "created_at": [10, 30, 20],
            "source_updated_at": [100, 300, 200],
            "job_id": ["job-1", "job-1", "job-2"],
            "sub_job_id": ["job-1", "job-1", "job-2"],
            "search_text": ["found cve-2026-0001 exploit", "benign trace", "cve-2026-9999 patch"],
            "tags": [["sec", "rl"], ["benign"], ["sec", "sft"]],
            "messages": ['{"m":1}', '{"m":2}', '{"m":3}'],
        }
    )
    doris_session.add("wt_serving", df)

    flight_res = doris_session.filter(
        "wt_serving",
        "array_has_any(tags, ['sec']) AND search_text LIKE '%cve%'",
        columns=["id", "created_at", "tags"],
        order_by="created_at",
        ascending=False,
        checkout_latest=True,
    )
    assert list(flight_res.columns) == ["id", "created_at", "tags"]
    assert list(flight_res["id"]) == ["s3", "s1"]

    # Verify PyMySQL fallback produces identical DataFrame
    mysql_only_cfg = replace(doris_session.doris_config, enable_flight_sql=False)
    mysql_session = DorisSession(mysql_only_cfg, auto_create_db=False)
    try:
        mysql_res = mysql_session.filter(
            "wt_serving",
            "array_has_any(tags, ['sec']) AND search_text LIKE '%cve%'",
            columns=["id", "created_at", "tags"],
            order_by="created_at",
            ascending=False,
            checkout_latest=True,
        )
        assert list(mysql_res.columns) == ["id", "created_at", "tags"]
        assert list(mysql_res["id"]) == ["s3", "s1"]
        assert list(mysql_res.iloc[0]["tags"]) == ["sec", "sft"]
    finally:
        mysql_session.shutdown()


@pytest.mark.doris_e2e
def test_e2e_value_partition_filter_and_list_partitions(doris_session):
    val_schema = pa.schema(
        [
            pa.field("id", pa.int64(), nullable=False),
            pa.field("name", pa.string()),
            pa.field("dt", pa.string(), nullable=False),
        ]
    )
    doris_session.create_table(
        "events",
        val_schema,
        partition_column="dt",
        partition_type="VALUE",
    )
    doris_session.add(
        "events",
        pd.DataFrame(
            {
                "id": [1, 2, 3],
                "name": ["d1", "d2", "d3"],
                "dt": ["20260101", "20260102", "20260103"],
            }
        ),
    )

    tbl = doris_session._get_table("events")
    assert sorted(tbl.list_partitions()) == ["20260101", "20260102", "20260103"]
    assert doris_session.count_rows("events", partition="20260102") == 1

    r_cond = doris_session.filter(
        "events",
        "id IS NOT NULL",
        partition_cond="dt >= '20260102'",
        order_by="id",
        checkout_latest=True,
    )
    assert list(r_cond["id"]) == [2, 3]


@pytest.mark.doris_e2e
def test_e2e_etl_cross_page_snapshot_isolation_under_concurrent_writes(doris_session):
    schema = pa.schema(
        [
            pa.field("id", pa.string(), nullable=False),
            pa.field("job_id", pa.string(), nullable=False),
            pa.field("source_updated_at", pa.int64(), nullable=False),
            pa.field("payload", pa.large_string()),
        ]
    )
    doris_session.create_table(
        "wt_landing",
        schema,
        partition_column="job_id",
        partition_type="HASH",
        partitions=8,
    )

    job = "job-snap"
    bucket = stable_hash(job) % 8
    initial_n = 120
    doris_session.add(
        "wt_landing",
        pd.DataFrame(
            {
                "id": [f"row-{i:04d}" for i in range(initial_n)],
                "job_id": [job] * initial_n,
                "source_updated_at": [1000] * initial_n,
                "payload": [f"v1-{i}" for i in range(initial_n)],
            }
        ),
    )

    # ETL Page 1 opens snapshot via checkout_latest=True
    page1 = doris_session.filter(
        "wt_landing",
        "source_updated_at >= 1000",
        partitions=[bucket],
        order_by="id",
        limit=50,
        offset=0,
        checkout_latest=True,
    )
    assert len(page1) == 50
    assert list(page1["id"]) == [f"row-{i:04d}" for i in range(0, 50)]

    # Concurrent writer inserts row-0000a (which sorts BEFORE row-0001!), deletes row-0060, and mutates row-0080!
    writer = DorisSession(doris_session.doris_config, auto_create_db=False)
    try:
        writer.add(
            "wt_landing",
            pd.DataFrame(
                {
                    "id": ["row-0000a"],
                    "job_id": [job],
                    "source_updated_at": [2000],
                    "payload": ["concurrent-insert"],
                }
            ),
        )
        writer.delete("wt_landing", "job_id = 'job-snap' AND id = 'row-0060'")
        writer.update(
            "wt_landing",
            where="job_id = 'job-snap' AND id = 'row-0080'",
            values={"payload": "mutated-v2"},
        )
    finally:
        writer.shutdown()

    # ETL Page 2 & Page 3 read with checkout_latest=False -> MUST observe the exact frozen snapshot from Page 1!
    page2 = doris_session.filter(
        "wt_landing",
        "source_updated_at >= 1000",
        partitions=[bucket],
        order_by="id",
        limit=50,
        offset=50,
        checkout_latest=False,
    )
    page3 = doris_session.filter(
        "wt_landing",
        "source_updated_at >= 1000",
        partitions=[bucket],
        order_by="id",
        limit=50,
        offset=100,
        checkout_latest=False,
    )
    combined_ids = list(page1["id"]) + list(page2["id"]) + list(page3["id"])
    assert combined_ids == [f"row-{i:04d}" for i in range(initial_n)]
    row_80 = page2[page2["id"] == "row-0080"]
    assert row_80.iloc[0]["payload"] == "v1-80"

    # A fresh checkout_latest=True immediately sees the concurrent writer's updates!
    fresh = doris_session.filter(
        "wt_landing",
        "source_updated_at >= 1000",
        partitions=[bucket],
        order_by="id",
        checkout_latest=True,
    )
    assert "row-0000a" in set(fresh["id"])
    assert "row-0060" not in set(fresh["id"])
    assert fresh[fresh["id"] == "row-0080"].iloc[0]["payload"] == "mutated-v2"
