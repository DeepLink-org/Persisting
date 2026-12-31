"""Implicit Doris + StarRocks dual-write session.

Reads stay on the primary engine. DDL/DML are applied to both engines; a
secondary failure is raised to the caller.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Union

import pandas as pd
import pyarrow as pa

from dldb.session import SessionBase
from dldb.table import IndexCoverage, PartitionStatus


class DualWriteSession(SessionBase):
    """Fan-out wrapper over a primary OLAP session and a secondary engine."""

    def __init__(self, primary, secondary, **kwargs) -> None:
        super().__init__(**kwargs)
        self.primary = primary
        self.secondary = secondary
        self.doris_config = getattr(primary, "doris_config", None) or getattr(
            secondary, "doris_config", None
        )
        self.starrocks_config = getattr(primary, "starrocks_config", None) or getattr(
            secondary, "starrocks_config", None
        )
        self.olap_config = getattr(primary, "olap_config", None)
        self.client = primary.client
        self.stream_loader = primary.stream_loader
        self.schema_table = primary.schema_table
        self.db_conn = primary.db_conn
        self.tables = primary.tables
        self.raw_db_name = primary.raw_db_name
        self.last_call = None
        self.last_calls = primary.last_calls
        self._metrics = getattr(primary, "_metrics", None)

    def _write(self, method: str, *args, **kwargs):
        result = getattr(self.primary, method)(*args, **kwargs)
        getattr(self.secondary, method)(*args, **kwargs)
        self.last_call = getattr(self.primary, "last_call", None)
        return result

    def create_table(self, *args, **kwargs):
        return self._write("create_table", *args, **kwargs)

    def drop_table(self, *args, **kwargs):
        return self._write("drop_table", *args, **kwargs)

    def add_columns(self, *args, **kwargs):
        return self._write("add_columns", *args, **kwargs)

    def add(self, table_name: str, datas: Union[pd.DataFrame, pa.Table], partition=None):
        return self._write("add", table_name, datas, partition=partition)

    def add_from_table(self, table_name: str, source_table_name: str, partition):
        return self._write("add_from_table", table_name, source_table_name, partition)

    def upsert(self, *args, **kwargs):
        return self._write("upsert", *args, **kwargs)

    def update(self, *args, **kwargs):
        return self._write("update", *args, **kwargs)

    def delete(self, *args, **kwargs):
        return self._write("delete", *args, **kwargs)

    def create_scalar_index(self, *args, **kwargs):
        return self._write("create_scalar_index", *args, **kwargs)

    def create_fts_index(self, *args, **kwargs):
        return self._write("create_fts_index", *args, **kwargs)

    def compact_files(self, *args, **kwargs):
        return self._write("compact_files", *args, **kwargs)

    def cleanup_old_versions(self, *args, **kwargs):
        return self._write("cleanup_old_versions", *args, **kwargs)

    def optimize_indices(self, *args, **kwargs):
        return self._write("optimize_indices", *args, **kwargs)

    def optimize(self, *args, **kwargs):
        return self._write("optimize", *args, **kwargs)

    def table_exists(self, table_name: str) -> bool:
        return self.primary.table_exists(table_name)

    def list_tables(self) -> List[str]:
        return self.primary.list_tables()

    def get_schema(self, table_name: str) -> pa.Schema:
        return self.primary.get_schema(table_name)

    def schema(self, table_name: str) -> pa.Schema:
        return self.primary.schema(table_name)

    def count_rows(self, table_name: str, partition=None) -> int:
        return self.primary.count_rows(table_name, partition=partition)

    def filter(self, *args, **kwargs):
        return self.primary.filter(*args, **kwargs)

    def fts_search(self, *args, **kwargs):
        return self.primary.fts_search(*args, **kwargs)

    def list_indices(self, table_name: str, partition=None):
        return self.primary.list_indices(table_name, partition=partition)

    def list_index_coverage(
        self,
        table_name: str,
        partition: Optional[int] = None,
        index_name: Optional[str] = None,
    ) -> List[IndexCoverage]:
        return self.primary.list_index_coverage(
            table_name, partition=partition, index_name=index_name
        )

    def has_unindexed(self, *args, **kwargs):
        return self.primary.has_unindexed(*args, **kwargs)

    def partition_status(self, table_name: str, *, partition=None) -> PartitionStatus:
        return self.primary.partition_status(table_name, partition=partition)

    def export_parquet(self, *args, **kwargs):
        return self.primary.export_parquet(*args, **kwargs)

    def _get_table(self, table_name: str, partition=None):
        return self.primary._get_table(table_name, partition=partition)

    def _debug_version(self, table_name: str, partition=None) -> Optional[int]:
        return self.primary._debug_version(table_name, partition=partition)

    def _debug_snapshot(self, table_name: str, partition=None):
        return self.primary._debug_snapshot(table_name, partition=partition)

    def _drop_database_for_test(self) -> None:
        self.primary._drop_database_for_test()
        self.secondary._drop_database_for_test()

    def shutdown(self):
        secondary_err = None
        try:
            self.secondary.shutdown()
        except Exception as exc:
            secondary_err = exc
        result = self.primary.shutdown()
        if secondary_err is not None:
            raise secondary_err
        return result
