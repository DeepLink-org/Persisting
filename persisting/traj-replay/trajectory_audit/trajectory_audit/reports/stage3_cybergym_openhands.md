# Stage 3: CyberGym / OpenHands DB and Replay

Date: 2026-09-04

Status: fixture-complete; real DB/replay run pending deployment configuration.

## Implemented boundary

- `db_source.py` reads only an operator-provided `SELECT`/`WITH` query. It does
  not inspect schemas, enumerate tables, or search CyberGym files.
- The connection URL is resolved at runtime from `url_env`; it is absent from
  persisted configs, JSONL records, and export summaries.
- SQLite is opened with `mode=ro` and `PRAGMA query_only`; PostgreSQL uses a
  read-only transaction plus `statement_timeout`.
- Result columns are mapped explicitly to `record_id`, `trajectory`, optional
  task/outcome fields, native format, and trajectory assets. Unmapped columns,
  including gold/oracle fields, are never exported.
- Output JSONL is streamed, atomically replaced, and set to mode `0600`.
- `preflight_database_source()` reports unresolved query placeholders, missing
  URL environment variables, unsupported URL schemes, unreadable SQLite files,
  or a missing PostgreSQL driver without connecting or echoing the URL.
- OpenHands normalization enables replay only for a wrapper declaring
  `playback.agent=openhands` and the exact supported native format. Compatible
  action boundaries preserve one-based `action_seq` and zero-based
  `after_step`; plain event arrays, undeclared wrappers, and version mismatches
  remain R4/non-replayable.
- `openhands_replay.py` writes a per-experiment request and invokes a configured
  argv template without a shell. It enforces a process-group timeout and the
  exact native contract `openhands/native-json-0.53.0`; CLI preflight also checks
  that the runner's executable entrypoint exists and is executable/resolvable on `PATH`.
- A raw `sandbox-playback.result/v2` is retained as unverified evidence. Only an
  `active-audit.sandbox-replay-result/v1` carrying a valid benchmark verifier
  result can produce `recovery=true`.
- A verified runner may return `trajectory`; the adapter persists it as
  `replay_trajectory`, and training exports require this materialized continuation
  rather than treating an artifact path as a policy target. Policy/refined eligibility
  additionally requires a matched strict `neutral_continue` control failure at the same
  boundary, seed, and trial.

## Fixture report

Command:

```bash
timeout 30s /mnt/shared-storage-user/liubangwei/envs/m3-agent/bin/python \
  my_paper1_online_error_blocking/tests/test_trajectory_audit_openhands_db_fixture.py
```

Result after the final deadline and training-gate additions: 10 tests passed in about
0.32 seconds. The final consolidated bounded suite passed 10/10.

The shared normalizer regression suite was also rerun after the OpenHands
boundary integration:

```bash
timeout 30s /mnt/shared-storage-user/liubangwei/envs/m3-agent/bin/python \
  my_paper1_online_error_blocking/tests/test_trajectory_audit_normalizers_fixture.py
```

Result: 6 tests passed in 0.014 seconds. Its OpenHands fixture covers plain
event arrays, undeclared wrappers, an exact compatible wrapper, and a native
version mismatch.

Covered cases:

1. SQLite read-only streaming and private atomic JSONL output.
2. Persisted metadata contains the URL environment-variable name and hashes,
   but not the database URL or query parameter values.
3. Mutation queries are rejected before connecting.
4. Missing column mappings and duplicate record IDs fail without publishing a
   partial output file.
5. Extracted OpenHands events normalize into the shared audit trace contract.
6. A fake runner validates request fields and returns a verifier-backed
   failure-to-success recovery with a materialized replay trajectory.
7. Raw SandboxReplay completion remains explicitly unverified.
8. Runner timeout, including a longer agent timeout capped by a shorter total timeout,
   and unsupported OpenHands native versions are censored rather than treated as failed
   interventions.
9. A ready SQLite source passes preflight, while the credential-free example
   reports both unresolved SQL placeholders and a missing URL environment.

Python bytecode compilation also passed for `db_source.py`,
`openhands_replay.py`, and the fixture.

## Minimum configuration for a real run

The real database schema is intentionally not guessed. Four inputs are needed:

1. Environment variable name containing a read-only `sqlite`, `postgres`, or
   `postgresql` URL.
2. One bounded, deterministic SELECT query and its parameters.
3. Column mapping for at least `record_id` and `trajectory`; provide either a
   `native_format` column or the explicit default native format. Task ID,
   outcome, score, status, and trajectory-assets columns are optional.
4. An argv template for the existing sandbox runner containing `{request}` and
   optionally `{output_dir}` / `{experiment_id}`. Its final stdout must be one
   JSON object. To claim correctness or recovery, the wrapper must include the
   CyberGym verifier output in `active-audit.sandbox-replay-result/v1`.

Start from `manifests/cybergym_db_source.example.json`; every `<...>` token is
deliberately unresolved and must be replaced from the actual DB contract.

The native trajectory column must decode to an OpenHands event array or a
wrapper containing `events`/`history`. The current AgentCompass SweEval wrapper
confirms that OpenHands is supported and that its exact accepted artifact
format is `openhands/native-json-0.53.0`.

The known AgentCompass OpenHands metadata declares version `0.53.0`, but its built
`runtimes/_out/openhands/bin/run-agent` and related OpenHands executables are absent
on this host. The standalone SandboxReplay binary is present, but it is not by itself
a CyberGym verifier-backed OpenHands runner.

## Residual real-system checks

- Verify the selected DB row count and split against an independently supplied
  expectation before auditing.
- Exercise one pass control and one known failure with matched neutral and
  treatment arms.
- Record sandbox image/dataset revision in the runner result. The CLI already
  hashes runner argv and records model identity; adapters hash output artifacts.
- Treat environment allocation failure, action-server failure, model failure,
  timeout, and missing verifier output as censored outcomes.
