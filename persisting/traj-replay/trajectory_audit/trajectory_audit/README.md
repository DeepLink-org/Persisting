# Active Trajectory Audit

Scientific interface v1: see [EXPERIMENT_PROTOCOL.md](EXPERIMENT_PROTOCOL.md) for the frozen definitions and evaluation plan, and [reports/scientific_interface_v1.md](reports/scientific_interface_v1.md) for implementation, validation, and compatibility notes.

The package layout and ownership boundaries are documented in
[`ARCHITECTURE.md`](ARCHITECTURE.md). The short version is:

```text
trajectory_audit/
  core/       contracts, SQLite state, audit tools, replay protocol
  ingestion/  JSONL normalization and optional read-only DB source
  replay/     Science/Pi, SWE-Gym mini-swe, and OpenHands adapters
  runtime/    Pi RPC, loopback HTTP bridge, and supervisor
  export/     redacted public JSONL/report exporters
  manifests/  versioned input/config examples
  reports/    stage verification reports
```

`config.py`, `sdk.py`, and `cli.py` form the stable public surface. The old flat
implementation module names are compatibility aliases for callers migrating to
the subpackages.

This package runs one persistent Pi audit-agent session per source trajectory. The
agent reads a normalized, oracle-hidden trace, maintains evidence-linked hypotheses,
submits matched sandbox replay experiments, waits for their verifier results, and
decides whether to intervene again or finish the audit.

SQLite is the authoritative resumable state. JSONL is the input and public export
surface. Raw source records and replay artifacts remain private run artifacts.

## Closed Loop

1. `ingest` detects Science/Pi, AgentCompass mini-swe-agent, OpenHands, or ACTF and
   normalizes it to `audit-trajectory/v1`.
2. The Python Supervisor starts one Pi RPC session with only six audit tools enabled.
3. Pi inspects bounded trace windows and persists versioned hypotheses.
4. `audit_run_replays` validates a replayable boundary and an exactly matched neutral
   control/treatment design, submits 2-6 isolated jobs, and blocks until results or
   the bounded wait deadline.
5. Pi can inspect the results and run another matched experiment within budget.
6. `audit_finish` validates all cited IDs and the causal strength of the final label.
7. `export` creates redacted audit, monitor, policy, preference, and recovery JSONL.

The MVP interventions are `neutral_continue`, `reconsider`, and `diagnostic_hint`.
Every control must use `neutral_continue`; control and treatment must share the same
boundary, seed, and trial index. A `confirmed_causal` label is rejected unless the
cited evidence contains a strict verifier-negative control and strict verifier-positive
treatment in one matched pair.

## Entry Point

```bash
PY=/mnt/shared-storage-user/liubangwei/envs/m3-agent/bin/python

$PY my_paper1_online_error_blocking/run_trajectory_audit.py --help
$PY my_paper1_online_error_blocking/run_trajectory_audit.py preflight --help
$PY my_paper1_online_error_blocking/run_trajectory_audit.py ingest --help
$PY my_paper1_online_error_blocking/run_trajectory_audit.py run --help
$PY my_paper1_online_error_blocking/run_trajectory_audit.py export --help
$PY my_paper1_online_error_blocking/run_trajectory_audit.py db-export --help
$PY my_paper1_online_error_blocking/run_trajectory_audit.py all --help
```

`all` performs ingest, audit/resume, and export. Re-running it against the same output
directory preserves completed cases, resumes their Pi session path when appropriate,
and reuses content-addressed replay experiments.

CLI commands emit one `trajectory-audit-progress/v1` JSON object per line to
`stderr` and flush each record immediately. The final command result remains the
only JSON object on `stdout`, so existing scripts can continue parsing it. Progress
covers ingest/export phases, case lifecycle, audit tool calls, replay batches, and
individual replay jobs. Pass `--no-progress` to disable it; the Python SDK is quiet
by default.

```json
{"audit_id":"aud_...","event":"replay_started","experiment_id":"exp_...","schema_version":"trajectory-audit-progress/v1"}
```

For an OpenAI-compatible auditor endpoint, pass `--auditor-base-url`; the CLI creates
a private run-local Pi model config. The API key is referenced by
`--auditor-api-key-env` and is never copied into run metadata.

## Public v1 configuration and SDK

The stable interface is `trajectory-audit/v1`. Use one YAML/JSON document for
the auditor model, replay model, replay environment, budgets, and storage. The
example at `trajectory_audit/manifests/trajectory_audit.v1.example.yaml` uses
the AgentCompass SWE-Gym backend; change `replay.backend` to `science_pi` for
ScienceAgentBench.

```bash
$PY my_paper1_online_error_blocking/run_trajectory_audit.py all \
  --input /path/to/trajectories.jsonl \
  --config trajectory_audit/manifests/trajectory_audit.v1.example.yaml
```

`storage.metadata_dir` is the private resumable run directory. The exported
public `refined_trajectories.jsonl` stream is also copied to
`storage.output_jsonl`. Credential values are resolved from explicit `*_env`
references or the AgentCompass RJob profile and never enter the config snapshot
or run metadata.

The same workflow is available in Python:

Copy a profile from `trajectory_audit/manifests/profiles/` (`swe.yaml`, `science.yaml`, or `cyber.yaml`) and replace its placeholders. One run uses one profile. For SWE-Gym, `trajectory-audit stack check` reports whether the local replay stack matches `third_party/UPSTREAM.lock.json`; `preflight` is still the gate for Pi and the selected backend. An agent that drives this command should follow `trajectory_audit/skill/SKILL.md`.

```python
from trajectory_audit import AuditAgent

agent = AuditAgent("trajectory_audit/manifests/profiles/swe.yaml")
result = agent.run_jsonl(
    "/path/to/trajectories.jsonl",
    output_path="/path/to/processed.jsonl",
)
```

Legacy stage-specific flags remain supported for compatibility. When both a
config file and a legacy flag are supplied, the explicit legacy flag wins.

## Stage 1: Science/Pi

```bash
$PY my_paper1_online_error_blocking/trajectory_audit/build_mvp_input.py \
  --output /tmp/science_pi_audit_mvp.jsonl --overwrite --summary

$PY my_paper1_online_error_blocking/run_trajectory_audit.py all \
  --input /tmp/science_pi_audit_mvp.jsonl \
  --output-dir /tmp/trajectory_audit_science \
  --auditor-provider audit-kimi \
  --auditor-model kimi-k26-w4a8 \
  --auditor-base-url http://10.140.158.149:8180/v1 \
  --replay-provider audit-kimi \
  --replay-model kimi-k26-w4a8 \
  --replay-base-url http://10.140.158.149:8180/v1
```

## Stage 2: SWE-Gym/mini-swe-agent

```bash
$PY my_paper1_online_error_blocking/trajectory_audit/build_mini_swe_mvp_input.py \
  --output my_paper1_online_error_blocking/trajectory_audit/data/mini_swe/mini_swe_audit_mvp.jsonl \
  --overwrite --summary
```

省略 `--output` 时，构建器也会默认写入上述项目内路径；生成文件位于
`trajectory_audit/data/mini_swe/`，不会依赖 `/tmp`。

```bash
$PY my_paper1_online_error_blocking/run_trajectory_audit.py preflight \
  --stage mini-swe --output-dir /tmp/trajectory_audit_mini \
  --auditor-provider audit-kimi --auditor-model kimi-k26-w4a8 \
  --auditor-base-url http://10.140.158.149:8180/v1
```

The configured AgentCompass root defaults to the owned
`third_party/AgentCompass` snapshot shipped beside this package. A separately
installed replay stack can be selected with `--agentcompass-root`, an absolute
`replay.environment.agentcompass_root` value, or
`TRAJECTORY_AUDIT_AGENTCOMPASS_ROOT`. The adapter calls AgentCompass's
`tools/run_swe_gym_rjob_replays.sh`; the launcher then uses its OpenSandbox SDK
provider and SandboxReplay harness integration.

The caller does not need to export `OPEN_SANDBOX_DOMAIN` or
`OPEN_SANDBOX_API_KEY`. When those values are absent, the adapter reads the newest
non-empty endpoint under
`sandbox/RjobOpensandbox/.rjob-server/**/endpoint` and reads `[server].api_key`
from `sandbox/RjobOpensandbox/config/swe-gym.private.toml`. The values are injected
only into the launcher child process and are never written to manifests or public
metadata. Explicit environment values, when present, still take precedence.

The complete owned environment, runtime, private RJob profile, storage
attestation, and service startup procedure is in
[`../docs/replay_stack_setup.md`](../docs/replay_stack_setup.md).

The client bootstrap also installs the owned SWE-Bench fork and its evaluator
dependencies into `third_party/AgentCompass/.venv`. The mini-SWE preflight imports
the official grading and test-spec modules from that fork. A missing evaluator
dependency therefore makes the stage not ready before an RJob is submitted.

mini-swe-agent represents a successful terminal submission with a synthetic
`action was not executed` tool observation followed by an `exit` message whose
status is `Submitted` and whose submission contains the patch. The normalizer marks
that observation as `terminal_submission_placeholder`; it must not be treated as an
environment failure on its own. A replay whose fresh evaluator cannot produce a
valid result is stored as `censored`, with `verification.is_correct=null` and the
evaluator error retained.

## Stage 3: CyberGym/OpenHands

CyberGym input is materialized only from an explicit database contract. No directory
search or schema enumeration is performed.

```bash
$PY my_paper1_online_error_blocking/run_trajectory_audit.py db-export \
  --config /path/to/cybergym_db_source.json \
  --output /tmp/cybergym_audit_input.jsonl

$PY my_paper1_online_error_blocking/run_trajectory_audit.py preflight \
  --stage openhands --output-dir /tmp/trajectory_audit_cyber \
  --db-config /path/to/cybergym_db_source.json \
  --openhands-runner-arg /path/to/runner \
  --openhands-runner-arg '{request}' \
  --auditor-provider audit-kimi --auditor-model kimi-k26-w4a8 \
  --auditor-base-url http://10.140.158.149:8180/v1
```

Start from `manifests/cybergym_db_source.example.json`. The DB URL is supplied only
through its configured environment-variable name. The OpenHands runner must emit one
`active-audit.sandbox-replay-result/v1` JSON object; a raw SandboxReplay result without
a benchmark verifier remains unverified and cannot create a recovery label.

## Outputs

Each output directory contains:

- `audit_state.sqlite`: authoritative cases, hypothesis revisions, replay jobs, events,
  usage, and final reports.
- `pi_sessions/`: one resumable Pi JSONL session per trajectory.
- `artifacts/<harness>/<experiment_id>/`: private replay requests, logs, and results.
- `errors.jsonl`: private, stable, redacted ingest/runtime error history.
- `exports/audits.jsonl`, `audit_reports.jsonl`, `hypotheses.jsonl`,
  `experiments.jsonl`, and `audit_events.jsonl`.
- `exports/monitor_examples.jsonl`: full normalized trace plus validated attribution.
- `exports/policy_examples.jsonl`: prefix-only policy training examples.
- `exports/preference_pairs.jsonl`: strict matched control-failure/treatment-success pairs.
- `exports/refined_trajectories.jsonl`: verifier-positive strict treatment trajectories;
  only matched strict neutral-control failures are training-eligible.
- `exports/run_meta.json` and `export_report.md`: hashes, provenance, counts, and quality gates.

SQLite, sessions, and replay artifacts use private permissions. Public exports pass a
second recursive secret/oracle redaction layer and receive stable content IDs.

## Results dashboard

Run the read-only results website from the repository root:

```bash
python -m my_paper1_online_error_blocking.trajectory_audit.dashboard --port 8765
```

Open <http://127.0.0.1:8765>. The dashboard discovers audit runs in `outputs/`,
opens the newest run, and separates original success, replay verifier outcomes,
and causal recovery. It includes original/replay step viewers, matched experiment
evidence, hypotheses, verifier logs, and audit events. See
[`dashboard/README.md`](dashboard/README.md) for remote access, custom run paths,
offline HTML export, and metric definitions.

## Tests

```bash
$PY my_paper1_online_error_blocking/trajectory_audit/run_fixture_suite.py \
  --output-json /tmp/trajectory_audit_test_suite.json
```

Every child test has an independent hard timeout. Deployment limitations are reported
separately by `preflight`; they are not converted into failed interventions.
