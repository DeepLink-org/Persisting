"""P0: HASH writes must maintain the correct logical ``__dldb_bucket``."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional, Set

import pandas as pd
import pyarrow as pa
import pytest

from dldb.doris.client import quote_ident
from dldb.doris.dml import _compute_and_check_buckets, execute_update
from dldb.doris.partitioning import validate_hash_partition_id
from dldb.doris.schema import HIDDEN_BUCKET_COL
from dldb.utils import stable_hash


HASH_SCHEMA = pa.schema(
    [
        pa.field("id", pa.string(), nullable=False),
        pa.field("job_id", pa.string(), nullable=False),
        pa.field("sub_job_id", pa.string(), nullable=False),
        pa.field("payload", pa.string(), nullable=True),
        pa.field("reward", pa.float32(), nullable=True),
    ]
)


def _distinct_bucket_jobs(n: int = 128) -> tuple[str, int, str, int]:
    first_job = "bucket-route-a"
    first_b = stable_hash(first_job) % n
    for idx in range(200):
        cand = f"bucket-route-b-{idx}"
        cb = stable_hash(cand) % n
        if cb != first_b:
            return first_job, first_b, cand, cb
    raise RuntimeError("Could not find distinct HASH buckets")


@dataclass
class _FakeRec:
    table_name: str = "t"
    partition_column: Optional[str] = "sub_job_id"
    partitions: int = 128
    has_dldb_bucket: bool = True
    unique_keys: tuple[str, ...] = ("job_id", "id")
    schema: pa.Schema = HASH_SCHEMA
    physical_columns: tuple[str, ...] = ()
    materialized_buckets: Set[int] = field(default_factory=set)


def test_validate_hash_partition_id_rejects_out_of_range():
    assert validate_hash_partition_id(0, 128) == 0
    assert validate_hash_partition_id(127, 128) == 127
    with pytest.raises(AssertionError, match="out of range"):
        validate_hash_partition_id(-1, 128)
    with pytest.raises(ValueError, match="out of range"):
        validate_hash_partition_id(128, 128, error_cls=ValueError)


def test_compute_and_check_buckets_requires_range_for_explicit_partition():
    rec = _FakeRec()
    df = pd.DataFrame({"id": ["1"], "job_id": ["j"], "payload": ["x"]})
    with pytest.raises(AssertionError, match="out of range"):
        _compute_and_check_buckets(df, rec, partition=128, error_cls=AssertionError)
    with pytest.raises(AssertionError, match="out of range"):
        _compute_and_check_buckets(df, rec, partition=-3, error_cls=AssertionError)

    buckets = _compute_and_check_buckets(df, rec, partition=7, error_cls=AssertionError)
    assert buckets == [7]


def test_compute_and_check_buckets_from_partition_column():
    rec = _FakeRec(partitions=16)
    sub, bucket, _, _ = _distinct_bucket_jobs(16)
    df = pd.DataFrame(
        {
            "id": ["1", "2"],
            "job_id": ["j", "j"],
            "sub_job_id": [sub, sub],
            "payload": ["a", "b"],
        }
    )
    buckets = _compute_and_check_buckets(df, rec, partition=None)
    assert buckets == [bucket, bucket]

    with pytest.raises(AssertionError, match="datas must belong partition"):
        _compute_and_check_buckets(df, rec, partition=(bucket + 1) % 16)


def test_execute_update_rejects_hash_partition_column_change():
    rec = _FakeRec()

    class _Client:
        def execute(self, *args: Any, **kwargs: Any) -> None:
            raise AssertionError("UPDATE must not run when partition column changes")

    with pytest.raises(ValueError, match="HASH partition column"):
        execute_update(
            client=_Client(),  # type: ignore[arg-type]
            rec=rec,  # type: ignore[arg-type]
            where="id = '1'",
            values={"sub_job_id": "moved"},
        )


@pytest.mark.doris_e2e
def test_e2e_sparse_upsert_insert_missing_true_requires_routing(doris_session):
    doris_session.create_table(
        "wt_landing",
        HASH_SCHEMA,
        partition_column="sub_job_id",
        partition_type="HASH",
        partitions=128,
        unique_keys=["job_id", "id"],
    )
    sparse = pd.DataFrame(
        {
            "job_id": ["job-1"],
            "id": ["r1"],
            "reward": [0.5],
        }
    )
    with pytest.raises(ValueError, match="requires column 'sub_job_id'|explicit partition"):
        doris_session.upsert("wt_landing", ["job_id", "id"], sparse, insert_missing=True)


@pytest.mark.doris_e2e
def test_e2e_add_and_upsert_write_correct_dldb_bucket(doris_session):
    partitions = 128
    doris_session.create_table(
        "wt_landing",
        HASH_SCHEMA,
        partition_column="sub_job_id",
        partition_type="HASH",
        partitions=partitions,
        unique_keys=["job_id", "id"],
    )
    sub_a, bucket_a, sub_b, bucket_b = _distinct_bucket_jobs(partitions)
    assert bucket_a != 0 or bucket_b != 0

    seed = pd.DataFrame(
        {
            "id": ["a1", "b1"],
            "job_id": ["job-a", "job-b"],
            "sub_job_id": [sub_a, sub_b],
            "payload": ["pa", "pb"],
            "reward": [0.1, 0.2],
        }
    )
    doris_session.add("wt_landing", seed)

    # Sparse insert_missing=True with routing must land in the hashed bucket, not DEFAULT 0.
    doris_session.upsert(
        "wt_landing",
        ["job_id", "id"],
        pd.DataFrame(
            {
                "job_id": ["job-a", "job-c"],
                "id": ["a1", "c1"],
                "sub_job_id": [sub_a, sub_a],
                "reward": [0.9, 0.8],
                "payload": ["pa-updated", "pc"],
            }
        ),
        insert_missing=True,
    )

    rows, _ = doris_session.client.query_tuples(
        f"SELECT {quote_ident('id')}, {quote_ident(HIDDEN_BUCKET_COL)} "
        f"FROM {quote_ident('wt_landing')} ORDER BY {quote_ident('id')}"
    )
    by_id = {str(r[0]): int(r[1]) for r in rows}
    assert by_id["a1"] == bucket_a
    assert by_id["b1"] == bucket_b
    assert by_id["c1"] == bucket_a
    assert doris_session.count_rows("wt_landing", partition=bucket_a) == 2
    assert doris_session.count_rows("wt_landing", partition=bucket_b) == 1
    # Wrong-bucket scan must not see the rows (silent loss regression guard).
    live = set(doris_session._get_table("wt_landing").list_partitions())
    assert live == {bucket_a, bucket_b}
    if 0 not in live:
        with pytest.raises(ValueError, match="partition 0 does not exist"):
            doris_session.count_rows("wt_landing", partition=0)


@pytest.mark.doris_e2e
def test_e2e_matched_only_large_batch_preserves_bucket_when_partition_col_present(
    doris_session,
):
    partitions = 32
    doris_session.create_table(
        "wt_landing",
        HASH_SCHEMA,
        partition_column="sub_job_id",
        partition_type="HASH",
        partitions=partitions,
        unique_keys=["job_id", "id"],
    )
    sub_a, bucket_a, sub_b, bucket_b = _distinct_bucket_jobs(partitions)
    n_existing = 600
    seed = pd.DataFrame(
        {
            "id": [f"step-{i:04d}" for i in range(n_existing)],
            "job_id": ["job-large"] * n_existing,
            "sub_job_id": [sub_a] * n_existing,
            "payload": [f"p{i}" for i in range(n_existing)],
            "reward": [0.0] * n_existing,
        }
    )
    doris_session.add("wt_landing", seed)

    # Move half of the matched rows to another HASH partition; bucket must follow.
    total_patch = 1200
    patch_subs = [sub_b if i < n_existing else sub_a for i in range(total_patch)]
    patch_df = pd.DataFrame(
        {
            "job_id": ["job-large"] * total_patch,
            "id": [f"step-{i:04d}" for i in range(total_patch)],
            "sub_job_id": patch_subs,
            "reward": [float(i) for i in range(total_patch)],
        }
    )
    doris_session.upsert(
        "wt_landing",
        ["job_id", "id"],
        patch_df,
        insert_missing=False,
    )

    assert doris_session.count_rows("wt_landing") == n_existing
    rows, _ = doris_session.client.query_tuples(
        f"SELECT {quote_ident('id')}, {quote_ident('sub_job_id')}, "
        f"{quote_ident(HIDDEN_BUCKET_COL)} "
        f"FROM {quote_ident('wt_landing')} "
        f"WHERE {quote_ident('id')} IN ('step-0000', 'step-0599')"
    )
    by_id = {str(r[0]): (str(r[1]), int(r[2])) for r in rows}
    assert by_id["step-0000"] == (sub_b, bucket_b)
    assert by_id["step-0599"] == (sub_b, bucket_b)
    assert doris_session.count_rows("wt_landing", partition=bucket_b) == n_existing
    assert doris_session.count_rows("wt_landing", partition=bucket_a) == 0


@pytest.mark.doris_e2e
def test_e2e_explicit_partition_out_of_range_rejected(doris_session):
    doris_session.create_table(
        "wt_landing",
        HASH_SCHEMA,
        partition_column="sub_job_id",
        partition_type="HASH",
        partitions=16,
        unique_keys=["job_id", "id"],
    )
    df = pd.DataFrame(
        {
            "id": ["x1"],
            "job_id": ["jx"],
            "payload": ["p"],
            "reward": [0.0],
        }
    )
    with pytest.raises(AssertionError, match="out of range"):
        doris_session.add("wt_landing", df, partition=16)


@pytest.mark.doris_e2e
def test_e2e_update_rejects_partition_column_mutation(doris_session):
    partitions = 16
    doris_session.create_table(
        "wt_landing",
        HASH_SCHEMA,
        partition_column="sub_job_id",
        partition_type="HASH",
        partitions=partitions,
        unique_keys=["job_id", "id"],
    )
    sub_a, bucket_a, sub_b, _ = _distinct_bucket_jobs(partitions)
    doris_session.add(
        "wt_landing",
        pd.DataFrame(
            {
                "id": ["u1"],
                "job_id": ["j1"],
                "sub_job_id": [sub_a],
                "payload": ["old"],
                "reward": [0.0],
            }
        ),
    )
    with pytest.raises(ValueError, match="HASH partition column"):
        doris_session.update(
            "wt_landing",
            where="id = 'u1'",
            values={"sub_job_id": sub_b},
            partition=bucket_a,
        )
