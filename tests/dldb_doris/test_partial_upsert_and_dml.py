from __future__ import annotations

import pandas as pd
import pyarrow as pa
import pytest

from dldb.utils import stable_hash


PATCH_SCHEMA = pa.schema(
    [
        pa.field("dataset_type", pa.string(), nullable=False),
        pa.field("dt", pa.string(), nullable=False),
        pa.field("id", pa.string(), nullable=False),
        pa.field("created_at", pa.int64(), nullable=False),
        pa.field("source_updated_at", pa.int64(), nullable=False),
        pa.field("job_id", pa.string(), nullable=True),
        pa.field("sub_job_id", pa.string(), nullable=True),
        pa.field("step_reward", pa.float32()),
        pa.field("reward", pa.float32()),
        pa.field("messages", pa.large_string()),
        pa.field("role", pa.string(), nullable=True),
    ]
)


def _distinct_bucket_jobs(n: int = 128) -> tuple[str, int, str, int]:
    first_job = "sub-alpha"
    first_b = stable_hash(first_job) % n
    for idx in range(100):
        cand = f"sub-other-{idx}"
        cb = stable_hash(cand) % n
        if cb != first_b:
            return first_job, first_b, cand, cb
    raise RuntimeError("Could not find distinct bucket")


@pytest.mark.doris_e2e
def test_e2e_upsert_full_and_partial_insert_missing_true(doris_session):
    doris_session.create_table(
        "wt_landing",
        PATCH_SCHEMA,
        partition_column="sub_job_id",
        partition_type="HASH",
        partitions=128,
    )
    sub_a, _, _, _ = _distinct_bucket_jobs()
    seed = pd.DataFrame(
        {
            "dataset_type": ["rl"],
            "dt": ["20261204"],
            "id": ["r1"],
            "created_at": [100],
            "source_updated_at": [100],
            "job_id": ["job-1"],
            "sub_job_id": [sub_a],
            "step_reward": [0.1],
            "reward": [0.2],
            "messages": ['{"orig":1}'],
            "role": ["assistant"],
        }
    )
    doris_session.add("wt_landing", seed)

    # Full-row upsert overwrites r1 and inserts r2
    full_up = pd.DataFrame(
        {
            "dataset_type": ["rl", "rl"],
            "dt": ["20261204", "20261204"],
            "id": ["r1", "r2"],
            "created_at": [100, 101],
            "source_updated_at": [200, 201],
            "job_id": ["job-1", "job-1"],
            "sub_job_id": [sub_a, sub_a],
            "step_reward": [0.5, 0.6],
            "reward": [0.7, 0.8],
            "messages": ['{"orig":1,"v":2}', '{"orig":2}'],
            "role": ["assistant", "tool"],
        }
    )
    doris_session.upsert("wt_landing", ["job_id", "id"], full_up, insert_missing=True)

    # Partial-column upsert with insert_missing=True updates only provided columns on r1.
    # HASH tables require partition routing even for sparse insert_missing=True upserts.
    partial_up = pd.DataFrame(
        {
            "job_id": ["job-1"],
            "id": ["r1"],
            "sub_job_id": [sub_a],
            "source_updated_at": [300],
            "reward": [0.99],
        }
    )
    doris_session.upsert("wt_landing", ["job_id", "id"], partial_up, insert_missing=True)

    rows = doris_session.filter("wt_landing", "job_id = 'job-1'", order_by="id", checkout_latest=True)
    assert list(rows["id"]) == ["r1", "r2"]
    assert rows.iloc[0]["messages"] == '{"orig":1,"v":2}'
    assert pytest.approx(float(rows.iloc[0]["reward"]), rel=1e-5) == 0.99
    assert int(rows.iloc[0]["source_updated_at"]) == 300


@pytest.mark.doris_e2e
def test_e2e_upsert_insert_missing_false_semi_join_skips_missing_and_deleted_keys(doris_session):
    doris_session.create_table(
        "wt_landing",
        PATCH_SCHEMA,
        partition_column="sub_job_id",
        partition_type="HASH",
        partitions=128,
    )
    sub_a, bucket_a, sub_b, bucket_b = _distinct_bucket_jobs()

    seed = pd.DataFrame(
        {
            "dataset_type": ["rl", "rl"],
            "dt": ["20261204", "20261204"],
            "id": ["alive-1", "deleted-2"],
            "created_at": [100, 101],
            "source_updated_at": [100, 101],
            "job_id": ["job-a", "job-a"],
            "sub_job_id": [sub_a, sub_a],
            "step_reward": [0.0, 0.0],
            "reward": [0.0, 0.0],
            "messages": ['{"keep":"payload-alive-1"}', '{"keep":"payload-deleted-2"}'],
            "role": ["assistant", "assistant"],
        }
    )
    doris_session.add("wt_landing", seed)
    doris_session.delete("wt_landing", "job_id = 'job-a' AND id = 'deleted-2'")

    # Sparse reward patch without messages/dt/dataset_type/sub_job_id!
    patch_df = pd.DataFrame(
        {
            "job_id": ["job-a", "job-a", "job-b"],
            "id": ["alive-1", "deleted-2", "missing-999"],
            "step_reward": [0.75, 0.50, 0.90],
            "reward": [1.0, 0.5, 0.9],
            "source_updated_at": [500, 500, 500],
        }
    )
    doris_session.upsert(
        "wt_landing",
        ["job_id", "id"],
        patch_df,
        insert_missing=False,
    )

    all_rows = doris_session.filter("wt_landing", "id IS NOT NULL", checkout_latest=True)
    assert list(all_rows["id"]) == ["alive-1"]
    assert all_rows.iloc[0]["messages"] == '{"keep":"payload-alive-1"}'
    assert pytest.approx(float(all_rows.iloc[0]["step_reward"]), rel=1e-5) == 0.75
    assert pytest.approx(float(all_rows.iloc[0]["reward"]), rel=1e-5) == 1.0
    assert int(all_rows.iloc[0]["source_updated_at"]) == 500

    # Unmatched bucket must never materialize
    assert doris_session._get_table("wt_landing").list_partitions() == [bucket_a]
    assert bucket_b not in doris_session._get_table("wt_landing").list_partitions()


@pytest.mark.doris_e2e
def test_e2e_upsert_insert_missing_false_large_batch_key_probe(doris_session):
    doris_session.create_table(
        "wt_landing",
        PATCH_SCHEMA,
        partition_column="sub_job_id",
        partition_type="HASH",
        partitions=128,
    )
    sub_a, _, _, _ = _distinct_bucket_jobs()
    n_existing = 600
    seed = pd.DataFrame(
        {
            "dataset_type": ["rl"] * n_existing,
            "dt": ["20261204"] * n_existing,
            "id": [f"step-{i:04d}" for i in range(n_existing)],
            "created_at": list(range(n_existing)),
            "source_updated_at": [100] * n_existing,
            "job_id": ["job-large"] * n_existing,
            "sub_job_id": [sub_a] * n_existing,
            "step_reward": [0.0] * n_existing,
            "reward": [0.0] * n_existing,
            "messages": [f'{{"idx":{i}}}' for i in range(n_existing)],
            "role": ["assistant"] * n_existing,
        }
    )
    doris_session.add("wt_landing", seed)

    # 600 existing + 600 missing = 1200 rows (> 500 threshold -> triggers key-probe + Stream Load)
    total_patch = 1200
    patch_df = pd.DataFrame(
        {
            "job_id": ["job-large"] * total_patch,
            "id": [f"step-{i:04d}" for i in range(total_patch)],
            "reward": [float(i) for i in range(total_patch)],
            "source_updated_at": [999] * total_patch,
        }
    )
    doris_session.upsert(
        "wt_landing",
        ["job_id", "id"],
        patch_df,
        insert_missing=False,
    )

    assert doris_session.count_rows("wt_landing") == n_existing
    sample = doris_session.filter(
        "wt_landing",
        "job_id = 'job-large' AND id = 'step-0599'",
        checkout_latest=True,
    )
    assert len(sample) == 1
    assert sample.iloc[0]["messages"] == '{"idx":599}'
    assert pytest.approx(float(sample.iloc[0]["reward"]), rel=1e-5) == 599.0


@pytest.mark.doris_e2e
def test_e2e_update_and_delete_with_reserved_columns_and_large_payload(doris_session):
    doris_session.create_table(
        "wt_landing",
        PATCH_SCHEMA,
        partition_column="sub_job_id",
        partition_type="HASH",
        partitions=16,
    )
    sub_a = "sub-u1"
    bucket_a = stable_hash(sub_a) % 16
    doris_session.add(
        "wt_landing",
        pd.DataFrame(
            {
                "dataset_type": ["rl", "rl"],
                "dt": ["20261204", "20261204"],
                "id": ["u1", "u2"],
                "created_at": [1, 2],
                "source_updated_at": [1, 2],
                "job_id": ["j1", "j1"],
                "sub_job_id": [sub_a, sub_a],
                "step_reward": [0.0, 0.0],
                "reward": [0.0, 0.0],
                "messages": ["old1", "old2"],
                "role": ["user", "user"],
            }
        ),
    )

    large_updated_msg = "M" * (1024 * 1024)
    doris_session.update(
        "wt_landing",
        where="id = 'u1'",
        values={"role": "assistant", "messages": large_updated_msg, "source_updated_at": 10},
        partition=bucket_a,
    )
    r1 = doris_session.filter("wt_landing", "id = 'u1'", checkout_latest=True)
    assert r1.iloc[0]["role"] == "assistant"
    assert len(r1.iloc[0]["messages"]) == 1024 * 1024

    doris_session.delete("wt_landing", where="id = 'u2'", partition=bucket_a)
    assert doris_session.count_rows("wt_landing", partition=bucket_a) == 1
