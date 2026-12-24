import heapq
import inspect
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Dict, List, Optional, Union

import pandas as pd
import pyarrow as pa
from dldb.utils import filter_values, schema_from_string, schema_to_string, stable_hash
from lancedb import LanceDBConnection
from lancedb.index import IndexConfig
from lancedb.table import FragmentStatistics, FragmentSummaryStats, TableStatistics
from loguru import logger


DEFAULT_COMPACT_BATCH_SIZE = 64
OPTIMIZE_CLEANUP_OLDER_THAN = timedelta(days=7)
DEFAULT_FTS_MAX_CONCURRENCY = 4

_FTS_SIMPLE_ONLY_MSG = (
    "FTS is only supported on Simple and HASH tables; "
    "VALUE partition FTS is not implemented yet"
)


def _reject_fts_partition(partition) -> None:
    if partition is not None:
        raise NotImplementedError(
            "FTS with partition= is not implemented yet; "
            "currently only non-partitioned (Simple) tables are supported "
            f"(got partition={partition!r})"
        )


def _is_fts_index(index: IndexConfig) -> bool:
    index_type = str(getattr(index, "index_type", "") or "").upper()
    return index_type == "FTS" or "FTS" in index_type


def _lance_table_has_fts_index(table) -> bool:
    return any(_is_fts_index(index) for index in table.list_indices())


def _fts_search_lance_table(
    table,
    query: str,
    *,
    where: str = None,
    limit: int = None,
    columns: List[str] = None,
    checkout_latest: bool = False,
    **lance_kwargs,
) -> pd.DataFrame:
    if checkout_latest:
        table.checkout_latest()
    search_kwargs = dict(lance_kwargs)
    search_kwargs.pop("max_concurrency", None)
    search_kwargs["query_type"] = "fts"

    def _run(select_columns):
        query_stat = table.search(query, **search_kwargs)
        if where is not None:
            query_stat = query_stat.where(where)
        if select_columns is not None:
            query_stat = query_stat.select(select_columns)
        if limit is not None:
            query_stat = query_stat.limit(limit)
        return query_stat.to_pandas()

    if columns is None:
        return _run(None)

    # Lance currently auto-projects `_score` for FTS selects, but rejects
    # `_score` as an explicit select field. If a future release stops
    # auto-projecting, fall back to an unprojected search and trim locally.
    select_columns = [column for column in columns if column != "_score"]
    frame = _run(select_columns)
    if "_score" not in frame.columns:
        frame = _run(None)
    keep = [column for column in columns if column in frame.columns]
    if "_score" in frame.columns and "_score" not in keep:
        keep.append("_score")
    return frame.loc[:, keep]


class _ScoreHeapItem:
    """Min-heap item: heap[0] is the worst kept row."""

    def __init__(self, score: float, tie: str, record: dict):
        self.score = score
        self.tie = tie
        self.record = record

    def __lt__(self, other: "_ScoreHeapItem") -> bool:
        if self.score != other.score:
            return self.score < other.score
        return self.tie > other.tie


class _BoundedScoreQueue:
    """Keep at most `limit` highest-_score rows while merging bucket hits."""

    def __init__(self, limit: int):
        if limit <= 0:
            raise ValueError("limit must be a positive integer")
        self.limit = limit
        self._heap = []

    @staticmethod
    def _tie_key(record: dict) -> str:
        if "id" in record and record["id"] is not None:
            return str(record["id"])
        return ""

    def offer_frame(self, frame: pd.DataFrame) -> None:
        if frame is None or frame.empty:
            return
        if "_score" not in frame.columns:
            raise RuntimeError("HASH FTS merge requires _score on every bucket result")
        for record in frame.to_dict("records"):
            self.offer(record)

    def offer(self, record: dict) -> None:
        score = record.get("_score")
        if score is None or pd.isna(score):
            raise RuntimeError("HASH FTS merge requires a numeric _score")
        item = _ScoreHeapItem(float(score), self._tie_key(record), record)
        if len(self._heap) < self.limit:
            heapq.heappush(self._heap, item)
            return
        if item.score > self._heap[0].score or (
            item.score == self._heap[0].score and item.tie < self._heap[0].tie
        ):
            heapq.heapreplace(self._heap, item)

    def to_pandas(self, columns: Optional[List[str]] = None) -> pd.DataFrame:
        ranked = sorted(self._heap, key=lambda item: (-item.score, item.tie))
        rows = [item.record for item in ranked]
        if not rows:
            return pd.DataFrame(columns=columns or [])
        frame = pd.DataFrame(rows)
        if columns is not None:
            keep = [column for column in columns if column in frame.columns]
            if "_score" in frame.columns and "_score" not in keep:
                frame = frame.drop(columns=["_score"])
            frame = frame.loc[:, [column for column in keep if column in frame.columns]]
        elif "_score" in frame.columns:
            frame = frame.drop(columns=["_score"])
        return frame.reset_index(drop=True)


@dataclass(frozen=True)
class IndexCoverage:
    table_name: str
    partition: Any
    index_name: str
    num_indexed_rows: Optional[int]
    num_unindexed_rows: Optional[int]
    fully_indexed: bool


@dataclass(frozen=True)
class PartitionStatus:
    table_name: str
    partition: int
    partitions: int
    materialized: bool
    version: Optional[int]
    stats: Optional[TableStatistics]
    coverage: List[IndexCoverage]


def _unindexed_ratio(coverage: IndexCoverage) -> Optional[float]:
    indexed = coverage.num_indexed_rows or 0
    unindexed = coverage.num_unindexed_rows or 0
    denom = indexed + unindexed
    if denom == 0:
        return 0.0
    return unindexed / denom


def _worst_index_coverage(rows: List[IndexCoverage]) -> Optional[IndexCoverage]:
    if not rows:
        return None

    def sort_key(row: IndexCoverage):
        return (row.num_unindexed_rows or 0, _unindexed_ratio(row) or 0.0)

    return max(rows, key=sort_key)


def _partition_coverage_failure(
    rows: List[IndexCoverage],
    *,
    max_unindexed_rows: Optional[int],
    max_unindexed_ratio: Optional[float],
) -> Optional[IndexCoverage]:
    if max_unindexed_rows is None and max_unindexed_ratio is None:
        return None
    worst = _worst_index_coverage(rows)
    if worst is None:
        return None
    rows_ok = (
        max_unindexed_rows is None
        or (worst.num_unindexed_rows or 0) <= max_unindexed_rows
    )
    ratio = _unindexed_ratio(worst)
    ratio_ok = max_unindexed_ratio is None or (
        ratio is not None and ratio <= max_unindexed_ratio
    )
    if rows_ok and ratio_ok:
        return None
    return worst


def _raise_if_coverage_failures(failures: List[IndexCoverage]) -> None:
    if failures:
        raise IndexCoverageExceededError(failures)


def _run_partitions_with_coverage(
    table,
    partitions,
    body,
    *,
    max_unindexed_rows: Optional[int],
    max_unindexed_ratio: Optional[float],
):
    failures: List[IndexCoverage] = []
    result = None
    for partition in partitions:
        result = body(partition)
        failure = _partition_coverage_failure(
            table.list_index_coverage(partition=partition),
            max_unindexed_rows=max_unindexed_rows,
            max_unindexed_ratio=max_unindexed_ratio,
        )
        if failure is not None:
            failures.append(failure)
    _raise_if_coverage_failures(failures)
    return result


class IndexCoverageExceededError(Exception):
    """Raised when a partition's worst index exceeds coverage thresholds."""

    def __init__(self, failures: List[IndexCoverage]):
        self.failures = list(failures)
        details = []
        for failure in self.failures:
            ratio = _unindexed_ratio(failure)
            ratio_txt = "n/a" if ratio is None else f"{ratio:.4f}"
            details.append(
                f"partition={failure.partition!r} index={failure.index_name} "
                f"unindexed={failure.num_unindexed_rows} ratio={ratio_txt}"
            )
        super().__init__("index coverage exceeded: " + "; ".join(details))


def _read_index_row_stats(lance_table, index_cfg) -> tuple[Optional[int], Optional[int]]:
    name = index_cfg.name
    stats = lance_table.index_stats(name)
    indexed = None
    unindexed = None
    if stats is not None:
        indexed = getattr(stats, "num_indexed_rows", None)
        unindexed = getattr(stats, "num_unindexed_rows", None)
    if unindexed is None:
        unindexed = getattr(index_cfg, "num_unindexed_rows", None)
    if indexed is None:
        indexed = getattr(index_cfg, "num_indexed_rows", None)
    return indexed, unindexed


def _coverage_for_lance_table(
    lance_table,
    table_name: str,
    partition,
    index_name: Optional[str] = None,
) -> List[IndexCoverage]:
    indices = list(lance_table.list_indices())
    if index_name is not None:
        indices = [i for i in indices if i.name == index_name]
    out: List[IndexCoverage] = []
    for idx in indices:
        indexed, unindexed = _read_index_row_stats(lance_table, idx)
        out.append(
            IndexCoverage(
                table_name=table_name,
                partition=partition,
                index_name=idx.name,
                num_indexed_rows=indexed,
                num_unindexed_rows=unindexed,
                fully_indexed=(unindexed == 0),
            )
        )
    return out


def _coerce_table_statistics(stats) -> TableStatistics:
    if isinstance(stats, TableStatistics):
        return stats
    fragment = stats["fragment_stats"]
    if not isinstance(fragment, FragmentStatistics):
        lengths = fragment["lengths"]
        if not isinstance(lengths, FragmentSummaryStats):
            lengths = FragmentSummaryStats(**lengths)
        fragment = FragmentStatistics(
            num_fragments=fragment["num_fragments"],
            num_small_fragments=fragment["num_small_fragments"],
            lengths=lengths,
        )
    return TableStatistics(
        total_bytes=stats["total_bytes"],
        num_rows=stats["num_rows"],
        num_indices=stats["num_indices"],
        fragment_stats=fragment,
    )


def _lance_index_names(lance_table) -> set[str]:
    return {idx.name for idx in lance_table.list_indices()}


def _is_index_wait_timeout(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "timed out" in text or "timeout" in text


def _complete_scalar_index_create(
    lance_table,
    index_name: str,
    wait_timeout: Optional[timedelta] = None,
) -> None:
    """Finish create_scalar_index without treating unindexed tails as failure.

    LanceDB's wait_for_index waits until num_unindexed_rows == 0. That does
    not stabilize on tables that keep appending, even after the index exists.
    OSS native create_scalar_index is already synchronous, so the default is
    to confirm the index name is listed and return.

    If wait_timeout is set, wait_for_index is called. A timeout is ignored
    when the index already exists (unindexed rows remain queryable via scan).
    """
    if wait_timeout is None:
        if index_name not in _lance_index_names(lance_table):
            raise RuntimeError(
                f"index {index_name!r} was not present after create_scalar_index"
            )
        return

    wait_kwargs = {}
    wait_fn = lance_table.wait_for_index
    try:
        params = inspect.signature(wait_fn).parameters
    except (TypeError, ValueError):
        params = {}
    if "timeout" in params:
        wait_kwargs["timeout"] = wait_timeout
    try:
        wait_fn([index_name], **wait_kwargs)
    except Exception as exc:
        if _is_index_wait_timeout(exc) and index_name in _lance_index_names(lance_table):
            logger.warning(
                "wait_for_index timed out for {} after {}; index exists, "
                "unindexed rows remain",
                index_name,
                wait_timeout,
            )
            return
        raise


class InformationSchemaRecord:
    def __init__(self, record: dict) -> None:
        self.table_name = record["table_name"]
        self.schema_str = record["schema_str"]
        self.partition_column = record["partition_column"]
        self.partition_type = record["partition_type"]
        self.partitions = record["partitions"]

    @property
    def schema(self):
        return schema_from_string(self.schema_str)


class InformationSchemaTable:
    table_name = "information_schema"

    def __init__(self, db_conn: LanceDBConnection):
        table_names = db_conn.list_tables().tables
        self.db_conn = db_conn
        if self.table_name in table_names:
            self.table = self.db_conn.open_table(self.table_name)
        else:
            self.table = self.db_conn.create_table(
                self.table_name,
                schema=pa.schema(
                    [
                        pa.field("table_name", pa.string()),
                        pa.field("schema_str", pa.string()),
                        pa.field("partition_column", pa.string()),
                        pa.field("partition_type", pa.string()),
                        pa.field("partitions", pa.int32()),
                    ]
                ),
            )
        self.load()

    def load(self):
        records = self.table.to_pandas().to_dict("records")
        self.schema_records = dict()
        for record in records:
            schema_record = InformationSchemaRecord(record)
            self.schema_records[schema_record.table_name] = schema_record

    def add(
        self,
        table_name: str,
        schema: pa.Schema,
        partition_column: str = None,
        partition_type: str = None,
        partitions: int = None,
    ):
        schema_str = schema_to_string(schema)
        if not partition_column:
            partition_column = ""
            partition_type = ""
            partitions = -1
        record = {
            "table_name": table_name,
            "schema_str": schema_str,
            "partition_column": partition_column or "",
            "partition_type": partition_type or "",
            "partitions": partitions or -1,
        }
        if self.exist(table_name):
            self.table.update(where=f"table_name = '{table_name}'", values=record)
        else:
            self.table.add([record])
        self.schema_records[table_name] = InformationSchemaRecord(record)

    def drop(self, table_name: str):
        self.table.delete(f"table_name = '{table_name}'")
        self.schema_records.pop(table_name, None)

    def update_schema(self, table_name: str, schema: pa.Schema):
        schema_str = schema_to_string(schema)
        record = {
            "schema_str": schema_str,
        }
        self.table.update(where=f"table_name = '{table_name}'", values=record)
        self.schema_records[table_name].schema_str = schema_str

    def get(self, table_name: str):
        return self.schema_records.get(table_name, None)

    def exist(self, table_name: str):
        return table_name in self.schema_records

    def reload(self):
        self.table.checkout_latest()
        self.load()

    def list_tables(self):
        return list(self.schema_records.keys())


def _filter_with_lance(
    table, query: str, limit: int, columns: List[str], offset: int, order_by: str, ascending: bool
) -> pd.DataFrame:
    """Use Lance dataset API to filter with order_by support.

    Lance's to_table natively supports order_by, and limit/offset
    are applied after sorting by the engine.
    """
    from lance.dataset import ColumnOrdering

    ds = table.to_lance()
    kwargs = {"filter": query}
    if columns is not None:
        kwargs["columns"] = columns
    if limit is not None:
        kwargs["limit"] = limit
    if offset is not None:
        kwargs["offset"] = offset
    kwargs["order_by"] = [ColumnOrdering(order_by, ascending=ascending)]
    return ds.to_table(**kwargs).to_pandas()


def _run_debug_step(api: str, fn):
    from dldb.instrumentation import run_debug_step

    return run_debug_step(api, fn)


def _hash_buckets_for_values(values, partitions: int) -> List[int]:
    return [stable_hash(value) % partitions for value in values]


def _assert_arrow_belongs_to_hash_partition(
    table: pa.Table, column: str, partition: int, partitions: int
) -> None:
    if column not in table.column_names:
        raise ValueError(f"partition column {column!r} not in source table")
    buckets = set(_hash_buckets_for_values(table.column(column).to_pylist(), partitions))
    if buckets and buckets != {partition}:
        raise ValueError(
            f"source rows must belong to HASH partition={partition}, got {sorted(buckets)}"
        )


def _split_arrow_by_hash(table: pa.Table, column: str, partitions: int) -> dict[int, pa.Table]:
    if column not in table.column_names:
        raise ValueError(f"partition column {column!r} not in source table")
    if table.num_rows == 0:
        return {}
    unique_vals = table.column(column).unique().to_pylist()
    buckets = set(_hash_buckets_for_values(unique_vals, partitions))
    if len(buckets) == 1:
        return {next(iter(buckets)): table}
    row_buckets = _hash_buckets_for_values(table.column(column).to_pylist(), partitions)
    groups: dict[int, List[int]] = {}
    for i, bucket in enumerate(row_buckets):
        groups.setdefault(bucket, []).append(i)
    return {bucket: table.take(indices) for bucket, indices in groups.items()}


def _split_pandas_by_hash(datas: pd.DataFrame, column: str, partitions: int) -> dict[int, pd.DataFrame]:
    if column not in datas.columns:
        raise ValueError(f"partition column {column!r} not in source table")
    if len(datas) == 0:
        return {}
    unique_vals = datas[column].unique().tolist()
    buckets = set(_hash_buckets_for_values(unique_vals, partitions))
    if len(buckets) == 1:
        return {next(iter(buckets)): datas}
    copied = datas.copy()
    copied["_hash_partition"] = copied[column].map(lambda value: stable_hash(value) % partitions)
    return {
        int(key): group.drop(columns=["_hash_partition"]).reset_index(drop=True)
        for key, group in copied.groupby("_hash_partition", sort=False)
    }


_UPSERT_KEY_IN_CHUNK = 200


def _to_pandas(table: pa.Table) -> pd.DataFrame:
    """Arrow → pandas with ArrowDtype so extension types (e.g. arrow.json) round-trip."""
    return table.to_pandas(types_mapper=pd.ArrowDtype)


def _sql_literal(value: Any) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return "NULL"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    text = str(value).replace("'", "''")
    return f"'{text}'"


def _as_arrow_table(datas: Union[pd.DataFrame, pa.Table]) -> pa.Table:
    if isinstance(datas, pa.Table):
        return datas
    if isinstance(datas, pd.DataFrame):
        return pa.Table.from_pandas(datas, preserve_index=False)
    raise TypeError(f"upsert datas must be pandas.DataFrame or pyarrow.Table, got {type(datas)}")


def _key_tuples_from_table(table: pa.Table, columns: List[str]) -> List[tuple]:
    if table.num_rows == 0:
        return []
    cols = [table.column(name).to_pylist() for name in columns]
    return [tuple(row[i] for row in cols) for i in range(table.num_rows)]


def _predicate_for_key(columns: List[str], key: tuple) -> str:
    parts = []
    for col, value in zip(columns, key):
        if value is None or (isinstance(value, float) and pd.isna(value)):
            parts.append(f"{col} IS NULL")
        else:
            parts.append(f"{col} = {_sql_literal(value)}")
    return "(" + " AND ".join(parts) + ")"


def _where_for_keys(columns: List[str], keys: List[tuple]) -> List[str]:
    """Split key predicates into chunks so IN/OR clauses stay bounded."""
    if not keys:
        return []
    clauses = [_predicate_for_key(columns, key) for key in keys]
    return [
        " OR ".join(clauses[i : i + _UPSERT_KEY_IN_CHUNK])
        for i in range(0, len(clauses), _UPSERT_KEY_IN_CHUNK)
    ]


def _query_projected(
    lance_table,
    where: str,
    columns: Optional[List[str]],
) -> pa.Table:
    query = lance_table.search().where(where)
    if columns is not None:
        query = query.select(columns)
    # Prefer Arrow to avoid pandas dtype surprises on key columns.
    if hasattr(query, "to_arrow"):
        return query.to_arrow()
    return pa.Table.from_pandas(query.to_pandas(), preserve_index=False)


def _align_table_to_schema(table: pa.Table, schema: pa.Schema) -> pa.Table:
    arrays = []
    for field in schema:
        if field.name in table.column_names:
            column = table.column(field.name)
            if column.type != field.type:
                try:
                    column = column.cast(field.type)
                except Exception:
                    column = pa.array(column.to_pylist(), type=field.type)
            arrays.append(column)
        else:
            arrays.append(pa.nulls(table.num_rows, type=field.type))
    return pa.Table.from_arrays(arrays, schema=schema)


def _overlay_matched_rows(
    existing: pa.Table,
    source: pa.Table,
    key_columns: List[str],
) -> pa.Table:
    """Apply source columns onto existing rows matched by key (partial-update semantics)."""
    if existing.num_rows == 0:
        return source
    existing_df = _to_pandas(existing)
    source_df = _to_pandas(source)
    existing_df = existing_df.set_index(key_columns, drop=False)
    source_df = source_df.set_index(key_columns, drop=False)
    # Keep source row order; update only columns present in source.
    merged = existing_df.loc[source_df.index].copy()
    for column in source_df.columns:
        merged[column] = source_df[column]
    return pa.Table.from_pandas(merged.reset_index(drop=True), preserve_index=False)


def _mask_rows_for_keys(table: pa.Table, columns: List[str], keys: set) -> pa.Table:
    if table.num_rows == 0 or not keys:
        return table.slice(0, 0)
    key_list = _key_tuples_from_table(table, columns)
    indices = [i for i, key in enumerate(key_list) if key in keys]
    if not indices:
        return table.slice(0, 0)
    return table.take(indices)


def _execute_merge_insert(
    lance_table,
    columns,
    datas,
    *,
    insert_missing: bool,
    use_native_merge_insert: bool = False,
) -> None:
    """Insert-or-replace for upsert.

    Default (use_native_merge_insert=False): key-probe → overlay → delete → add.
    Avoids Lance merge_insert Arrow i32 offset overflow / OOM on large
    string/binary columns. Partial updates use ArrowDtype-aware to_pandas so
    extension types such as arrow.json round-trip.

    use_native_merge_insert=True: Lance merge_insert (may overflow/OOM on wide
    variable-length tables).

    Semantics:
    - insert_missing=True: update matched keys, insert unmatched keys
    - insert_missing=False: update matched keys only; unmatched source rows dropped
    - source may carry a subset of columns; matched rows keep unspecified fields
    """
    if use_native_merge_insert:
        builder = lance_table.merge_insert(columns).when_matched_update_all()
        if insert_missing:
            builder = builder.when_not_matched_insert_all()
        builder.execute(datas)
        return

    source = _as_arrow_table(datas)
    if source.num_rows == 0:
        return
    for column in columns:
        if column not in source.column_names:
            raise ValueError(f"upsert match column {column!r} missing from source data")

    source_keys = _key_tuples_from_table(source.select(columns), columns)
    unique_source_keys = list(dict.fromkeys(source_keys))
    existing_keyset: set = set()
    for where in _where_for_keys(columns, unique_source_keys):
        found = _query_projected(lance_table, where, columns)
        existing_keyset.update(_key_tuples_from_table(found, columns))

    matched_keys = {key for key in unique_source_keys if key in existing_keyset}
    new_keys = {key for key in unique_source_keys if key not in existing_keyset}

    append_parts: List[pa.Table] = []
    target_schema = lance_table.schema

    if matched_keys:
        source_matched = _mask_rows_for_keys(source, columns, matched_keys)
        # Partial payloads: load only the matched rows (batch-sized), overlay, then replace.
        needs_overlay = any(name not in source.column_names for name in target_schema.names)
        if needs_overlay:
            existing_parts = []
            for where in _where_for_keys(columns, list(matched_keys)):
                existing_parts.append(_query_projected(lance_table, where, None))
            existing_full = (
                pa.concat_tables(existing_parts, promote_options="default")
                if existing_parts
                else source_matched.slice(0, 0)
            )
            # De-dupe existing by key in case of historical duplicates; last wins.
            if existing_full.num_rows:
                existing_df = _to_pandas(existing_full).drop_duplicates(
                    subset=columns, keep="last"
                )
                existing_full = pa.Table.from_pandas(existing_df, preserve_index=False)
            replaced = _overlay_matched_rows(existing_full, source_matched, columns)
        else:
            replaced = source_matched
        append_parts.append(_align_table_to_schema(replaced, target_schema))
        for where in _where_for_keys(columns, list(matched_keys)):
            lance_table.delete(where)
        if hasattr(lance_table, "checkout_latest"):
            try:
                lance_table.checkout_latest()
            except Exception:
                pass

    if insert_missing and new_keys:
        source_new = _mask_rows_for_keys(source, columns, new_keys)
        append_parts.append(_align_table_to_schema(source_new, target_schema))

    if not append_parts:
        return
    to_add = append_parts[0] if len(append_parts) == 1 else pa.concat_tables(append_parts)
    if to_add.num_rows:
        lance_table.add(to_add)


def _materialized_upsert_partitions(table, wanted):
    materialized, catalog_names = table._partition_catalog()
    materialized_set = set(materialized)
    return [partition for partition in wanted if partition in materialized_set], catalog_names


def _is_table_not_found(exc: BaseException) -> bool:
    return isinstance(exc, ValueError) and "not found" in str(exc).lower()


def _optimize_indices_on_lance_table(
    lance_table,
    *,
    retrain: bool = False,
    num_indices_to_merge: Optional[int] = None,
    index_names: Optional[List[str]] = None,
) -> None:
    kwargs = {}
    if retrain:
        kwargs["retrain"] = True
    if num_indices_to_merge is not None:
        kwargs["num_indices_to_merge"] = num_indices_to_merge
    if index_names is not None:
        kwargs["index_names"] = index_names

    def _run():
        lance_table.to_lance().optimize.optimize_indices(**kwargs)
        lance_table.checkout_latest()

    _run_debug_step("optimize_indices", _run)


def _compact_files_kwargs(
    *,
    batch_size: Optional[int] = DEFAULT_COMPACT_BATCH_SIZE,
    max_source_fragments: Optional[int] = None,
    extra: Optional[dict] = None,
) -> dict:
    opts = dict(extra or {})
    if batch_size is not None:
        opts["batch_size"] = batch_size
    if max_source_fragments is not None:
        opts["max_source_fragments"] = max_source_fragments
    return opts


def _compact_files_on_lance_table(
    lance_table,
    *,
    batch_size: Optional[int] = DEFAULT_COMPACT_BATCH_SIZE,
    max_source_fragments: Optional[int] = None,
    **kwargs,
):
    compact = lance_table.to_lance().optimize.compact_files
    opts = _compact_files_kwargs(
        batch_size=batch_size,
        max_source_fragments=max_source_fragments,
        extra=kwargs,
    )
    signature = inspect.signature(compact)
    supported = set(signature.parameters)
    accepts_var_keyword = any(
        parameter.kind == inspect.Parameter.VAR_KEYWORD
        for parameter in signature.parameters.values()
    )
    if not accepts_var_keyword:
        unknown = [key for key in opts if key not in supported]
        if unknown:
            raise TypeError(
                f"compact_files does not support {unknown} on this pylance version; "
                f"supported={sorted(supported)}"
            )
        opts = {key: value for key, value in opts.items() if key in supported}

    def _run():
        stats = compact(**opts)
        lance_table.checkout_latest()
        return stats

    return _run_debug_step("compact_files", _run)


def _cleanup_on_lance_table(
    lance_table,
    *,
    cleanup_older_than: Optional[timedelta] = None,
    delete_unverified: bool = False,
):
    older_than = cleanup_older_than if cleanup_older_than is not None else OPTIMIZE_CLEANUP_OLDER_THAN

    def _run():
        stats = lance_table.to_lance().cleanup_old_versions(
            older_than,
            delete_unverified=delete_unverified,
        )
        lance_table.checkout_latest()
        return stats

    return _run_debug_step("cleanup_old_versions", _run)


def _full_optimize_on_lance_table(
    lance_table,
    *,
    cleanup_older_than: Optional[timedelta] = None,
    delete_unverified: bool = False,
    retrain: bool = False,
    batch_size: Optional[int] = DEFAULT_COMPACT_BATCH_SIZE,
    max_source_fragments: Optional[int] = None,
):
    stats = _compact_files_on_lance_table(
        lance_table,
        batch_size=batch_size,
        max_source_fragments=max_source_fragments,
    )
    _cleanup_on_lance_table(
        lance_table,
        cleanup_older_than=cleanup_older_than,
        delete_unverified=delete_unverified,
    )
    _optimize_indices_on_lance_table(lance_table, retrain=retrain)
    return stats


class BaseTable:
    """Base class for table handling"""

    def __init__(
        self,
        db_conn: LanceDBConnection,
        schema_table: InformationSchemaTable,
        table_name: str,
        schema: pa.Schema,
        mode: str,
    ) -> None:
        assert table_name, "table_name cannot be empty"
        assert schema_table, "schema_table cannot be empty"
        assert db_conn is not None, "db_conn cannot be None"

        self.raw_table_name = table_name
        self.db_conn = db_conn
        self.schema_table = schema_table
        self.schema = schema
        self.mode = mode

    def create_table(self):
        raise NotImplementedError

    def drop_table(self, partition=None):
        raise NotImplementedError

    def add(self, datas: Union[pd.DataFrame, pa.Table], partition=None):
        raise NotImplementedError

    def count_rows(self, partition=None) -> int:
        raise NotImplementedError

    def filter(
        self,
        query: str,
        limit: int = None,
        columns: List[str] = None,
        offset: int = None,
        *,
        partitions: list = None,
        partition_cond: str = None,
        order_by: str = None,
        ascending: bool = True,
        checkout_latest: bool = False,
    ) -> pd.DataFrame:
        raise NotImplementedError

    def create_scalar_index(
        self,
        column: str,
        partition=None,
        index_type: str = "BTREE",
        wait_timeout: Optional[timedelta] = None,
    ):
        raise NotImplementedError

    def create_fts_index(self, column: str, *, partition=None, wait: bool = True, **kwargs):
        raise NotImplementedError(_FTS_SIMPLE_ONLY_MSG)

    def fts_search(
        self,
        query: str,
        *,
        where: str = None,
        limit: int = None,
        columns: List[str] = None,
        partition=None,
        checkout_latest: bool = False,
        max_concurrency: int = DEFAULT_FTS_MAX_CONCURRENCY,
        **lance_kwargs,
    ) -> pd.DataFrame:
        raise NotImplementedError(_FTS_SIMPLE_ONLY_MSG)

    def list_indices(self, partition=None) -> list[IndexConfig]:
        raise NotImplementedError

    def list_index_coverage(
        self, partition=None, index_name: Optional[str] = None
    ) -> List[IndexCoverage]:
        raise NotImplementedError

    def partition_status(self, partition=None) -> PartitionStatus:
        raise NotImplementedError

    def compact_files(
        self,
        *,
        partition=None,
        batch_size: Optional[int] = DEFAULT_COMPACT_BATCH_SIZE,
        max_source_fragments: Optional[int] = None,
        **kwargs,
    ):
        raise NotImplementedError

    def cleanup_old_versions(
        self,
        *,
        partition=None,
        cleanup_older_than: Optional[timedelta] = None,
        delete_unverified: bool = False,
    ):
        raise NotImplementedError

    def optimize(
        self,
        *,
        partition=None,
        cleanup_older_than: Optional[timedelta] = None,
        delete_unverified: bool = False,
        retrain: bool = False,
        batch_size: Optional[int] = DEFAULT_COMPACT_BATCH_SIZE,
        max_source_fragments: Optional[int] = None,
        max_unindexed_rows: Optional[int] = None,
        max_unindexed_ratio: Optional[float] = None,
    ):
        raise NotImplementedError

    def optimize_indices(
        self,
        *,
        partition=None,
        retrain: bool = False,
        num_indices_to_merge: Optional[int] = None,
        index_names: Optional[List[str]] = None,
        max_unindexed_rows: Optional[int] = None,
        max_unindexed_ratio: Optional[float] = None,
    ) -> None:
        raise NotImplementedError

    def to_pandas(self, partition=None) -> pd.DataFrame:
        raise NotImplementedError

    def clear(self, partition=None):
        raise NotImplementedError

    def delete(self, where: str, partition=None):
        raise NotImplementedError

    def update(self, where: str, values: dict, partition=None):
        raise NotImplementedError

    def upsert(
        self,
        columns: List[str],
        datas: Union[pd.DataFrame, pa.Table],
        partition=None,
        *,
        insert_missing: bool = True,
        use_native_merge_insert: bool = False,
    ):
        raise NotImplementedError

    def add_columns(self, transforms: Union[Dict[str, str], pa.field, List[pa.field], pa.Schema]):
        raise NotImplementedError


class SimpleTable(BaseTable):
    """Simple table without partitions"""

    def __init__(
        self,
        db_conn: LanceDBConnection,
        schema_table: InformationSchemaTable,
        table_name: str,
        schema: pa.Schema = None,
        mode: str = None,
    ) -> None:
        super().__init__(db_conn, schema_table, table_name, schema, mode)
        self.table_name = table_name
        if schema is not None:
            self.table = self.create_table()
        else:
            self.table = self.open_table()

    @classmethod
    def from_table_name(
        cls, db_conn: LanceDBConnection, schema_table: InformationSchemaTable, table_name: str
    ):
        return cls(db_conn, schema_table, table_name)

    def create_table(self):
        self.table = self.db_conn.create_table(self.table_name, schema=self.schema, mode=self.mode)
        return self.table

    def open_table(self):
        self.table = self.db_conn.open_table(self.table_name)
        return self.table

    def drop_table(self, partition=None):
        assert partition is None, "Partitioning not supported for SimpleTable"
        self.db_conn.drop_table(self.table_name)

    def add(self, datas: Union[pd.DataFrame, pa.Table], partition=None):
        assert partition is None, "Partitioning not supported for SimpleTable"
        if self.table is None:
            self.open_table()
        self.table.add(datas)

    def count_rows(self, partition=None) -> int:
        assert partition is None, "Partitioning not supported for SimpleTable"
        if self.table is None:
            self.open_table()
        return self.table.count_rows()

    def filter(
        self,
        query: str,
        limit: int = None,
        columns: List[str] = None,
        offset: int = None,
        *,
        partitions: list = None,
        partition_cond: str = None,
        order_by: str = None,
        ascending: bool = True,
        checkout_latest: bool = False,
    ) -> pd.DataFrame:
        assert partitions is None and partition_cond is None, (
            "Partitioning not supported for SimpleTable"
        )
        if self.table is None:
            self.open_table()
        if checkout_latest:
            self.table.checkout_latest()
        if order_by is not None:
            return _filter_with_lance(
                self.table, query, limit, columns, offset, order_by, ascending
            )
        query_stat = self.table.search().where(query)
        if columns is not None:
            query_stat = query_stat.select(columns)
        if limit is not None:
            query_stat = query_stat.limit(limit)
        if offset is not None:
            query_stat = query_stat.offset(offset)
        return query_stat.to_pandas()

    def create_scalar_index(
        self,
        column: str,
        partition=None,
        index_type: str = "BTREE",
        wait_timeout: Optional[timedelta] = None,
    ):
        assert partition is None, "Partitioning not supported for SimpleTable"
        if self.table is None:
            self.open_table()
        _compact_files_on_lance_table(
            self.table,
            batch_size=DEFAULT_COMPACT_BATCH_SIZE,
        )

        def _create():
            self.table.create_scalar_index(column, index_type=index_type)
            index_name = f"{column}_idx"
            _complete_scalar_index_create(self.table, index_name, wait_timeout=wait_timeout)

        _run_debug_step("create_index", _create)

    def create_fts_index(self, column: str, *, partition=None, wait: bool = True, **kwargs):
        _reject_fts_partition(partition)
        if self.table is None:
            self.open_table()
        self.table.create_fts_index(column, **kwargs)
        if wait:
            index_name = f"{column}_idx"
            self.table.wait_for_index([index_name])

    def fts_search(
        self,
        query: str,
        *,
        where: str = None,
        limit: int = None,
        columns: List[str] = None,
        partition=None,
        checkout_latest: bool = False,
        max_concurrency: int = DEFAULT_FTS_MAX_CONCURRENCY,
        **lance_kwargs,
    ) -> pd.DataFrame:
        del max_concurrency
        _reject_fts_partition(partition)
        if self.table is None:
            self.open_table()
        if checkout_latest:
            self.table.checkout_latest()
        search_kwargs = dict(lance_kwargs)
        search_kwargs["query_type"] = "fts"
        query_stat = self.table.search(query, **search_kwargs)
        if where is not None:
            query_stat = query_stat.where(where)
        if columns is not None:
            query_stat = query_stat.select(columns)
        if limit is not None:
            query_stat = query_stat.limit(limit)
        return query_stat.to_pandas()

    def list_indices(self, partition=None) -> list[IndexConfig]:
        assert partition is None, "Partitioning not supported for SimpleTable"
        if self.table is None:
            self.open_table()
        return self.table.list_indices()

    def list_index_coverage(
        self, partition=None, index_name: Optional[str] = None
    ) -> List[IndexCoverage]:
        assert partition is None, "Partitioning not supported for SimpleTable"
        if self.table is None:
            self.open_table()
        return _coverage_for_lance_table(
            self.table, self.raw_table_name, None, index_name=index_name
        )

    def compact_files(
        self,
        *,
        partition=None,
        batch_size: Optional[int] = DEFAULT_COMPACT_BATCH_SIZE,
        max_source_fragments: Optional[int] = None,
        **kwargs,
    ):
        assert partition is None, "Partitioning not supported for SimpleTable"
        if self.table is None:
            self.open_table()
        return _compact_files_on_lance_table(
            self.table,
            batch_size=batch_size,
            max_source_fragments=max_source_fragments,
            **kwargs,
        )

    def cleanup_old_versions(
        self,
        *,
        partition=None,
        cleanup_older_than: Optional[timedelta] = None,
        delete_unverified: bool = False,
    ):
        assert partition is None, "Partitioning not supported for SimpleTable"
        if self.table is None:
            self.open_table()
        return _cleanup_on_lance_table(
            self.table,
            cleanup_older_than=cleanup_older_than,
            delete_unverified=delete_unverified,
        )

    def optimize(
        self,
        *,
        partition=None,
        cleanup_older_than: Optional[timedelta] = None,
        delete_unverified: bool = False,
        retrain: bool = False,
        batch_size: Optional[int] = DEFAULT_COMPACT_BATCH_SIZE,
        max_source_fragments: Optional[int] = None,
        max_unindexed_rows: Optional[int] = None,
        max_unindexed_ratio: Optional[float] = None,
    ):
        assert partition is None, "Partitioning not supported for SimpleTable"
        if self.table is None:
            self.open_table()
        stats = _full_optimize_on_lance_table(
            self.table,
            cleanup_older_than=cleanup_older_than,
            delete_unverified=delete_unverified,
            retrain=retrain,
            batch_size=batch_size,
            max_source_fragments=max_source_fragments,
        )
        failures = []
        failure = _partition_coverage_failure(
            self.list_index_coverage(),
            max_unindexed_rows=max_unindexed_rows,
            max_unindexed_ratio=max_unindexed_ratio,
        )
        if failure is not None:
            failures.append(failure)
        _raise_if_coverage_failures(failures)
        return stats

    def optimize_indices(
        self,
        *,
        partition=None,
        retrain: bool = False,
        num_indices_to_merge: Optional[int] = None,
        index_names: Optional[List[str]] = None,
        max_unindexed_rows: Optional[int] = None,
        max_unindexed_ratio: Optional[float] = None,
    ) -> None:
        assert partition is None, "Partitioning not supported for SimpleTable"
        if self.table is None:
            self.open_table()
        _optimize_indices_on_lance_table(
            self.table,
            retrain=retrain,
            num_indices_to_merge=num_indices_to_merge,
            index_names=index_names,
        )
        failures = []
        failure = _partition_coverage_failure(
            self.list_index_coverage(),
            max_unindexed_rows=max_unindexed_rows,
            max_unindexed_ratio=max_unindexed_ratio,
        )
        if failure is not None:
            failures.append(failure)
        _raise_if_coverage_failures(failures)

    def to_pandas(self, partition=None) -> pd.DataFrame:
        assert partition is None, "Partitioning not supported for SimpleTable"
        if self.table is None:
            self.open_table()
        return self.table.to_pandas()

    def delete(self, where: str, partition=None):
        assert partition is None, "Partitioning not supported for SimpleTable"
        if self.table is None:
            self.open_table()
        self.table.delete(where)

    def update(self, where: str, values: dict, partition=None):
        assert partition is None, "Partitioning not supported for SimpleTable"
        if self.table is None:
            self.open_table()
        self.table.update(where, values)

    def upsert(
        self,
        columns: List[str],
        datas: Union[pd.DataFrame, pa.Table],
        partition=None,
        *,
        insert_missing: bool = True,
        use_native_merge_insert: bool = False,
    ):
        assert partition is None, "Partitioning not supported for SimpleTable"
        if self.table is None:
            self.open_table()
        _execute_merge_insert(
            self.table,
            columns,
            datas,
            insert_missing=insert_missing,
            use_native_merge_insert=use_native_merge_insert,
        )

    def add_columns(self, transforms: Union[Dict[str, str], pa.field, List[pa.field], pa.Schema]):
        if self.table is None:
            self.open_table()

        self.table.add_columns(transforms)
        self.schema = self.table.schema


class ValuePartitionTable(BaseTable):
    """Table for VALUE partition type"""

    def __init__(
        self,
        db_conn: LanceDBConnection,
        schema_table: InformationSchemaTable,
        table_name: str,
        schema: pa.Schema,
        mode: str,
        partition_column: str,
        partition: str = None,
    ) -> None:
        super().__init__(db_conn, schema_table, table_name, schema, mode)
        assert partition_column, "Partition column must be specified"
        assert mode != "overwrite", "mode cannot be overwrite for VALUE partition type"

        self.partition_column = partition_column
        self.table_name_prefix = f"{table_name}_type_VALUE_column_{partition_column}_partition_"
        self.tables = {}
        self._lock = threading.Lock()  # Add thread lock for concurrent access
        if partition is not None and mode == "OPEN":
            self.open_table([partition], create_when_missing=False)

    def add(self, datas: pd.DataFrame, partition=None):
        dfs = {
            d: g.reset_index(drop=True) for d, g in datas.groupby(self.partition_column, sort=False)
        }
        if partition is not None:
            assert len(dfs) == 1 and partition in dfs, f"datas must belong partition='{partition}'"

        with self._lock:
            self.open_table(list(dfs.keys()), create_when_missing=True)
        for partition, value in dfs.items():
            self.tables[partition].add(value)

    def get_table_name(self, partition):
        return self.table_name_prefix + str(partition)

    def get_partition(self, table_name):
        return table_name[len(self.table_name_prefix) :]

    def open_table(self, partitions, create_when_missing=False, table_names=None):
        for partition in partitions:
            assert partition, "partition can not be None"
            assert isinstance(partition, str), "partition must be a string"
        missing = [partition for partition in partitions if partition not in self.tables]
        if not missing:
            return

        if table_names is None:
            table_names = set(self.db_conn.list_tables().tables)
        else:
            table_names = set(table_names)
        for partition in missing:
            table_name = self.get_table_name(partition)
            if table_name in table_names:
                table = self.db_conn.open_table(table_name)
            elif create_when_missing:
                try:
                    table = self.db_conn.create_table(
                        table_name,
                        schema=self.schema,
                        mode="create",
                    )
                except ValueError as e:
                    # Table might have been created by another thread
                    if "already exists" in str(e):
                        table = self.db_conn.open_table(table_name)
                    else:
                        raise
            else:
                raise ValueError(
                    f"Table {self.raw_table_name} partition {partition} does not exist"
                )
            self.tables[partition] = table

    def _partition_catalog(self) -> tuple[list[str], set[str]]:
        table_names = set(self.db_conn.list_tables().tables)
        partitions = []
        for table_name in table_names:
            if table_name.startswith(self.table_name_prefix):
                partitions.append(self.get_partition(table_name))
        return partitions, table_names

    def list_partitions(self) -> list[str]:
        partitions, _ = self._partition_catalog()
        return partitions

    def count_rows(self, partition=None) -> int:
        if partition is not None:
            self.open_table([partition])
            return self.tables[partition].count_rows()

        all_partitions = self.list_partitions()
        self.open_table(all_partitions)
        result = 0
        for table in self.tables.values():
            result += table.count_rows()
        return result

    def _contain_index(self, table, index_name):
        index_list = table.list_indices()
        for index in index_list:
            if index.name == index_name:
                return True
        return False

    def create_scalar_index(
        self,
        column: str,
        partition=None,
        index_type: str = "BTREE",
        wait_timeout: Optional[timedelta] = None,
    ):
        if partition is not None:
            partitions = [partition]
        else:
            partitions = self.list_partitions()

        self.open_table(partitions)
        for partition in partitions:
            index_name = f"{column}_idx"
            _compact_files_on_lance_table(
                self.tables[partition],
                batch_size=DEFAULT_COMPACT_BATCH_SIZE,
            )

            def _create(p=partition, name=index_name):
                self.tables[p].create_scalar_index(column, index_type=index_type)
                _complete_scalar_index_create(
                    self.tables[p], name, wait_timeout=wait_timeout
                )

            _run_debug_step("create_index", _create)

    def list_indices(self, partition) -> list[IndexConfig]:
        assert partition is not None, (
            "partition cannot be None when value partition table listing indices"
        )
        self.open_table([partition])
        return self.tables[partition].list_indices()

    def list_index_coverage(
        self, partition=None, index_name: Optional[str] = None
    ) -> List[IndexCoverage]:
        assert partition is not None, (
            "partition cannot be None when value partition table listing index coverage"
        )
        self.open_table([partition])
        return _coverage_for_lance_table(
            self.tables[partition],
            self.raw_table_name,
            partition,
            index_name=index_name,
        )

    def compact_files(
        self,
        *,
        partition=None,
        batch_size: Optional[int] = DEFAULT_COMPACT_BATCH_SIZE,
        max_source_fragments: Optional[int] = None,
        **kwargs,
    ):
        if partition is not None:
            partitions = [partition]
        else:
            partitions = self.list_partitions()

        self.open_table(partitions)
        stats = None
        for p in partitions:
            stats = _compact_files_on_lance_table(
                self.tables[p],
                batch_size=batch_size,
                max_source_fragments=max_source_fragments,
                **kwargs,
            )
        return stats

    def cleanup_old_versions(
        self,
        *,
        partition=None,
        cleanup_older_than: Optional[timedelta] = None,
        delete_unverified: bool = False,
    ):
        if partition is not None:
            partitions = [partition]
        else:
            partitions = self.list_partitions()

        self.open_table(partitions)
        stats = None
        for p in partitions:
            stats = _cleanup_on_lance_table(
                self.tables[p],
                cleanup_older_than=cleanup_older_than,
                delete_unverified=delete_unverified,
            )
        return stats

    def optimize(
        self,
        *,
        partition=None,
        cleanup_older_than: Optional[timedelta] = None,
        delete_unverified: bool = False,
        retrain: bool = False,
        batch_size: Optional[int] = DEFAULT_COMPACT_BATCH_SIZE,
        max_source_fragments: Optional[int] = None,
        max_unindexed_rows: Optional[int] = None,
        max_unindexed_ratio: Optional[float] = None,
    ):
        if partition is not None:
            partitions = [partition]
        else:
            partitions = self.list_partitions()

        self.open_table(partitions)

        def _body(p):
            return _full_optimize_on_lance_table(
                self.tables[p],
                cleanup_older_than=cleanup_older_than,
                delete_unverified=delete_unverified,
                retrain=retrain,
                batch_size=batch_size,
                max_source_fragments=max_source_fragments,
            )

        return _run_partitions_with_coverage(
            self,
            partitions,
            _body,
            max_unindexed_rows=max_unindexed_rows,
            max_unindexed_ratio=max_unindexed_ratio,
        )

    def optimize_indices(
        self,
        *,
        partition=None,
        retrain: bool = False,
        num_indices_to_merge: Optional[int] = None,
        index_names: Optional[List[str]] = None,
        max_unindexed_rows: Optional[int] = None,
        max_unindexed_ratio: Optional[float] = None,
    ) -> None:
        if partition is not None:
            partitions = [partition]
        else:
            partitions = self.list_partitions()

        self.open_table(partitions)

        def _body(p):
            _optimize_indices_on_lance_table(
                self.tables[p],
                retrain=retrain,
                num_indices_to_merge=num_indices_to_merge,
                index_names=index_names,
            )
            return None

        _run_partitions_with_coverage(
            self,
            partitions,
            _body,
            max_unindexed_rows=max_unindexed_rows,
            max_unindexed_ratio=max_unindexed_ratio,
        )

    def drop_table(self, partition=None):
        if partition is not None:
            partitions = [partition]
        else:
            partitions = self.list_partitions()

        for partition in partitions:
            table_name = self.get_table_name(partition)
            self.db_conn.drop_table(table_name)
            self.tables.pop(partition, None)

    def filter(
        self,
        query: str,
        limit: int = None,
        columns: List[str] = None,
        offset: int = None,
        *,
        partitions: list = None,
        partition_cond: str = None,
        order_by: str = None,
        ascending: bool = True,
        checkout_latest: bool = False,
    ) -> pd.DataFrame:
        catalog_names = None
        if partitions is None:
            partitions, catalog_names = self._partition_catalog()
            if partition_cond is not None:
                partitions = filter_values(
                    partitions, partition_cond, column_name=self.partition_column
                )
        if offset is not None:
            assert len(partitions) == 1, "offset is not supported for multiple partitions"
        partitions = sorted(partitions)

        self.open_table(partitions, table_names=catalog_names)
        result = pd.DataFrame()
        for partition in partitions:
            table = self.tables[partition]
            if checkout_latest:
                table.checkout_latest()
            if order_by is not None:
                query_result = _filter_with_lance(
                    table, query, limit, columns, offset, order_by, ascending
                )
            else:
                query_stat = table.search().where(query)
                if columns is not None:
                    query_stat = query_stat.select(columns)
                if limit is not None:
                    query_stat = query_stat.limit(limit)
                if offset is not None:
                    query_stat = query_stat.offset(offset)
                query_result = query_stat.to_pandas()
            result = pd.concat([result, query_result], ignore_index=True)
            if limit is not None:
                limit -= len(query_result)
                if limit <= 0:
                    break

        return result

    def to_pandas(self, partition) -> pd.DataFrame:
        assert partition is not None, (
            "partition cannot be None when value partition table to_pandas"
        )
        self.open_table([partition])
        return self.tables[partition].to_pandas()

    def delete(self, where: str, partition=None):
        partitions = []
        if partition is not None:
            partitions = [partition]
        else:
            partitions = self.list_partitions()

        self.open_table(partitions)
        for partition in partitions:
            self.tables[partition].delete(where)

    def update(self, where: str, values: dict, partition=None):
        partitions = []
        if partition is not None:
            partitions = [partition]
        else:
            partitions = self.list_partitions()

        self.open_table(partitions)
        for partition in partitions:
            self.tables[partition].update(where, values)

    def upsert(
        self,
        columns: List[str],
        datas: pd.DataFrame,
        partition=None,
        *,
        insert_missing: bool = True,
        use_native_merge_insert: bool = False,
    ):
        dfs = {
            d: g.reset_index(drop=True) for d, g in datas.groupby(self.partition_column, sort=False)
        }
        if partition is not None:
            assert len(dfs) == 1 and partition in dfs, f"datas must belong partition='{partition}'"

        wanted = list(dfs.keys())
        if insert_missing:
            self.open_table(wanted, create_when_missing=True)
        else:
            wanted, catalog_names = _materialized_upsert_partitions(self, wanted)
            if not wanted:
                return
            self.open_table(wanted, create_when_missing=False, table_names=catalog_names)
        for partition_key in wanted:
            _execute_merge_insert(
                self.tables[partition_key],
                columns,
                dfs[partition_key],
                insert_missing=insert_missing,
                use_native_merge_insert=use_native_merge_insert,
            )

    @classmethod
    def from_table_name(
        cls,
        db_conn: LanceDBConnection,
        schema_table: InformationSchemaTable,
        table_name: str,
        partition=None,
    ):
        if not schema_table.exist(table_name):
            schema_table.reload()
        assert schema_table.exist(table_name), f"Table {table_name} does not exist"
        schema_record = schema_table.get(table_name)
        assert schema_record.schema is not None, f"Table {table_name} does not have a schema"
        assert schema_record.partition_column is not None, (
            f"Table {table_name} does not have a partition_column"
        )
        assert schema_record.partition_type == "VALUE", (
            f"Table {table_name} partition_type={schema_record.partition_type}, not equal to VALUE"
        )

        return cls(
            db_conn,
            schema_table,
            table_name,
            schema=schema_record.schema,
            mode="OPEN",
            partition_column=schema_record.partition_column,
            partition=partition,
        )

    def add_columns(self, transforms: Union[Dict[str, str], pa.field, List[pa.field], pa.Schema]):
        partitions = self.list_partitions()
        self.open_table(partitions)
        schema_updated = False
        for partition in partitions:
            self.tables[partition].add_columns(transforms)
            if not schema_updated:
                self.schema = self.tables[partition].schema
                schema_updated = True


class HashPartitionTable(BaseTable):
    """Table for HASH partition type"""

    def __init__(
        self,
        db_conn: LanceDBConnection,
        schema_table: InformationSchemaTable,
        table_name: str,
        schema: pa.Schema,
        mode: str,
        partition_column: str,
        partitions: int,
        partition: int = None,
    ) -> None:
        super().__init__(db_conn, schema_table, table_name, schema, mode)
        assert isinstance(partitions, int) and partitions > 0, (
            "partitions must be a positive integer"
        )
        assert partition_column, "Partition column must be specified"
        assert mode != "overwrite", "mode cannot be overwrite for HASH partition type"

        self.partition_column = partition_column
        self.partitions = partitions
        self.table_name_prefix = (
            f"{table_name}_type_HASH_column_{partition_column}_partitions_{partitions}_partition_"
        )
        self.tables = {}
        self._lock = threading.RLock()  # Reentrant: add() opens tables under the same lock
        if partition is not None and mode == "OPEN":
            self.open_table([partition], create_when_missing=False)

    def _hash_partition(self, value) -> int:
        """Calculate hash partition index for a value"""
        return stable_hash(value) % self.partitions

    def get_table_name(self, partition: int) -> str:
        return self.table_name_prefix + str(partition)

    def get_partition(self, table_name: str) -> int:
        return int(table_name[len(self.table_name_prefix) :])

    def open_table(self, partitions: List[int], create_when_missing=False, table_names=None):
        for partition in partitions:
            assert partition is not None, "partition can not be None"
            assert isinstance(partition, int), "partition must be an integer"
            assert 0 <= partition < self.partitions, (
                f"partition must be in range [0, {self.partitions})"
            )
        with self._lock:
            missing = [partition for partition in partitions if partition not in self.tables]
            if not missing:
                return

            if table_names is None:
                table_names = set(self.db_conn.list_tables().tables)
            else:
                table_names = set(table_names)
            for partition in missing:
                table_name = self.get_table_name(partition)
                if table_name in table_names:
                    table = self.db_conn.open_table(table_name)
                elif create_when_missing:
                    try:
                        table = self.db_conn.create_table(
                            table_name,
                            schema=self.schema,
                            mode="create",
                        )
                    except ValueError as e:
                        # Table might have been created by another thread
                        if "already exists" in str(e):
                            table = self.db_conn.open_table(table_name)
                        else:
                            raise
                else:
                    raise ValueError(
                        f"Table {self.raw_table_name} partition {partition} does not exist"
                    )
                self.tables[partition] = table

    def _partition_catalog(self) -> tuple[List[int], set[str]]:
        table_names = set(self.db_conn.list_tables().tables)
        partitions = []
        for table_name in table_names:
            if table_name.startswith(self.table_name_prefix):
                partitions.append(self.get_partition(table_name))
        return partitions, table_names

    def list_partitions(self) -> List[int]:
        partitions, _ = self._partition_catalog()
        return partitions

    def add_arrow(self, datas: pa.Table, partition: int):
        assert isinstance(partition, int), "partition must be an integer"
        _assert_arrow_belongs_to_hash_partition(
            datas, self.partition_column, partition, self.partitions
        )
        if datas.num_rows == 0:
            return
        with self._lock:
            self.open_table([partition], create_when_missing=True)
        self.tables[partition].add(datas)

    def _groups_for_write(self, datas, partition) -> dict:
        groups = (
            _split_arrow_by_hash(datas, self.partition_column, self.partitions)
            if isinstance(datas, pa.Table)
            else _split_pandas_by_hash(datas, self.partition_column, self.partitions)
        )
        if partition is not None:
            assert (
                len(groups) == 1 and partition in groups
            ), f"datas must belong partition={partition}"
        return groups

    def add(self, datas: Union[pd.DataFrame, pa.Table], partition=None):
        groups = self._groups_for_write(datas, partition)
        if not groups:
            return
        with self._lock:
            self.open_table(list(groups.keys()), create_when_missing=True)
        for partition_idx, value in groups.items():
            self.tables[partition_idx].add(value)

    def count_rows(self, partition=None) -> int:
        if partition is not None:
            self.open_table([partition])
            return self.tables[partition].count_rows()

        all_partitions = self.list_partitions()
        self.open_table(all_partitions)
        result = 0
        for table in self.tables.values():
            result += table.count_rows()
        return result

    def _contain_index(self, table, index_name):
        index_list = table.list_indices()
        for index in index_list:
            if index.name == index_name:
                return True
        return False

    def create_scalar_index(
        self,
        column: str,
        partition=None,
        index_type: str = "BTREE",
        wait_timeout: Optional[timedelta] = None,
    ):
        if partition is not None:
            partitions = [partition]
        else:
            partitions = self.list_partitions()

        self.open_table(partitions)
        for partition in partitions:
            index_name = f"{column}_idx"
            _compact_files_on_lance_table(
                self.tables[partition],
                batch_size=DEFAULT_COMPACT_BATCH_SIZE,
            )

            def _create(p=partition, name=index_name):
                self.tables[p].create_scalar_index(column, index_type=index_type)
                _complete_scalar_index_create(
                    self.tables[p], name, wait_timeout=wait_timeout
                )

            _run_debug_step("create_index", _create)

    def create_fts_index(self, column: str, *, partition=None, wait: bool = True, **kwargs):
        if partition is not None:
            assert isinstance(partition, int), "partition must be an integer"
            assert 0 <= partition < self.partitions, (
                f"partition must be in range [0, {self.partitions})"
            )
            partitions = [partition]
        else:
            partitions = self.list_partitions()

        if not partitions:
            return

        self.open_table(partitions, create_when_missing=False)
        index_name = kwargs.get("name") or f"{column}_idx"
        for current in partitions:
            table = self.tables[current]
            if table.count_rows() == 0:
                continue
            table.create_fts_index(column, **kwargs)
            if wait:
                table.wait_for_index([index_name])

    def fts_search(
        self,
        query: str,
        *,
        where: str = None,
        limit: int = None,
        columns: List[str] = None,
        partition=None,
        checkout_latest: bool = False,
        max_concurrency: int = DEFAULT_FTS_MAX_CONCURRENCY,
        **lance_kwargs,
    ) -> pd.DataFrame:
        if not query or not str(query).strip():
            raise ValueError("fts_search query cannot be empty")
        if columns is None:
            raise ValueError("HASH fts_search requires explicit columns")
        if limit is None or int(limit) <= 0:
            raise ValueError("HASH fts_search requires a positive limit")
        if max_concurrency is None or int(max_concurrency) <= 0:
            raise ValueError("max_concurrency must be a positive integer")

        limit = int(limit)
        max_concurrency = int(max_concurrency)
        catalog_names = None

        if partition is not None:
            assert isinstance(partition, int), "partition must be an integer"
            assert 0 <= partition < self.partitions, (
                f"partition must be in range [0, {self.partitions})"
            )
            materialized, catalog_names = self._partition_catalog()
            if partition not in materialized:
                return pd.DataFrame(columns=list(columns))
            partitions = [partition]
        else:
            partitions, catalog_names = self._partition_catalog()

        if not partitions:
            logger.info("HASH fts_search found no materialized buckets")
            return pd.DataFrame(columns=list(columns))

        self.open_table(partitions, create_when_missing=False, table_names=catalog_names)

        searchable = []
        for current in partitions:
            table = self.tables[current]
            if checkout_latest:
                table.checkout_latest()
            has_fts = _lance_table_has_fts_index(table)
            if partition is not None and not has_fts:
                raise ValueError(
                    f"HASH partition {current} is materialized but has no FTS index"
                )
            if has_fts:
                searchable.append(current)

        if not searchable:
            logger.info("HASH fts_search found no materialized buckets with an FTS index")
            return pd.DataFrame(columns=list(columns))

        workers = max(1, min(max_concurrency, len(searchable)))

        def _search_bucket(bucket: int) -> pd.DataFrame:
            return _fts_search_lance_table(
                self.tables[bucket],
                query,
                where=where,
                limit=limit,
                columns=columns,
                checkout_latest=False,
                **lance_kwargs,
            )

        queue = _BoundedScoreQueue(limit)
        if workers == 1:
            for bucket in searchable:
                queue.offer_frame(_search_bucket(bucket))
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(_search_bucket, bucket) for bucket in searchable]
                for future in as_completed(futures):
                    queue.offer_frame(future.result())

        return queue.to_pandas(columns=list(columns))

    def list_indices(self, partition) -> list[IndexConfig]:
        assert partition is not None, (
            "partition cannot be None when hash partition table listing indices"
        )
        self.open_table([partition])
        return self.tables[partition].list_indices()

    def list_index_coverage(
        self, partition=None, index_name: Optional[str] = None
    ) -> List[IndexCoverage]:
        assert partition is not None, (
            "partition cannot be None when hash partition table listing index coverage"
        )
        assert isinstance(partition, int), "partition must be an integer"
        assert 0 <= partition < self.partitions, (
            f"partition must be in range [0, {self.partitions})"
        )
        self.open_table([partition])
        return _coverage_for_lance_table(
            self.tables[partition],
            self.raw_table_name,
            partition,
            index_name=index_name,
        )

    def partition_status(self, partition=None) -> PartitionStatus:
        assert partition is not None, (
            "partition cannot be None when hash partition table reporting status"
        )
        assert isinstance(partition, int), "partition must be an integer"
        assert 0 <= partition < self.partitions, (
            f"partition must be in range [0, {self.partitions})"
        )
        physical_name = self.get_table_name(partition)
        if partition not in self.tables:
            table_names = set(self.db_conn.list_tables().tables)
            if physical_name not in table_names:
                return PartitionStatus(
                    table_name=self.raw_table_name,
                    partition=partition,
                    partitions=self.partitions,
                    materialized=False,
                    version=None,
                    stats=None,
                    coverage=[],
                )
        self.open_table([partition], create_when_missing=False)
        lance_table = self.tables[partition]
        lance_table.checkout_latest()
        return PartitionStatus(
            table_name=self.raw_table_name,
            partition=partition,
            partitions=self.partitions,
            materialized=True,
            version=lance_table.version,
            stats=_coerce_table_statistics(lance_table.stats()),
            coverage=_coverage_for_lance_table(
                lance_table,
                self.raw_table_name,
                partition,
            ),
        )

    def compact_files(
        self,
        *,
        partition=None,
        batch_size: Optional[int] = DEFAULT_COMPACT_BATCH_SIZE,
        max_source_fragments: Optional[int] = None,
        **kwargs,
    ):
        if partition is not None:
            partitions = [partition]
        else:
            partitions = self.list_partitions()

        self.open_table(partitions)
        stats = None
        for p in partitions:
            stats = _compact_files_on_lance_table(
                self.tables[p],
                batch_size=batch_size,
                max_source_fragments=max_source_fragments,
                **kwargs,
            )
        return stats

    def cleanup_old_versions(
        self,
        *,
        partition=None,
        cleanup_older_than: Optional[timedelta] = None,
        delete_unverified: bool = False,
    ):
        if partition is not None:
            partitions = [partition]
        else:
            partitions = self.list_partitions()

        self.open_table(partitions)
        stats = None
        for p in partitions:
            stats = _cleanup_on_lance_table(
                self.tables[p],
                cleanup_older_than=cleanup_older_than,
                delete_unverified=delete_unverified,
            )
        return stats

    def optimize(
        self,
        *,
        partition=None,
        cleanup_older_than: Optional[timedelta] = None,
        delete_unverified: bool = False,
        retrain: bool = False,
        batch_size: Optional[int] = DEFAULT_COMPACT_BATCH_SIZE,
        max_source_fragments: Optional[int] = None,
        max_unindexed_rows: Optional[int] = None,
        max_unindexed_ratio: Optional[float] = None,
    ):
        if partition is not None:
            partitions = [partition]
        else:
            partitions = self.list_partitions()

        self.open_table(partitions)

        def _body(p):
            return _full_optimize_on_lance_table(
                self.tables[p],
                cleanup_older_than=cleanup_older_than,
                delete_unverified=delete_unverified,
                retrain=retrain,
                batch_size=batch_size,
                max_source_fragments=max_source_fragments,
            )

        return _run_partitions_with_coverage(
            self,
            partitions,
            _body,
            max_unindexed_rows=max_unindexed_rows,
            max_unindexed_ratio=max_unindexed_ratio,
        )

    def optimize_indices(
        self,
        *,
        partition=None,
        retrain: bool = False,
        num_indices_to_merge: Optional[int] = None,
        index_names: Optional[List[str]] = None,
        max_unindexed_rows: Optional[int] = None,
        max_unindexed_ratio: Optional[float] = None,
    ) -> None:
        if partition is not None:
            partitions = [partition]
        else:
            partitions = self.list_partitions()

        self.open_table(partitions)

        def _body(p):
            _optimize_indices_on_lance_table(
                self.tables[p],
                retrain=retrain,
                num_indices_to_merge=num_indices_to_merge,
                index_names=index_names,
            )
            return None

        _run_partitions_with_coverage(
            self,
            partitions,
            _body,
            max_unindexed_rows=max_unindexed_rows,
            max_unindexed_ratio=max_unindexed_ratio,
        )

    def drop_table(self, partition=None):
        if partition is not None:
            partitions = [partition]
        else:
            partitions = self.list_partitions()

        for partition in partitions:
            table_name = self.get_table_name(partition)
            self.db_conn.drop_table(table_name)
            self.tables.pop(partition, None)

    def filter(
        self,
        query: str,
        limit: int = None,
        columns: List[str] = None,
        offset: int = None,
        *,
        partitions: list = None,
        partition_cond: str = None,
        order_by: str = None,
        ascending: bool = True,
        checkout_latest: bool = False,
    ) -> pd.DataFrame:
        assert partition_cond is None, "partition_cond is not supported for hash partition table"

        catalog_names = None
        if partitions is None:
            partitions, catalog_names = self._partition_catalog()
            if offset is not None:
                assert len(partitions) == 1, "offset is not supported for multiple partitions"
        else:
            # Explicit prune: reject illegal buckets; treat valid but unmaterialized
            # buckets as empty (lazy HASH materialization).
            for partition in partitions:
                assert partition is not None, "partition can not be None"
                assert isinstance(partition, int), "partition must be an integer"
                assert 0 <= partition < self.partitions, (
                    f"partition must be in range [0, {self.partitions})"
                )
            if offset is not None:
                assert len(partitions) == 1, "offset is not supported for multiple partitions"
            cached = [partition for partition in partitions if partition in self.tables]
            uncached = [partition for partition in partitions if partition not in self.tables]
            if uncached:
                materialized, catalog_names = self._partition_catalog()
                materialized_set = set(materialized)
                uncached = [partition for partition in uncached if partition in materialized_set]
            partitions = cached + uncached
        partitions = sorted(partitions)

        self.open_table(partitions, table_names=catalog_names)
        result = pd.DataFrame()
        for partition in partitions:
            table = self.tables[partition]
            if checkout_latest:
                table.checkout_latest()
            if order_by is not None:
                query_result = _filter_with_lance(
                    table, query, limit, columns, offset, order_by, ascending
                )
            else:
                query_stat = table.search().where(query)
                if columns is not None:
                    query_stat = query_stat.select(columns)
                if limit is not None:
                    query_stat = query_stat.limit(limit)
                if offset is not None:
                    query_stat = query_stat.offset(offset)
                query_result = query_stat.to_pandas()
            result = pd.concat([result, query_result], ignore_index=True)
            if limit is not None:
                limit -= len(query_result)
                if limit <= 0:
                    break

        return result

    def to_pandas(self, partition) -> pd.DataFrame:
        assert partition is not None, "partition cannot be None when hash partition table to_pandas"
        self.open_table([partition])
        return self.tables[partition].to_pandas()

    def delete(self, where: str, partition=None):
        partitions = []
        if partition is not None:
            partitions = [partition]
        else:
            partitions = self.list_partitions()

        self.open_table(partitions)
        for partition in partitions:
            self.tables[partition].delete(where)

    def update(self, where: str, values: dict, partition=None):
        partitions = []
        if partition is not None:
            partitions = [partition]
        else:
            partitions = self.list_partitions()

        self.open_table(partitions)
        for partition in partitions:
            self.tables[partition].update(where, values)

    def upsert(
        self,
        columns: List[str],
        datas: Union[pd.DataFrame, pa.Table],
        partition=None,
        *,
        insert_missing: bool = True,
        use_native_merge_insert: bool = False,
    ):
        groups = self._groups_for_write(datas, partition)
        wanted = list(groups.keys())
        if not wanted:
            return
        if insert_missing:
            self.open_table(wanted, create_when_missing=True)
        elif partition is not None:
            # Explicit partition: open by physical name (no catalog list);
            # skip unmaterialized buckets without creating them.
            opened = []
            for p in wanted:
                if p not in self.tables:
                    try:
                        self.tables[p] = self.db_conn.open_table(self.get_table_name(p))
                    except ValueError as e:
                        if not _is_table_not_found(e):
                            raise
                        continue
                opened.append(p)
            wanted = opened
            if not wanted:
                return
        else:
            wanted, catalog_names = _materialized_upsert_partitions(self, wanted)
            if not wanted:
                return
            self.open_table(wanted, create_when_missing=False, table_names=catalog_names)
        for partition_idx in wanted:
            _execute_merge_insert(
                self.tables[partition_idx],
                columns,
                groups[partition_idx],
                insert_missing=insert_missing,
                use_native_merge_insert=use_native_merge_insert,
            )

    @classmethod
    def from_table_name(
        cls,
        db_conn: LanceDBConnection,
        schema_table: InformationSchemaTable,
        table_name: str,
        partition=None,
    ):
        if not schema_table.exist(table_name):
            schema_table.reload()
        assert schema_table.exist(table_name), f"Table {table_name} does not exist"
        schema_record = schema_table.get(table_name)
        assert schema_record.schema is not None, f"Table {table_name} does not have a schema"
        assert schema_record.partition_column is not None, (
            f"Table {table_name} does not have a partition_column"
        )
        assert schema_record.partition_type == "HASH", (
            f"Table {table_name} partition_type={schema_record.partition_type}, not equal to HASH"
        )
        assert schema_record.partitions > 0, (
            f"Table {table_name} does not have valid partitions count"
        )

        return cls(
            db_conn,
            schema_table,
            table_name,
            schema=schema_record.schema,
            mode="OPEN",
            partition_column=schema_record.partition_column,
            partitions=schema_record.partitions,
            partition=partition,
        )

    def add_columns(self, transforms: Union[Dict[str, str], pa.field, List[pa.field], pa.Schema]):
        partitions = self.list_partitions()
        self.open_table(partitions)
        schema_updated = False
        for partition in partitions:
            self.tables[partition].add_columns(transforms)
            if not schema_updated:
                self.schema = self.tables[partition].schema
                schema_updated = True


def create_table(
    db_conn: LanceDBConnection,
    schema_table: InformationSchemaTable,
    table_name: str,
    schema: pa.Schema,
    mode: str,
    partition_column: str = None,
    partition_type: str = None,
    partitions: int = None,
) -> BaseTable:
    if partition_column is None:
        return SimpleTable(db_conn, schema_table, table_name, schema, mode)

    if partition_type == "VALUE":
        return ValuePartitionTable(
            db_conn, schema_table, table_name, schema, mode, partition_column
        )
    elif partition_type == "HASH":
        return HashPartitionTable(
            db_conn, schema_table, table_name, schema, mode, partition_column, partitions
        )
    else:
        raise ValueError(f"Partition type must be either 'HASH' or 'VALUE', got '{partition_type}'")


def open_table_by_partition_type(
    db_conn: LanceDBConnection,
    schema_table: InformationSchemaTable,
    table_name: str,
    partition_type: str,
    partition=None,
) -> BaseTable:
    record = schema_table.get(table_name)
    if record is not None and not record.partition_column:
        return SimpleTable.from_table_name(db_conn, schema_table, table_name)

    if partition_type == "VALUE":
        return ValuePartitionTable.from_table_name(db_conn, schema_table, table_name, partition)
    if partition_type == "HASH":
        return HashPartitionTable.from_table_name(db_conn, schema_table, table_name, partition)

    return SimpleTable.from_table_name(db_conn, schema_table, table_name)
