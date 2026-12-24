import sys
from collections import deque
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Dict, List, Optional, Union

import lancedb
import pandas as pd
import pyarrow as pa
from dldb.metrics import MetricsCollector
from dldb.table import (
    DEFAULT_COMPACT_BATCH_SIZE,
    HashPartitionTable,
    IndexCoverage,
    InformationSchemaTable,
    PartitionStatus,
    SimpleTable,
    _assert_arrow_belongs_to_hash_partition,
    _coerce_table_statistics,
    create_table,
    open_table_by_partition_type,
)
from lancedb.index import IndexConfig
from loguru import logger

logger.remove()
logger.add(sys.stdout, level="INFO")


def _debug_state_from_stats(stats, coverage) -> dict:
    fragments = rows = num_indices = None
    if stats is not None:
        rows = getattr(stats, "num_rows", None)
        num_indices = getattr(stats, "num_indices", None)
        fragment_stats = getattr(stats, "fragment_stats", None)
        if fragment_stats is not None:
            fragments = getattr(fragment_stats, "num_fragments", None)
    return {
        "rows": rows,
        "fragments": fragments,
        "num_indices": num_indices,
        "coverage": [
            {
                "index_name": row.index_name,
                "num_indexed_rows": row.num_indexed_rows,
                "num_unindexed_rows": row.num_unindexed_rows,
                "fully_indexed": row.fully_indexed,
            }
            for row in coverage or []
        ],
    }


HEARTBEAT_INTERVAL_UNSET = object()
DEFAULT_DEBUG_HEARTBEAT_INTERVAL_S = 15.0


def _resolve_heartbeat_interval_s(model: Optional[str], raw) -> Optional[float]:
    if model != "debug":
        return None
    if raw is HEARTBEAT_INTERVAL_UNSET:
        return DEFAULT_DEBUG_HEARTBEAT_INTERVAL_S
    if raw is None:
        return None
    interval = float(raw)
    if interval <= 0:
        return None
    return interval


@dataclass
class Config:
    use_memory_queue: bool
    flush_every: int
    storage_options: dict
    model: Optional[str]
    last_calls_maxlen: int
    heartbeat_interval_s: Optional[float]

    @staticmethod
    def from_args(
        use_memory_queue: bool = False,
        flush_every: int = 1000,
        storage_options: dict = None,
        model: Optional[str] = None,
        last_calls_maxlen: int = 100,
        heartbeat_interval_s=HEARTBEAT_INTERVAL_UNSET,
        **kwargs,
    ):
        _ = kwargs
        resolved_model = model if model != "" else None
        return Config(
            use_memory_queue=use_memory_queue,
            flush_every=flush_every,
            storage_options=storage_options,
            model=resolved_model,
            last_calls_maxlen=int(last_calls_maxlen),
            heartbeat_interval_s=_resolve_heartbeat_interval_s(
                resolved_model, heartbeat_interval_s
            ),
        )


class SessionBase:
    def __init__(self, **kwargs) -> None:
        super().__init__()
        self.config = Config.from_args(**kwargs)

    def shutdown(self) -> None:
        pass

    def create_table(
        self,
        table_name: str,
        schema: pa.Schema,
        mode: str = "create",
        partition_column: str = None,
        partition_type: str = "VALUE",
        partitions: int = -1,
    ):
        """Create table in the database.

        Parameters
        ----------
        table_name: The name of the table
        schema: The schema of the table
        mode: str; default "create"
            The mode to use when creating the table.
            Can be either "create" or "overwrite".
            By default, if the table already exists, an exception is raised.
            If you want to overwrite the table, use mode="overwrite".
        partition_column: str; partition column, default None
        partition_type: str; default "VALUE"
            The type to use when partitioning the table.
            Can be either "VALUE" or "HASH".
        partitions: int; number of partitions, default -1.
            If partition_type is "VALUE", partitions will be ignore and should always be inf.
            If partition_type is "HASH", partitions must be greater than zero and will be used to determine the number of partitions.

        Examples
        --------
        >>> import pyarrow as pa
        >>> custom_schema = pa.schema([
        ...   pa.field("vector", pa.list_(pa.float32(), 2)),
        ...   pa.field("lat", pa.float32()),
        ...   pa.field("long", pa.float32())
        ... ])
        >>> session.create("table", schema = custom_schema)
        """
        raise NotImplementedError

    def add(self, table_name: str, datas: Union[pd.DataFrame, pa.Table], partition=None):
        raise NotImplementedError

    def add_from_table(self, table_name: str, source_table_name: str, partition):
        raise NotImplementedError

    def count_rows(self, table_name: str, partition=None):
        raise NotImplementedError

    def filter(
        self,
        table_name: str,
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
        table_name: str,
        column: str,
        *,
        partition=None,
        index_type: str = "BTREE",
        wait_timeout: Optional[timedelta] = None,
    ):
        raise NotImplementedError

    def create_fts_index(
        self, table_name: str, column: str, *, partition=None, wait: bool = True, **kwargs
    ):
        raise NotImplementedError

    def fts_search(
        self,
        table_name: str,
        query: str,
        *,
        where: str = None,
        limit: int = None,
        columns: List[str] = None,
        partition=None,
        checkout_latest: bool = False,
        max_concurrency: int = 4,
        **lance_kwargs,
    ) -> pd.DataFrame:
        raise NotImplementedError

    def list_indices(self, table_name: str, partition=None) -> list[IndexConfig]:
        raise NotImplementedError

    def list_index_coverage(
        self,
        table_name: str,
        *,
        partition=None,
        index_name: Optional[str] = None,
    ) -> list[IndexCoverage]:
        raise NotImplementedError

    def has_unindexed(
        self,
        table_name: str,
        *,
        partition=None,
        index_name: Optional[str] = None,
    ) -> bool:
        raise NotImplementedError

    def partition_status(self, table_name: str, *, partition=None) -> PartitionStatus:
        raise NotImplementedError

    def compact_files(
        self,
        table_name: str,
        *,
        partition=None,
        batch_size: Optional[int] = DEFAULT_COMPACT_BATCH_SIZE,
        max_source_fragments: Optional[int] = None,
        **kwargs,
    ):
        raise NotImplementedError

    def cleanup_old_versions(
        self,
        table_name: str,
        *,
        partition=None,
        cleanup_older_than: Optional[timedelta] = None,
        delete_unverified: bool = False,
    ):
        raise NotImplementedError

    def optimize(
        self,
        table_name: str,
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
        table_name: str,
        *,
        partition=None,
        retrain: bool = False,
        num_indices_to_merge: Optional[int] = None,
        index_names: Optional[List[str]] = None,
        max_unindexed_rows: Optional[int] = None,
        max_unindexed_ratio: Optional[float] = None,
    ) -> None:
        raise NotImplementedError

    def drop_table(self, table_name: str, partition=None):
        raise NotImplementedError

    def table_exists(self, table_name: str) -> bool:
        raise NotImplementedError

    def list_tables(self) -> List[str]:
        raise NotImplementedError

    def get_schema(self, table_name: str) -> pa.Schema:
        raise NotImplementedError

    def delete(self, table_name: str, where: str, partition=None):
        raise NotImplementedError

    def update(self, table_name: str, where: str, values: dict, partition=None):
        raise NotImplementedError

    def upsert(
        self,
        table_name: str,
        columns: List[str],
        datas: Union[pd.DataFrame, pa.Table],
        partition=None,
        *,
        insert_missing: bool = True,
        use_native_merge_insert: bool = False,
    ):
        """When data not exist in table, insert data, otherwise update data.

        Parameters
        ----------

        columns: List[str]
        columns to join on.  This is how records from the
        source table and target table are matched.

        insert_missing: bool
        If True (default), unmatched join keys are inserted. If False,
        unmatched keys are ignored and HASH/VALUE buckets are not created.

        use_native_merge_insert: bool
        If False (default), upsert uses key-probe delete+append (avoids
        merge_insert 2GiB overflow; ArrowDtype-safe overlay). If True, use
        Lance merge_insert (may OOM/overflow on large variable-length columns).

        Examples
        --------
        >>> datas = pd.DataFrame({"id": [1, 2, 3], "name": ["a", "b", "c"], "date": ["2025", "2026", "2027"]})
        >>> session.upsert("table", columns=["id", "name"], datas=datas, partition="2025")
        """
        raise NotImplementedError

    def add_columns(
        self,
        table_name: str,
        transforms: Union[Dict[str, str], pa.field, List[pa.field], pa.Schema],
    ):
        """
        Add new columns with defined values.

        Parameters
        ----------
        transforms: Dict[str, str], pa.Field, List[pa.Field], pa.Schema
            A map of column name to a SQL expression to use to calculate the
            value of the new column. These expressions will be evaluated for
            each row in the table, and can reference existing columns.
            Alternatively, a pyarrow Field or Schema can be provided to add
            new columns with the specified data types. The new columns will
            be initialized with null values.

        Examples
        --------
        >>> data = pa.table({"id": [0, 1]})
        >>> table = db.create_table("my_table", data=data)
        >>> table.add_columns([pa.field("x", pa.int64()), pa.field("vector", pa.list_(pa.float32(), 8))])   # table will have columns: id, x, vector
        >>> table.add_columns(pa.schema([pa.field("y", pa.int64()), pa.field("emb", pa.list_(pa.float32(), 8))]))   # table will have columns: id, x, vector, y, emb
        >>> table.add_columns({"new_col": "id + 2"})    # table will have columns: id, x, vector, y, emb, new_col
        """
        raise NotImplementedError

    def schema(self, table_name: str):
        raise NotImplementedError


class DBName:
    def __init__(self, db_name: str) -> None:
        if not isinstance(db_name, str):
            raise TypeError("db_name must be a string")
        if not db_name:
            raise ValueError("db_name cannot be empty")
        self.db_name = db_name

    @property
    def memory_db_name(self):
        return f"memory://{self.db_name}"


class LanceSession(SessionBase):
    def __init__(self, db_name: str, **kwargs) -> None:
        super().__init__(**kwargs)
        self.db_name = DBName(db_name)
        self.db_conn = lancedb.connect(db_name, storage_options=self.config.storage_options)
        self.schema_table = InformationSchemaTable(self.db_conn)
        self.tables = dict()
        self.last_call: Optional[dict] = None
        self.last_calls = deque(maxlen=self.config.last_calls_maxlen)
        self._metrics: Optional[MetricsCollector] = (
            MetricsCollector() if self.config.model == "metrics" else None
        )
        if self.config.use_memory_queue:
            self.memory_db_conn = lancedb.connect(self.db_name.memory_db_name)
            self.memory_tables = dict()

    def _maybe_df_bytes(self, df: Any) -> Optional[int]:
        try:
            if isinstance(df, pd.DataFrame):
                return int(df.memory_usage(deep=True).sum())
        except Exception:
            return None
        return None

    def _rows_bytes_from_result(
        self, api: str, result: Any, *, datas: Optional[pd.DataFrame] = None
    ) -> tuple[Optional[int], Optional[int]]:
        if api == "add" and datas is not None:
            rows = int(len(datas))
            bytes_ = self._maybe_df_bytes(datas)
            return rows, bytes_
        if isinstance(result, pd.DataFrame):
            rows = int(len(result))
            bytes_ = self._maybe_df_bytes(result)
            return rows, bytes_
        return None, None

    def _record_call(self, timing: dict) -> None:
        self.last_call = timing
        self.last_calls.append(timing)
        if self._metrics is not None:
            self._metrics.record(timing)

    def create_table(
        self,
        table_name: str,
        schema: pa.Schema,
        mode: str = "create",
        partition_column: str = None,
        partition_type: str = "VALUE",
        partitions: int = -1,
    ):
        assert table_name, "Table name cannot be empty"
        assert schema, "Schema cannot be None"
        assert mode in ["create", "overwrite"], "Mode must be one of 'create', 'overwrite'"
        if self.schema_table.exist(table_name):
            if mode == "create":
                raise ValueError(f"Table '{table_name}' already exists")

        table = create_table(
            self.db_conn,
            self.schema_table,
            table_name,
            schema,
            mode,
            partition_column,
            partition_type,
            partitions,
        )
        self.tables[table.raw_table_name] = table
        self.schema_table.add(table_name, schema, partition_column, partition_type, partitions)
        if self.config.use_memory_queue:
            memory_table = create_table(
                self.memory_db_conn,
                self.schema_table,
                table_name,
                schema,
                mode,
                partition_column,
                partition_type,
                partitions,
            )
            self.memory_tables[memory_table.raw_table_name] = memory_table

    def _get_table(self, table_name: str, partition=None):
        table = self.tables.get(table_name, None)
        if table is not None:
            return table

        record = self.schema_table.get(table_name)
        assert record, f"{table_name} not exist"
        table = open_table_by_partition_type(
            self.db_conn, self.schema_table, table_name, record.partition_type, partition
        )
        self.tables[table_name] = table
        return table

    def _debug_open_lance(self, table_name: str, partition):
        record = self.schema_table.get(table_name)
        table = self._get_table(table_name, partition)
        kind = (getattr(record, "partition_type", None) or "").upper()
        if kind not in {"HASH", "VALUE"}:
            lance = getattr(table, "table", None)
            if lance is None:
                table.open_table()
                lance = table.table
            try:
                lance.checkout_latest()
            except Exception:
                pass
            return table, kind, lance
        if partition is None:
            return table, kind, None
        table.open_table([partition], create_when_missing=False)
        return table, kind, table.tables.get(partition)

    def _debug_version(self, table_name: str, partition):
        table, kind, lance = self._debug_open_lance(table_name, partition)
        if lance is not None:
            return lance.version
        if kind == "HASH" and partition is not None:
            return table.partition_status(partition).version
        return None

    def _debug_snapshot(self, table_name: str, partition):
        table, kind, lance = self._debug_open_lance(table_name, partition)
        if kind == "HASH":
            if partition is None:
                return None, None
            status = table.partition_status(partition)
            return status.version, _debug_state_from_stats(status.stats, status.coverage)
        if lance is None:
            return None, None
        try:
            lance.checkout_latest()
        except Exception:
            pass
        stats = _coerce_table_statistics(lance.stats())
        coverage = (
            table.list_index_coverage(partition)
            if kind == "VALUE"
            else table.list_index_coverage()
        )
        return lance.version, _debug_state_from_stats(stats, coverage)

    def _add_to_disk(
        self, table_name: str, datas: Union[pd.DataFrame, pa.Table], partition=None
    ):
        table = self._get_table(table_name, partition)
        table.add(datas, partition)
        logger.debug(f"add {len(datas)} rows to {table_name}")

    def _add_to_memory(
        self, table_name: str, datas: Union[pd.DataFrame, pa.Table], partition=None
    ):
        table = self.memory_tables(table_name, None)
        if len(datas) >= self.config.flush_every or (
            table is not None
            and (table.count_rows(partition) + len(datas) >= self.config.flush_every)
        ):
            if table is not None:
                datas = pd.concat([table.to_pandas(partition), datas], ignore_index=True)
                table.clear(partition)
            self._add_to_disk(table_name, datas, partition)
            return

        if table is None:
            table = self.memory_db_conn.create_table(table_name, datas)
            self.memory_tables[table_name] = table
        else:
            table.add(datas, partition)
        logger.debug(f"add {len(datas)} rows to {table_name}")

    def add(self, table_name: str, datas: Union[pd.DataFrame, pa.Table], partition=None):
        if not self.config.use_memory_queue:
            return self._add_to_disk(table_name, datas, partition)
        return self._add_to_memory(table_name, datas, partition)

    def add_from_table(self, table_name: str, source_table_name: str, partition):
        assert table_name, "table_name is required"
        assert source_table_name, "source_table_name is required"
        assert partition is not None, "partition is required"
        source = self._get_table(source_table_name)
        dest = self._get_table(table_name)
        if not isinstance(source, SimpleTable):
            raise ValueError("source table must be a Simple table")
        if not isinstance(dest, HashPartitionTable):
            raise ValueError("destination table must be a HASH table")
        if source.table is None:
            source.open_table()

        source.table.checkout_latest()
        version = source.table.version
        try:
            source.table.checkout(version)
            dataset = source.table.to_lance()
            keys = dataset.to_table(columns=[dest.partition_column])
            _assert_arrow_belongs_to_hash_partition(
                keys, dest.partition_column, partition, dest.partitions
            )
            if keys.num_rows == 0:
                return
            for batch in dataset.to_batches():
                dest.add_arrow(pa.Table.from_batches([batch]), partition)
        finally:
            try:
                source.table.checkout_latest()
            except Exception:
                pass

    def count_rows(self, table_name: str, partition=None):
        table = self._get_table(table_name, partition)
        return table.count_rows(partition)

    def filter(
        self,
        table_name: str,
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
        if partitions is not None and len(partitions) > 0:
            assert partition_cond is None, "partition_cond is not supported with partitions"
        table = self._get_table(table_name, None)
        return table.filter(
            query,
            limit,
            columns,
            offset=offset,
            partitions=partitions,
            partition_cond=partition_cond,
            order_by=order_by,
            ascending=ascending,
            checkout_latest=checkout_latest,
        )

    def create_scalar_index(
        self,
        table_name: str,
        column: str,
        *,
        partition=None,
        index_type: str = "BTREE",
        wait_timeout: Optional[timedelta] = None,
    ):
        table = self._get_table(table_name, partition)
        return table.create_scalar_index(
            column, partition, index_type, wait_timeout=wait_timeout
        )

    def create_fts_index(
        self, table_name: str, column: str, *, partition=None, wait: bool = True, **kwargs
    ):
        table = self._get_table(table_name, partition)
        return table.create_fts_index(column, partition=partition, wait=wait, **kwargs)

    def fts_search(
        self,
        table_name: str,
        query: str,
        *,
        where: str = None,
        limit: int = None,
        columns: List[str] = None,
        partition=None,
        checkout_latest: bool = False,
        max_concurrency: int = 4,
        **lance_kwargs,
    ) -> pd.DataFrame:
        table = self._get_table(table_name, None)
        return table.fts_search(
            query,
            where=where,
            limit=limit,
            columns=columns,
            partition=partition,
            checkout_latest=checkout_latest,
            max_concurrency=max_concurrency,
            **lance_kwargs,
        )

    def list_indices(self, table_name: str, partition=None) -> list[IndexConfig]:
        table = self._get_table(table_name, partition)
        return table.list_indices(partition)

    def list_index_coverage(
        self,
        table_name: str,
        *,
        partition=None,
        index_name: Optional[str] = None,
    ) -> list[IndexCoverage]:
        table = self._get_table(table_name, partition)
        return table.list_index_coverage(partition, index_name=index_name)

    def has_unindexed(
        self,
        table_name: str,
        *,
        partition=None,
        index_name: Optional[str] = None,
    ) -> bool:
        coverage = self.list_index_coverage(
            table_name, partition=partition, index_name=index_name
        )
        if not coverage:
            return False
        return any(not c.fully_indexed for c in coverage)

    def partition_status(self, table_name: str, *, partition=None) -> PartitionStatus:
        record = self.schema_table.get(table_name)
        assert record, f"{table_name} not exist"
        if record.partition_type != "HASH":
            raise TypeError(
                "partition_status is only supported for HASH tables, "
                f"got {record.partition_type!r}"
            )
        table = self._get_table(table_name, None)
        return table.partition_status(partition)

    def compact_files(
        self,
        table_name: str,
        *,
        partition=None,
        batch_size: Optional[int] = DEFAULT_COMPACT_BATCH_SIZE,
        max_source_fragments: Optional[int] = None,
        **kwargs,
    ):
        table = self._get_table(table_name, partition)
        return table.compact_files(
            partition=partition,
            batch_size=batch_size,
            max_source_fragments=max_source_fragments,
            **kwargs,
        )

    def cleanup_old_versions(
        self,
        table_name: str,
        *,
        partition=None,
        cleanup_older_than: Optional[timedelta] = None,
        delete_unverified: bool = False,
    ):
        table = self._get_table(table_name, partition)
        return table.cleanup_old_versions(
            partition=partition,
            cleanup_older_than=cleanup_older_than,
            delete_unverified=delete_unverified,
        )

    def optimize(
        self,
        table_name: str,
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
        table = self._get_table(table_name, partition)
        return table.optimize(
            partition=partition,
            cleanup_older_than=cleanup_older_than,
            delete_unverified=delete_unverified,
            retrain=retrain,
            batch_size=batch_size,
            max_source_fragments=max_source_fragments,
            max_unindexed_rows=max_unindexed_rows,
            max_unindexed_ratio=max_unindexed_ratio,
        )

    def optimize_indices(
        self,
        table_name: str,
        *,
        partition=None,
        retrain: bool = False,
        num_indices_to_merge: Optional[int] = None,
        index_names: Optional[List[str]] = None,
        max_unindexed_rows: Optional[int] = None,
        max_unindexed_ratio: Optional[float] = None,
    ) -> None:
        table = self._get_table(table_name, partition)
        return table.optimize_indices(
            partition=partition,
            retrain=retrain,
            num_indices_to_merge=num_indices_to_merge,
            index_names=index_names,
            max_unindexed_rows=max_unindexed_rows,
            max_unindexed_ratio=max_unindexed_ratio,
        )

    def drop_table(self, table_name: str, partition=None):
        table = self._get_table(table_name, partition)
        table.drop_table(partition)
        if partition is None:
            self.tables.pop(table_name, None)
            self.schema_table.drop(table_name)

    def _full_flush(self):
        memory_table_to_deletes = []
        disk_table_to_adds = []
        for db_name, dbinfo in self.dbs.items():
            if not self._is_memory_db(db_name):
                continue

            disk_db_name = self._memory_db_to_disk_db(db_name)
            for table_name, table in dbinfo.tables.items():
                disk_table_to_adds.append((disk_db_name, table_name, table.to_pandas()))
                memory_table_to_deletes.append((db_name, table_name))

        for db_name, table_name, datas in disk_table_to_adds:
            self._add_to_disk(db_name, table_name, datas)

        for db_name, table_name in memory_table_to_deletes:
            self._delete_table(db_name, table_name)

    def shutdown(self):
        if self.config.use_memory_queue:
            self._full_flush()
        _ = super().shutdown()
        if self.config.model == "metrics" and self._metrics is not None:
            return self._metrics.summary()
        return None

    def table_exists(self, table_name: str) -> bool:
        return self.schema_table.exist(table_name)

    def list_tables(self) -> List[str]:
        return self.schema_table.list_tables()

    def get_schema(self, table_name: str) -> pa.Schema:
        record = self.schema_table.get(table_name)
        if record is None:
            raise ValueError(f"Table '{table_name}' not exist")
        return record.schema

    def delete(self, table_name: str, where: str, partition=None):
        assert table_name, "table_name is required"
        assert where, "where is required"
        table = self._get_table(table_name, partition)
        return table.delete(where, partition)

    def update(self, table_name: str, where: str, values: dict, partition=None):
        assert table_name, "table_name is required"
        assert where, "where is required"
        assert values, "values is required"
        table = self._get_table(table_name, partition)
        return table.update(where, values, partition)

    def upsert(
        self,
        table_name: str,
        columns: List[str],
        datas: Union[pd.DataFrame, pa.Table],
        partition=None,
        *,
        insert_missing: bool = True,
        use_native_merge_insert: bool = False,
    ):
        assert table_name, "table_name is required"
        assert columns and len(columns) > 0, "columns is required"
        assert datas is not None and len(datas) > 0, "datas is required"
        table = self._get_table(table_name, partition)
        return table.upsert(
            columns,
            datas,
            partition,
            insert_missing=insert_missing,
            use_native_merge_insert=use_native_merge_insert,
        )

    def add_columns(
        self,
        table_name: str,
        transforms: Union[Dict[str, str], pa.field, List[pa.field], pa.Schema],
    ):
        assert table_name, "table_name is required"
        assert transforms is not None, "transforms is required"
        table = self._get_table(table_name)
        table.add_columns(transforms)
        self.schema_table.update_schema(table_name, table.schema)

    def schema(self, table_name: str):
        table = self._get_table(table_name)
        return table.schema
