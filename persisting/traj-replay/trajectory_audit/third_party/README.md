# Replay stack source snapshots

This directory contains source snapshots needed by the SWE-Gym replay backend.
They are kept outside the `trajectory-audit` Python wheel because they have
different release cycles and deployment responsibilities.

```text
AgentCompass/       client runner and mini-swe playback integration
SandboxReplay/      in-sandbox replay SDK and intervention transport
SweEval/            benchmark harness and agent runtime builder
RjobOpensandbox/    optional, separately deployed OpenSandbox server
```

`AgentCompass/sandbox/*` contains relative links to the three sibling projects
so the existing launcher contract still works from this owned checkout.

## Delivery model

- Install `trajectory-audit` as the user-facing SDK/CLI.
- Install AgentCompass in a separate Python 3.12 environment.
- Build SandboxReplay and SweEval runtimes, or download release artifacts whose
  checksums match the suite release lock.
- Treat RjobOpensandbox as an operator-managed service. Normal SDK users receive
  only its endpoint and API key through environment variables or a secret store.
- Never include `.env`, `*.private.toml`, `.rjob-server`, runtime state, model
  keys, sandbox keys, trajectory data, or result directories in a release.

Generated runtimes are intentionally absent from this source snapshot. The
source projects' build scripts recreate them under ignored `_out` directories.
The end-to-end setup procedure is in
[`../docs/replay_stack_setup.md`](../docs/replay_stack_setup.md).

## Updating a component

Import a clean upstream snapshot first, update `UPSTREAM.lock.json`, and then
apply trajectory-audit changes as a separate commit. Record public behavior
changes in the component's provenance/change file and retain its license and
notices. Do not copy Git history containing credentials.

The current copies are an isolation step, not the final release topology. Before
external delivery, these components should become separately tagged repositories
or pinned submodules so the main audit package remains small.
