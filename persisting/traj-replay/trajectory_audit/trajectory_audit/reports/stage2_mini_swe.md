# Stage 2 Test Report: SWE-Gym / mini-swe-agent

Date: 2026-09-04

## Scope

This stage adds a `ReplayAdapter` for normalized harness `mini_swe_agent`. It invokes
AgentCompass's existing `run_swe_gym_rjob_replays.sh` path, which runs SandboxReplay
inside a fresh SWE-Gym task environment and then runs the existing fresh-container
verifier. Each audit experiment gets a unique AgentCompass experiment namespace and
an explicit `run` id.

Implemented files:

- `trajectory_audit/replay/mini_swe_replay.py`
- `tests/test_trajectory_audit_mini_swe_replay_fixture.py`
- `trajectory_audit/manifests/mini_swe_mvp.json`
- `trajectory_audit/build_mini_swe_mvp_input.py`

The adapter supports `neutral_continue`, `reconsider`, and `diagnostic_hint`.
Treatments are transported through SandboxReplay `continuation_messages`; treatment
results are accepted only when SandboxReplay attests the exact message count and
SHA-256. The control arm sends no continuation messages.

`preflight_mini_swe_replay(config)` is a read-only prerequisite check. It returns
only paths and booleans for launcher/root/runtime availability, required environment
key presence, and Docker Unix-socket availability. It never returns configuration
values and does not contact either backend.

## Safety And Fidelity Checks

- Only a normalized, replayable `before_action` boundary is accepted.
- The native non-negative `after_step` is copied into the playback manifest.
- Source detail and playback manifest are private mode `0600` artifacts.
- The launcher runs in a new process group with an outer wall timeout and TERM/KILL cleanup.
- A details file must belong to the experiment-specific result namespace, match the
  exact task id, and have a modification time after this launcher invocation.
- The result must contain `sandbox-playback.result/v2`, mini-swe-agent version `2.4.6`,
  status `completed`, and the requested `after_step`.
- Prefix fidelity records exact and divergent observations. `strict=true` only when
  every replayed tool call has an exact observation match.
- Recovery is positive only when the normalized source verifier is valid and false,
  and the fresh replay verifier is valid and true.
- The fresh attempt's ACTF/native continuation is persisted as `replay_trajectory`;
  policy/refined/preference exports are training-eligible only when this payload is
  present in addition to strict verifier evidence and a matched strict neutral-control
  failure for the same boundary, seed, and trial.

## MVP Data

The fixed manifest contains ten original `round2` details, not prior intervention
experiments: six failed trajectories and four passed controls. It covers Bokeh,
Conan, Dask, DVC, pandas, and MONAI. Every source has native mini-swe-agent `2.4.6`
data and at least 22 replayable action batches. The manifest pins every file by
task id, original correctness, minimum replayable count, and SHA-256, so the builder
does not scan the source directory.

Rebuild the JSONL with:

```bash
timeout 120s /mnt/shared-storage-user/liubangwei/envs/m3-agent/bin/python \
  my_paper1_online_error_blocking/trajectory_audit/build_mini_swe_mvp_input.py \
  --output my_paper1_online_error_blocking/trajectory_audit/data/mini_swe/mini_swe_audit_mvp.jsonl \
  --overwrite \
  --summary
```

The builder defaults to the same project-local path when `--output` is omitted;
the generated input is kept under `trajectory_audit/data/mini_swe/` rather than
`/tmp`.

Observed build result:

```text
record_count=10
category_counts={original_failure: 6, original_pass: 4}
output_sha256=47b75c314538fc3521e1818c10438713c6dd8efcfb7dfbb5c47685574bae912c
```

The generated JSONL was ingested into a fresh `AuditStore`: 10 created, 0 errors,
with all ten cases classified `R2_reconstructed_prefix` and the 6/4 outcome split
preserved.

## Test Results

`py_compile`: PASS. The final consolidated bounded suite also passed 10/10, including
the Stage 1 budget/attempt-isolation regressions and the Stage 3 timeout regression.

Focused adapter fixture: PASS. It covers:

- neutral control manifest construction and a valid verifier-negative result;
- diagnostic treatment transport attestation and a false-to-true recovery;
- replay observation divergence producing `strict=false`;
- outer timeout termination and censored `runner_timeout`;
- preflight environment-key and Docker-socket booleans, including a sentinel-secret
  non-disclosure assertion;
- private artifact modes and equality of returned versus persisted result.
- replay trajectory materialization for downstream policy training.

Command:

```bash
timeout 30s /mnt/shared-storage-user/liubangwei/envs/m3-agent/bin/python \
  my_paper1_online_error_blocking/tests/test_trajectory_audit_mini_swe_replay_fixture.py
```

Real saved artifact compatibility: PASS. The parser was exercised read-only against:

```text
/mnt/shared-storage-user/steai-share/zhuxinnan/AgentCompass/results/swe-gym-rjob/
branchbank-fidelity-smoke-rerun3-b1-valid/swe_gym/Qwen3.5-4B/branch1/details/
pandas-dev__pandas-47504_all.json
```

The artifact contains a completed real SandboxReplay v2 run at `after_step=3` and a
fresh SWE-Gym verifier result. Parsing recovered three replayed tool calls, two exact
observations, one divergent observation, `strict=false`, and valid `is_correct=false`.

## Live Backend Limitation

A new sandbox was not launched from this host. The AgentCompass checkout has the
built SandboxReplay and mini-swe-agent runtimes plus model configuration, but its
`.env` currently has neither `OPEN_SANDBOX_DOMAIN` nor `OPEN_SANDBOX_API_KEY`.
The local Docker daemon is also absent. This blocks a new RJob or local-Docker smoke;
it does not affect the completed fixture, MVP ingestion, or real saved-artifact
compatibility checks.

The read-only preflight observed `launcher_executable=true`, both runtime executables
`true`, all three model keys present, both OpenSandbox keys absent,
`remote_sandbox_available=false`, and `docker.socket_available=false`.

A real one-case adapter smoke was also attempted with hard process/agent/command
timeouts. The existing AgentCompass launcher was entered, but no isolated latest-run
directory was produced; the adapter returned censored `runner_no_result` and did not
produce verifier or recovery evidence. This is consistent with the missing sandbox
backend and is not counted as a task failure.

The private RJob profile file is present with mode `0600`, but no usable OpenSandbox
domain/API key is exposed to this run, so it was not activated and no secret value was
printed.

When RJob credentials are available, construct and register the adapter as follows:

```python
adapter = MiniSweReplayAdapter(
    MiniSweReplayConfig(
        agentcompass_root=Path(
            "/mnt/shared-storage-user/steai-share/zhuxinnan/AgentCompass"
        )
    ),
    artifact_root,
)
registry.register("mini_swe_agent", adapter=adapter)
```

## Live-run regression: 2026-09-08

A one-case GLM-5.2 replay reached both matched branches and captured a submitted
patch, but the controller-side evaluator returned
`SWE-bench evaluation unavailable: No module named 'bs4'`. The earlier audit
incorrectly interpreted mini-swe-agent's synthetic `action was not executed`
terminal observation as a rejected submission even though the following native
exit record had `exit_status=Submitted` and contained the patch.

The owned client environment now installs the local SWE-Bench fork and all of its
declared evaluator dependencies. Preflight imports the official grading and
test-spec APIs with the exact Python used by the AgentCompass launcher, and
requires the imported source to resolve inside the owned fork. The current live
preflight reports `evaluator.importable=true`, `source_matches_fork=true`,
`rjob_ready=true`, and top-level `stage_ready=true`.

Invalid fresh verifier results now produce a censored experiment with
`verification.is_correct=null` and an explicit evaluator error. Fidelity,
submission hashes, replay trajectories, and artifact references remain available
for diagnosis, while the result is excluded from training eligibility. The
normalizer also labels the terminal observation as
`terminal_submission_placeholder` and exposes the native Submitted status.

Post-fix verification:

- evaluator bootstrap check: PASS;
- mini-SWE replay/error-propagation fixture: PASS;
- real saved submission normalization: PASS;
- full bounded fixture suite: 14/14 PASS.

The suite report is stored at
`outputs/trajectory_audit_fix_test_suite.json`. No new live RJob replay was
submitted as part of this regression test.
