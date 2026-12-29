# Owned replay stack setup test report

Date: 2026-09-07

## Outcome

The owned AgentCompass replay stack is prepared and passes local component and
contract tests. A real SWE-Gym replay was not submitted because the owned RJob
service has not been started. Service start is intentionally blocked until the
runtime bundle is protected by a storage-level immutability policy.

## Prepared artifacts

| Item | Result |
| --- | --- |
| Client environment | Python 3.12.12 environment created; dependency check passed |
| AgentCompass model profile | GLM-5.2-w4a8c8 profile created with mode 0600 |
| Default AgentCompass root | Resolves to `third_party/AgentCompass` |
| SandboxReplay runtime | Built from owned source; checksums passed; version 0.2.0 |
| mini-swe-agent runtime | Verified ABI2 artifact installed; mini-swe-agent 2.4.6, Python 3.12.11, LiteLLM 1.97.0 |
| SWE-Gym evaluator fork | Installed below the owned AgentCompass tree |
| RJob private profile | Generated with mode 0600; schema check passed |
| RJob server environment | Python 3.10.19 environment prepared; dependency check passed |
| RJob runtime bundle | Owned bootstrap built with Go 1.23.12; pinned execd checksum passed |

The mini-swe-agent runtime was copied from the collaborator's verified build
without modifying the source tree. It was not rebuilt on this host because this
host has no usable Docker daemon. The owned source builder is ready for a Linux
amd64 Docker builder and pins all three versions listed above.

## Test results

| Suite | Result |
| --- | --- |
| trajectory-audit fixture suite | 14 passed, 0 failed |
| Replay-stack distribution fixtures | 8 passed |
| SandboxReplay full suite | Passed, 1 skipped |
| SweEval full suite | 881 passed |
| RjobOpensandbox full suite | 383 passed, 2 skipped |
| RJob configuration validation | Passed |
| RJob server environment check | Passed |
| SandboxReplay runtime checksums | Passed |

SweEval's loopback HTTP tests initially failed under the Codex network sandbox
with `EPERM`. Running the same full suite with loopback socket access produced
881 passes. The RJob skips are external integration coverage: PostgreSQL needs a
test DSN, and one optional client-environment import check did not use the
separate server environment where `brainpp` is installed.

The machine-readable trajectory-audit fixture result is in
`replay_stack_setup_test.json`.

## Remaining deployment gate

The generated RJob profile keeps `runtime.immutable_bundle_attested=false`.
The prepared runtime directory must first be protected from sandbox identities
with a GPFS ACL, read-only snapshot/export, or an equivalent storage policy.
After that, rotate the still-undistributed secrets while setting the attestation,
inspect `start_server_rjob.sh --dry-run`, and start the owned service. Its endpoint
file will then make trajectory-audit preflight resolve RJob credentials without
requiring users to export values from another checkout.

Until that service endpoint exists, `trajectory-audit preflight --stage mini-swe`
correctly reports `rjob_credentials.resolved=false` and `stage_ready=false`.
