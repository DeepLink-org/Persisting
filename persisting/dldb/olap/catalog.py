from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

import pyarrow as pa

from dldb.olap.client import OlapClient, quote_ident
from dldb.olap.schema import CATALOG_TABLE_NAME
from dldb.utils import schema_from_string, schema_to_string

MATERIALIZED_BUCKETS_TABLE = "__dldb_materialized_buckets"
STRONG_META_HINT = (
    "/*+ SET_VAR(cloud_partition_version_cache_ttl_ms=0, "
    "cloud_table_version_cache_ttl_ms=0, enable_strong_consistency_read=true) */ "
)


def _meta_hint(client: OlapClient) -> str:
    return getattr(client, "dialect", None).strong_meta_hint if getattr(client, "dialect", None) else STRONG_META_HINT


@dataclass
class OlapSchemaRecord:
    table_name: str
    schema_str: str
    partition_column: str
    partition_type: str
    partitions: int
    unique_keys: Tuple[str, ...]
    physical_columns: Tuple[str, ...]
    materialized_buckets: Set[int] = field(default_factory=set)

    @property
    def schema(self) -> pa.Schema:
        return schema_from_string(self.schema_str)

    @property
    def has_dldb_bucket(self) -> bool:
        return bool(self.partition_column and self.partition_type.upper() == "HASH")


class _CatalogTableUpdateShim:
    """Compatibility shim for callers/tests calling session.schema_table.table.update(...)."""

    def __init__(self, catalog: "OlapCatalog") -> None:
        self._catalog = catalog

    def update(self, where: str, values: dict) -> None:
        from dldb.olap.dialect import build_where_clause

        set_parts: List[str] = []
        params: List[object] = []
        for k, v in values.items():
            set_parts.append(f"{quote_ident(k)} = %s")
            params.append(v)
        where_sql = build_where_clause(where)
        sql = f"UPDATE {quote_ident(CATALOG_TABLE_NAME)} SET {', '.join(set_parts)} WHERE {where_sql}"
        self._catalog.client.execute(sql, params)
        self._catalog.invalidate_cache()


class OlapCatalog:
    """Manages `__dldb_information_schema` and lock-free `__dldb_materialized_buckets` inside Doris."""

    def __init__(self, client: OlapClient) -> None:
        self.client = client
        self._lock = threading.Lock()
        self._table_ensured = False
        self._records: Optional[Dict[str, OlapSchemaRecord]] = None
        self.table = _CatalogTableUpdateShim(self)

    def _ensure_catalog_table(self) -> None:
        if self._table_ensured:
            return
        with self._lock:
            if self._table_ensured:
                return
            dialect = getattr(self.client, "dialect", None)
            key_model = getattr(dialect, "catalog_key_model", "UNIQUE")
            props = getattr(
                dialect,
                "catalog_properties_sql",
                '"enable_unique_key_merge_on_write" = "true"',
            )
            self.client.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {quote_ident(CATALOG_TABLE_NAME)} (
                    `table_name` VARCHAR(256) NOT NULL,
                    `schema_str` STRING NOT NULL,
                    `partition_column` VARCHAR(256) NOT NULL,
                    `partition_type` VARCHAR(64) NOT NULL,
                    `partitions` INT NOT NULL,
                    `unique_keys_json` STRING NOT NULL,
                    `physical_columns_json` STRING NOT NULL
                ) {key_model} KEY(`table_name`)
                DISTRIBUTED BY HASH(`table_name`) BUCKETS 1
                PROPERTIES (
                    {props}
                )
                """
            )
            self.client.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {quote_ident(MATERIALIZED_BUCKETS_TABLE)} (
                    `table_name` VARCHAR(256) NOT NULL,
                    `bucket_id` INT NOT NULL
                ) {key_model} KEY(`table_name`, `bucket_id`)
                DISTRIBUTED BY HASH(`table_name`) BUCKETS 1
                PROPERTIES (
                    {props}
                )
                """
            )
            self._table_ensured = True

    def invalidate_cache(self) -> None:
        with self._lock:
            self._records = None

    def _load_records(self, *, strong: bool = False) -> Dict[str, OlapSchemaRecord]:
        self._ensure_catalog_table()
        hint = _meta_hint(self.client) if strong else ""
        rows = self.client.query_dicts(
            f"SELECT {hint}`table_name`, `schema_str`, `partition_column`, "
            f"`partition_type`, `partitions`, `unique_keys_json`, `physical_columns_json` "
            f"FROM {quote_ident(CATALOG_TABLE_NAME)}"
        )
        b_rows, _ = self.client.query_tuples(
            f"SELECT {hint}`table_name`, `bucket_id` FROM {quote_ident(MATERIALIZED_BUCKETS_TABLE)}"
        )
        buckets_by_tbl: Dict[str, Set[int]] = {}
        for tname, bid in b_rows:
            buckets_by_tbl.setdefault(str(tname), set()).add(int(bid))

        records: Dict[str, OlapSchemaRecord] = {}
        for row in rows:
            tname = row["table_name"]
            records[tname] = OlapSchemaRecord(
                table_name=tname,
                schema_str=row["schema_str"],
                partition_column=row["partition_column"] or "",
                partition_type=row["partition_type"] or "",
                partitions=int(row["partitions"]),
                unique_keys=tuple(json.loads(row["unique_keys_json"])),
                physical_columns=tuple(json.loads(row["physical_columns_json"])),
                materialized_buckets=buckets_by_tbl.get(tname, set()),
            )
        with self._lock:
            self._records = records
        return records

    def _get_cached_or_load(self) -> Dict[str, OlapSchemaRecord]:
        with self._lock:
            if self._records is not None:
                return dict(self._records)
        return self._load_records(strong=True)

    def exist(self, table_name: str) -> bool:
        records = self._get_cached_or_load()
        if table_name in records:
            return True
        records = self._load_records(strong=True)
        return table_name in records

    def get(self, table_name: str, *, refresh: bool = False) -> Optional[OlapSchemaRecord]:
        if not refresh:
            records = self._get_cached_or_load()
            rec = records.get(table_name)
            if rec is not None:
                return rec
        records = self._load_records(strong=True)
        return records.get(table_name)

    def list_tables(self) -> List[str]:
        records = self._load_records(strong=True)
        hidden = {CATALOG_TABLE_NAME, MATERIALIZED_BUCKETS_TABLE}
        return sorted(name for name in records.keys() if name not in hidden)

    def upsert_record(
        self,
        *,
        table_name: str,
        schema: pa.Schema,
        partition_column: Optional[str],
        partition_type: Optional[str],
        partitions: Optional[int],
        unique_keys: Sequence[str],
        physical_columns: Sequence[str],
        materialized_buckets: Iterable[int] = (),
        reset_buckets: bool = False,
    ) -> OlapSchemaRecord:
        self._ensure_catalog_table()
        if not partition_column:
            norm_col = ""
            norm_type = ""
            norm_parts = -1
        else:
            norm_col = partition_column
            norm_type = (partition_type or "VALUE").upper()
            norm_parts = int(partitions) if (partitions is not None and norm_type == "HASH") else -1

        schema_str = schema_to_string(schema)
        uk_tuple = tuple(unique_keys)
        phys_tuple = tuple(physical_columns)
        mat_set = {int(b) for b in materialized_buckets}

        if reset_buckets:
            self.client.execute(
                f"DELETE FROM {quote_ident(MATERIALIZED_BUCKETS_TABLE)} WHERE `table_name` = %s",
                (table_name,),
            )

        self.client.execute(
            f"INSERT INTO {quote_ident(CATALOG_TABLE_NAME)} "
            f"(`table_name`, `schema_str`, `partition_column`, `partition_type`, "
            f"`partitions`, `unique_keys_json`, `physical_columns_json`) "
            f"VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (
                table_name,
                schema_str,
                norm_col,
                norm_type,
                norm_parts,
                json.dumps(list(uk_tuple)),
                json.dumps(list(phys_tuple)),
            ),
        )
        if mat_set:
            placeholders = ", ".join(["(%s, %s)"] * len(mat_set))
            params: List[object] = []
            for b in sorted(mat_set):
                params.extend([table_name, int(b)])
            self.client.execute(
                f"INSERT INTO {quote_ident(MATERIALIZED_BUCKETS_TABLE)} (`table_name`, `bucket_id`) VALUES {placeholders}",
                params,
            )

        rec = OlapSchemaRecord(
            table_name=table_name,
            schema_str=schema_str,
            partition_column=norm_col,
            partition_type=norm_type,
            partitions=norm_parts,
            unique_keys=uk_tuple,
            physical_columns=phys_tuple,
            materialized_buckets=mat_set,
        )
        with self._lock:
            if self._records is None:
                self._records = {}
            self._records[table_name] = rec
        return rec

    def mark_buckets_materialized(self, table_name: str, buckets: Iterable[int]) -> None:
        """Lock-free, concurrency-safe per-bucket insert on UNIQUE KEY(table_name, bucket_id)."""
        new_buckets = {int(b) for b in buckets}
        if not new_buckets:
            return
        self._ensure_catalog_table()
        rec = self.get(table_name)
        if rec is not None and not rec.has_dldb_bucket:
            return
        missing = new_buckets - (rec.materialized_buckets if rec is not None else set())
        if not missing:
            return

        placeholders = ", ".join(["(%s, %s)"] * len(missing))
        params: List[object] = []
        for b in sorted(missing):
            params.extend([table_name, int(b)])
        self.client.execute(
            f"INSERT INTO {quote_ident(MATERIALIZED_BUCKETS_TABLE)} (`table_name`, `bucket_id`) VALUES {placeholders}",
            params,
        )
        if rec is not None:
            with self._lock:
                rec.materialized_buckets |= missing

    def is_bucket_materialized(self, table_name: str, bucket: int) -> bool:
        b = int(bucket)
        rec = self.get(table_name)
        if rec is not None and b in rec.materialized_buckets:
            return True
        self._ensure_catalog_table()
        rows, _ = self.client.query_tuples(
            f"SELECT {_meta_hint(self.client)}1 FROM {quote_ident(MATERIALIZED_BUCKETS_TABLE)} "
            f"WHERE `table_name` = %s AND `bucket_id` = %s LIMIT 1",
            (table_name, b),
        )
        if rows:
            if rec is not None:
                with self._lock:
                    rec.materialized_buckets.add(b)
            return True
        return False

    def unmark_bucket_materialized(self, table_name: str, bucket: int) -> None:
        self._ensure_catalog_table()
        b = int(bucket)
        self.client.execute(
            f"DELETE FROM {quote_ident(MATERIALIZED_BUCKETS_TABLE)} "
            f"WHERE `table_name` = %s AND `bucket_id` = %s",
            (table_name, b),
        )
        rec = self.get(table_name)
        if rec is not None:
            with self._lock:
                rec.materialized_buckets.discard(b)

    def update_schema(
        self,
        table_name: str,
        new_schema: pa.Schema,
        new_physical_columns: Sequence[str],
    ) -> OlapSchemaRecord:
        rec = self.get(table_name, refresh=True)
        if rec is None:
            raise ValueError(f"Table '{table_name}' not exist")
        return self.upsert_record(
            table_name=table_name,
            schema=new_schema,
            partition_column=rec.partition_column or None,
            partition_type=rec.partition_type or None,
            partitions=rec.partitions,
            unique_keys=rec.unique_keys,
            physical_columns=new_physical_columns,
            materialized_buckets=rec.materialized_buckets,
            reset_buckets=False,
        )

    def drop(self, table_name: str) -> None:
        self._ensure_catalog_table()
        self.client.execute(
            f"DELETE FROM {quote_ident(CATALOG_TABLE_NAME)} WHERE `table_name` = %s",
            (table_name,),
        )
        self.client.execute(
            f"DELETE FROM {quote_ident(MATERIALIZED_BUCKETS_TABLE)} WHERE `table_name` = %s",
            (table_name,),
        )
        with self._lock:
            if self._records is not None:
                self._records.pop(table_name, None)
