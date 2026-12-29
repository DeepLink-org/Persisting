# Stage 1 Test Report: ScienceAgentBench / Pi

Date: 2026-09-04

Status: implementation and prefix-replay validation complete; a fresh model-mediated
audit/recovery run is blocked by the current execution environment.

## Implemented

- One durable Pi RPC session per source trajectory, with `agent_settled` as the only
  completion barrier and persisted session paths for resume.
- A loopback-only authenticated tool bridge exposing case, trace, hypothesis, replay,
  experiment, and finish operations. Built-in Pi coding tools are disabled.
- SQLite case/hypothesis/experiment/event state with atomic usage accounting and leased,
  idempotent replay jobs.
- Pi auditor turn/token/wall budgets are enforced during a live run: usage is atomically
  accounted at each `turn_end`, then the Supervisor aborts the active run and commits
  `budget_exhausted` when a limit is reached.
- Matched neutral control/treatment validation, 2-6 branch limit, replay/verifier/time
  budgets, bounded subprocess groups, and censored infrastructure outcomes.
- Science/Pi replay through the existing `run_sciencebench_replay.py`, using a single
  selected checkpointed boundary, strict prefix-divergence blocking, native Pi session
  truncation, continuation, and the existing ScienceAgentBench evaluator.
- Every Science experiment invocation gets its own private run directory and completion
  manifest. A non-zero retry cannot reuse an older `attempts.jsonl`.
- Continuation Pi events and final output are materialized as `replay_trajectory`;
  policy/refined/preference examples remain ineligible if a runner returns only an
  artifact reference without trainable trajectory content, or lacks a matched strict
  neutral-control failure.
- Server-side validation of final evidence IDs and causal strength. Gold/oracle fields
  are absent from the Audit Agent view.

## MVP Data

The pinned manifest builds 10 source trajectories:

- 3 strict recoverable failures: instances 5, 10, 19.
- 3 evaluated non-recovered failures: 13, 34, 56.
- 2 replay/infrastructure anomalies: 52, 78.
- 2 original passes: 3, 6.

Observed deterministic build SHA-256:

```text
2e9f5e2104939e72205296c75ab562243e1983ce074dc495c860ffda518e5b8e
```

Fresh ingest produced 10 cases and 0 normalization errors.

## Test Results

The consolidated bounded suite reported 10/10 passed. Stage 1 evidence includes:

- Pi RPC protocol fixture: PASS. It covers strict LF JSONL, a 300 KB record, U+2028,
  fast-settled race handling, `agent_end` not being terminal, durable entry cursors,
  and loading the real Pi 0.81.1 extension.
- Supervisor state fixture: PASS. It covers finish persistence, live token/turn budget
  interruption, session persistence, and conversion of pre-start transport failures from
  `running` to `error`.
- Store/service fixture: PASS. It covers concurrent atomic usage, replay caching,
  neutral controls, exact seed/trial matching, boundary visibility, immutable final
  state, and strict causal-label validation.
- Exporter fixture: PASS. It covers monitor/policy/preference outputs, prefix truncation,
  revision history, matched neutral-control quality gates, stable hashes, and secret/oracle
  redaction.
- Real Science prefix reconstruction: PASS for instance 5 at action 16. The existing
  runner restored the actual checkpointed workspace and truncated native Pi session;
  strict prefix fidelity was true. Artifacts from the latest run were written under
  `/tmp/trajectory_audit_stage1_suite`.
- The earlier loopback HTTP/Supervisor subprocess fixture passed before the execution
  sandbox began rejecting further loopback escalation. The current state machine is
  additionally covered by the in-process fixture above.

Reproduce the suite with:

```bash
timeout 1500s /mnt/shared-storage-user/liubangwei/envs/m3-agent/bin/python \
  my_paper1_online_error_blocking/trajectory_audit/run_fixture_suite.py \
  --output-json /tmp/trajectory_audit_test_suite.json
```

## Live Endpoint Result

The generated run-local Pi model config was loaded successfully and listed
`audit-kimi/kimi-k26-w4a8`. A bounded direct Pi prompt then failed all transport
retries with `Connection error` and zero model tokens because this execution sandbox
cannot connect to `10.140.158.149:8180`; an independent 5-second TCP probe timed out.
The real one-case CLI invocation reached the Supervisor but was rejected at loopback
socket bind with `PermissionError: [Errno 1] Operation not permitted`. The loopback
Supervisor/Pi fake-session fixture passes when socket execution is permitted.

Therefore this report does not claim a fresh end-to-end LLM-selected intervention or
fresh evaluator-backed recovery. The real checkpoint reconstruction is verified; model
continuation and evaluator recovery remain a deployment test once endpoint and loopback
access are permitted.
