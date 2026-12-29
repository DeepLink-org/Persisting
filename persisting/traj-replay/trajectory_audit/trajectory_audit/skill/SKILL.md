---
name: trajectory-audit
description: >
  Run trajectory-audit on agent trajectories. Use when the user asks to audit,
  replay, or attribute failures in SWE-Gym, ScienceAgentBench, or
  CyberGym/OpenHands trajectories, or runs /trajectory-audit.
---

# Trajectory audit

Run the `trajectory-audit` command. From a source checkout that command is `python -m trajectory_audit`. Do not edit SandboxReplay, SweEval, RJob, or SQLite.

Profiles, and the fields they require, are the files in `trajectory_audit/manifests/profiles/`:

- `swe.yaml` for mini-swe / SWE-Gym
- `science.yaml` for ScienceAgentBench / Pi
- `cyber.yaml` for OpenHands / CyberGym

## Steps

1. Pick one profile from the trajectory harness. If the harness is not one of those three, stop and name the missing normalizer or adapter. Do not guess a backend.
2. Copy that profile to a run config. Replace its placeholder paths and model fields. Secrets stay in the environment variables named by `api_key_env`. Do not write secret values into the file.
3. For `swe.yaml` only, run `trajectory-audit stack check`. If `source_ok` is false, stop and report `problems`. If `runtime_ready` is false, stop and say the replay runtimes are not built.
4. Run `trajectory-audit preflight --config <config>`. If `ok` is false, report `missing` and stop.
5. Run `trajectory-audit all --input <jsonl> --config <config>`. Progress is `trajectory-audit-progress/v1` JSONL on stderr. The result is one JSON object on stdout.
6. Read `<metadata_dir>/exports/*.jsonl` only. Resume by repeating `all` with the same `storage.metadata_dir`.

One run uses one profile. Do not mix SWE, science, and cyber in one `all`.
