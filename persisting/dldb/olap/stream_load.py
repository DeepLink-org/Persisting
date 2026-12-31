from __future__ import annotations

import io
import json
import math
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Sequence, Union
from urllib.parse import urlparse, urlunparse

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.ipc as ipc
import requests
from requests.adapters import HTTPAdapter

from dldb.olap.client import quote_ident
from dldb.olap.config import OlapConnectionConfig
from dldb.olap.schema import HIDDEN_BUCKET_COL


def _normalize_json_value(val: Any) -> Any:
    if val is None or val is pd.NA:
        return None
    if isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            return None
        return val
    if isinstance(val, np.floating):
        f = float(val)
        return None if (math.isnan(f) or math.isinf(f)) else f
    if isinstance(val, np.integer):
        return int(val)
    if isinstance(val, np.bool_):
        return bool(val)
    if isinstance(val, np.ndarray):
        return [_normalize_json_value(x) for x in val.tolist()]
    if isinstance(val, (list, tuple)):
        return [_normalize_json_value(x) for x in val]
    if isinstance(val, (bytes, bytearray)):
        return val.decode("utf-8", errors="replace")
    return val


def dataframe_to_jsonl_bytes(
    df: pd.DataFrame,
    columns: Sequence[str],
    *,
    extra_col: Optional[tuple[str, Sequence[Any]]] = None,
) -> bytes:
    if len(df) == 0:
        return b""
    proj_cols = [c for c in columns if extra_col is None or c != extra_col[0]]
    sub = df[proj_cols]
    if extra_col is not None:
        sub = sub.copy(deep=False)
        sub[extra_col[0]] = extra_col[1]
        sub = sub[list(columns)]
    text = sub.to_json(orient="records", lines=True, force_ascii=False)
    return text.encode("utf-8") if text else b""


def columns_dict_to_jsonl_bytes(col_data: Dict[str, List[Any]], columns: Sequence[str]) -> bytes:
    if not columns:
        return b""
    n_rows = len(col_data[columns[0]])
    if n_rows == 0:
        return b""

    norm_cols = {c: [_normalize_json_value(v) for v in col_data[c]] for c in columns}
    lines: List[str] = []
    dumps = json.dumps
    for idx in range(n_rows):
        row_obj = {c: norm_cols[c][idx] for c in columns}
        lines.append(dumps(row_obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
    return ("\n".join(lines) + "\n").encode("utf-8")


def _doris_wire_arrow_type(pa_type: pa.DataType) -> Optional[pa.DataType]:
    if pa.types.is_string(pa_type) or pa.types.is_large_string(pa_type):
        return pa_type
    if pa.types.is_boolean(pa_type):
        return pa.bool_()
    if pa.types.is_int8(pa_type):
        return pa.int8()
    if pa.types.is_int16(pa_type):
        return pa.int16()
    if pa.types.is_int32(pa_type) or pa.types.is_uint8(pa_type) or pa.types.is_uint16(pa_type):
        return pa.int32()
    if pa.types.is_int64(pa_type) or pa.types.is_uint32(pa_type):
        return pa.int64()
    if pa.types.is_float16(pa_type) or pa.types.is_float32(pa_type):
        return pa.float32()
    if pa.types.is_float64(pa_type):
        return pa.float64()
    if pa.types.is_list(pa_type) or pa.types.is_large_list(pa_type):
        elem = _doris_wire_arrow_type(pa_type.value_type)
        if elem is None:
            return None
        return pa.list_(elem)
    return None


def try_datas_to_arrow_ipc_bytes(
    datas: Union[pd.DataFrame, pa.Table],
    logical_schema: pa.Schema,
    physical_columns: Sequence[str],
    *,
    extra_col: Optional[tuple[str, Sequence[Any]]] = None,
) -> Optional[bytes]:
    """Serialize full-row DataFrame or Arrow Table into Doris physical-order Arrow IPC stream."""
    wire_fields: List[pa.Field] = []
    for col in physical_columns:
        if col == HIDDEN_BUCKET_COL:
            wire_fields.append(pa.field(HIDDEN_BUCKET_COL, pa.int16(), nullable=False))
            continue
        f = logical_schema.field(col)
        wt = _doris_wire_arrow_type(f.type)
        if wt is None:
            return None
        wire_fields.append(pa.field(col, wt, nullable=f.nullable))

    wire_schema = pa.schema(wire_fields)
    try:
        if isinstance(datas, pa.Table):
            if datas.num_rows == 0:
                return b""
            arrays: List[pa.Array] = []
            for field in wire_fields:
                if extra_col is not None and field.name == extra_col[0]:
                    arrays.append(pa.array(extra_col[1], type=field.type))
                else:
                    col_arr = datas.column(field.name)
                    if col_arr.type != field.type:
                        col_arr = col_arr.cast(field.type)
                    arrays.append(col_arr)
            tbl = pa.Table.from_arrays(arrays, schema=wire_schema)
        else:
            if len(datas) == 0:
                return b""
            proj = [c for c in physical_columns if extra_col is None or c != extra_col[0]]
            sub = datas[proj]
            if extra_col is not None:
                sub = sub.copy(deep=False)
                sub[extra_col[0]] = np.asarray(extra_col[1], dtype=np.int16)
                sub = sub[list(physical_columns)]
            tbl = pa.Table.from_pandas(sub, schema=wire_schema, preserve_index=False)

        buf = io.BytesIO()
        with ipc.new_stream(buf, wire_schema) as writer:
            writer.write_table(tbl)
        return buf.getvalue()
    except Exception:
        return None


class OlapStreamLoader:
    """Thread-safe HTTP Stream Load client with per-thread keep-alive pooling & 307 auth preservation."""

    def __init__(self, config: OlapConnectionConfig, dialect=None) -> None:
        from dldb.olap.dialects import DORIS_DIALECT

        self.config = config
        self.dialect = dialect or getattr(config, "dialect", None) or DORIS_DIALECT
        self._tls = threading.local()
        self._sessions_lock = threading.Lock()
        self._sessions: List[requests.Session] = []
        self._pending_lock = threading.Lock()
        self._pending_labels: Dict[str, set[str]] = {}

    def clear_pending(self, table_name: Optional[str] = None) -> None:
        with self._pending_lock:
            if table_name is None:
                self._pending_labels.clear()
            else:
                self._pending_labels.pop(table_name, None)

    def has_pending(self, table_name: str) -> bool:
        with self._pending_lock:
            return bool(self._pending_labels.get(table_name))

    def _discard_pending_label(self, table_name: str, label: str) -> None:
        with self._pending_lock:
            cur = self._pending_labels.get(table_name)
            if cur is not None:
                cur.discard(label)
                if not cur:
                    self._pending_labels.pop(table_name, None)

    def _track_pending_label(self, table_name: str, label: str) -> None:
        with self._pending_lock:
            self._pending_labels.setdefault(table_name, set()).add(label)

    def flush_pending(
        self,
        table_name: Optional[str] = None,
        *,
        timeout_s: float = 30.0,
        ignore_errors: bool = False,
    ) -> None:
        """Wait until tracked labels are VISIBLE.

        UNKNOWN / empty / not-found states are unconfirmed and must keep waiting.
        ABORTED fails immediately. Timeout means visibility is still unconfirmed —
        not proof that the load never landed — so callers may retry via UNIQUE KEY.
        """
        with self._pending_lock:
            if not self._pending_labels:
                return
            if table_name is not None:
                targets = {table_name: set(self._pending_labels.get(table_name, ()))}
                if not targets[table_name]:
                    return
            else:
                targets = {t: set(lbls) for t, lbls in self._pending_labels.items() if lbls}
                if not targets:
                    return

        http = self._get_http_session()
        state_url = f"http://{self.config.host}:{self.config.http_port}/api/{self.config.database}/get_load_state"
        auth = (self.config.user, self.config.password)
        deadline = time.monotonic() + timeout_s

        for tbl, labels in targets.items():
            for lbl in labels:
                last_state = ""
                while True:
                    try:
                        resp = http.get(
                            state_url,
                            params={"label": lbl},
                            auth=auth,
                            timeout=(self.config.connect_timeout_s, 10.0),
                        )
                        data = resp.json() if resp.status_code == 200 else {}
                        state = ""
                        for key in self.dialect.load_state_keys:
                            if data.get(key):
                                state = str(data.get(key) or "").upper()
                                break
                        last_state = state
                    except Exception:
                        if ignore_errors:
                            break
                        raise

                    if ignore_errors and resp.status_code != 200:
                        # Soft path: leave the label tracked; do not treat as success.
                        break

                    if state == "VISIBLE":
                        self._discard_pending_label(tbl, lbl)
                        break

                    if state == "ABORTED":
                        self._discard_pending_label(tbl, lbl)
                        if ignore_errors:
                            break
                        raise RuntimeError(
                            f"Doris Stream Load aborted on {tbl} (label={lbl}): {data}"
                        )

                    # UNKNOWN / PREPARE / COMMITTED / empty / label-not-found: keep waiting.
                    if time.monotonic() >= deadline:
                        if ignore_errors:
                            break
                        raise TimeoutError(
                            f"Timed out waiting for Doris Stream Load visibility on {tbl} "
                            f"(label={lbl}, last_state={last_state or 'UNKNOWN'})"
                        )
                    time.sleep(0.015)

    def _get_http_session(self) -> requests.Session:
        sess = getattr(self._tls, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.trust_env = False
            adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
            sess.mount("http://", adapter)
            sess.mount("https://", adapter)
            self._tls.session = sess
            with self._sessions_lock:
                self._sessions.append(sess)
        return sess

    def _public_stream_load_url(self, location: str) -> str:
        """Rewrite FE 307 Location to the client-facing host.

        SelectDB/Doris FE may redirect Stream Load to private BE IPs. Clients that
        only reach the public VIP must retarget the hop while keeping the BE HTTP
        port and path. Auth stays in ``auth=``.
        """
        parsed = urlparse(location)
        if self.dialect.rewrite_cn_http_port:
            port = getattr(self.config, "cn_http_port", None) or parsed.port or 8040
        else:
            port = parsed.port or 8040
        return urlunparse(
            (
                parsed.scheme or "http",
                f"{self.config.host}:{port}",
                parsed.path,
                parsed.params,
                parsed.query,
                parsed.fragment,
            )
        )

    def close(self) -> None:
        """Flush pending labels with real errors; never silently drop unconfirmed loads."""
        flush_error: Optional[BaseException] = None
        try:
            self.flush_pending(timeout_s=10.0, ignore_errors=False)
        except BaseException as exc:
            flush_error = exc
        with self._sessions_lock:
            sessions = list(self._sessions)
            self._sessions.clear()
        for sess in sessions:
            try:
                sess.close()
            except Exception:
                pass
        if flush_error is not None:
            raise flush_error
        # Successful flush leaves no pending labels; clear defensively.
        self.clear_pending()

    def load_arrow_bytes(
        self,
        *,
        table_name: str,
        payload: bytes,
        use_group_commit: bool = True,
    ) -> dict:
        if not payload:
            return {"Status": "Success", "NumberLoadedRows": 0}
        headers: Dict[str, str] = {
            "format": "arrow",
            "max_filter_ratio": "0",
        }
        return self._send_stream_load(
            table_name=table_name,
            payload=payload,
            headers=headers,
            partial_columns=False,
            use_group_commit=use_group_commit,
        )

    def load_json_bytes(
        self,
        *,
        table_name: str,
        payload: bytes,
        columns: Sequence[str],
        partial_columns: bool = False,
        use_group_commit: bool = True,
    ) -> dict:
        if not payload:
            return {"Status": "Success", "NumberLoadedRows": 0}

        stripped = payload.lstrip()
        is_json_array = stripped.startswith(b"[")

        headers: Dict[str, str] = {
            "format": "json",
            "max_filter_ratio": "0",
            "columns": ", ".join(quote_ident(c) for c in columns),
        }
        if is_json_array:
            headers["strip_outer_array"] = "true"
        else:
            headers["read_json_by_line"] = "true"

        return self._send_stream_load(
            table_name=table_name,
            payload=payload,
            headers=headers,
            partial_columns=partial_columns,
            use_group_commit=use_group_commit,
        )

    def _send_stream_load(
        self,
        *,
        table_name: str,
        payload: bytes,
        headers: Dict[str, str],
        partial_columns: bool,
        use_group_commit: bool,
    ) -> dict:
        gc_mode = (self.config.group_commit_mode or "").strip()
        max_gc_bytes = self.config.group_commit_max_bytes
        within_gc_size = (max_gc_bytes <= 0) or (len(payload) < max_gc_bytes)
        effective_gc = bool(
            self.dialect.allow_group_commit
            and not partial_columns
            and use_group_commit
            and within_gc_size
            and gc_mode
            and gc_mode.lower() != "off_mode"
        )
        if not effective_gc:
            # Ensure any prior async_mode writes on this table are visible before non-GC / partial Stream Load
            self.flush_pending(table_name)

        if partial_columns:
            headers[self.dialect.stream_partial_header] = "true"
            headers["label"] = f"dldb_part_{uuid.uuid4().hex}"
        elif effective_gc:
            headers["group_commit"] = gc_mode
        else:
            headers["label"] = f"dldb_sl_{uuid.uuid4().hex}"

        fe_url = (
            f"http://{self.config.host}:{self.config.http_port}"
            f"/api/{self.config.database}/{table_name}/_stream_load"
        )
        auth = (self.config.user, self.config.password)
        timeout = (self.config.connect_timeout_s, self.config.read_timeout_s)
        http = self._get_http_session()

        fe_headers = {**headers, "Expect": "100-continue"}
        resp = http.put(
            fe_url,
            data=None,
            headers=fe_headers,
            auth=auth,
            allow_redirects=False,
            timeout=timeout,
        )
        if resp.status_code in (301, 302, 303, 307, 308) and "Location" in resp.headers:
            be_url = self._public_stream_load_url(resp.headers["Location"])
            # Do NOT send Expect: 100-continue on Hop 2 with urllib3/requests keep-alive sockets
            resp = http.put(
                be_url,
                data=payload,
                headers=headers,
                auth=auth,
                allow_redirects=False,
                timeout=timeout,
            )
        elif resp.status_code == 200:
            body = resp.json()
            if body.get("NumberLoadedRows", 0) == 0 and payload:
                direct_headers = dict(headers)
                if "label" in direct_headers:
                    direct_headers["label"] = f"dldb_sl_{uuid.uuid4().hex}"
                resp = http.put(
                    fe_url,
                    data=payload,
                    headers=direct_headers,
                    auth=auth,
                    allow_redirects=False,
                    timeout=timeout,
                )

        if resp.status_code != 200:
            raise RuntimeError(
                f"Doris Stream Load HTTP {resp.status_code} on {table_name}: {resp.text[:500]}"
            )
        result = resp.json()
        status = result.get("Status")
        filtered = int(result.get("NumberFilteredRows", 0) or 0)
        if status not in {"Success", "Publish Timeout"} or filtered > 0:
            raise RuntimeError(f"Doris Stream Load failed on {table_name}: {result}")

        label = str(result.get("Label") or headers.get("label") or "").strip()
        needs_visibility_wait = False
        if status == "Publish Timeout":
            if not label:
                raise RuntimeError(
                    f"Doris Stream Load Publish Timeout without Label on {table_name}; "
                    f"cannot confirm visibility: {result}"
                )
            needs_visibility_wait = True
        elif (
            effective_gc
            and gc_mode.lower() == "async_mode"
            and result.get("GroupCommit")
        ):
            # Async group commit "Success" only means accepted, not yet VISIBLE.
            if not label:
                raise RuntimeError(
                    f"Doris async group_commit response missing Label on {table_name}; "
                    f"cannot confirm visibility: {result}"
                )
            needs_visibility_wait = True

        if needs_visibility_wait:
            self._track_pending_label(table_name, label)
            # add/upsert must not return until this write is VISIBLE.
            self.flush_pending(
                table_name,
                timeout_s=max(1.0, float(self.config.read_timeout_s)),
            )
        return result
