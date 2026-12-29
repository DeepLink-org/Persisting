# SWE-Gym replay stack setup

This runbook prepares an owned AgentCompass replay stack without reading code,
runtimes, credentials, or endpoint state from another user's checkout.

## Paths and responsibilities

| Component | Owned path | Role |
| --- | --- | --- |
| trajectory-audit | project root | Public SDK and audit orchestration |
| AgentCompass | `third_party/AgentCompass` | Replay client and SWE-Gym launcher |
| SandboxReplay | `third_party/SandboxReplay` | In-sandbox trajectory replay and intervention |
| SweEval | `third_party/SweEval` | mini-swe-agent runtime and verifier integration |
| RjobOpensandbox | `third_party/RjobOpensandbox` | Separately deployed lifecycle service |

`trajectory-audit` discovers the owned AgentCompass directory by default. Use
`TRAJECTORY_AUDIT_AGENTCOMPASS_ROOT` only when the replay stack is installed in
a separate absolute location.

All commands below start from `my_paper1_online_error_blocking`:

```bash
cd /mnt/shared-storage-gpfs2/evobox-share-gpfs2/liubangwei/codes/Agents_Failure_Attribution/my_paper1_online_error_blocking
```

## 1. Client environment

Create the Python 3.12 environment used by the hard-coded AgentCompass launcher
path, then create a local model profile. The model profile contains `EMPTY`, not
a sandbox or model secret; trajectory-audit injects explicit replay settings into
the child process.

```bash
TRAJECTORY_AUDIT_UV=/root/.local/bin/uv \
  tools/bootstrap_replay_environment.sh

tools/init_agentcompass_env.py \
  --model-name GLM-5.2-w4a8c8 \
  --model-base-url http://10.140.158.149:49153/v1

tools/bootstrap_replay_environment.sh --check
```

Use `--force` only to recreate the Python environment or replace `.env`.
The bootstrap installs the local
`third_party/AgentCompass/docker-data/swe_gym_images/SWE-Bench-Fork` as an
editable package, including its evaluator dependencies. `--check` also verifies
that the imported `swebench` code resolves to this owned fork. Do not replace this
step with `PYTHONPATH` alone: that exposes the fork's source without installing
dependencies such as `beautifulsoup4`, `GitPython`, and `unidiff`.

## 2. Replay runtimes

Build both ignored runtime trees:

```bash
tools/build_replay_runtimes.sh --component sandbox-replay
tools/build_replay_runtimes.sh --component mini-swe-agent
```

SandboxReplay downloads checksum-pinned Go 1.23.12 and CPython 3.12.12 GNU/musl
artifacts when they are not cached. The output is
`third_party/SandboxReplay/runtime/_out` and includes a complete checksum file.

mini-swe-agent requires a usable Docker daemon. Its builder uses a container
because executable paths are installed directly at their final sandbox mount
locations. The owned builder pins mini-swe-agent 2.4.6, CPython 3.12.11, and
LiteLLM 1.97.0. Its output is
`third_party/SweEval/runtimes/_out/mini-swe-agent`.

If the current host has no Docker daemon, build mini-swe-agent on a Linux amd64
builder with Docker, then publish the whole output directory as a versioned,
checksum-protected release artifact. Do not add either `_out` tree to Git.

`--force` replaces an existing runtime. Do not use it while a sandbox has that
runtime mounted.

## 3. Private RJob configuration

Generate a mode-0600 profile with fresh independent API and proxy secrets:

```bash
tools/init_rjob_config.py \
  --cluster-entry https://h.pjlab.org.cn \
  --namespace ailab-steai \
  --charged-group steai_gpu \
  --private-machine Group \
  --service-cpu 4 \
  --service-memory-mib 8192
```

The default mount translation is:

```text
/mnt/shared-storage-gpfs2/... -> gpfs://gpfs2/...
```

Allowed client roots are the owned AgentCompass, SandboxReplay, and SweEval
trees, plus the project `outputs/` directory used for live rjob logs beside
audit artifacts. `RjobOpensandbox` stays unmapped because its config holds the
API key.

The exact `gpfs://gpfs2` mapping is also used by existing RJob profiles on this
cluster. Override `--gpfs-root` and `--gpfs-uri-root` together on another cluster.

The generator prints only public paths and mapping values. It never prints the
generated secrets. By default it refuses to overwrite the profile. `--force`
rotates both secrets and should not be used after distributing the API key.

## 4. RJob server environment and runtime

Prepare the independently managed server environment and its small immutable
runtime bundle. This step performs no RJob submission:

```bash
cd third_party/RjobOpensandbox

RJOB_SERVER_GPFS_ROOT=/mnt/shared-storage-gpfs2 \
RJOB_SERVER_GPFS_URI_ROOT=gpfs://gpfs2 \
RJOB_SERVER_UV=/root/.local/bin/uv \
  ./scripts/prepare_server_environment.sh

RJOB_SERVER_GPFS_ROOT=/mnt/shared-storage-gpfs2 \
RJOB_SERVER_GPFS_URI_ROOT=gpfs://gpfs2 \
RJOB_SERVER_UV=/root/.local/bin/uv \
  ./scripts/prepare_server_environment.sh --check
```

The normal builder uses `skopeo` and `jq` to extract a digest-pinned `execd`.
An offline builder may instead set `RJOB_SERVER_EXECD_SOURCE` to a previously
released `execd` file; the build refuses it unless its SHA256 equals the pinned
value.

## 5. Immutability and service start

The generated profile intentionally has
`runtime.immutable_bundle_attested=false`. Mode 0555 and the sandbox's read-only
remount are defense in depth, not the shared-storage trust boundary. Before the
first service start, a cluster storage administrator must protect the prepared
`.runtime/execd-v1.0.21-bootstrap-v0.2.0-ro` directory from sandbox identities
using a GPFS ACL, read-only snapshot/export, or equivalent policy.

Before the first service has been started and before any API key has been
distributed, regenerate the profile with an explicit attestation:

```bash
cd ../..
tools/init_rjob_config.py \
  --force \
  --attest-immutable-runtime \
  --cluster-entry https://h.pjlab.org.cn \
  --namespace ailab-steai \
  --charged-group steai_gpu \
  --private-machine Group \
  --service-cpu 4 \
  --service-memory-mib 8192
cd third_party/RjobOpensandbox
```

Inspect the RJob object without submitting it:

```bash
RJOB_SERVER_GPFS_ROOT=/mnt/shared-storage-gpfs2 \
RJOB_SERVER_GPFS_URI_ROOT=gpfs://gpfs2 \
  ./scripts/start_server_rjob.sh --dry-run config/swe-gym.private.toml
```

Submit only after the dry run is correct:

```bash
RJOB_SERVER_GPFS_ROOT=/mnt/shared-storage-gpfs2 \
RJOB_SERVER_GPFS_URI_ROOT=gpfs://gpfs2 \
  ./scripts/start_server_rjob.sh config/swe-gym.private.toml
```

The service writes its live origin under `.rjob-server/**/endpoint`. The audit
adapter reads that endpoint and `[server].api_key` from the owned private profile
and injects both only into the replay child process. Users do not export another
person's `OPEN_SANDBOX_DOMAIN` or `OPEN_SANDBOX_API_KEY`.

## 6. Preflight

After the service endpoint exists:

```bash
cd ../..
third_party/AgentCompass/.venv/bin/trajectory-audit preflight \
  --stage mini-swe \
  --output-dir /tmp/trajectory-audit-owned-preflight \
  --auditor-provider openai \
  --auditor-model GLM-5.2-w4a8c8 \
  --auditor-base-url http://10.140.158.149:49153/v1 \
  --replay-model GLM-5.2-w4a8c8 \
  --replay-base-url http://10.140.158.149:49153/v1 \
  --mini-swe-model-api-key EMPTY
```

Success requires `pi_ready=true`, `runtimes.*_executable=true`,
`rjob_credentials.resolved=true`, and `stage_ready=true`.
