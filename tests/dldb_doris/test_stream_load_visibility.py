"""Stream Load sync-visibility semantics for add/upsert.

add/upsert must return only after the write is VISIBLE. Async group commit
acceptance and Publish Timeout are unconfirmed until get_load_state says
VISIBLE; UNKNOWN must keep waiting; close must not drop pending labels.
"""
from __future__ import annotations

from dataclasses import replace
from unittest.mock import MagicMock, patch

import pandas as pd
import pyarrow as pa
import pytest

from dldb.doris.config import DorisConnectionConfig
from dldb.doris.stream_load import DorisStreamLoader


def _loader(**kwargs) -> DorisStreamLoader:
    cfg_kwargs = {
        "host": "10.12.111.133",
        "query_port": 9030,
        "http_port": 8030,
        "user": "fangtianshun",
        "password": "secret",
        "database": "dldb_test",
        "group_commit_mode": "async_mode",
        "read_timeout_s": 5.0,
    }
    cfg_kwargs.update(kwargs)
    return DorisStreamLoader(DorisConnectionConfig(**cfg_kwargs))


def test_flush_pending_unknown_keeps_waiting_then_times_out():
    loader = _loader()
    loader._track_pending_label("t1", "lbl-unknown")

    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"data": "UNKNOWN"}

    with patch.object(loader, "_get_http_session") as get_sess:
        sess = MagicMock()
        sess.get.return_value = resp
        get_sess.return_value = sess
        with patch("dldb.doris.stream_load.time.sleep", return_value=None):
            with patch(
                "dldb.doris.stream_load.time.monotonic",
                side_effect=[0.0, 0.0, 10.0],
            ):
                with pytest.raises(TimeoutError, match="last_state=UNKNOWN"):
                    loader.flush_pending("t1", timeout_s=1.0)

    assert loader.has_pending("t1")


def test_flush_pending_empty_state_is_unconfirmed_and_times_out():
    loader = _loader()
    loader._track_pending_label("t1", "lbl-missing")

    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"data": ""}

    with patch.object(loader, "_get_http_session") as get_sess:
        sess = MagicMock()
        sess.get.return_value = resp
        get_sess.return_value = sess
        with patch("dldb.doris.stream_load.time.sleep", return_value=None):
            with patch(
                "dldb.doris.stream_load.time.monotonic",
                side_effect=[0.0, 0.0, 10.0],
            ):
                with pytest.raises(TimeoutError, match="last_state=UNKNOWN"):
                    loader.flush_pending("t1", timeout_s=1.0)

    assert loader.has_pending("t1")


def test_flush_pending_visible_discards_label():
    loader = _loader()
    loader._track_pending_label("t1", "lbl-ok")

    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"data": "VISIBLE"}

    with patch.object(loader, "_get_http_session") as get_sess:
        sess = MagicMock()
        sess.get.return_value = resp
        get_sess.return_value = sess
        loader.flush_pending("t1", timeout_s=1.0)

    assert not loader.has_pending("t1")


def test_flush_pending_aborted_raises_and_discards_label():
    loader = _loader()
    loader._track_pending_label("t1", "lbl-bad")

    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"data": "ABORTED", "msg": "fail"}

    with patch.object(loader, "_get_http_session") as get_sess:
        sess = MagicMock()
        sess.get.return_value = resp
        get_sess.return_value = sess
        with pytest.raises(RuntimeError, match="aborted"):
            loader.flush_pending("t1", timeout_s=1.0)

    assert not loader.has_pending("t1")


def test_async_group_commit_waits_until_visible_before_returning():
    loader = _loader()

    redirect = MagicMock()
    redirect.status_code = 307
    redirect.headers = {
        "Location": "http://10.119.7.164:8040/api/dldb_test/wt/_stream_load"
    }

    accept = MagicMock()
    accept.status_code = 200
    accept.json.return_value = {
        "Status": "Success",
        "NumberLoadedRows": 1,
        "NumberFilteredRows": 0,
        "GroupCommit": True,
        "Label": "async-lbl-1",
    }

    state_unknown = MagicMock()
    state_unknown.status_code = 200
    state_unknown.json.return_value = {"data": "UNKNOWN"}
    state_visible = MagicMock()
    state_visible.status_code = 200
    state_visible.json.return_value = {"data": "VISIBLE"}

    put_calls = []

    def fake_put(url, *, data=None, headers=None, auth=None, allow_redirects=True, timeout=None):
        put_calls.append(url)
        return redirect if len(put_calls) == 1 else accept

    get_calls = {"n": 0}

    def fake_get(url, *, params=None, auth=None, timeout=None):
        get_calls["n"] += 1
        assert params == {"label": "async-lbl-1"}
        return state_unknown if get_calls["n"] == 1 else state_visible

    with patch.object(loader, "_get_http_session") as get_sess:
        sess = MagicMock()
        sess.put.side_effect = fake_put
        sess.get.side_effect = fake_get
        get_sess.return_value = sess
        with patch("dldb.doris.stream_load.time.sleep", return_value=None):
            with patch(
                "dldb.doris.stream_load.time.monotonic",
                side_effect=[0.0, 0.0, 0.1, 0.2, 0.3],
            ):
                result = loader.load_json_bytes(
                    table_name="wt",
                    payload=b'{"id":"1"}\n',
                    columns=["id"],
                    use_group_commit=True,
                )

    assert result["Label"] == "async-lbl-1"
    assert get_calls["n"] == 2
    assert not loader.has_pending("wt")
    # FE redirect should be rewritten to the public VIP host.
    assert put_calls[1].startswith("http://10.12.111.133:8040/")


def test_publish_timeout_tracks_label_and_awaits_visible():
    loader = DorisStreamLoader(
        DorisConnectionConfig(
            host="10.12.111.133",
            query_port=9030,
            http_port=8030,
            user="u",
            password="p",
            database="dldb_test",
            group_commit_mode="off_mode",
            read_timeout_s=5.0,
        )
    )

    redirect = MagicMock()
    redirect.status_code = 307
    redirect.headers = {
        "Location": "http://10.12.111.133:8040/api/dldb_test/wt/_stream_load"
    }
    publish_timeout = MagicMock()
    publish_timeout.status_code = 200
    publish_timeout.json.return_value = {
        "Status": "Publish Timeout",
        "NumberLoadedRows": 1,
        "NumberFilteredRows": 0,
        "Label": "pub-lbl-1",
    }
    visible = MagicMock()
    visible.status_code = 200
    visible.json.return_value = {"data": "VISIBLE"}

    put_n = {"n": 0}

    def fake_put(url, *, data=None, headers=None, auth=None, allow_redirects=True, timeout=None):
        put_n["n"] += 1
        return redirect if put_n["n"] == 1 else publish_timeout

    with patch.object(loader, "_get_http_session") as get_sess:
        sess = MagicMock()
        sess.put.side_effect = fake_put
        sess.get.return_value = visible
        get_sess.return_value = sess
        result = loader.load_json_bytes(
            table_name="wt",
            payload=b'{"id":"1"}\n',
            columns=["id"],
            use_group_commit=False,
        )

    assert result["Status"] == "Publish Timeout"
    assert not loader.has_pending("wt")
    sess.get.assert_called()
    assert sess.get.call_args.kwargs["params"] == {"label": "pub-lbl-1"}


def test_async_success_without_label_raises():
    """Async group commit acceptance without Label cannot confirm visibility."""
    loader = _loader()

    redirect = MagicMock()
    redirect.status_code = 307
    redirect.headers = {
        "Location": "http://10.12.111.133:8040/api/dldb_test/wt/_stream_load"
    }
    bad = MagicMock()
    bad.status_code = 200
    bad.json.return_value = {
        "Status": "Success",
        "NumberLoadedRows": 1,
        "NumberFilteredRows": 0,
        "GroupCommit": True,
        # Label intentionally missing
    }

    put_n = {"n": 0}

    def fake_put(url, *, data=None, headers=None, auth=None, allow_redirects=True, timeout=None):
        put_n["n"] += 1
        return redirect if put_n["n"] == 1 else bad

    with patch.object(loader, "_get_http_session") as get_sess:
        sess = MagicMock()
        sess.put.side_effect = fake_put
        get_sess.return_value = sess
        with pytest.raises(RuntimeError, match="missing Label"):
            loader.load_json_bytes(
                table_name="wt",
                payload=b'{"id":"1"}\n',
                columns=["id"],
                use_group_commit=True,
            )


def test_publish_timeout_without_label_raises():
    """Publish Timeout with neither result Label nor request label is unconfirmable."""
    loader = DorisStreamLoader(
        DorisConnectionConfig(
            host="10.12.111.133",
            query_port=9030,
            http_port=8030,
            user="u",
            password="p",
            database="dldb_test",
            group_commit_mode="async_mode",
        )
    )

    redirect = MagicMock()
    redirect.status_code = 307
    redirect.headers = {
        "Location": "http://10.12.111.133:8040/api/dldb_test/wt/_stream_load"
    }
    bad = MagicMock()
    bad.status_code = 200
    bad.json.return_value = {
        "Status": "Publish Timeout",
        "NumberLoadedRows": 1,
        "NumberFilteredRows": 0,
        "GroupCommit": True,
    }

    put_n = {"n": 0}

    def fake_put(url, *, data=None, headers=None, auth=None, allow_redirects=True, timeout=None):
        put_n["n"] += 1
        return redirect if put_n["n"] == 1 else bad

    with patch.object(loader, "_get_http_session") as get_sess:
        sess = MagicMock()
        sess.put.side_effect = fake_put
        get_sess.return_value = sess
        # async_mode + GroupCommit uses no request label header
        with pytest.raises(RuntimeError, match="Publish Timeout without Label"):
            loader.load_json_bytes(
                table_name="wt",
                payload=b'{"id":"1"}\n',
                columns=["id"],
                use_group_commit=True,
            )


def test_close_does_not_clear_pending_labels_on_timeout():
    loader = _loader()
    loader._track_pending_label("t1", "lbl-stuck")

    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"data": "UNKNOWN"}

    with patch.object(loader, "_get_http_session") as get_sess:
        sess = MagicMock()
        sess.get.return_value = resp
        get_sess.return_value = sess
        with patch("dldb.doris.stream_load.time.sleep", return_value=None):
            with patch(
                "dldb.doris.stream_load.time.monotonic",
                side_effect=[0.0, 0.0, 100.0],
            ):
                with pytest.raises(TimeoutError):
                    loader.close()

    assert loader.has_pending("t1")


def _redirect_then(body_or_resp: MagicMock):
    """FE 307 then BE response helper for Stream Load unit tests."""
    redirect = MagicMock()
    redirect.status_code = 307
    redirect.headers = {
        "Location": "http://10.119.7.164:8040/api/dldb_test/wt/_stream_load"
    }
    put_n = {"n": 0}

    def fake_put(url, *, data=None, headers=None, auth=None, allow_redirects=True, timeout=None):
        put_n["n"] += 1
        return redirect if put_n["n"] == 1 else body_or_resp

    return fake_put


def test_stream_load_status_fail_raises_with_doris_message():
    loader = _loader(group_commit_mode="off_mode")
    fail = MagicMock()
    fail.status_code = 200
    fail.json.return_value = {
        "Status": "Fail",
        "Message": "too many filtered rows",
        "ErrorURL": "http://be/api/_load_error_log?id=1",
        "NumberFilteredRows": 0,
        "NumberLoadedRows": 0,
    }

    with patch.object(loader, "_get_http_session") as get_sess:
        sess = MagicMock()
        sess.put.side_effect = _redirect_then(fail)
        get_sess.return_value = sess
        with pytest.raises(RuntimeError, match="too many filtered rows") as ei:
            loader.load_json_bytes(
                table_name="wt",
                payload=b'{"id":"1"}\n',
                columns=["id"],
                use_group_commit=False,
            )

    msg = str(ei.value)
    assert "Fail" in msg
    assert "ErrorURL" in msg
    assert not loader.has_pending("wt")


def test_stream_load_http_503_raises_with_response_body():
    loader = _loader(group_commit_mode="off_mode")
    be_err = MagicMock()
    be_err.status_code = 503
    be_err.text = "BE unavailable: disk full on backend-1"

    with patch.object(loader, "_get_http_session") as get_sess:
        sess = MagicMock()
        sess.put.side_effect = _redirect_then(be_err)
        get_sess.return_value = sess
        with pytest.raises(RuntimeError, match="HTTP 503") as ei:
            loader.load_json_bytes(
                table_name="wt",
                payload=b'{"id":"1"}\n',
                columns=["id"],
                use_group_commit=False,
            )

    assert "disk full on backend-1" in str(ei.value)
    assert not loader.has_pending("wt")


def test_stream_load_filtered_rows_raises_with_doris_result():
    loader = _loader(group_commit_mode="off_mode")
    filtered = MagicMock()
    filtered.status_code = 200
    filtered.json.return_value = {
        "Status": "Success",
        "Message": "partially filtered",
        "NumberLoadedRows": 0,
        "NumberFilteredRows": 2,
        "ErrorURL": "http://be/err",
    }

    with patch.object(loader, "_get_http_session") as get_sess:
        sess = MagicMock()
        sess.put.side_effect = _redirect_then(filtered)
        get_sess.return_value = sess
        with pytest.raises(RuntimeError, match="NumberFilteredRows") as ei:
            loader.load_json_bytes(
                table_name="wt",
                payload=b'{"id":"1"}\n{"id":"2"}\n',
                columns=["id"],
                use_group_commit=False,
            )

    msg = str(ei.value)
    assert "'NumberFilteredRows': 2" in msg or '"NumberFilteredRows": 2' in msg
    assert "partially filtered" in msg
    assert not loader.has_pending("wt")


@pytest.mark.doris_e2e
def test_e2e_async_group_commit_add_is_visible_on_return(doris_session):
    """add() with default async_mode must leave data queryable immediately."""
    # Force async_mode regardless of URI query defaults.
    doris_session.doris_config = replace(
        doris_session.doris_config,
        group_commit_mode="async_mode",
        stream_load_format="json",
        read_timeout_s=60.0,
    )
    doris_session.stream_loader.config = doris_session.doris_config

    schema = pa.schema(
        [
            pa.field("id", pa.string(), nullable=False),
            pa.field("job_id", pa.string(), nullable=False),
            pa.field("val", pa.int64()),
        ]
    )
    doris_session.create_table(
        "vis_landing",
        schema,
        unique_keys=["job_id", "id"],
        partition_column="job_id",
        partition_type="HASH",
        partitions=8,
    )

    df = pd.DataFrame(
        {
            "id": ["vis-1", "vis-2"],
            "job_id": ["job-vis", "job-vis"],
            "val": [11, 22],
        }
    )
    doris_session.add("vis_landing", df)
    assert not doris_session.stream_loader.has_pending("vis_landing")

    # No extra flush: add return already implies VISIBLE.
    out = doris_session.filter("vis_landing", "id = 'vis-1'", checkout_latest=True)
    assert len(out) == 1
    assert int(out.iloc[0]["val"]) == 11
    assert doris_session.count_rows("vis_landing") == 2


@pytest.mark.doris_e2e
def test_e2e_stream_load_fail_surfaces_doris_error_body(doris_session):
    """Real Doris Fail/filtered response must raise with Doris fields in the message."""
    doris_session.doris_config = replace(
        doris_session.doris_config,
        group_commit_mode="off_mode",
        stream_load_format="json",
        read_timeout_s=60.0,
    )
    doris_session.stream_loader.config = doris_session.doris_config

    schema = pa.schema(
        [
            pa.field("id", pa.string(), nullable=False),
            pa.field("job_id", pa.string(), nullable=False),
            pa.field("val", pa.int64(), nullable=False),
        ]
    )
    doris_session.create_table(
        "fail_landing",
        schema,
        unique_keys=["job_id", "id"],
    )

    # Type mismatch under max_filter_ratio=0 → Fail or filtered rows from Doris.
    with pytest.raises(RuntimeError) as ei:
        doris_session.stream_loader.load_json_bytes(
            table_name="fail_landing",
            payload=b'{"id":"bad-1","job_id":"job-fail","val":"not-an-int"}\n',
            columns=["id", "job_id", "val"],
            partial_columns=False,
            use_group_commit=False,
        )

    msg = str(ei.value)
    assert "fail_landing" in msg
    assert (
        "Fail" in msg
        or "NumberFilteredRows" in msg
        or "filtered" in msg.lower()
        or "ErrorURL" in msg
        or "Message" in msg
    ), f"Doris error body missing from exception: {msg}"
    assert doris_session.count_rows("fail_landing") == 0
