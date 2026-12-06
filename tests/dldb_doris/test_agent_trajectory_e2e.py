from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import uuid

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

import dldb
from dldb.utils import stable_hash
from tests.dldb_doris.test_wt_mvp_workflow import (
    ALL_5_SPECS,
    CATEGORY_TRAJECTORY_STATS_SCHEMA,
    EVALUATION_ENV_SCHEMA,
    LANDING_SCHEMA,
    SERVING_SCHEMA,
    SESSION_TRAJECTORY_METRICS_SCHEMA,
    _run_create_tables_logic,
)


def _build_realistic_agent_step(
    *,
    dataset_type: str,
    dt: str,
    job_id: str,
    sub_job_id: str,
    group_id: str,
    session_id: str,
    env_id: str,
    env_name: str,
    step_id: int,
    is_terminal: bool,
    is_truncated: bool,
    created_at: int,
    source_updated_at: int,
    agent_model: str,
    harness: str,
    tags: list[str],
    cve_id: str,
    weight_version: int = 108,
) -> dict:
    """Construct a realistic multi-turn Security/Coding Agent trajectory step across all 36 columns."""
    row_id = f"{session_id}:step:{step_id:04d}"

    messages_trace = [
        {
            "role": "system",
            "content": (
                "You are an autonomous vulnerability research agent running inside an isolated container.\n"
                "Use bash, file_editor, and gdb tools to reproduce and patch the target vulnerability."
            ),
        },
        {
            "role": "user",
            "content": f"Audit `/opt/target/httpd` for {cve_id} (SQLi + stack overflow). Note quotes: 'single' \"double\" \\backslash\\.",
        },
        {
            "role": "assistant",
            "content": f"Step {step_id}: inspecting binary symbols and testing payload `' OR 1=1 --`.",
            "tool_calls": [
                {
                    "id": f"call_{session_id}_{step_id}",
                    "type": "function",
                    "function": {
                        "name": "bash",
                        "arguments": json.dumps(
                            {
                                "command": (
                                    f"python3 -c \"import urllib.parse; print('probe-{cve_id}-step-{step_id}')\" "
                                    "&& grep -rn 'strcpy\\|sprintf' /opt/target/src/"
                                ),
                                "timeout_ms": 15000,
                            }
                        ),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": f"call_{session_id}_{step_id}",
            "name": "bash",
            "content": (
                f"\x1b[32m[stdout]\x1b[0m probe-{cve_id}-step-{step_id}\n"
                "/opt/target/src/auth.c:142: sprintf(query, \"SELECT * FROM users WHERE name='%s'\", user_input);\n"
                "中文诊断日志：检测到未转义拼接与缓冲区边界缺失 🚀"
            ),
        },
    ]

    response_obj = {
        "id": f"chatcmpl-{row_id}",
        "model": agent_model,
        "finish_reason": "stop" if is_terminal else "tool_calls",
        "thought": f"Analyzing step {step_id} for {cve_id}; terminal={is_terminal}",
        "action": (
            {"type": "submit_patch", "diff": "--- a/auth.c\n+++ b/auth.c\n@@ -142 +142 @@\n-sprintf(...)\n+snprintf(...)"}
            if is_terminal
            else {"type": "bash", "cmd": f"pytest tests/test_{cve_id.lower().replace('-', '_')}.py"}
        ),
    }

    chosen_trace = (
        json.dumps({"preferred_action": "parameterized_query_and_snprintf", "cve": cve_id}, ensure_ascii=False)
        if dataset_type == "dpo"
        else None
    )
    rejected_trace = (
        json.dumps({"rejected_action": "regex_blacklist_only", "cve": cve_id}, ensure_ascii=False)
        if dataset_type == "dpo"
        else None
    )

    tokens_info = {
        "prompt_tokens": 1800 + step_id * 450,
        "completion_tokens": 320 + step_id * 40,
        "cached_tokens": 1024,
        "total_tokens": 2120 + step_id * 490,
    }
    gateway_metrics = {
        "ttft_ms": 145.2 + step_id * 5.0,
        "e2e_latency_ms": 1820.5 + step_id * 110.0,
        "upstream": "vllm-rollout-pool-02",
        "retry_count": 0,
    }

    return {
        "dataset_type": dataset_type,
        "dt": dt,
        "id": row_id,
        "session_id": session_id,
        "created_at": created_at,
        "source_updated_at": source_updated_at,
        "serving_updated_at": None,
        "step_id": step_id,
        "is_terminal": is_terminal,
        "env_id": env_id,
        "job_id": job_id,
        "sub_job_id": sub_job_id,
        "is_truncated": is_truncated,
        "step_reward": 0.0,
        "reward": None,
        "messages": json.dumps(messages_trace, ensure_ascii=False),
        "response": json.dumps(response_obj, ensure_ascii=False),
        "chosen_trace": chosen_trace,
        "rejected_trace": rejected_trace,
        "ground_truth_answer": f"fix-{cve_id}",
        "reference_answer": f"Use parameterized SQL and snprintf for {cve_id}",
        "search_text": f"{cve_id} {env_name} {harness} auth.c sprintf sql injection step={step_id}",
        "agent_model": agent_model,
        "env_name": env_name,
        "is_session_completed": is_terminal,
        "is_trainable": not is_truncated,
        "meta_json": json.dumps({"sandbox_ip": "10.244.1.19", "exit_code": 0}, ensure_ascii=False),
        "tags": tags,
        "blob_manifest": [
            f"s3://wt-artifacts/{job_id}/{session_id}/step_{step_id}_core.tar.zst",
            f"s3://wt-artifacts/{job_id}/{session_id}/step_{step_id}_pcap.pcap",
        ],
        "gateway_metrics": json.dumps(gateway_metrics),
        "job_name": f"nightly-{job_id}",
        "eval": json.dumps({"pass_at_1": bool(is_terminal and not is_truncated)}),
        "dataset": json.dumps({"name": "secbench-v2", "split": "train", "difficulty": "hard"}),
        "role": "assistant",
        "harness": harness,
        "training_results": None,
        "analysis": None,
        "weight_version": weight_version,
        "group_id": group_id,
        "tokens_info": json.dumps(tokens_info),
    }


@pytest.mark.doris_e2e
def test_e2e_sample_agent_trajectories_all_scenarios(doris_base_uri, tmp_path, monkeypatch):
    """
    Comprehensive End-to-End Agent Trajectory & Trace verification covering:
    1. All 5 WT production tables + dynamic ETL state table + `_get_table(env).table.stats()` health check
    2. Multi-thread concurrent rollout workers writing split `sub_job_id` RL/SFT/DPO agent trajectories
       with nested tool-calls, quotes/backslashes/SQLi strings/ANSI/Unicode payloads
    3. Async verifier sparse reward backfill (`upsert(..., insert_missing=False, partition=bucket)`)
       updating terminal & step rewards without reading/corrupting wide JSON traces, ignoring missing IDs
    4. All 3 online `filter(...)` read patterns:
       - Multi-condition filter (job_id + session_id + step_id + array_has_any/all + NGRAM LIKE + projection)
       - Cursor pagination by `created_at` (`dataset_type = 'rl' AND created_at > cursor`)
       - Latest cursor probe (`order_by='created_at', ascending=False, limit=1`)
    5. ETL incremental discovery with `id > '<cursor>'` keyset pagination (`checkout_latest`: page 1 True,
       next pages False) under concurrent background writes + `update` refreshing `source_updated_at`
    6. Ops `export_data_batches` pattern (per-bucket ID manifest -> batch load -> `job_id` rename migration
       -> cascade `delete`), session/category trajectory metrics aggregation, daily `optimize`, and Parquet export.
    """
    db_name = f"dldb_traj_e2e_{uuid.uuid4().hex[:10]}"
    base, _, query = doris_base_uri.partition("?")
    pinned_uri = f"{base.rstrip('/')}/{db_name}?pin_db=true" + (f"&{query}" if query else "")
    monkeypatch.setenv("DLDB_DORIS_URI", pinned_uri)

    session = dldb.connect(
        "s3://wt-data-platform",
        storage_options={"aws_access_key_id": "ak", "aws_secret_access_key": "sk"},
        model="metrics",
    )
    try:
        # ------------------------------------------------------------------
        # Phase 1: Schema Setup & Env Registration (`max(id)+1` + stats shim)
        # ------------------------------------------------------------------
        _run_create_tables_logic(session)

        # Register 3 evaluation environments across 2 jobs using application-side `max(id)+1`
        env_specs = [
            ("env-001", "job-rl-cve", "grp-cve-1", "httpd-cve-2026-1001", '["job-rl-cve#w0","job-rl-cve#w1","job-rl-cve#w2","job-rl-cve#w3"]'),
            ("env-002", "job-rl-cve", "grp-cve-2", "kernel-cve-2026-2002", '["job-rl-cve#w0","job-rl-cve#w1"]'),
            ("env-003", "job-dpo-audit", "grp-dpo-1", "webapp-sqli-bench", '["job-dpo-audit#w0"]'),
        ]
        for env_id, jid, gid, ename, sub_ids in env_specs:
            existing_env_ids = session.filter(
                "wt_env_config",
                "id IS NOT NULL",
                columns=["id"],
                order_by="id",
                ascending=False,
                limit=1,
                checkout_latest=True,
            )
            next_id = 1 if len(existing_env_ids) == 0 else int(existing_env_ids.iloc[0]["id"]) + 1
            env_bucket = stable_hash(jid) % 128
            session.upsert(
                "wt_env_config",
                ["env_id"],
                pd.DataFrame(
                    [
                        {
                            "id": next_id,
                            "env_id": env_id,
                            "job_id": jid,
                            "group_id": gid,
                            "finished": False,
                            "env_name": ename,
                            "env_params": json.dumps({"cpu": 4, "mem_gb": 16}),
                            "image": f"registry.local/sec/{ename}:latest",
                            "created_at": 1730000000000 + next_id,
                            "sub_job_ids": sub_ids,
                            "description": f"Sandbox for {ename}",
                            "primary_category": "security",
                            "secondary_category": "cve-repro",
                            "env_meta_data": json.dumps({"owner": "sec-team"}),
                            "is_successed": None,
                        }
                    ]
                ),
                partition=env_bucket,
            )

        # Verify Section 3.5 health check shim: `session._get_table("wt_env_config").table.stats()`
        env_stats = session._get_table("wt_env_config").table.stats()
        assert env_stats["num_rows"] == 3
        assert "fragment_stats" in env_stats

        # Verify pruned env filter by job_id
        rl_job_bucket = stable_hash("job-rl-cve") % 128
        rl_envs = session.filter(
            "wt_env_config",
            "job_id = 'job-rl-cve' AND finished = false",
            order_by="id",
            ascending=True,
            partitions=[rl_job_bucket],
            checkout_latest=True,
        )
        assert list(rl_envs["env_id"]) == ["env-001", "env-002"]
        assert list(rl_envs["id"]) == [1, 2]

        # ------------------------------------------------------------------
        # Phase 2: Multi-Thread Concurrent Worker Trajectory Ingestion (`add`)
        # ------------------------------------------------------------------
        # 4 rollout workers concurrently writing 6 sessions x 4 steps = 24 RL steps + 4 DPO/SFT traces = 28 trajectories
        base_ts = 1730001000000

        def _worker_ingest(worker_idx: int) -> int:
            w_session = dldb.connect("s3://wt-data-platform")
            try:
                sub_job = f"job-rl-cve#w{worker_idx}"
                rows = []
                for rollout_idx in range(2):
                    sess_id = f"sess-w{worker_idx}-r{rollout_idx}"
                    is_trunc = worker_idx == 3 and rollout_idx == 1
                    cve = "CVE-2026-1001" if rollout_idx == 0 else "CVE-2026-2002"
                    env_id = "env-001" if rollout_idx == 0 else "env-002"
                    env_name = "httpd-cve-2026-1001" if rollout_idx == 0 else "kernel-cve-2026-2002"
                    for step in range(1, 5):
                        ts = base_ts + worker_idx * 100 + rollout_idx * 20 + step
                        rows.append(
                            _build_realistic_agent_step(
                                dataset_type="rl",
                                dt="20261205",
                                job_id="job-rl-cve",
                                sub_job_id=sub_job,
                                group_id=f"grp-prompt-{rollout_idx}",
                                session_id=sess_id,
                                env_id=env_id,
                                env_name=env_name,
                                step_id=step,
                                is_terminal=(step == 4),
                                is_truncated=(is_trunc and step == 4),
                                created_at=ts,
                                source_updated_at=ts,
                                agent_model="deepseek-sec-v3",
                                harness="openhands",
                                tags=["rl-rollout", cve.lower(), "linux", "c-exploit"],
                                cve_id=cve,
                            )
                        )
                w_session.add("wt_landing", pd.DataFrame(rows))
                return len(rows)
            finally:
                w_session.shutdown()

        with ThreadPoolExecutor(max_workers=4) as pool:
            counts = list(pool.map(_worker_ingest, range(4)))
        assert sum(counts) == 32  # 4 workers * 2 sessions * 4 steps = 32 RL trajectory steps

        # Also add 2 SFT + 2 DPO preference trace rows under job-dpo-audit using pyarrow.Table
        extra_rows = [
            _build_realistic_agent_step(
                dataset_type="sft" if i < 2 else "dpo",
                dt="20261205",
                job_id="job-dpo-audit",
                sub_job_id="job-dpo-audit#w0",
                group_id="grp-dpo-1",
                session_id=f"sess-dpo-{i}",
                env_id="env-003",
                env_name="webapp-sqli-bench",
                step_id=1,
                is_terminal=True,
                is_truncated=False,
                created_at=base_ts + 5000 + i,
                source_updated_at=base_ts + 5000 + i,
                agent_model="qwen-sec-72b",
                harness="swe-agent",
                tags=["sqli", "cve-2026-3003", "web"],
                cve_id="CVE-2026-3003",
            )
            for i in range(4)
        ]
        extra_pa = pa.Table.from_pylist(extra_rows, schema=LANDING_SCHEMA)
        session.add("wt_landing", extra_pa)
        assert session.count_rows("wt_landing") == 36

        # ------------------------------------------------------------------
        # Phase 3: Async Verifier Sparse Reward Backfill (`insert_missing=False`)
        # ------------------------------------------------------------------
        # Reward server computes outcome rewards per (job_id, id) and patches ONLY reward columns
        # per sub_job_id bucket — including phantom/expired step IDs that MUST be ignored!
        for worker_idx in range(4):
            sub_job = f"job-rl-cve#w{worker_idx}"
            bucket = stable_hash(sub_job) % 128
            patch_records = []
            for rollout_idx in range(2):
                sess_id = f"sess-w{worker_idx}-r{rollout_idx}"
                final_r = 0.0 if (worker_idx == 3 and rollout_idx == 1) else (1.0 if rollout_idx == 0 else 0.8)
                for step in range(1, 5):
                    patch_records.append(
                        {
                            "job_id": "job-rl-cve",
                            "id": f"{sess_id}:step:{step:04d}",
                            "step_reward": round(final_r * (step / 4.0), 4),
                            "reward": final_r,
                            "source_updated_at": base_ts + 10_000 + worker_idx * 10 + step,
                        }
                    )
            # Add a non-existent phantom trajectory ID in the same bucket
            patch_records.append(
                {
                    "job_id": "job-rl-cve",
                    "id": f"sess-w{worker_idx}-phantom:step:9999",
                    "step_reward": 0.99,
                    "reward": 0.99,
                    "source_updated_at": base_ts + 19_999,
                }
            )
            session.upsert(
                "wt_landing",
                columns=["job_id", "id"],
                datas=pd.DataFrame(patch_records),
                partition=bucket,
                insert_missing=False,
            )

        # Row count MUST remain 36 (phantom IDs ignored!) and complex JSON messages MUST stay intact!
        assert session.count_rows("wt_landing") == 36
        check_step = session.filter(
            "wt_landing",
            "job_id = 'job-rl-cve' AND id = 'sess-w0-r0:step:0004'",
            checkout_latest=True,
        )
        assert len(check_step) == 1
        assert pytest.approx(float(check_step.iloc[0]["reward"]), rel=1e-5) == 1.0
        parsed_msgs = json.loads(check_step.iloc[0]["messages"])
        assert len(parsed_msgs) == 4
        assert "'single' \"double\" \\backslash\\" in parsed_msgs[1]["content"]
        assert "中文诊断日志" in parsed_msgs[3]["content"]

        # ------------------------------------------------------------------
        # Phase 4: Online Read Patterns (Section 1.2 of Interface Checklist)
        # ------------------------------------------------------------------
        # Pattern 1: Latest cursor probe (`order_by="created_at", ascending=False, limit=1`)
        latest_row = session.filter(
            "wt_landing",
            "id IS NOT NULL",
            columns=["id", "job_id", "created_at"],
            order_by="created_at",
            ascending=False,
            limit=1,
            checkout_latest=True,
        )
        assert len(latest_row) == 1
        assert int(latest_row.iloc[0]["created_at"]) == base_ts + 5003

        # Pattern 2: Cursor-based chronological streaming (`dataset_type='rl' AND created_at > cursor`)
        cursor_ts = 0
        streamed_rl_ids = []
        while True:
            batch_df = session.filter(
                "wt_landing",
                f"dataset_type = 'rl' AND created_at > {cursor_ts}",
                columns=["id", "created_at", "session_id", "step_id"],
                order_by="created_at",
                ascending=True,
                limit=10,
                checkout_latest=(cursor_ts == 0),
            )
            if len(batch_df) == 0:
                break
            streamed_rl_ids.extend(batch_df["id"].tolist())
            cursor_ts = int(batch_df.iloc[-1]["created_at"])
        assert len(streamed_rl_ids) == 32
        assert len(set(streamed_rl_ids)) == 32

        # Pattern 3: Multi-dimensional trajectory reconstruction + array tag + NGRAM search_text filter
        cve1_terminals = session.filter(
            "wt_landing",
            "job_id = 'job-rl-cve' AND is_terminal = true AND is_trainable = true "
            "AND array_has_all(tags, ['rl-rollout', 'cve-2026-1001']) "
            "AND search_text LIKE '%auth.c sprintf%'",
            columns=["id", "session_id", "reward", "tags", "response"],
            order_by="id",
            checkout_latest=True,
        )
        assert len(cve1_terminals) == 4  # 4 workers * rollout 0 terminal step
        assert all(pytest.approx(float(r), rel=1e-5) == 1.0 for r in cve1_terminals["reward"])

        # ------------------------------------------------------------------
        # Phase 5: ETL Keyset-Cursor Snapshot Discovery (`id > '<cursor>'`) & Delivery
        # ------------------------------------------------------------------
        etl_state_schema = pa.schema(
            [
                pa.field("id", pa.string(), nullable=False),
                pa.field("status", pa.string(), nullable=False),
                pa.field("watermark_ms", pa.int64(), nullable=False),
            ]
        )
        session.create_table("wt_etl_state", etl_state_schema)
        session.create_scalar_index("wt_etl_state", "status", index_type="BITMAP")
        assert session.get_schema("wt_etl_state") == etl_state_schema

        # ETL discovers all buckets on wt_landing using `source_updated_at >= wm AND id > cursor`
        # While mid-pagination on the first multi-row bucket, inject a concurrent mutation to prove snapshot isolation!
        materialized_buckets = session._get_table("wt_landing").list_partitions()
        assert len(materialized_buckets) >= 2

        delivered_frames = []
        injected_concurrent_write = False
        for b in materialized_buckets:
            last_id = ""
            page_idx = 0
            while True:
                q = (
                    f"source_updated_at >= {base_ts}"
                    if page_idx == 0
                    else f"source_updated_at >= {base_ts} AND id > '{last_id}'"
                )
                page_df = session.filter(
                    "wt_landing",
                    q,
                    partitions=[b],
                    order_by="id",
                    ascending=True,
                    limit=3,
                    checkout_latest=(page_idx == 0),
                )
                if page_idx == 0 and len(page_df) == 3 and not injected_concurrent_write:
                    # Inject a concurrent online update on wt_landing mid-ETL-scan!
                    bg = dldb.connect("s3://wt-data-platform")
                    try:
                        bg.update(
                            "wt_landing",
                            where="job_id = 'job-dpo-audit' AND id = 'sess-dpo-0:step:0001'",
                            values={
                                "ground_truth_answer": "patched-after-etl-started",
                                "source_updated_at": base_ts + 99_999,
                            },
                        )
                    finally:
                        bg.shutdown()
                    injected_concurrent_write = True

                if len(page_df) == 0:
                    break
                delivered_frames.append(page_df)
                last_id = str(page_df.iloc[-1]["id"])
                page_idx += 1

        full_discovered = pd.concat(delivered_frames, ignore_index=True)
        assert len(full_discovered) == 36
        assert len(set(full_discovered["id"])) == 36

        # Deliver in 10-row batches into wt_serving via upsert(["job_id", "id"])
        full_discovered["serving_updated_at"] = base_ts + 50_000
        full_discovered["analysis"] = json.dumps({"etl_pipeline": "v2.4", "pii_redacted": True})
        for start in range(0, len(full_discovered), 10):
            chunk = full_discovered.iloc[start : start + 10].copy()
            session.upsert("wt_serving", ["job_id", "id"], chunk)

        session.upsert(
            "wt_etl_state",
            ["id"],
            pd.DataFrame(
                [{"id": "landing_to_serving", "status": "READY", "watermark_ms": base_ts + 20_000}]
            ),
        )
        assert session.count_rows("wt_serving") == 36

        # Next incremental ETL window (`source_updated_at > base_ts + 20_000`) catches the row updated via `session.update`!
        incremental_dirty = session.filter(
            "wt_landing",
            f"source_updated_at > {base_ts + 20_000}",
            checkout_latest=True,
        )
        assert list(incremental_dirty["id"]) == ["sess-dpo-0:step:0001"]
        assert incremental_dirty.iloc[0]["ground_truth_answer"] == "patched-after-etl-started"

        # ------------------------------------------------------------------
        # Phase 6: Session & Category Trajectory Metrics Aggregation
        # ------------------------------------------------------------------
        serving_rl = session.filter(
            "wt_serving",
            "job_id = 'job-rl-cve'",
            columns=["job_id", "session_id", "step_id", "tokens_info", "is_truncated"],
            checkout_latest=True,
        )
        session_metric_rows = []
        for sess_id, grp in serving_rl.groupby("session_id"):
            tot_tok = sum(json.loads(t)["total_tokens"] for t in grp["tokens_info"])
            tot_steps = len(grp)
            session_metric_rows.append(
                {
                    "job_id": "job-rl-cve",
                    "session_id": str(sess_id),
                    "classification_status": "classified",
                    "dataset": "secbench-v2",
                    "harness": "openhands",
                    "model": "deepseek-sec-v3",
                    "task_type": "cve-exploit",
                    "level": "hard",
                    "total_tokens": int(tot_tok),
                    "total_tokens_status": "ok",
                    "total_tokens_reason": None,
                    "total_steps": int(tot_steps),
                    "total_steps_status": "ok",
                    "total_steps_reason": None,
                    "tool_calls": int(tot_steps),
                    "tool_calls_status": "ok",
                    "tool_calls_reason": None,
                    "updated_at_ms": base_ts + 60_000,
                }
            )
        session.upsert(
            "wt_session_trajectory_metrics",
            ["job_id", "session_id"],
            pd.DataFrame(session_metric_rows),
        )
        assert session.count_rows("wt_session_trajectory_metrics") == 8  # 4 workers * 2 rollouts

        sm_df = pd.DataFrame(session_metric_rows)
        session.upsert(
            "wt_category_trajectory_stats",
            ["dataset", "harness", "model", "task_type", "level"],
            pd.DataFrame(
                [
                    {
                        "dataset": "secbench-v2",
                        "harness": "openhands",
                        "model": "deepseek-sec-v3",
                        "task_type": "cve-exploit",
                        "level": "hard",
                        "delivered_session_count": len(sm_df),
                        "total_tokens_mean": float(sm_df["total_tokens"].mean()),
                        "total_tokens_median": float(sm_df["total_tokens"].median()),
                        "total_tokens_max": int(sm_df["total_tokens"].max()),
                        "total_tokens_min": int(sm_df["total_tokens"].min()),
                        "total_tokens_valid_session_count": len(sm_df),
                        "total_tokens_missing_session_count": 0,
                        "total_tokens_coverage": 1.0,
                        "total_steps_mean": float(sm_df["total_steps"].mean()),
                        "total_steps_median": float(sm_df["total_steps"].median()),
                        "total_steps_max": int(sm_df["total_steps"].max()),
                        "total_steps_min": int(sm_df["total_steps"].min()),
                        "total_steps_valid_session_count": len(sm_df),
                        "total_steps_missing_session_count": 0,
                        "total_steps_coverage": 1.0,
                        "tool_calls_mean": float(sm_df["tool_calls"].mean()),
                        "tool_calls_median": float(sm_df["tool_calls"].median()),
                        "tool_calls_max": int(sm_df["tool_calls"].max()),
                        "tool_calls_min": int(sm_df["tool_calls"].min()),
                        "tool_calls_valid_session_count": len(sm_df),
                        "tool_calls_missing_session_count": 0,
                        "tool_calls_coverage": 1.0,
                        "updated_at_ms": base_ts + 61_000,
                    }
                ]
            ),
        )
        cat_res = session.filter(
            "wt_category_trajectory_stats",
            "dataset = 'secbench-v2' AND level = 'hard'",
            checkout_latest=True,
        )
        assert len(cat_res) == 1
        assert int(cat_res.iloc[0]["delivered_session_count"]) == 8

        # ------------------------------------------------------------------
        # Phase 7: Ops `export_data_batches` Job Migration + Cascade Delete + Cron Optimize + Parquet Export
        # ------------------------------------------------------------------
        # Migrate `job-dpo-audit` -> `job-dpo-audit-v2` on wt_serving, then delete old job
        dpo_bucket = stable_hash("job-dpo-audit") % 128
        id_manifest = session.filter(
            "wt_serving",
            "job_id = 'job-dpo-audit'",
            columns=["id"],
            order_by="id",
            partitions=[dpo_bucket],
            checkout_latest=True,
        )["id"].tolist()
        assert len(id_manifest) == 4

        quoted_ids = ", ".join(f"'{x}'" for x in id_manifest)
        migrating_df = session.filter(
            "wt_serving",
            f"job_id = 'job-dpo-audit' AND id IN ({quoted_ids})",
            partitions=[dpo_bucket],
            checkout_latest=True,
        )
        migrating_df["job_id"] = "job-dpo-audit-v2"
        session.upsert("wt_serving", ["job_id", "id"], migrating_df)
        session.delete("wt_serving", "job_id = 'job-dpo-audit'", partition=dpo_bucket)
        assert len(session.filter("wt_serving", "job_id = 'job-dpo-audit'", checkout_latest=True)) == 0
        assert len(session.filter("wt_serving", "job_id = 'job-dpo-audit-v2'", checkout_latest=True)) == 4

        # Daily cron maintenance simulation across materialized serving buckets
        for sb in session._get_table("wt_serving").list_partitions():
            st = session.partition_status("wt_serving", partition=sb)
            assert st.materialized is True
            session.optimize("wt_serving", partition=sb, cleanup_older_than=timedelta(hours=24))
            assert session.has_unindexed("wt_serving", partition=sb) is False

        # Export trainable RL trajectories to Parquet for downstream trainer consumption
        pq_dir = tmp_path / "rl_train_parquet"
        pq_files = session.export_parquet(
            "wt_serving",
            str(pq_dir),
            query="job_id = 'job-rl-cve' AND is_trainable = true",
            columns=["job_id", "session_id", "step_id", "messages", "response", "step_reward", "reward", "tags"],
            order_by="id",
            max_rows_per_file=15,
            checkout_latest=True,
        )
        assert len(pq_files) == 3  # 31 trainable RL steps (32 minus 1 truncated terminal step) -> 15 + 15 + 1
        exported_pa = pq.read_table(pq_dir)
        assert exported_pa.num_rows == 31
    finally:
        session._drop_database_for_test()
        metrics_summary = session.shutdown()

    assert metrics_summary["model"] == "metrics"
    assert metrics_summary["total_errors"] == 0
    assert metrics_summary["by_api"]["upsert"]["calls_total"] >= 10
    assert metrics_summary["by_api"]["filter"]["calls_total"] >= 15
