from __future__ import annotations

from datetime import timedelta
import uuid

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from loguru import logger

import dldb
from dldb.utils import stable_hash


@pytest.mark.doris_e2e
def test_e2e_create_scalar_index_coverage_and_partition_status(doris_session):
    schema = pa.schema(
        [
            pa.field("id", pa.int64(), nullable=False),
            pa.field("name", pa.string()),
            pa.field("bio", pa.string()),
            pa.field("job_id", pa.string(), nullable=False),
        ]
    )
    doris_session.create_table(
        "ht",
        schema,
        partition_column="job_id",
        partition_type="HASH",
        partitions=8,
    )
    job = "job-idx"
    bucket = stable_hash(job) % 8
    unmat_bucket = (bucket + 1) % 8

    doris_session.add(
        "ht",
        pd.DataFrame(
            {
                "id": [1, 2],
                "name": ["alice", "bob"],
                "bio": ["sec", "rl"],
                "job_id": [job, job],
            }
        ),
    )

    # Back-to-back index creations must wait for Doris Cloud SCHEMA_CHANGE and never collide
    doris_session.create_scalar_index("ht", "name", partition=bucket)
    doris_session.create_scalar_index("ht", "bio", partition=bucket)
    # Idempotent repeat must be a fast no-op
    doris_session.create_scalar_index("ht", "name", partition=bucket)

    indices = doris_session.list_indices("ht", partition=bucket)
    idx_names = {i.name for i in indices}
    assert "name_idx" in idx_names
    assert "bio_idx" in idx_names
    assert "idx___dldb_bucket" not in idx_names

    # Partitioned table requires partition= for list_index_coverage / has_unindexed
    with pytest.raises(AssertionError):
        doris_session.list_index_coverage("ht")
    with pytest.raises(AssertionError):
        doris_session.has_unindexed("ht")

    cov = doris_session.list_index_coverage("ht", partition=bucket)
    assert len(cov) >= 2
    assert all(c.num_unindexed_rows == 0 and c.fully_indexed for c in cov)
    assert doris_session.has_unindexed("ht", partition=bucket) is False

    st_mat = doris_session.partition_status("ht", partition=bucket)
    assert st_mat.materialized is True
    assert st_mat.stats.num_rows == 2

    st_unmat = doris_session.partition_status("ht", partition=unmat_bucket)
    assert st_unmat.materialized is False


@pytest.mark.doris_e2e
def test_e2e_fts_index_and_search_on_simple_table(doris_session):
    fts_schema = pa.schema(
        [
            pa.field("id", pa.int64(), nullable=False),
            pa.field("name", pa.string()),
            pa.field("bio", pa.string()),
            pa.field("status", pa.string()),
        ]
    )
    doris_session.create_table("users", fts_schema)
    doris_session.add(
        "users",
        pd.DataFrame(
            {
                "id": [1, 2, 3],
                "name": ["alice", "bob", "carol"],
                "bio": ["loves hiking and dogs", "enjoys pasta", "hiking with cats"],
                "status": ["active", "active", "inactive"],
            }
        ),
    )

    with pytest.raises(NotImplementedError, match="partition="):
        doris_session.create_fts_index("users", "bio", partition="x")

    doris_session.create_fts_index("users", "bio")
    res = doris_session.fts_search(
        "users",
        "hiking",
        where="status = 'active'",
        columns=["id", "name", "status"],
        checkout_latest=True,
    )
    assert len(res) == 1
    assert res.iloc[0]["name"] == "alice"


@pytest.mark.doris_e2e
def test_e2e_maintain_debug_and_metrics_modes(doris_base_uri):
    db_debug = f"dldb_dbg_{uuid.uuid4().hex[:10]}"
    base, _, query = doris_base_uri.partition("?")
    uri_debug = f"{base.rstrip('/')}/{db_debug}" + (f"?{query}" if query else "")

    lines: list[str] = []
    hid = logger.add(lambda m: lines.append(m.record["message"]), level="INFO")
    dbg = dldb.connect(uri_debug, model="debug", heartbeat_interval_s=0)
    try:
        schema = pa.schema([pa.field("id", pa.int64(), nullable=False), pa.field("name", pa.string())])
        dbg.create_table("t", schema)
        dbg.add("t", pd.DataFrame({"id": [1, 2, 3], "name": ["a", "b", "c"]}))
        lines.clear()
        dbg.create_scalar_index("t", "name")

        rec = dbg.last_call
        assert rec["api"] == "create_scalar_index"
        assert rec["ok"] is True
        assert [s["api"] for s in rec["steps"]] == ["compact_files", "create_index"]
        assert rec["state"]["rows"] == 3
        assert any("api=create_scalar_index" in ln and "event=completed" in ln for ln in lines)

        cleanup_stats = dbg.cleanup_old_versions("t", cleanup_older_than=timedelta(0), delete_unverified=True)
        assert hasattr(cleanup_stats, "old_versions")
        assert hasattr(cleanup_stats, "bytes_removed")

        dbg.optimize("t")
        opt_rec = dbg.last_call
        assert opt_rec["api"] == "optimize"
        assert [s["api"] for s in opt_rec["steps"]] == [
            "compact_files",
            "cleanup_old_versions",
            "optimize_indices",
        ]
    finally:
        logger.remove(hid)
        dbg._drop_database_for_test()
        dbg.shutdown()

    db_met = f"dldb_met_{uuid.uuid4().hex[:10]}"
    uri_met = f"{base.rstrip('/')}/{db_met}" + (f"?{query}" if query else "")
    met = dldb.connect(uri_met, model="metrics")
    try:
        schema = pa.schema([pa.field("id", pa.int64(), nullable=False), pa.field("name", pa.string())])
        met.create_table("t", schema)
        met.add("t", pd.DataFrame({"id": [1, 2], "name": ["x", "y"]}))
        _ = met.filter("t", "id > 0", checkout_latest=True)
    finally:
        met._drop_database_for_test()
        summary = met.shutdown()
    assert summary["model"] == "metrics"
    assert summary["by_api"]["add"]["rows_total"] == 2
    assert summary["by_api"]["filter"]["rows_total"] == 2


@pytest.mark.doris_e2e
def test_e2e_export_parquet_local_chunks_and_server_s3_outfile(doris_session, tmp_path):
    schema = pa.schema(
        [
            pa.field("id", pa.string(), nullable=False),
            pa.field("job_id", pa.string(), nullable=False),
            pa.field("dataset_type", pa.string(), nullable=False),
            pa.field("tags", pa.list_(pa.string())),
            pa.field("messages", pa.large_string()),
        ]
    )
    doris_session.create_table(
        "wt_serving",
        schema,
        partition_column="job_id",
        partition_type="HASH",
        partitions=8,
    )
    doris_session.add(
        "wt_serving",
        pd.DataFrame(
            {
                "id": ["1", "2", "3", "4", "5"],
                "job_id": ["j1"] * 5,
                "dataset_type": ["rl", "rl", "rl", "sft", "rl"],
                "tags": [["a"], ["b"], ["c"], ["d"], ["e"]],
                "messages": ["m1", "m2", "m3", "m4", "m5"],
            }
        ),
    )

    out_dir = tmp_path / "pq_export"
    written_files = doris_session.export_parquet(
        "wt_serving",
        str(out_dir),
        query="dataset_type = 'rl'",
        columns=["id", "job_id", "tags", "messages"],
        order_by="id",
        max_rows_per_file=2,
        checkout_latest=True,
    )
    assert len(written_files) == 2
    merged = pq.read_table(out_dir)
    assert merged.num_rows == 4
    assert merged["id"].to_pylist() == ["1", "2", "3", "5"]
    assert merged["tags"].to_pylist() == [["a"], ["b"], ["c"], ["e"]]

    # Also verify Doris server-side SELECT ... INTO OUTFILE FORMAT AS PARQUET to MinIO S3
    s3_prefix = f"s3://doris-cloud/exports/{uuid.uuid4().hex}/part_"
    outfile_info = doris_session.export_parquet(
        "wt_serving",
        s3_prefix,
        query="dataset_type = 'rl'",
        columns=["id", "job_id", "messages"],
        order_by="id",
        s3_properties={
            "s3.endpoint": "http://172.31.41.11:9000",
            "s3.access_key": "minioadmin",
            "s3.secret_key": "minioadminpassword",
            "s3.region": "us-east-1",
            "use_path_style": "true",
        },
        checkout_latest=True,
    )
    assert isinstance(outfile_info, list) and len(outfile_info) >= 1
    assert sum(int(r.get("TotalRows", 0)) for r in outfile_info) == 4
