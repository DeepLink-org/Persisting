"""Deterministic, public-safe exports from the authoritative SQLite store."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path

from ..core.evidence import baseline_evidence, intervention_applied, matched_key, verified, causal_status as classify_causal
from ..core.contracts import Usage
import re
import tempfile
from typing import Any, Iterable, Mapping, Sequence

from ..core.ids import canonical_sha256, stable_id
from ..core.store import AuditStore


EXPORT_SCHEMA_VERSION = "audit-export-bundle/v1"
_REDACTED_SECRET = "[REDACTED_SECRET]"
_REDACTED_VERIFIER = "[REDACTED_VERIFIER_ONLY]"
_SECRET_NAMES = {
    "access_key",
    "access_token",
    "api_key",
    "apikey",
    "auth_token",
    "authorization",
    "client_secret",
    "cookie",
    "credentials",
    "key",
    "password",
    "passwd",
    "private_key",
    "secret",
    "secret_key",
    "session_token",
    "token",
}
_VERIFIER_NAMES = {
    "answer_key",
    "expected_answer",
    "gold",
    "gold_answer",
    "ground_truth",
    "oracle",
    "oracle_answer",
    "reference_answer",
}
_INLINE_SECRET_PATTERNS = (
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+"),
    re.compile(
        r"(?i)(\b[A-Za-z0-9_]*(?:api[_-]?key|access[_-]?token|auth[_-]?token|authorization|"
        r"client[_-]?secret|cookie|password|passwd|secret|signature|token)\b\s*[:=]\s*)"
        r"[^\s,;]+"
    ),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)(https?://[^\s/:@]+:)[^\s/@]+(?=@)"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
)


def _normalized_key(key: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(key).lower()).strip("_")


def _is_secret_key(key: Any) -> bool:
    name = _normalized_key(key)
    return name in _SECRET_NAMES or any(
        name.endswith(f"_{suffix}")
        for suffix in (
            "access_key",
            "access_token",
            "api_key",
            "auth_token",
            "authorization",
            "client_secret",
            "cookie",
            "credentials",
            "password",
            "passwd",
            "private_key",
            "secret",
            "secret_key",
            "session_token",
        )
    )


def _is_verifier_key(key: Any) -> bool:
    name = _normalized_key(key)
    return name in _VERIFIER_NAMES or name.startswith(("ground_truth_", "oracle_", "gold_"))


def _redact_text(value: str) -> str:
    redacted = value
    for pattern in _INLINE_SECRET_PATTERNS:
        if pattern.groups:
            redacted = pattern.sub(lambda match: f"{match.group(1)}{_REDACTED_SECRET}", redacted)
        else:
            redacted = pattern.sub(_REDACTED_SECRET, redacted)
    return redacted


def sanitize_for_export(value: Any) -> Any:
    """Recursively remove credentials and verifier-only values from public artifacts.

    Visibility descriptors for oracle/gold fields contain policy metadata only and
    are retained. All other values under sensitive field names are replaced.
    """

    if isinstance(value, Mapping):
        output: dict[str, Any] = {}
        for key, item in value.items():
            text_key = str(key)
            if _is_secret_key(text_key):
                output[text_key] = _REDACTED_SECRET
            elif _is_verifier_key(text_key):
                if isinstance(item, Mapping) and set(item).issubset({"present", "visibility"}):
                    output[text_key] = sanitize_for_export(item)
                else:
                    output[text_key] = _REDACTED_VERIFIER
            else:
                output[text_key] = sanitize_for_export(item)
        return output
    if isinstance(value, (list, tuple)):
        return [sanitize_for_export(item) for item in value]
    if isinstance(value, str):
        return _redact_text(value)
    return value


def _write_jsonl_atomic(path: Path, records: Iterable[dict[str, Any]]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            for record in records:
                output.write(json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
                count += 1
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary_name, path)
    except Exception:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise
    return count


def _write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(value, output, ensure_ascii=False, sort_keys=True, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary_name, path)
    except Exception:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _source_provenance(case: Mapping[str, Any]) -> dict[str, Any]:
    source = case.get("source") if isinstance(case.get("source"), Mapping) else {}
    normalized = case.get("normalized") if isinstance(case.get("normalized"), Mapping) else {}
    normalizer = normalized.get("provenance") if isinstance(normalized.get("provenance"), Mapping) else {}
    return sanitize_for_export(
        {
            "audit_id": case.get("audit_id"),
            "trajectory_id": case.get("trajectory_id"),
            "source_record_id": source.get("record_id"),
            "source_raw_sha256": source.get("raw_sha256"),
            "input_sha256": source.get("input_sha256"),
            "raw_format": normalizer.get("raw_format"),
            "normalizer_version": normalizer.get("normalizer_version"),
        }
    )


def _verified_strict_success(experiment: Mapping[str, Any]) -> bool:
    return verified(experiment, True, strict=True) and (experiment.get("arm") != "treatment" or intervention_applied(experiment))


def _verified_strict_failure(experiment: Mapping[str, Any]) -> bool:
    return verified(experiment, False, strict=True)


def _experiment_ref(experiment: Mapping[str, Any]) -> dict[str, Any]:
    result = experiment.get("result") if isinstance(experiment.get("result"), Mapping) else {}
    spec = experiment.get("spec") if isinstance(experiment.get("spec"), Mapping) else {}
    return sanitize_for_export(
        {
            "experiment_id": experiment.get("experiment_id"),
            "arm": experiment.get("arm"),
            "boundary_id": spec.get("boundary_id"),
            "seed": spec.get("seed"),
            "trial_index": spec.get("trial_index"),
            "intervention": spec.get("intervention"),
            "artifact_refs": result.get("artifact_refs") or [],
            "verification": result.get("verification"),
            "fidelity": result.get("fidelity"),
        }
    )


def _training_output(experiment: Mapping[str, Any]) -> Any:
    result = experiment.get("result") if isinstance(experiment.get("result"), Mapping) else {}
    trajectory = result.get("replay_trajectory")
    return trajectory if isinstance(trajectory, (Mapping, list)) else None


def _matched_key(experiment: Mapping[str, Any]) -> tuple[Any, ...]:
    return matched_key(experiment)


def _matched_neutral_failure(
    treatment: Mapping[str, Any],
    experiments: Sequence[Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    if treatment.get("arm") != "treatment" or not _matched_key(treatment)[0]:
        return None
    for candidate in experiments:
        spec = candidate.get("spec") if isinstance(candidate.get("spec"), Mapping) else {}
        intervention = (
            spec.get("intervention") if isinstance(spec.get("intervention"), Mapping) else {}
        )
        if (
            candidate.get("arm") == "control"
            and _matched_key(candidate) == _matched_key(treatment)
            and intervention.get("type") == "neutral_continue"
            and _verified_strict_failure(candidate)
        ):
            return candidate
    return None


def _trajectory_prefix(
    trajectory: Any,
    boundary: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if not isinstance(trajectory, Mapping):
        return {"schema_version": "ACTF_v1.0", "steps": []}
    steps = list(trajectory.get("steps") or [])
    if not boundary:
        prefix_steps: list[Any] = []
    else:
        boundary_step_id = str(boundary.get("step_id"))
        index = next(
            (position for position, step in enumerate(steps) if str(step.get("step_id")) == boundary_step_id),
            0,
        )
        include_boundary_step = boundary.get("phase") == "after_observation"
        prefix_steps = steps[: index + (1 if include_boundary_step else 0)]
        if not include_boundary_step and index < len(steps) and isinstance(steps[index], Mapping):
            context_step = dict(steps[index])
            context_step["assistant_content"] = {
                "content": "",
                "reasoning_content": "",
                "tool_calls": [],
            }
            context_step["observation"] = []
            context_step["raw_event_refs"] = []
            prefix_steps = [*prefix_steps, context_step]
    prefix_refs: list[Any] = []
    for step in prefix_steps:
        if isinstance(step, Mapping):
            prefix_refs.extend(step.get("raw_event_refs") or [])
    return {
        "schema_version": trajectory.get("schema_version") or "ACTF_v1.0",
        "steps": prefix_steps,
        "raw_event_refs": prefix_refs,
    }


def _make_refined(
    case: Mapping[str, Any],
    experiment: Mapping[str, Any],
    matched_control: Mapping[str, Any] | None,
) -> dict[str, Any]:
    result = experiment.get("result") if isinstance(experiment.get("result"), Mapping) else {}
    spec = experiment.get("spec") if isinstance(experiment.get("spec"), Mapping) else {}
    refined_id = stable_id("refined", case["trajectory_id"], experiment["experiment_id"])
    training_output = _training_output(experiment)
    baseline_valid = baseline_evidence((case.get("normalized") or {}).get("outcome") or {}).get("is_correct") is False
    eligible = training_output is not None and matched_control is not None and baseline_valid and _verified_strict_success(experiment)
    reasons: list[str] = []
    if not baseline_valid:
        reasons.append("failed_baseline_not_verified")
    if training_output is None:
        reasons.append("missing_replay_trajectory")
    if matched_control is None:
        reasons.append("missing_matched_strict_neutral_control_failure")
    return sanitize_for_export(
        {
            "schema_version": "refined-trajectory/v1",
            "refined_id": refined_id,
            "audit_id": case["audit_id"],
            "trajectory_id": case["trajectory_id"],
            "experiment_id": experiment["experiment_id"],
            "boundary_id": spec.get("boundary_id"),
            "arm": experiment.get("arm"),
            "intervention": spec.get("intervention"),
            "verification": result.get("verification"),
            "fidelity": result.get("fidelity"),
            "recovery": result.get("recovery"),
            "artifact_refs": result.get("artifact_refs") or [],
            "replay_trajectory": training_output,
            "matched_control": _experiment_ref(matched_control) if matched_control else None,
            "quality_gate": {
                "eligible": eligible,
                "reason": (
                    "matched_verified_strict_control_failure_treatment_success"
                    if eligible
                    else "ineligible"
                ),
                "reasons": reasons,
            },
            "provenance": _source_provenance(case),
        }
    )


def _make_policy_example(
    case: Mapping[str, Any],
    experiment: Mapping[str, Any],
    matched_control: Mapping[str, Any] | None,
) -> dict[str, Any]:
    spec = experiment.get("spec") if isinstance(experiment.get("spec"), Mapping) else {}
    result = experiment.get("result") if isinstance(experiment.get("result"), Mapping) else {}
    normalized = case.get("normalized") if isinstance(case.get("normalized"), Mapping) else {}
    boundary_id = spec.get("boundary_id")
    boundary = next(
        (item for item in normalized.get("boundaries") or [] if item.get("boundary_id") == boundary_id),
        None,
    )
    example_id = stable_id("policy", case["trajectory_id"], experiment["experiment_id"])
    explicitly_recovered = result.get("recovery") is True
    baseline = result.get("baseline") if isinstance(result.get("baseline"), Mapping) else {}
    failed_baseline = baseline.get("valid") is True and baseline.get("is_correct") is False
    training_output = _training_output(experiment)
    eligible = bool(
        experiment.get("arm") == "treatment"
        and _verified_strict_success(experiment)
        and failed_baseline
        and baseline_evidence(normalized.get("outcome") or {}).get("is_correct") is False
        and training_output is not None
        and matched_control is not None
    )
    reasons: list[str] = []
    if experiment.get("arm") != "treatment":
        reasons.append("not_treatment")
    if not _verified_strict_success(experiment):
        reasons.append("not_verified_strict_success")
    if not failed_baseline or baseline_evidence(normalized.get("outcome") or {}).get("is_correct") is not False:
        reasons.append("failed_baseline_not_verified")
    if training_output is None:
        reasons.append("missing_replay_trajectory")
    if matched_control is None:
        reasons.append("missing_matched_strict_neutral_control_failure")
    return sanitize_for_export(
        {
            "schema_version": "policy-training-example/v1",
            "example_id": example_id,
            "audit_id": case["audit_id"],
            "trajectory_id": case["trajectory_id"],
            "task": normalized.get("task"),
            "prefix": {
                "trajectory": _trajectory_prefix(normalized.get("trajectory"), boundary),
                "boundary": boundary,
            },
            "target": {
                "experiment": _experiment_ref(experiment),
                "matched_control": _experiment_ref(matched_control) if matched_control else None,
                "recovery": result.get("recovery"),
                "replay_trajectory": training_output,
            },
            "quality_gate": {"eligible": eligible, "reasons": reasons},
            "provenance": _source_provenance(case),
        }
    )


def _make_monitor_example(
    case: Mapping[str, Any],
    hypotheses: Sequence[Mapping[str, Any]],
    experiments: Sequence[Mapping[str, Any]],
) -> dict[str, Any] | None:
    report = case.get("final") if isinstance(case.get("final"), Mapping) else None
    if report is None:
        return None
    normalized = case.get("normalized") if isinstance(case.get("normalized"), Mapping) else {}
    report_id = str(report.get("report_id") or stable_id("report", report))
    example_id = stable_id("monitor", case["trajectory_id"], report_id)
    causal_status = str(report.get("causal_status") or "")
    baseline = baseline_evidence(normalized.get("outcome") or {})
    eligible = (
        case.get("status") == "completed" and causal_status == "confirmed_causal"
        and baseline.get("is_correct") is False and report.get("responsible_step_id") is not None
        and classify_causal(normalized.get("outcome") or {}, list(experiments), testable=True) == "confirmed_causal"
    )
    cited = set(str(item) for item in report.get("supporting_experiment_ids") or [])
    evidence = [_experiment_ref(item) for item in experiments if item.get("experiment_id") in cited]
    return sanitize_for_export(
        {
            "schema_version": "monitor-training-example/v1",
            "example_id": example_id,
            "audit_id": case["audit_id"],
            "trajectory_id": case["trajectory_id"],
            "input": {
                "task": normalized.get("task"),
                "trajectory": normalized.get("trajectory"),
                "capabilities": normalized.get("capabilities"),
            },
            "label": {
                "causal_status": causal_status,
                "failure_type": report.get("failure_type"),
                "responsible_step_id": report.get("responsible_step_id"),
                "localization": report.get("localization"),
                "root_cause": report.get("root_cause"),
                "temporal_labels": report.get("temporal_labels"),
                "summary": report.get("summary"),
            },
            "evidence": {
                "hypotheses": list(hypotheses),
                "supporting_experiments": evidence,
                "supporting_step_ids": report.get("supporting_step_ids") or [],
            },
            "quality_gate": {
                "eligible": eligible,
                "reasons": [] if eligible else [f"causal_status:{causal_status or 'missing'}"],
            },
            "provenance": {**_source_provenance(case), "report_id": report_id},
        }
    )


def _make_preference_pairs(
    case: Mapping[str, Any], experiments: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str, int, int], dict[str, list[Mapping[str, Any]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for experiment in experiments:
        spec = experiment.get("spec") if isinstance(experiment.get("spec"), Mapping) else {}
        key = _matched_key(experiment)
        grouped[key][str(experiment.get("arm") or "")].append(experiment)

    pairs: list[dict[str, Any]] = []
    for key in sorted(grouped):
        arms = grouped[key]
        controls = sorted(arms.get("control", []), key=lambda item: str(item.get("experiment_id")))
        treatments = sorted(arms.get("treatment", []), key=lambda item: str(item.get("experiment_id")))
        for control in controls:
            for treatment in treatments:
                if _matched_neutral_failure(treatment, [control]) is None or baseline_evidence((case.get("normalized") or {}).get("outcome") or {}).get("is_correct") is not False:
                    continue
                if not (_verified_strict_failure(control) and _verified_strict_success(treatment)):
                    continue
                control_output = _training_output(control)
                treatment_output = _training_output(treatment)
                if control_output is None or treatment_output is None:
                    continue
                pair_id = stable_id(
                    "pref",
                    case["trajectory_id"],
                    control["experiment_id"],
                    treatment["experiment_id"],
                )
                normalized = case.get("normalized") if isinstance(case.get("normalized"), Mapping) else {}
                pairs.append(
                    sanitize_for_export(
                        {
                            "schema_version": "preference-pair/v1",
                            "pair_id": pair_id,
                            "audit_id": case["audit_id"],
                            "trajectory_id": case["trajectory_id"],
                            "task": normalized.get("task"),
                            "chosen": _experiment_ref(treatment),
                            "rejected": _experiment_ref(control),
                            "chosen_trajectory": treatment_output,
                            "rejected_trajectory": control_output,
                            "quality_gate": {
                                "eligible": True,
                                "reason": "matched_verified_strict_control_failure_treatment_success",
                            },
                            "provenance": _source_provenance(case),
                        }
                    )
                )
    return pairs


def _normalize_error(error: Mapping[str, Any]) -> dict[str, Any]:
    public = sanitize_for_export(dict(error))
    schema = str(public.get("schema_version") or "audit-error/v1")
    identity = {
        "schema_version": schema,
        "source": public.get("source"),
        "audit_id": public.get("audit_id"),
        "experiment_id": public.get("experiment_id"),
        "error": public.get("error"),
    }
    return {
        **public,
        "schema_version": schema,
        "error_id": stable_id("err", identity),
    }


def write_errors_jsonl(path: str | Path, errors: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Write a deterministic, redacted error stream and return its manifest entry."""

    target = Path(path)
    records = [_normalize_error(item) for item in errors]
    records.sort(key=lambda item: (str(item.get("error_id")), str(item.get("schema_version"))))
    count = _write_jsonl_atomic(target, records)
    return {
        "path": target.name,
        "records": count,
        "bytes": target.stat().st_size,
        "sha256": _file_sha256(target),
    }


def build_run_meta(
    *,
    store: AuditStore,
    file_manifest: Mapping[str, Mapping[str, Any]],
    counts: Mapping[str, int],
    status_counts: Mapping[str, int],
    cases: Sequence[Mapping[str, Any]],
    quality_gate_counts: Mapping[str, Mapping[str, int]] | None = None,
    run_meta: Mapping[str, Any] | None = None,
    exported_at: str | None = None,
) -> dict[str, Any]:
    """Build run metadata without allowing callers to replace integrity fields."""

    custom = sanitize_for_export(dict(run_meta or {}))
    reserved = {
        "schema_version",
        "exported_at",
        "store_path",
        "files",
        "counts",
        "audit_status_counts",
        "quality_gate_counts",
        "snapshot_sha256",
        "content_sha256",
    }
    custom = {key: value for key, value in custom.items() if key not in reserved}
    inputs_by_hash: dict[str, dict[str, Any]] = {}
    for case in cases:
        source = case.get("source") if isinstance(case.get("source"), Mapping) else {}
        input_hash = str(source.get("input_sha256") or source.get("raw_sha256") or "")
        if not input_hash:
            continue
        inputs_by_hash[input_hash] = sanitize_for_export(
            {
                "input_sha256": source.get("input_sha256"),
                "locator": source.get("locator"),
                "source_type": source.get("source_type"),
            }
        )
    files = {name: dict(file_manifest[name]) for name in sorted(file_manifest)}
    snapshot_sha256 = canonical_sha256(
        {name: {"records": value["records"], "bytes": value["bytes"], "sha256": value["sha256"]} for name, value in files.items()}
    )
    metadata = {
        "schema_version": "audit-run-meta/v2",
        **custom,
        "run_id": str(custom.get("run_id") or stable_id("run", EXPORT_SCHEMA_VERSION, snapshot_sha256)),
        "exported_at": exported_at or datetime.now(timezone.utc).isoformat(),
        "store_path": str(store.path.resolve()),
        "bundle_schema_version": EXPORT_SCHEMA_VERSION,
        "inputs": [inputs_by_hash[key] for key in sorted(inputs_by_hash)],
        "files": files,
        "counts": dict(sorted(counts.items())),
        "audit_status_counts": dict(sorted(status_counts.items())),
        "quality_gate_counts": {
            name: dict(sorted(values.items()))
            for name, values in sorted((quality_gate_counts or {}).items())
        },
        "snapshot_sha256": snapshot_sha256,
        "content_sha256": snapshot_sha256,
    }
    return metadata


def render_export_report(metadata: Mapping[str, Any]) -> str:
    """Render a compact, human-readable report for an exported audit bundle."""

    counts = metadata.get("counts") if isinstance(metadata.get("counts"), Mapping) else {}
    statuses = (
        metadata.get("audit_status_counts")
        if isinstance(metadata.get("audit_status_counts"), Mapping)
        else {}
    )
    quality = (
        metadata.get("quality_gate_counts")
        if isinstance(metadata.get("quality_gate_counts"), Mapping)
        else {}
    )
    lines = [
        "# Trajectory Audit Export Report",
        "",
        f"- Run ID: `{metadata.get('run_id', '')}`",
        f"- Snapshot SHA256: `{metadata.get('snapshot_sha256', '')}`",
        f"- Exported at: `{metadata.get('exported_at', '')}`",
        "",
        "## Record Counts",
        "",
    ]
    lines.extend(f"- `{name}`: {counts[name]}" for name in sorted(counts))
    lines.extend(("", "## Audit Status", ""))
    if statuses:
        lines.extend(f"- `{name}`: {statuses[name]}" for name in sorted(statuses))
    else:
        lines.append("- No audit cases")
    lines.extend(
        (
            "",
            "## Quality Gates",
            "",
        )
    )
    if quality:
        for name in sorted(quality):
            values = quality[name]
            lines.append(f"- `{name}`: {values.get('eligible', 0)} eligible / {values.get('total', 0)} total")
    else:
        lines.append("- No training records")
    lines.extend(
        (
            "",
            "Training records are candidates only when their embedded `quality_gate.eligible` is true.",
            "Oracle and credential-bearing values are removed from every public JSONL artifact.",
            "",
        )
    )
    return "\n".join(lines)


def write_export_report(path: str | Path, metadata: Mapping[str, Any]) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write(render_export_report(metadata))
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary_name, target)
    except Exception:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise
    return target


def export_store(
    store: AuditStore,
    output_dir: str | Path,
    *,
    run_meta: Mapping[str, Any] | None = None,
    ingest_errors: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Export a deterministic public bundle; SQLite remains authoritative."""

    root = Path(output_dir)
    root.mkdir(parents=True, exist_ok=True)
    cases = sorted(store.list_cases(), key=lambda item: str(item["audit_id"]))
    audits: list[dict[str, Any]] = []
    normalized: list[dict[str, Any]] = []
    hypotheses: list[dict[str, Any]] = []
    experiments: list[dict[str, Any]] = []
    reports: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    refined: list[dict[str, Any]] = []
    monitor_examples: list[dict[str, Any]] = []
    policy_examples: list[dict[str, Any]] = []
    preference_pairs: list[dict[str, Any]] = []
    operational_errors: list[dict[str, Any]] = list(ingest_errors or [])

    for case in cases:
        audit_id = str(case["audit_id"])
        case_experiments = sorted(
            store.list_experiments(audit_id), key=lambda item: str(item["experiment_id"])
        )
        all_hypotheses = store.list_hypotheses(audit_id)
        active_hypotheses = [item for item in all_hypotheses if item.get("active") is True]
        case_events = store.list_events(audit_id)
        provenance = _source_provenance(case)

        normalized.append(sanitize_for_export(case["normalized"]))
        for item in all_hypotheses:
            hypothesis = sanitize_for_export(
                {
                    **item,
                    "schema_version": "audit-hypothesis/v1",
                    "record_id": stable_id(
                        "hrec", audit_id, item.get("hypothesis_id"), item.get("revision")
                    ),
                    "audit_id": audit_id,
                    "provenance": provenance,
                }
            )
            hypotheses.append(hypothesis)
        for experiment in case_experiments:
            exported_experiment = sanitize_for_export(
                {
                    **experiment,
                    "schema_version": "audit-experiment/v1",
                    "record_id": experiment["experiment_id"],
                    "provenance": provenance,
                }
            )
            experiments.append(exported_experiment)
            result = experiment.get("result") if isinstance(experiment.get("result"), Mapping) else {}
            if experiment.get("status") in {"failed", "censored", "cancelled"}:
                operational_errors.append(
                    {
                        "schema_version": "audit-experiment-error/v1",
                        "audit_id": audit_id,
                        "trajectory_id": case["trajectory_id"],
                        "experiment_id": experiment["experiment_id"],
                        "status": experiment.get("status"),
                        "error": result.get("error") or {"type": "unknown", "message": "no error payload"},
                        "source": provenance,
                    }
                )
            matched_control = _matched_neutral_failure(experiment, case_experiments)
            if experiment.get("arm") == "treatment" and _verified_strict_success(experiment):
                refined.append(_make_refined(case, experiment, matched_control))
            if experiment.get("status") == "completed":
                policy_examples.append(_make_policy_example(case, experiment, matched_control))

        for event in case_events:
            events.append(
                sanitize_for_export(
                    {
                        **event,
                        "schema_version": "audit-event/v1",
                        "event_id": stable_id(
                            "evt",
                            audit_id,
                            event.get("event_seq"),
                            event.get("event_type"),
                            event.get("payload"),
                        ),
                        "provenance": provenance,
                    }
                )
            )

        active_ids = [str(item["hypothesis_id"]) for item in active_hypotheses]
        final = sanitize_for_export(case.get("final")) if case.get("final") is not None else None
        audit_record = sanitize_for_export(
            {
                "schema_version": "audit-record/v2",
                "record_id": stable_id("arec", audit_id),
                "audit_id": audit_id,
                "trajectory_id": case["trajectory_id"],
                "source": case["source"],
                "status": case["status"],
                "replay_tier": case["replay_tier"],
                "budget": case["budget"],
                "usage": Usage.from_dict(case["usage"]).to_dict(),
                "pi_session_path": case["pi_session_path"],
                "active_hypothesis_ids": active_ids,
                "hypothesis_ids": active_ids,
                "experiment_ids": [item["experiment_id"] for item in case_experiments],
                "report_id": final.get("report_id") if isinstance(final, Mapping) else None,
                "final": final,
                "created_at": case["created_at"],
                "updated_at": case["updated_at"],
                "provenance": provenance,
            }
        )
        audits.append(audit_record)
        if isinstance(final, Mapping):
            reports.append(
                sanitize_for_export(
                    {
                        **final,
                        "schema_version": final.get("schema_version", "audit-report/v2"),
                        "report_id": final.get("report_id") or stable_id("report", final),
                        "provenance": provenance,
                    }
                )
            )
        monitor = _make_monitor_example(case, active_hypotheses, case_experiments)
        if monitor is not None:
            monitor_examples.append(monitor)
        preference_pairs.extend(_make_preference_pairs(case, case_experiments))

        if case.get("status") == "error":
            operational_errors.append(
                {
                    "schema_version": "audit-case-error/v1",
                    "audit_id": audit_id,
                    "trajectory_id": case["trajectory_id"],
                    "error": {"type": "audit_case_error", "message": "case ended in error status"},
                    "source": provenance,
                }
            )

    record_sets = {
        "audits.jsonl": sorted(audits, key=lambda item: item["audit_id"]),
        "normalized_trajectories.jsonl": sorted(
            normalized, key=lambda item: str(item.get("trajectory_id"))
        ),
        "hypotheses.jsonl": sorted(hypotheses, key=lambda item: item["record_id"]),
        "experiments.jsonl": sorted(experiments, key=lambda item: item["record_id"]),
        "audit_reports.jsonl": sorted(reports, key=lambda item: str(item["report_id"])),
        "audit_events.jsonl": sorted(events, key=lambda item: (item["audit_id"], item["event_seq"])),
        "refined_trajectories.jsonl": sorted(refined, key=lambda item: item["refined_id"]),
        "monitor_examples.jsonl": sorted(monitor_examples, key=lambda item: item["example_id"]),
        "policy_examples.jsonl": sorted(policy_examples, key=lambda item: item["example_id"]),
        "preference_pairs.jsonl": sorted(preference_pairs, key=lambda item: item["pair_id"]),
    }
    file_manifest: dict[str, dict[str, Any]] = {}
    counts: dict[str, int] = {}
    for filename, records in record_sets.items():
        path = root / filename
        count = _write_jsonl_atomic(path, records)
        key = filename.removesuffix(".jsonl")
        counts[key] = count
        file_manifest[filename] = {
            "path": filename,
            "records": count,
            "bytes": path.stat().st_size,
            "sha256": _file_sha256(path),
        }
    errors_manifest = write_errors_jsonl(root / "errors.jsonl", operational_errors)
    counts["errors"] = int(errors_manifest["records"])
    file_manifest["errors.jsonl"] = errors_manifest

    status_counts = Counter(str(item["status"]) for item in audits)
    quality_gate_counts: dict[str, dict[str, int]] = {}
    for name, records in (
        ("monitor_examples", monitor_examples),
        ("policy_examples", policy_examples),
        ("preference_pairs", preference_pairs),
        ("refined_trajectories", refined),
    ):
        quality_gate_counts[name] = {
            "eligible": sum(
                1
                for item in records
                if isinstance(item.get("quality_gate"), Mapping)
                and item["quality_gate"].get("eligible") is True
            ),
            "total": len(records),
        }
    metadata = build_run_meta(
        store=store,
        file_manifest=file_manifest,
        counts=counts,
        status_counts=status_counts,
        quality_gate_counts=quality_gate_counts,
        cases=cases,
        run_meta=run_meta,
    )
    _write_json_atomic(root / "run_meta.json", metadata)
    write_export_report(root / "export_report.md", metadata)
    return metadata


__all__ = [
    "build_run_meta",
    "export_store",
    "render_export_report",
    "sanitize_for_export",
    "write_errors_jsonl",
    "write_export_report",
]
