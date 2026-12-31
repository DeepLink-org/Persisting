from __future__ import annotations

from typing import Iterable, Sequence

import numpy as np
import pandas as pd
import pyarrow as pa

from dldb.utils import stable_hash


def _compute_buckets_from_values(values: Iterable[object], partitions: int) -> np.ndarray:
    if partitions <= 0:
        raise ValueError(f"partitions must be > 0, got {partitions}")
    cache: dict[object, int] = {}
    out = np.empty(0, dtype=np.int16)
    vals_list = list(values)
    n = len(vals_list)
    if n == 0:
        return out
    res = np.empty(n, dtype=np.int16)
    for idx, val in enumerate(vals_list):
        if val is None or (isinstance(val, float) and np.isnan(val)):
            raise TypeError("HASH partition column value cannot be null/NaN")
        # Convert numpy integer/str scalars cleanly
        if isinstance(val, np.integer):
            py_val: object = int(val)
        elif isinstance(val, np.str_):
            py_val = str(val)
        else:
            py_val = val
        bucket = cache.get(py_val)
        if bucket is None:
            bucket = int(stable_hash(py_val) % partitions)
            cache[py_val] = bucket
        res[idx] = bucket
    return res


def compute_hash_buckets_df(df: pd.DataFrame, partition_column: str, partitions: int) -> pd.Series:
    if partition_column not in df.columns:
        raise KeyError(f"Partition column {partition_column!r} missing from DataFrame")
    arr = _compute_buckets_from_values(df[partition_column].tolist(), partitions)
    return pd.Series(arr, index=df.index, dtype="int16")


def compute_hash_buckets_arrow(
    table: pa.Table, partition_column: str, partitions: int
) -> pa.Array:
    if partition_column not in table.column_names:
        raise KeyError(f"Partition column {partition_column!r} missing from Arrow Table")
    arr = _compute_buckets_from_values(table[partition_column].to_pylist(), partitions)
    return pa.array(arr, type=pa.int16())


def validate_hash_partition_id(
    partition: int,
    partitions: int,
    *,
    error_cls: type[Exception] = AssertionError,
) -> int:
    """Require explicit HASH partition ids to be in ``[0, partitions)``."""
    if partitions <= 0:
        raise ValueError(f"partitions must be > 0, got {partitions}")
    expected = int(partition)
    n = int(partitions)
    if expected < 0 or expected >= n:
        msg = f"HASH partition {expected} out of range [0, {n})"
        if error_cls is ValueError:
            raise ValueError(msg)
        raise error_cls(msg)
    return expected


def validate_explicit_partition(
    computed_buckets: Sequence[int] | pd.Series | pa.Array,
    *,
    expected_partition: int,
    partitions: int | None = None,
    error_cls: type[Exception] = AssertionError,
) -> None:
    expected = int(expected_partition)
    if partitions is not None:
        validate_hash_partition_id(expected, partitions, error_cls=error_cls)
    if isinstance(computed_buckets, pa.Array):
        vals = set(computed_buckets.to_pylist())
    elif isinstance(computed_buckets, pd.Series):
        vals = set(int(x) for x in computed_buckets.unique())
    else:
        vals = {int(x) for x in computed_buckets}
    if vals and vals != {expected}:
        if error_cls is ValueError:
            raise ValueError(
                f"rows do not all belong to HASH partition {expected}: found {sorted(vals)}"
            )
        raise error_cls(f"datas must belong partition {expected}, got {sorted(vals)}")
