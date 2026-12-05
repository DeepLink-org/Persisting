from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import threading
from typing import List, Optional, Tuple

import pyarrow as pa


@dataclass(frozen=True)
class SnapshotSignature:
    table_name: str
    where_sql: str
    columns: Tuple[str, ...]
    order_by: Optional[str]
    ascending: bool


class SessionSnapshotCache:
    """Session-local bounded LRU cache for ETL cross-page snapshot consistency (offset & keyset cursor)."""

    def __init__(self, max_entries: int = 8) -> None:
        self._max_entries = max(1, max_entries)
        self._lock = threading.Lock()
        self._entries: "OrderedDict[SnapshotSignature, pa.Table]" = OrderedDict()

    def put(self, sig: SnapshotSignature, table: pa.Table) -> None:
        with self._lock:
            stale_keys = [k for k in self._entries if k.table_name == sig.table_name]
            for k in stale_keys:
                self._entries.pop(k, None)
            self._entries[sig] = table
            self._entries.move_to_end(sig)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def get(self, sig: SnapshotSignature) -> Optional[pa.Table]:
        with self._lock:
            tbl = self._entries.get(sig)
            if tbl is not None:
                self._entries.move_to_end(sig)
            return tbl

    def list_for_table(self, table_name: str) -> List[Tuple[SnapshotSignature, pa.Table]]:
        with self._lock:
            return [(k, v) for k, v in self._entries.items() if k.table_name == table_name]

    def invalidate_table(self, table_name: str) -> None:
        with self._lock:
            stale = [k for k in self._entries if k.table_name == table_name]
            for k in stale:
                self._entries.pop(k, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
