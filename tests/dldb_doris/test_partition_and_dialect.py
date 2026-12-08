from __future__ import annotations

import pandas as pd
import pyarrow as pa
import pytest

from dldb.utils import stable_hash


def test_compute_dldb_buckets_dataframe_matches_stable_hash_without_mutating_caller():
    from dldb.doris.partitioning import compute_hash_buckets_df, validate_explicit_partition

    jobs = ["job-alpha", "job-beta", "job-alpha", "job-gamma"]
    df = pd.DataFrame({"id": ["1", "2", "3", "4"], "job_id": jobs})
    orig_cols = list(df.columns)

    buckets = compute_hash_buckets_df(df, "job_id", 128)
    assert list(df.columns) == orig_cols
    assert list(buckets) == [stable_hash(j) % 128 for j in jobs]

    single_job = "job-alpha"
    single_bucket = stable_hash(single_job) % 128
    single_df = pd.DataFrame({"id": ["1", "2"], "job_id": [single_job, single_job]})
    validate_explicit_partition(
        compute_hash_buckets_df(single_df, "job_id", 128),
        expected_partition=single_bucket,
    )
    wrong_bucket = (single_bucket + 1) % 128
    with pytest.raises(AssertionError, match="datas must belong partition"):
        validate_explicit_partition(
            compute_hash_buckets_df(single_df, "job_id", 128),
            expected_partition=wrong_bucket,
        )


def test_compute_dldb_buckets_arrow_matches_stable_hash():
    from dldb.doris.partitioning import compute_hash_buckets_arrow

    tbl = pa.table({"id": [10, 20, 30], "uid": [100, 205, 100]})
    buckets = compute_hash_buckets_arrow(tbl, "uid", 8).to_pylist()
    assert buckets == [stable_hash(100) % 8, stable_hash(205) % 8, stable_hash(100) % 8]


def test_transpile_where_rejects_empty_and_wraps_or_with_bucket_filter():
    from dldb.doris.dialect import build_doris_where_clause

    with pytest.raises((AssertionError, ValueError)):
        build_doris_where_clause("")

    sql_where = build_doris_where_clause(
        "job_id = 'a' OR job_id = 'b'",
        hash_buckets=[3, 7],
    )
    # Must wrap user OR predicate in parentheses so AND binds to the whole user predicate
    assert "AND `__dldb_bucket` IN (3, 7)" in sql_where
    assert sql_where.startswith("(")


def test_transpile_array_predicates_and_reserved_keywords():
    from dldb.doris.dialect import build_doris_where_clause

    rewritten_any = build_doris_where_clause("array_has_any(tags, ['rl', 'sec'])")
    assert "array_contains" in rewritten_any.lower()
    assert "'rl'" in rewritten_any and "'sec'" in rewritten_any

    rewritten_all = build_doris_where_clause("array_has_all(tags, ['rl', 'sec'])")
    assert "array_contains" in rewritten_all.lower()
    assert " and " in rewritten_all.lower()

    rewritten_kw = build_doris_where_clause("role = 'assistant' AND level = 'hard'")
    assert "`role`" in rewritten_kw
    assert "`level`" in rewritten_kw
