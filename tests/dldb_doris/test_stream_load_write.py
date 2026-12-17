from __future__ import annotations

from unittest.mock import MagicMock, patch

import pandas as pd
import pyarrow as pa
import pytest

from dldb.utils import stable_hash


WT_MINI_SCHEMA = pa.schema(
    [
        pa.field("dataset_type", pa.string(), nullable=False),
        pa.field("dt", pa.string(), nullable=False),
        pa.field("id", pa.string(), nullable=False),
        pa.field("created_at", pa.int64(), nullable=False),
        pa.field("source_updated_at", pa.int64(), nullable=False),
        pa.field("job_id", pa.string(), nullable=True),
        pa.field("sub_job_id", pa.string(), nullable=True),
        pa.field("step_reward", pa.float32()),
        pa.field("messages", pa.large_string()),
        pa.field("tags", pa.list_(pa.string())),
        pa.field("role", pa.string(), nullable=True),
    ]
)


def test_stream_load_redirect_preserves_basic_auth_and_omits_label_in_group_commit():
    from dldb.doris.config import DorisConnectionConfig
    from dldb.doris.stream_load import DorisStreamLoader

    cfg = DorisConnectionConfig(
        host="172.31.41.13",
        query_port=9030,
        http_port=8030,
        user="root",
        password="secret",
        database="dldb_test",
        group_commit_mode="sync_mode",
    )
    loader = DorisStreamLoader(cfg)

    redirect_resp = MagicMock()
    redirect_resp.status_code = 307
    redirect_resp.headers = {"Location": "http://172.31.41.14:8040/api/dldb_test/wt_landing/_stream_load"}

    ok_resp = MagicMock()
    ok_resp.status_code = 200
    ok_resp.json.return_value = {"Status": "Success", "NumberLoadedRows": 2, "NumberFilteredRows": 0}

    calls = []

    def fake_put(url, *, data=None, headers=None, auth=None, allow_redirects=True, timeout=None):
        calls.append({"url": url, "headers": dict(headers or {}), "auth": auth, "allow_redirects": allow_redirects})
        return redirect_resp if len(calls) == 1 else ok_resp

    with patch("requests.Session.put", side_effect=fake_put):
        loader.load_json_bytes(
            table_name="wt_landing",
            payload=b'[{"job_id":"j1","id":"1"}]',
            columns=["job_id", "id"],
            partial_columns=False,
            use_group_commit=True,
        )

    assert len(calls) == 2
    assert calls[0]["allow_redirects"] is False
    assert calls[0]["auth"] == ("root", "secret")
    assert "label" not in {k.lower() for k in calls[0]["headers"]}
    assert calls[0]["headers"]["group_commit"] == "sync_mode"
    # Second call is rewritten to the client-facing VIP host:port and MUST retain Basic Auth.
    assert calls[1]["url"] == "http://172.31.41.13:8040/api/dldb_test/wt_landing/_stream_load"
    assert calls[1]["auth"] == ("root", "secret")


def test_stream_load_auto_bypasses_group_commit_above_max_bytes():
    from dldb.doris.config import DorisConnectionConfig
    from dldb.doris.stream_load import DorisStreamLoader

    cfg = DorisConnectionConfig.from_uri(
        "doris://root:@172.31.41.13:9030/dldb_test?group_commit=async_mode&group_commit_max_bytes=128"
    )
    assert cfg.group_commit_mode == "async_mode"
    assert cfg.group_commit_max_bytes == 128
    loader = DorisStreamLoader(cfg)

    redirect_resp = MagicMock()
    redirect_resp.status_code = 307
    redirect_resp.headers = {"Location": "http://172.31.41.14:8040/api/dldb_test/wt_landing/_stream_load"}
    ok_resp = MagicMock()
    ok_resp.status_code = 200
    ok_resp.json.return_value = {"Status": "Success", "NumberLoadedRows": 1, "NumberFilteredRows": 0}

    calls = []

    def fake_put(url, *, data=None, headers=None, auth=None, allow_redirects=True, timeout=None):
        calls.append({"url": url, "headers": dict(headers or {})})
        return redirect_resp if len(calls) % 2 == 1 else ok_resp

    with patch("requests.Session.put", side_effect=fake_put):
        # Small payload (< 128B): uses group_commit=async_mode
        loader.load_arrow_bytes(table_name="wt_landing", payload=b"x" * 64)
        # Large payload (>= 128B): auto-bypasses group_commit to multi-BE off_mode with unique label
        loader.load_arrow_bytes(table_name="wt_landing", payload=b"x" * 256)

    assert calls[0]["headers"]["format"] == "arrow"
    assert calls[0]["headers"]["group_commit"] == "async_mode"
    assert "label" not in calls[0]["headers"]
    assert "group_commit" not in calls[2]["headers"]
    assert calls[2]["headers"]["label"].startswith("dldb_sl_")


@pytest.mark.doris_e2e
def test_e2e_add_pandas_and_arrow_with_arrays_nulls_and_multi_mb_payload(doris_session):
    doris_session.create_table(
        "wt_landing",
        WT_MINI_SCHEMA,
        partition_column="sub_job_id",
        partition_type="HASH",
        partitions=128,
    )

    big_msg = '{"trace":"' + ("x" * (2 * 1024 * 1024)) + '"}'
    sub_a = "job-1#0"
    sub_b = "job-1#1"
    bucket_a = stable_hash(sub_a) % 128
    bucket_b = stable_hash(sub_b) % 128

    df = pd.DataFrame(
        {
            "dataset_type": ["rl", "rl"],
            "dt": ["20261204", "20261204"],
            "id": ["row-1", "row-2"],
            "created_at": [1000, 1001],
            "source_updated_at": [2000, 2001],
            "job_id": ["job-1", "job-1"],
            "sub_job_id": [sub_a, sub_b],
            "step_reward": [0.25, None],
            "messages": [big_msg, None],
            "tags": [["cve", "linux"], []],
            "role": ["assistant", None],
        }
    )
    orig_cols = list(df.columns)
    doris_session.add("wt_landing", df)
    assert list(df.columns) == orig_cols

    arrow_batch = pa.Table.from_pydict(
        {
            "dataset_type": ["sft"],
            "dt": ["20261204"],
            "id": ["row-3"],
            "created_at": [1002],
            "source_updated_at": [2002],
            "job_id": ["job-1"],
            "sub_job_id": [sub_a],
            "step_reward": [1.0],
            "messages": ['{"ok":true}'],
            "tags": [["sft"]],
            "role": ["user"],
        },
        schema=WT_MINI_SCHEMA,
    )
    doris_session.add("wt_landing", arrow_batch)

    assert doris_session.count_rows("wt_landing") == 3
    if bucket_a != bucket_b:
        assert doris_session.count_rows("wt_landing", partition=bucket_a) == 2
        assert doris_session.count_rows("wt_landing", partition=bucket_b) == 1

    res = doris_session.filter("wt_landing", "id = 'row-1'", checkout_latest=True)
    assert len(res) == 1
    assert res.iloc[0]["messages"] == big_msg
    assert list(res.iloc[0]["tags"]) == ["cve", "linux"]
    assert "__dldb_bucket" not in res.columns


@pytest.mark.doris_e2e
def test_e2e_add_explicit_partition_validation_and_add_from_table(doris_session):
    schema = pa.schema(
        [
            pa.field("id", pa.int64(), nullable=False),
            pa.field("name", pa.string()),
            pa.field("job_id", pa.string(), nullable=False),
        ]
    )
    doris_session.create_table("staging", schema)
    doris_session.create_table(
        "ht",
        schema,
        partition_column="job_id",
        partition_type="HASH",
        partitions=8,
    )

    job_a = "job-alpha"
    bucket_a = stable_hash(job_a) % 8
    wrong_bucket = (bucket_a + 1) % 8

    with pytest.raises(AssertionError, match="datas must belong partition"):
        doris_session.add(
            "ht",
            pd.DataFrame({"id": [1], "name": ["a"], "job_id": [job_a]}),
            partition=wrong_bucket,
        )
    assert doris_session.count_rows("ht") == 0

    doris_session.add("staging", pd.DataFrame({"id": [10, 20], "name": ["x", "y"], "job_id": [job_a, job_a]}))
    with pytest.raises(ValueError, match="HASH partition"):
        doris_session.add_from_table("ht", "staging", wrong_bucket)
    assert doris_session.count_rows("ht") == 0

    doris_session.add_from_table("ht", "staging", bucket_a)
    assert doris_session.count_rows("ht", partition=bucket_a) == 2
