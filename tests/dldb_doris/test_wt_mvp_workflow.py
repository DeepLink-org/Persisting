from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import subprocess
import sys
from typing import List, Optional, Tuple
import uuid

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

import dldb
from dldb.utils import stable_hash

JSON_STRING_TYPE = pa.large_string()

LANDING_SCHEMA = pa.schema(
    [
        pa.field("dataset_type", pa.string(), nullable=False),
        pa.field("dt", pa.string(), nullable=False),
        pa.field("id", pa.string(), nullable=False),
        pa.field("session_id", pa.string(), nullable=True),
        pa.field("created_at", pa.int64(), nullable=False),
        pa.field("source_updated_at", pa.int64(), nullable=False),
        pa.field("serving_updated_at", pa.int64(), nullable=True),
        pa.field("step_id", pa.int32()),
        pa.field("is_terminal", pa.bool_()),
        pa.field("env_id", pa.string(), nullable=True),
        pa.field("job_id", pa.string(), nullable=True),
        pa.field("sub_job_id", pa.string(), nullable=True),
        pa.field("is_truncated", pa.bool_(), nullable=True),
        pa.field("step_reward", pa.float32()),
        pa.field("reward", pa.float32()),
        pa.field("messages", JSON_STRING_TYPE),
        pa.field("response", JSON_STRING_TYPE),
        pa.field("chosen_trace", JSON_STRING_TYPE),
        pa.field("rejected_trace", JSON_STRING_TYPE),
        pa.field("ground_truth_answer", pa.string()),
        pa.field("reference_answer", pa.string()),
        pa.field("search_text", pa.string()),
        pa.field("agent_model", pa.string()),
        pa.field("env_name", pa.string()),
        pa.field("is_session_completed", pa.bool_()),
        pa.field("is_trainable", pa.bool_()),
        pa.field("meta_json", JSON_STRING_TYPE),
        pa.field("tags", pa.list_(pa.string())),
        pa.field("blob_manifest", pa.list_(pa.string())),
        pa.field("gateway_metrics", JSON_STRING_TYPE),
        pa.field("job_name", pa.string(), nullable=True),
        pa.field("eval", JSON_STRING_TYPE),
        pa.field("dataset", JSON_STRING_TYPE),
        pa.field("role", pa.string(), nullable=True),
        pa.field("harness", pa.string(), nullable=True),
        pa.field("training_results", JSON_STRING_TYPE),
        pa.field("analysis", JSON_STRING_TYPE),
        pa.field("weight_version", pa.int64(), nullable=True),
        pa.field("group_id", pa.string(), nullable=True),
        pa.field("tokens_info", JSON_STRING_TYPE),
    ]
)
SERVING_SCHEMA = LANDING_SCHEMA

EVALUATION_ENV_SCHEMA = pa.schema(
    [
        pa.field("id", pa.int64(), nullable=False),
        pa.field("env_id", pa.string(), nullable=False),
        pa.field("job_id", pa.string(), nullable=False),
        pa.field("group_id", pa.string(), nullable=True),
        pa.field("finished", pa.bool_(), nullable=False),
        pa.field("env_name", pa.string(), nullable=False),
        pa.field("env_params", pa.string(), nullable=True),
        pa.field("image", pa.string(), nullable=True),
        pa.field("created_at", pa.int64(), nullable=False),
        pa.field("sub_job_ids", pa.string(), nullable=True),
        pa.field("description", pa.string(), nullable=True),
        pa.field("primary_category", pa.string(), nullable=True),
        pa.field("secondary_category", pa.string(), nullable=True),
        pa.field("env_meta_data", pa.string(), nullable=True),
        pa.field("is_successed", pa.bool_(), nullable=True),
    ]
)

_METRIC_NAMES = ("total_tokens", "total_steps", "tool_calls")

SESSION_TRAJECTORY_METRICS_SCHEMA = pa.schema(
    [
        pa.field("job_id", pa.string(), nullable=False),
        pa.field("session_id", pa.string(), nullable=False),
        pa.field("classification_status", pa.string(), nullable=False),
        pa.field("dataset", pa.string(), nullable=True),
        pa.field("harness", pa.string(), nullable=True),
        pa.field("model", pa.string(), nullable=True),
        pa.field("task_type", pa.string(), nullable=True),
        pa.field("level", pa.string(), nullable=False),
        *[
            f
            for metric in _METRIC_NAMES
            for f in (
                pa.field(metric, pa.int64(), nullable=True),
                pa.field(f"{metric}_status", pa.string(), nullable=False),
                pa.field(f"{metric}_reason", pa.string(), nullable=True),
            )
        ],
        pa.field("updated_at_ms", pa.int64(), nullable=False),
    ]
)

CATEGORY_TRAJECTORY_STATS_SCHEMA = pa.schema(
    [
        pa.field("dataset", pa.string(), nullable=False),
        pa.field("harness", pa.string(), nullable=False),
        pa.field("model", pa.string(), nullable=False),
        pa.field("task_type", pa.string(), nullable=False),
        pa.field("level", pa.string(), nullable=False),
        pa.field("delivered_session_count", pa.int64(), nullable=False),
        *[
            f
            for metric in _METRIC_NAMES
            for f in (
                pa.field(f"{metric}_mean", pa.float64(), nullable=True),
                pa.field(f"{metric}_median", pa.float64(), nullable=True),
                pa.field(f"{metric}_max", pa.int64(), nullable=True),
                pa.field(f"{metric}_min", pa.int64(), nullable=True),
                pa.field(f"{metric}_valid_session_count", pa.int64(), nullable=False),
                pa.field(f"{metric}_missing_session_count", pa.int64(), nullable=False),
                pa.field(f"{metric}_coverage", pa.float64(), nullable=False),
            )
        ],
        pa.field("updated_at_ms", pa.int64(), nullable=False),
    ]
)


@dataclass
class _Spec:
    name: str
    schema: pa.Schema
    partition_column: Optional[str] = None
    partition_type: Optional[str] = None
    partitions: Optional[int] = None
    indexes: List[Tuple[str, str]] = field(default_factory=list)


ALL_5_SPECS = [
    _Spec(
        "wt_landing",
        LANDING_SCHEMA,
        "sub_job_id",
        "HASH",
        128,
        [("id", "BTREE"), ("job_id", "BTREE"), ("sub_job_id", "BTREE"), ("source_updated_at", "BTREE")],
    ),
    _Spec(
        "wt_serving",
        SERVING_SCHEMA,
        "job_id",
        "HASH",
        128,
        [("id", "BTREE"), ("job_id", "BTREE"), ("tags", "LABEL_LIST"), ("serving_updated_at", "BTREE")],
    ),
    _Spec(
        "wt_env_config",
        EVALUATION_ENV_SCHEMA,
        "job_id",
        "HASH",
        128,
        [("env_name", "BTREE"), ("env_id", "BTREE"), ("job_id", "BTREE"), ("finished", "BTREE")],
    ),
    _Spec(
        "wt_session_trajectory_metrics",
        SESSION_TRAJECTORY_METRICS_SCHEMA,
        "job_id",
        "HASH",
        128,
        [("job_id", "BTREE"), ("session_id", "BTREE")],
    ),
    _Spec("wt_category_trajectory_stats", CATEGORY_TRAJECTORY_STATS_SCHEMA),
]


def _run_create_tables_logic(session) -> None:
    for spec in ALL_5_SPECS:
        kwargs = {}
        if spec.partition_column:
            kwargs = {
                "partition_column": spec.partition_column,
                "partition_type": spec.partition_type,
                "partitions": spec.partitions,
            }
        if session.table_exists(spec.name):
            actual = session.get_schema(spec.name)
            if actual != spec.schema:
                raise ValueError(f"{spec.name}: schema mismatch")
        else:
            session.create_table(spec.name, spec.schema, **kwargs)

        if not spec.indexes:
            continue
        buckets: List[Optional[int]] = [None]
        if spec.partition_column:
            buckets = session._get_table(spec.name).list_partitions()
            if not buckets:
                continue
        for b in buckets:
            for col, idx_type in spec.indexes:
                idx_kw = {"index_type": idx_type}
                if b is not None:
                    idx_kw["partition"] = b
                session.create_scalar_index(spec.name, col, **idx_kw)


@pytest.mark.doris_e2e
def test_e2e_full_wt_business_mvp_workflow(doris_base_uri, tmp_path, monkeypatch):
    """End-to-end verification of zero-code-change S3 URI override + all 5 WT tables + ETL + Ops + Export."""
    db_name = f"dldb_mvp_{uuid.uuid4().hex[:10]}"
    base, _, query = doris_base_uri.partition("?")
    pinned_uri = f"{base.rstrip('/')}/{db_name}?pin_db=true" + (f"&{query}" if query else "")
    monkeypatch.setenv("DLDB_DORIS_URI", pinned_uri)

    # Connect using legacy S3 URI with AWS storage_options (zero caller code change!)
    session = dldb.connect(
        "s3://wt-data-platform",
        storage_options={
            "aws_access_key_id": "dummy",
            "aws_secret_access_key": "dummy",
            "allow_http": "true",
        },
    )
    try:
        # 1. Create all 5 production tables twice (second run validates strict pa.Schema equality)
        _run_create_tables_logic(session)
        _run_create_tables_logic(session)
        assert set(session.list_tables()) == {s.name for s in ALL_5_SPECS}

        # 2. Register environment in wt_env_config & query by job_id
        env_row = {
            "id": [1],
            "env_id": ["env-uuid-001"],
            "job_id": ["job-sec-01"],
            "group_id": ["grp-1"],
            "finished": [False],
            "env_name": ["linux-cve-bench"],
            "env_params": ['{"timeout":300}'],
            "image": ["registry/sec-env:v1"],
            "created_at": [1700000000000],
            "sub_job_ids": ['["job-sec-01#0","job-sec-01#1"]'],
            "description": ["CVE benchmark"],
            "primary_category": ["security"],
            "secondary_category": ["privilege-escalation"],
            "env_meta_data": ["{}"],
            "is_successed": [None],
        }
        session.upsert("wt_env_config", ["env_id"], pd.DataFrame(env_row))
        envs = session.filter("wt_env_config", "job_id = 'job-sec-01'", checkout_latest=True)
        assert len(envs) == 1
        assert envs.iloc[0]["env_name"] == "linux-cve-bench"

        # 3. Online multi-worker write into wt_landing across split sub_job_ids
        def _make_landing_row(row_id: str, sub_job: str, step_id: int, text: str) -> dict:
            row = {f.name: None for f in LANDING_SCHEMA}
            row.update(
                {
                    "dataset_type": "rl",
                    "dt": "20261204",
                    "id": row_id,
                    "session_id": "sess-01",
                    "created_at": 1700000001000 + step_id,
                    "source_updated_at": 1700000002000 + step_id,
                    "step_id": step_id,
                    "is_terminal": step_id == 2,
                    "env_id": "env-uuid-001",
                    "job_id": "job-sec-01",
                    "sub_job_id": sub_job,
                    "is_truncated": False,
                    "step_reward": 0.0,
                    "reward": 0.0,
                    "messages": f'[{{"role":"user","content":"step-{step_id}"}}]',
                    "response": f'{{"action":"exploit-{step_id}"}}',
                    "search_text": text,
                    "agent_model": "sec-agent-v2",
                    "env_name": "linux-cve-bench",
                    "is_session_completed": True,
                    "is_trainable": True,
                    "tags": ["cve", "linux"],
                    "blob_manifest": [],
                    "role": "assistant",
                    "harness": "openhands",
                    "weight_version": 42,
                    "group_id": "grp-1",
                }
            )
            return row

        landing_df = pd.DataFrame(
            [
                _make_landing_row("traj-1", "job-sec-01#0", 1, "probing local suid binary"),
                _make_landing_row("traj-2", "job-sec-01#1", 2, "triggered cve-2026-8888 root shell"),
            ]
        )
        session.add("wt_landing", landing_df)

        # 4. Async sparse reward patch with insert_missing=False (must skip nonexistent traj-ghost)
        reward_patch = pd.DataFrame(
            {
                "job_id": ["job-sec-01", "job-sec-01", "job-ghost"],
                "id": ["traj-1", "traj-2", "traj-ghost"],
                "step_reward": [0.4, 1.0, 0.9],
                "reward": [1.0, 1.0, 0.9],
                "source_updated_at": [1700000005000, 1700000005001, 1700000005002],
            }
        )
        session.upsert("wt_landing", ["job_id", "id"], reward_patch, insert_missing=False)
        assert session.count_rows("wt_landing") == 2

        # 5. ETL incremental bucket discovery + cross-page scan + wt_serving delivery + watermark table
        wm_schema = pa.schema(
            [
                pa.field("id", pa.string(), nullable=False),
                pa.field("watermark_ms", pa.int64(), nullable=False),
            ]
        )
        session.create_table("wt_etl_watermark", wm_schema)
        session.upsert(
            "wt_etl_watermark",
            ["id"],
            pd.DataFrame({"id": ["wt_landing_to_serving"], "watermark_ms": [1700000000000]}),
        )
        wm = int(
            session.filter("wt_etl_watermark", "id = 'wt_landing_to_serving'", checkout_latest=True)
            .iloc[0]["watermark_ms"]
        )

        discovered_pages = []
        for bucket in session._get_table("wt_landing").list_partitions():
            offset = 0
            first = True
            while True:
                page = session.filter(
                    "wt_landing",
                    f"source_updated_at >= {wm}",
                    partitions=[bucket],
                    order_by="id",
                    limit=1,
                    offset=offset,
                    checkout_latest=first,
                )
                first = False
                if len(page) == 0:
                    break
                discovered_pages.append(page)
                offset += 1

        etl_batch = pd.concat(discovered_pages, ignore_index=True)
        assert len(etl_batch) == 2
        etl_batch["serving_updated_at"] = 1700000009000
        etl_batch["analysis"] = '{"verdict":"verified_exploit"}'
        session.upsert("wt_serving", ["job_id", "id"], etl_batch, insert_missing=True)

        # 6. Downstream serving filter (array_has_any + NGRAM LIKE + reserved column)
        served = session.filter(
            "wt_serving",
            "array_has_any(tags, ['cve']) AND search_text LIKE '%cve-2026-8888%' AND role = 'assistant'",
            checkout_latest=True,
        )
        assert len(served) == 1
        assert served.iloc[0]["id"] == "traj-2"
        assert pytest.approx(float(served.iloc[0]["step_reward"]), rel=1e-5) == 1.0
        assert served.iloc[0]["messages"] == '[{"role":"user","content":"step-2"}]'

        # 7. Populate session & category trajectory stats tables
        sess_metrics = pd.DataFrame(
            [
                {
                    "job_id": "job-sec-01",
                    "session_id": "sess-01",
                    "classification_status": "ok",
                    "dataset": "cve-bench",
                    "harness": "openhands",
                    "model": "sec-agent-v2",
                    "task_type": "exploit",
                    "level": "hard",
                    "total_tokens": 4096,
                    "total_tokens_status": "valid",
                    "total_tokens_reason": None,
                    "total_steps": 2,
                    "total_steps_status": "valid",
                    "total_steps_reason": None,
                    "tool_calls": 5,
                    "tool_calls_status": "valid",
                    "tool_calls_reason": None,
                    "updated_at_ms": 1700000010000,
                }
            ]
        )
        session.upsert("wt_session_trajectory_metrics", ["job_id", "session_id"], sess_metrics)

        cat_stats = pd.DataFrame(
            [
                {
                    "dataset": "cve-bench",
                    "harness": "openhands",
                    "model": "sec-agent-v2",
                    "task_type": "exploit",
                    "level": "hard",
                    "delivered_session_count": 1,
                    "total_tokens_mean": 4096.0,
                    "total_tokens_median": 4096.0,
                    "total_tokens_max": 4096,
                    "total_tokens_min": 4096,
                    "total_tokens_valid_session_count": 1,
                    "total_tokens_missing_session_count": 0,
                    "total_tokens_coverage": 1.0,
                    "total_steps_mean": 2.0,
                    "total_steps_median": 2.0,
                    "total_steps_max": 2,
                    "total_steps_min": 2,
                    "total_steps_valid_session_count": 1,
                    "total_steps_missing_session_count": 0,
                    "total_steps_coverage": 1.0,
                    "tool_calls_mean": 5.0,
                    "tool_calls_median": 5.0,
                    "tool_calls_max": 5,
                    "tool_calls_min": 5,
                    "tool_calls_valid_session_count": 1,
                    "tool_calls_missing_session_count": 0,
                    "tool_calls_coverage": 1.0,
                    "updated_at_ms": 1700000011000,
                }
            ]
        )
        session.upsert(
            "wt_category_trajectory_stats",
            ["dataset", "harness", "model", "task_type", "level"],
            cat_stats,
        )
        assert session.count_rows("wt_category_trajectory_stats") == 1

        # 8. Mark env finished, run index maintenance check, and export Parquet
        session.update(
            "wt_env_config",
            where="env_id = 'env-uuid-001'",
            values={"finished": True, "is_successed": True},
        )
        _run_create_tables_logic(session)
        serving_bucket = stable_hash("job-sec-01") % 128
        assert session.has_unindexed("wt_serving", partition=serving_bucket) is False

        pq_files = session.export_parquet(
            "wt_serving",
            str(tmp_path / "serving_out"),
            query="job_id = 'job-sec-01'",
            order_by="id",
            checkout_latest=True,
        )
        exported_tbl = pq.read_table(pq_files[0])
        assert exported_tbl.num_rows == 2
    finally:
        session._drop_database_for_test()
        session.shutdown()


@pytest.mark.doris_e2e
def test_e2e_64mb_single_column_json_payload_and_sparse_patch(doris_session):
    """Verify >50MB (64MB) single-column JSON payload write, Flight SQL read, and sparse patch."""
    schema = pa.schema(
        [
            pa.field("job_id", pa.string(), nullable=False),
            pa.field("id", pa.string(), nullable=False),
            pa.field("reward", pa.float32()),
            pa.field("messages", pa.large_string()),
        ]
    )
    doris_session.create_table(
        "wt_landing",
        schema,
        partition_column="job_id",
        partition_type="HASH",
        partitions=16,
    )

    payload_64mb = '{"blob":"' + ("A" * (64 * 1024 * 1024)) + '"}'
    doris_session.add(
        "wt_landing",
        pd.DataFrame(
            {
                "job_id": ["job-64m"],
                "id": ["big-1"],
                "reward": [0.1],
                "messages": [payload_64mb],
            }
        ),
    )

    # Sparse update must NOT require reading or re-uploading the 64MB messages column
    doris_session.upsert(
        "wt_landing",
        ["job_id", "id"],
        pd.DataFrame({"job_id": ["job-64m"], "id": ["big-1"], "reward": [0.99]}),
        insert_missing=False,
    )

    got = doris_session.filter("wt_landing", "job_id = 'job-64m' AND id = 'big-1'", checkout_latest=True)
    assert len(got) == 1
    assert pytest.approx(float(got.iloc[0]["reward"]), rel=1e-5) == 0.99
    assert len(got.iloc[0]["messages"]) == len(payload_64mb)
    assert got.iloc[0]["messages"][:16] == payload_64mb[:16]
    assert got.iloc[0]["messages"][-16:] == payload_64mb[-16:]
