"""Compile auditor judgments and persisted execution evidence into one report."""

from __future__ import annotations

import math
from typing import Any

from .evidence import baseline_evidence, causal_status, mapping, verified

CAUSAL_STATUSES = frozenset({"confirmed_causal", "supported_causal", "recoverable_not_causal", "inconclusive", "infra_censored", "not_testable"})
PROTOCOL_VERSION = "trajectory-audit-protocol/v1"
_NULL_TOKENS = frozenset({"", "null", "none", "undefined"})


def optional_identifier(value: Any) -> str | None:
    """Treat JSON null, and the empty string Pi's anyOf coercion emits for null, as unknown.

    Integer 0 stays ``"0"``. It is a real step id, not a stand-in for unknown.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    text = str(value).strip()
    if text.lower() in _NULL_TOKENS:
        return None
    return text


def compile_report(case: dict[str, Any], params: dict[str, Any], experiments: list[dict[str, Any]]) -> dict[str, Any]:
    normalized = case["normalized"]
    steps = {str(item["step_id"]): item for item in normalized.get("trajectory", {}).get("steps", [])}
    boundaries = {str(item["boundary_id"]): item for item in normalized.get("boundaries", [])}
    root = mapping(params.get("root_cause"))
    temporal = mapping(params.get("temporal_labels"))
    uncertainty = list(params.get("uncertainty", params.get("remaining_uncertainty")) or [])
    labels: dict[str, Any] = {}
    for name in ("responsible_step_id", "onset_step_id", "manifestation_step_id", "first_detectable_step_id"):
        value = optional_identifier(params.get(name, temporal.get(name)))
        if value is not None and value not in steps:
            raise ValueError(f"{name} cites an unknown trajectory step")
        labels[name] = value
    if labels["responsible_step_id"] is None:
        uncertainty.append("responsible_step_unknown")
    ordered = {key: index for index, key in enumerate(steps)}
    onset, manifestation = labels["onset_step_id"], labels["manifestation_step_id"]
    if onset is not None and manifestation is not None and ordered[onset] > ordered[manifestation]:
        raise ValueError("onset_step_id must not follow manifestation_step_id")
    confidence = float(params.get("confidence", root.get("confidence", 0.0)))
    if not math.isfinite(confidence) or not 0 <= confidence <= 1:
        raise ValueError("confidence must be finite and between zero and one")
    supporting_steps = [
        identifier
        for identifier in (optional_identifier(value) for value in params.get("supporting_step_ids") or [])
        if identifier is not None
    ]
    if any(value not in steps for value in supporting_steps):
        raise ValueError("final report cites an unknown trajectory step")
    cited = list(params.get("supporting_experiment_ids") or [])
    known = {item["experiment_id"]: item for item in experiments}
    if any(value not in known for value in cited):
        raise ValueError("final report cites an unknown experiment")
    testable = any(item.get("replayable") is True for item in boundaries.values())
    outcome = mapping(normalized.get("outcome"))
    status = causal_status(outcome, experiments, testable=testable)
    # Evidence fields are compiled by the host, never accepted from LLM text.
    def result_view(item: dict[str, Any]) -> dict[str, Any]:
        result = mapping(item.get("result"))
        return {"experiment_id": item["experiment_id"], "status": item.get("status"),
                "matched_group_id": item.get("matched_group_id"), "spec": item.get("spec"),
                **{key: result.get(key) for key in ("verification", "baseline", "recovery", "fidelity", "intervention_requested", "intervention_transported", "intervention_applied", "intervention_effective", "intervention_evidence", "matching", "error")}}
    recovered = [str(mapping(item.get("spec")).get("boundary_id")) for item in experiments if item.get("arm") == "treatment" and verified(item, True)]
    recovered = [value for value in recovered if value in boundaries and baseline_evidence(outcome).get("is_correct") is False]
    last = max(recovered, key=lambda value: ordered.get(str(boundaries[value].get("step_id")), -1), default=None)
    requested_last = optional_identifier(
        params.get("last_recoverable_boundary_id", temporal.get("last_recoverable_boundary_id"))
    )
    if requested_last is not None and requested_last != last:
        raise ValueError("last_recoverable_boundary_id must be the latest tested boundary with verified treatment success")
    if last is not None:
        uncertainty.append("last_recoverable_boundary_is_latest_observed_not_global_limit")
    if any(item.get("status") in {"censored", "failed", "cancelled"} for item in experiments):
        uncertainty.append("some_experiments_infra_censored")
    if any(mapping(mapping(item.get("result")).get("matching")).get("seed_note") for item in experiments):
        uncertainty.append("replay_rng_seed_not_attested; matched_seed_is_pairing_identifier")
    failure_type = str(params.get("failure_type", root.get("failure_type")) or "UNKNOWN")
    responsible = steps.get(labels["responsible_step_id"], {})
    return {
        **params, "schema_version": "audit-report/v2", "protocol_version": PROTOCOL_VERSION,
        "audit_id": case["audit_id"], "trajectory_id": case["trajectory_id"],
        "failure_type": failure_type, **labels, "last_recoverable_boundary_id": last,
        "causal_status": status, "confidence": confidence,
        "supporting_step_ids": supporting_steps, "supporting_experiment_ids": cited,
        "control_result": {item["experiment_id"]: result_view(item) for item in experiments if item.get("arm") == "control"},
        "treatment_result": {item["experiment_id"]: result_view(item) for item in experiments if item.get("arm") == "treatment"},
        "prefix_fidelity": {item["experiment_id"]: mapping(item.get("result")).get("fidelity", {}) for item in experiments},
        "verifier_evidence": {"baseline": baseline_evidence(outcome), "experiments": {item["experiment_id"]: mapping(item.get("result")).get("verification", {}) for item in experiments}},
        "uncertainty": list(dict.fromkeys(uncertainty)),
        "localization": {"responsible_agent_id": responsible.get("agent_id", responsible.get("agent_name")), "source_step_refs": responsible.get("raw_event_refs", [])},
        "root_cause": {**root, "failure_type": failure_type, "confidence": confidence},
        "temporal_labels": {**labels, "last_recoverable_boundary_id": last},
        "remaining_uncertainty": list(dict.fromkeys(uncertainty)),
    }
