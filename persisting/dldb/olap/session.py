from __future__ import annotations

from collections import deque
from datetime import timedelta
from typing import Any, Dict, List, Optional, Sequence, Union

import pandas as pd
import pyarrow as pa

from dldb.olap.catalog import OlapCatalog, OlapSchemaRecord
from dldb.olap.client import OlapClient, quote_ident
from dldb.olap.config import OlapConnectionConfig
from dldb.olap.dialects import DORIS_DIALECT, EngineDialect
from dldb.olap.dialect import transpile_predicate_for
from dldb.olap.dml import (
    execute_add,
    execute_add_from_table,
    execute_delete,
    execute_update,
    execute_upsert,
)
from dldb.olap.export import execute_export_parquet
from dldb.olap.maintenance import (
    OlapCleanupStats,
    _wait_for_schema_change,
    build_debug_snapshot,
    execute_create_fts_index,
    execute_create_scalar_index,
    execute_fts_search,
    execute_list_index_coverage,
    execute_partition_status,
    list_user_indices,
    query_table_visible_version,
)
from dldb.olap.reader import OlapLogicalTable, execute_count_rows, execute_filter
from dldb.olap.schema import arrow_type_to_sql, compile_create_table_plan
from dldb.olap.snapshot import SessionSnapshotCache
from dldb.olap.stream_load import OlapStreamLoader
from dldb.instrumentation import run_debug_step
from dldb.metrics import MetricsCollector
from dldb.session import DEFAULT_COMPACT_BATCH_SIZE, SessionBase
from dldb.table import IndexCoverage, PartitionStatus


class _DBConnListTablesShim:
    """Compatibility shim for existing dldb tests that wrap `session.db_conn.list_tables`."""

    def __init__(self, catalog: OlapCatalog) -> None:
        self._catalog = catalog

    def list_tables(self):
        class _Result:
            def __init__(self, tables: List[str]) -> None:
                self.tables = tables

        return _Result(self._catalog.list_tables())


class OlapSession(SessionBase):
    """Apache Doris 4.1.5 Cloud-backed implementation of SessionBase."""

    def __init__(
        self,
        doris_config: OlapConnectionConfig = None,
        *,
        olap_config: OlapConnectionConfig = None,
        dialect: EngineDialect = DORIS_DIALECT,
        raw_db_name: str = "",
        auto_create_db: bool = True,
        _lazy_connect: bool = False,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        cfg = olap_config if olap_config is not None else doris_config
        if cfg is None:
            raise ValueError("olap_config is required")
        self.dialect = dialect
        self.olap_config = cfg
        self.doris_config = cfg
        self.starrocks_config = cfg
        self.raw_db_name = raw_db_name or cfg.database
        self.client = OlapClient(
            cfg,
            dialect=dialect,
            auto_create_db=auto_create_db,
            lazy=_lazy_connect,
        )
        self.stream_loader = OlapStreamLoader(cfg, dialect=dialect)
        self.schema_table = OlapCatalog(self.client)
        self.db_conn = _DBConnListTablesShim(self.schema_table)
        self._snapshot_cache = SessionSnapshotCache()
        self.tables: dict[str, OlapLogicalTable] = {}
        self.last_call: Optional[dict] = None
        self.last_calls = deque(maxlen=self.config.last_calls_maxlen)
        self._metrics: Optional[MetricsCollector] = (
            MetricsCollector() if self.config.model == "metrics" else None
        )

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
        if api in {"add", "upsert"} and datas is not None:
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

    def _require_record(self, table_name: str) -> OlapSchemaRecord:
        assert table_name, "table_name is required"
        rec = self.schema_table.get(table_name)
        assert rec is not None, f"{table_name} not exist"
        return rec

    def _get_table(self, table_name: str, partition=None) -> OlapLogicalTable:
        _ = partition
        cached = self.tables.get(table_name)
        if cached is not None:
            return cached
        rec = self._require_record(table_name)
        tbl = OlapLogicalTable(self, rec)
        self.tables[table_name] = tbl
        return tbl

    def _physical_table_exists(self, table_name: str) -> bool:
        rows, _ = self.client.query_tuples("SHOW TABLES LIKE %s", (table_name,))
        return any(str(r[0]) == table_name for r in rows)

    def create_table(
        self,
        table_name: str,
        schema: pa.Schema,
        mode: str = "create",
        partition_column: str = None,
        partition_type: str = "VALUE",
        partitions: int = -1,
        *,
        keys_type: Optional[str] = None,
        unique_keys: Optional[Sequence[str]] = None,
        distribution_keys: Optional[Sequence[str]] = None,
        buckets: Optional[int] = None,
        properties: Optional[Dict[str, str]] = None,
    ):
        """Create a Doris table.

        ``keys_type`` matches Doris CREATE TABLE models:
        ``UNIQUE`` (default, MOW), ``DUPLICATE``, or ``AGGREGATE``.
        Also accepts Doris SQL forms like ``"UNIQUE KEY"``.
        """
        assert table_name, "Table name cannot be empty"
        assert schema is not None, "Schema cannot be None"
        assert mode in ("create", "overwrite"), "Mode must be one of 'create', 'overwrite'"

        catalog_exists = self.schema_table.exist(table_name)
        physical_exists = self._physical_table_exists(table_name)

        if mode == "create":
            if catalog_exists or physical_exists:
                raise ValueError(f"Table '{table_name}' already exists")
        else:
            # overwrite: only then may we drop an existing physical/catalog table
            if catalog_exists or physical_exists:
                self.stream_loader.clear_pending(table_name)
                self.client.execute(f"DROP TABLE IF EXISTS {quote_ident(table_name)} FORCE")
                self.tables.pop(table_name, None)
                self._snapshot_cache.invalidate_table(table_name)
                if catalog_exists:
                    self.schema_table.drop(table_name)

        plan = compile_create_table_plan(
            table_name=table_name,
            schema=schema,
            partition_column=partition_column,
            partition_type=partition_type,
            partitions=partitions,
            unique_keys=unique_keys,
            distribution_keys=distribution_keys,
            buckets=buckets,
            properties=properties,
            keys_type=keys_type,
            dialect=self.dialect,
        )
        self.client.execute(plan.ddl_sql)
        rec = self.schema_table.upsert_record(
            table_name=table_name,
            schema=schema,
            partition_column=partition_column,
            partition_type=partition_type if partition_column else None,
            partitions=partitions if partition_column else -1,
            unique_keys=plan.unique_keys,
            physical_columns=plan.physical_columns,
            reset_buckets=True,
        )
        self.tables[table_name] = OlapLogicalTable(self, rec)

    def drop_table(self, table_name: str, partition=None):
        rec = self._require_record(table_name)
        self._snapshot_cache.invalidate_table(table_name)
        if partition is None:
            self.stream_loader.clear_pending(table_name)
            self.client.execute(f"DROP TABLE IF EXISTS {quote_ident(table_name)} FORCE")
            self.tables.pop(table_name, None)
            self.schema_table.drop(table_name)
            return

        self.stream_loader.flush_pending(table_name)
        if rec.has_dldb_bucket:
            self.client.execute(
                f"DELETE FROM {quote_ident(table_name)} WHERE `__dldb_bucket` = %s",
                (int(partition),),
            )
            self.schema_table.unmark_bucket_materialized(table_name, int(partition))
        elif rec.partition_column:
            self.client.execute(
                f"DELETE FROM {quote_ident(table_name)} WHERE {quote_ident(rec.partition_column)} = %s",
                (partition,),
            )
        else:
            raise AssertionError("Partitioning not supported for SimpleTable")

    def table_exists(self, table_name: str) -> bool:
        return self.schema_table.exist(table_name)

    def list_tables(self) -> List[str]:
        return self.schema_table.list_tables()

    def get_schema(self, table_name: str) -> pa.Schema:
        rec = self.schema_table.get(table_name)
        if rec is None:
            raise ValueError(f"Table '{table_name}' not exist")
        return rec.schema

    def schema(self, table_name: str) -> pa.Schema:
        return self._require_record(table_name).schema

    def add_columns(
        self,
        table_name: str,
        transforms: Union[Dict[str, str], pa.Field, List[pa.Field], pa.Schema],
    ):
        assert table_name, "table_name is required"
        assert transforms is not None, "transforms is required"
        rec = self._require_record(table_name)
        self.stream_loader.flush_pending(table_name)
        cur_schema = rec.schema
        existing_names = set(cur_schema.names)
        new_fields: List[pa.Field] = []
        new_phys = list(rec.physical_columns)

        if isinstance(transforms, pa.Field):
            fields_to_add = [transforms]
        elif isinstance(transforms, pa.Schema):
            fields_to_add = list(transforms)
        elif isinstance(transforms, list):
            fields_to_add = list(transforms)
        elif isinstance(transforms, dict):
            fields_to_add = []
            for col_name, expr_str in transforms.items():
                if col_name in existing_names:
                    raise ValueError(f"Column {col_name!r} already exists in {table_name!r}")
                doris_expr = transpile_predicate_for(expr_str, self.dialect.sqlglot_name)
                inferred_pa_type: pa.DataType = pa.string()
                arrow_probe = self.client.query_arrow(
                    f"SELECT ({doris_expr}) AS {quote_ident(col_name)} "
                    f"FROM {quote_ident(table_name)} LIMIT 0"
                )
                if arrow_probe is not None and len(arrow_probe.schema) == 1:
                    inferred_pa_type = arrow_probe.schema[0].type
                doris_type = arrow_type_to_sql(inferred_pa_type, is_key=False)
                self.client.execute(
                    f"ALTER TABLE {quote_ident(table_name)} "
                    f"ADD COLUMN {quote_ident(col_name)} {doris_type} NULL"
                )
                if self.dialect.show_alter_include_db:
                    _wait_for_schema_change(self.client, table_name)
                self.client.execute(
                    f"UPDATE {quote_ident(table_name)} SET {quote_ident(col_name)} = {doris_expr} "
                    f"WHERE {quote_ident(rec.unique_keys[0])} IS NOT NULL OR {quote_ident(rec.unique_keys[0])} IS NULL"
                )
                new_fields.append(pa.field(col_name, inferred_pa_type, nullable=True))
                new_phys.append(col_name)
                existing_names.add(col_name)
        else:
            raise TypeError(f"Unsupported transforms type: {type(transforms)}")

        for field in fields_to_add:
            if field.name in existing_names:
                raise ValueError(f"Column {field.name!r} already exists in {table_name!r}")
            nullable_field = field.with_nullable(True)
            doris_type = arrow_type_to_sql(nullable_field.type, is_key=False)
            self.client.execute(
                f"ALTER TABLE {quote_ident(table_name)} "
                f"ADD COLUMN {quote_ident(nullable_field.name)} {doris_type} NULL"
            )
            if self.dialect.show_alter_include_db:
                _wait_for_schema_change(self.client, table_name)
            new_fields.append(nullable_field)
            new_phys.append(nullable_field.name)
            existing_names.add(nullable_field.name)

        updated_schema = pa.schema(list(cur_schema) + new_fields)
        updated_rec = self.schema_table.update_schema(table_name, updated_schema, new_phys)
        self.tables[table_name] = OlapLogicalTable(self, updated_rec)
        self._snapshot_cache.invalidate_table(table_name)

    def add(self, table_name: str, datas: Union[pd.DataFrame, pa.Table], partition=None):
        rec = self._require_record(table_name)
        execute_add(
            client=self.client,
            catalog=self.schema_table,
            stream_loader=self.stream_loader,
            rec=rec,
            datas=datas,
            partition=partition,
        )

    def add_from_table(self, table_name: str, source_table_name: str, partition):
        assert table_name, "table_name is required"
        assert source_table_name, "source_table_name is required"
        assert partition is not None, "partition is required"
        source_rec = self._require_record(source_table_name)
        dest_rec = self._require_record(table_name)
        execute_add_from_table(
            client=self.client,
            catalog=self.schema_table,
            stream_loader=self.stream_loader,
            dest_rec=dest_rec,
            source_rec=source_rec,
            partition=int(partition),
        )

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
        _ = use_native_merge_insert
        assert table_name, "table_name is required"
        assert columns and len(columns) > 0, "columns is required"
        assert datas is not None and len(datas) > 0, "datas is required"
        rec = self._require_record(table_name)
        execute_upsert(
            client=self.client,
            catalog=self.schema_table,
            stream_loader=self.stream_loader,
            rec=rec,
            columns=columns,
            datas=datas,
            partition=partition,
            insert_missing=insert_missing,
        )

    def update(self, table_name: str, where: str, values: dict, partition=None):
        assert table_name, "table_name is required"
        assert where, "where is required"
        assert values, "values is required"
        rec = self._require_record(table_name)
        self.stream_loader.flush_pending(table_name)
        execute_update(
            client=self.client,
            rec=rec,
            where=where,
            values=values,
            partition=partition,
        )

    def delete(self, table_name: str, where: str, partition=None):
        assert table_name, "table_name is required"
        assert where, "where is required"
        rec = self._require_record(table_name)
        self.stream_loader.flush_pending(table_name)
        execute_delete(
            client=self.client,
            rec=rec,
            where=where,
            partition=partition,
        )

    def count_rows(self, table_name: str, partition=None) -> int:
        rec = self._require_record(table_name)
        self.stream_loader.flush_pending(table_name)
        return execute_count_rows(
            client=self.client,
            catalog=self.schema_table,
            rec=rec,
            partition=partition,
        )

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
        rec = self._require_record(table_name)
        return execute_filter(
            client=self.client,
            catalog=self.schema_table,
            snapshot_cache=self._snapshot_cache,
            rec=rec,
            query=query,
            limit=limit,
            columns=columns,
            offset=offset,
            partitions=partitions,
            partition_cond=partition_cond,
            order_by=order_by,
            ascending=ascending,
            checkout_latest=checkout_latest,
            stream_loader=self.stream_loader,
        )

    def _debug_version(self, table_name: str, partition=None) -> Optional[int]:
        rec = self.schema_table.get(table_name)
        if rec is None:
            return None
        _ = partition
        self.stream_loader.flush_pending(table_name)
        return query_table_visible_version(self.client, rec.table_name)

    def _debug_snapshot(self, table_name: str, partition=None):
        rec = self.schema_table.get(table_name)
        if rec is None:
            return None, None
        self.stream_loader.flush_pending(table_name)
        return build_debug_snapshot(
            client=self.client,
            catalog=self.schema_table,
            rec=rec,
            partition=partition,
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
        rec = self._require_record(table_name)
        self.stream_loader.flush_pending(table_name)
        execute_create_scalar_index(
            client=self.client,
            rec=rec,
            column=column,
            partition=partition,
            index_type=index_type,
            wait_timeout=wait_timeout,
        )

    def create_fts_index(
        self, table_name: str, column: str, *, partition=None, wait: bool = True, **kwargs
    ):
        rec = self._require_record(table_name)
        self.stream_loader.flush_pending(table_name)
        execute_create_fts_index(
            client=self.client,
            rec=rec,
            column=column,
            partition=partition,
            wait=wait,
            **kwargs,
        )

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
        _ = lance_kwargs
        _ = max_concurrency
        rec = self._require_record(table_name)
        self.stream_loader.flush_pending(table_name)
        return execute_fts_search(
            client=self.client,
            rec=rec,
            query=query,
            where=where,
            limit=limit,
            columns=columns,
            partition=partition,
            checkout_latest=checkout_latest,
        )

    def list_indices(self, table_name: str, partition=None):
        _ = partition
        rec = self._require_record(table_name)
        return list_user_indices(self.client, rec.table_name)

    def list_index_coverage(
        self,
        table_name: str,
        *,
        partition=None,
        index_name: Optional[str] = None,
    ) -> list[IndexCoverage]:
        rec = self._require_record(table_name)
        self.stream_loader.flush_pending(table_name)
        return execute_list_index_coverage(
            client=self.client,
            catalog=self.schema_table,
            rec=rec,
            partition=partition,
            index_name=index_name,
        )

    def has_unindexed(
        self,
        table_name: str,
        *,
        partition=None,
        index_name: Optional[str] = None,
    ) -> bool:
        cov = self.list_index_coverage(
            table_name, partition=partition, index_name=index_name
        )
        return any(not c.fully_indexed for c in cov)

    def partition_status(self, table_name: str, *, partition=None) -> PartitionStatus:
        rec = self._require_record(table_name)
        self.stream_loader.flush_pending(table_name)
        return execute_partition_status(
            client=self.client,
            catalog=self.schema_table,
            rec=rec,
            partition=partition,
        )

    def compact_files(
        self,
        table_name: str,
        *,
        partition=None,
        batch_size: Optional[int] = DEFAULT_COMPACT_BATCH_SIZE,
        max_source_fragments: Optional[int] = None,
        **kwargs,
    ):
        _ = (partition, batch_size, max_source_fragments, kwargs)
        self._require_record(table_name)
        return None

    def cleanup_old_versions(
        self,
        table_name: str,
        *,
        partition=None,
        cleanup_older_than: Optional[timedelta] = None,
        delete_unverified: bool = False,
    ):
        _ = (partition, cleanup_older_than, delete_unverified)
        self._require_record(table_name)
        return OlapCleanupStats(old_versions=0, bytes_removed=0)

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
        _ = (
            partition,
            retrain,
            num_indices_to_merge,
            index_names,
            max_unindexed_rows,
            max_unindexed_ratio,
        )
        self._require_record(table_name)
        return None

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
        self._require_record(table_name)
        run_debug_step(
            "compact_files",
            lambda: self.compact_files(
                table_name,
                partition=partition,
                batch_size=batch_size,
                max_source_fragments=max_source_fragments,
            ),
        )
        run_debug_step(
            "cleanup_old_versions",
            lambda: self.cleanup_old_versions(
                table_name,
                partition=partition,
                cleanup_older_than=cleanup_older_than,
                delete_unverified=delete_unverified,
            ),
        )
        run_debug_step(
            "optimize_indices",
            lambda: self.optimize_indices(
                table_name,
                partition=partition,
                retrain=retrain,
                max_unindexed_rows=max_unindexed_rows,
                max_unindexed_ratio=max_unindexed_ratio,
            ),
        )
        return None

    def export_parquet(
        self,
        table_name: str,
        output_path: str,
        *,
        query: str = "1 = 1",
        columns: Optional[Sequence[str]] = None,
        partitions: Optional[Sequence[Any]] = None,
        partition_cond: Optional[str] = None,
        order_by: Optional[str] = None,
        ascending: bool = True,
        checkout_latest: bool = False,
        max_rows_per_file: int = 100_000,
        compression: str = "zstd",
        s3_properties: Optional[Dict[str, str]] = None,
    ):
        rec = self._require_record(table_name)
        self.stream_loader.flush_pending(table_name)
        return execute_export_parquet(
            client=self.client,
            rec=rec,
            output_path=output_path,
            query=query,
            columns=columns,
            partitions=partitions,
            partition_cond=partition_cond,
            order_by=order_by,
            ascending=ascending,
            checkout_latest=checkout_latest,
            max_rows_per_file=max_rows_per_file,
            compression=compression,
            s3_properties=s3_properties,
        )

    def _drop_database_for_test(self) -> None:
        self.stream_loader.clear_pending()
        self.client.drop_database_for_test()

    def shutdown(self):
        self._snapshot_cache.clear()
        self.stream_loader.close()
        self.client.close()
        _ = super().shutdown()
        if self.config.model == "metrics" and self._metrics is not None:
            return self._metrics.summary()
        return None
