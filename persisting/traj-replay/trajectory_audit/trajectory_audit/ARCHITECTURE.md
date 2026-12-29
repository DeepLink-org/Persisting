# Trajectory Audit Architecture

`trajectory_audit` follows the same boundary used by DataElf: the public CLI and
SDK are thin entry points, the core owns durable job state and audit semantics,
and backend-specific code lives behind explicit adapters.

```text
CLI / SDK
  -> config + job paths
  -> ingestion (JSONL / optional DB materialization)
  -> core (contracts, SQLite store, tool service, replay protocol)
  -> replay adapters (Science/Pi, SWE-Gym mini-swe, OpenHands)
  -> runtime (Pi RPC, loopback tool server, supervisor)
  -> export (redacted JSONL and reports)
```

## Package boundaries

- `core/` contains schema contracts, deterministic IDs, the authoritative SQLite
  store, the validated audit tool service, and the adapter protocol. It does not
  know how a benchmark allocates an environment.
- `ingestion/` detects and normalizes Science/Pi, mini-swe-agent, OpenHands, and
  ACTF records. Database access is an explicit read-only source contract.
- `replay/` contains one adapter per external runner. Each adapter owns request
  translation, process timeouts, artifact capture, and result validation.
- `runtime/` contains the optional Pi process integration. It is isolated from
  normalization and persistence so the same core can be used with another
  auditor implementation later.
- `export/` is the only public-data boundary. It emits redacted monitor,
  recovery, policy, preference, and refined-trajectory JSONL streams.
- `manifests/` and `reports/` are package data, not executable Python modules.

The old flat module paths remain as re-export shims for one release cycle. New
code should import from the subpackages above; the shims keep existing scripts and
stored run metadata compatible while callers migrate.

## Install and use

From this directory:

```bash
python -m pip install -e .
trajectory-audit all --input /path/to/trajectories.jsonl --config /path/to/config.yaml
```

The package has no benchmark-specific Python dependency. Replay environments and
Pi are external runtime prerequisites selected by the configuration manifest.
