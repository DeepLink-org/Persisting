"""Scientific evidence contracts. Missing evidence must never become success."""

from __future__ import annotations

import json
import re
from typing import Any, Mapping


def mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def verifier_evidence(container: Mapping[str, Any], parent: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Read evaluator metadata, not task ground truth or a reference patch.

    SWE test results require completed execution and coverage of every expected
    test. A reported `correct` bit alone is retained only as an untrusted claim.
    Other harnesses can supply an explicit verification contract or evaluation.
    """
    parent = parent or {}
    extra = mapping(container.get("extra"))
    raw = mapping(extra.get("eval_raw_data")) or mapping(container.get("eval_raw_data"))
    evaluation = mapping(container.get("evaluation"))
    explicit = mapping(container.get("verification"))
    data = raw or explicit or evaluation
    report = mapping(data.get("report"))
    spec = mapping(data.get("test_spec"))
    statuses = mapping(report.get("tests_status")) or mapping(data.get("tests_status"))
    correct = next((value for value in (
        container.get("correct"), container.get("is_correct"), data.get("is_correct"),
        data.get("resolved"), parent.get("correct"),
    ) if isinstance(value, bool)), None)
    rc = data.get("pytest_returncode", data.get("returncode"))
    timeout = data.get("timed_out", container.get("timed_out"))
    output = str(data.get("test_output") or "")
    reasons: list[str] = []
    expected: dict[str, list[str]] = {}
    for group in ("FAIL_TO_PASS", "PASS_TO_PASS"):
        names = spec.get(group, data.get(group))
        if isinstance(names, str):
            try:
                names = json.loads(names)
            except ValueError:
                names = None
        section = mapping(statuses.get(group))
        expected[group] = list(names) if isinstance(names, list) else list(section.get("success") or []) + list(section.get("failure") or [])
    if correct is None:
        reasons.append("missing_boolean_outcome")
    if not data:
        reasons.append("missing_verifier_evidence")
    if data.get("valid") is False or data.get("completed") is False:
        reasons.append("verifier_incomplete")
    if timeout is True:
        reasons.append("verifier_timeout")
    if data.get("error") or container.get("status") in {"eval_error", "run_error", "run_error_or_eval_error", "error"}:
        reasons.append("verifier_or_environment_error")
    if isinstance(rc, int) and (rc < 0 or rc not in (0, 1)):
        reasons.append("invalid_test_returncode")
    if data.get("output_complete") is False or data.get("output_truncated") is True:
        reasons.append("incomplete_test_output")
    if raw:
        if raw.get("completed") is not True:
            reasons.append("completion_not_attested")
        if type(rc) is not int:
            reasons.append("missing_test_returncode")
        if not expected["FAIL_TO_PASS"] and not expected["PASS_TO_PASS"]:
            reasons.append("missing_test_inventory")
        for group, names in expected.items():
            section = mapping(statuses.get(group))
            observed = set(section.get("success") or []) | set(section.get("failure") or [])
            if set(names) - observed:
                reasons.append(f"incomplete_test_status:{group}")
        if not output.strip():
            reasons.append("missing_test_output")
    if report.get("evaluation_source") == "agentcompass_pytest_fallback":
        observed_names = set()
        for line in output.splitlines():
            match = re.match(r"\s*(?:(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\s+(\S+)|(\S+)\s+(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)(?:\s|$))", line)
            if match:
                observed_names.add(match.group(2) or match.group(3))
        for names in expected.values():
            for name in names:
                if not any(name == seen or name.endswith("/" + seen) or seen.endswith("/" + name) for seen in observed_names):
                    reasons.append("incomplete_fallback_output")
    if data.get("missing_tests") or report.get("missing_tests"):
        reasons.append("incomplete_test_output")
    if correct is True and (rc == 1 or any(mapping(section).get("failure") for section in statuses.values())):
        reasons.append("inconsistent_success_claim")
    patch_applied = data.get("patch_applied")
    if patch_applied is False:
        reasons.append("patch_apply_failed")
    patch = str(container.get("final_answer") or "")
    patch_files = list(dict.fromkeys(re.findall(r"^diff --git a/(.*?) b/.*$", patch, re.MULTILINE)))
    modified_files = data.get("modified_files")
    failed = [str(name) for section in statuses.values() for name in mapping(section).get("failure") or []]
    summary = str(data.get("error") or "") or "\n".join(failed)
    if not summary:
        summary = "\n".join(line for line in output.splitlines() if re.search(r"FAILED|ERROR|Error:|failed|timed out", line))
    return {
        "schema_version": "verifier-evidence/v1",
        "valid": not reasons,
        "is_correct": correct if not reasons else None,
        "reported_is_correct": correct,
        **expected,
        "tests_status": statuses,
        "failure_summary": summary[-6000:],
        "test_output_tail": output[-12000:],
        "test_output_tail_truncated": len(output) > 12000,
        "pytest_returncode": rc,
        "timed_out": timeout,
        "output_complete": not any("output" in reason or "test_status" in reason for reason in reasons) if raw else data.get("output_complete"),
        "modified_files": modified_files if isinstance(modified_files, list) else None,
        "modified_files_source": "verifier_workspace" if isinstance(modified_files, list) else None,
        "submitted_patch_files": patch_files,
        "patch_applied": patch_applied if isinstance(patch_applied, bool) else None,
        "patch_apply_returncode": data.get("patch_apply_returncode"),
        "invalid_reasons": list(dict.fromkeys(reasons)),
        "verifier_calls": 1 if data else 0,
    }


def baseline_evidence(outcome: Mapping[str, Any]) -> dict[str, Any]:
    evidence = mapping(outcome.get("verification"))
    if evidence:
        rc = evidence.get("pytest_returncode", evidence.get("returncode"))
        valid = (evidence.get("valid") is True and isinstance(evidence.get("is_correct"), bool)
                 and evidence.get("timed_out") is not True and not evidence.get("invalid_reasons")
                 and (rc is None or type(rc) is int and rc in (0, 1)))
        return {**evidence, "valid": valid, "is_correct": evidence.get("is_correct") if valid else None}
    valid = outcome.get("valid") is True and isinstance(outcome.get("is_correct"), bool)
    return {"valid": valid, "is_correct": outcome.get("is_correct") if valid else None,
            "invalid_reasons": [] if valid else ["baseline_verifier_not_validated"]}


def strict_fidelity(fidelity: Mapping[str, Any]) -> bool:
    strict = fidelity.get("strict_fidelity", fidelity.get("strict")) is True
    counts = [fidelity.get(key) for key in ("replayed_tool_calls", "exact_observations", "different_observations")]
    if any(value is not None for value in counts):
        return strict and all(type(value) is int and value >= 0 for value in counts) and counts[0] == counts[1] and counts[2] == 0
    return strict  # Exact snapshot adapters may attest state instead of tool counts.


def intervention_applied(experiment: Mapping[str, Any]) -> bool:
    result = mapping(experiment.get("result"))
    return result.get("intervention_requested") is True and result.get("intervention_transported") is True and result.get("intervention_applied") is True


def matched_key(experiment: Mapping[str, Any]) -> tuple[Any, ...]:
    spec = mapping(experiment.get("spec"))
    return (experiment.get("matched_group_id"), spec.get("boundary_id"), spec.get("seed"), spec.get("trial_index"),
            json.dumps(spec.get("execution_budget") or {}, sort_keys=True))


def verified(experiment: Mapping[str, Any], correct: bool, *, strict: bool = False) -> bool:
    result = mapping(experiment.get("result"))
    verification = mapping(result.get("verification"))
    return (experiment.get("status") == "completed" and verification.get("valid") is True
            and verification.get("is_correct") is correct
            and (not strict or strict_fidelity(mapping(result.get("fidelity")))))


def causal_status(outcome: Mapping[str, Any], experiments: list[dict[str, Any]], *, testable: bool) -> str:
    baseline = baseline_evidence(outcome)
    if not baseline["valid"]:
        return "infra_censored"
    if baseline["is_correct"] is True:
        return "not_testable"
    treatments = [item for item in experiments if item.get("arm") == "treatment" and verified(item, True) and mapping(mapping(item.get("spec")).get("intervention")).get("type") in {"reconsider", "diagnostic_hint"}]
    controls = [item for item in experiments if item.get("arm") == "control" and mapping(mapping(item.get("spec")).get("intervention")).get("type") == "neutral_continue" and verified(item, False)]
    pairs = [(c, t) for c in controls for t in treatments if matched_key(c) == matched_key(t) and c.get("matched_group_id") and intervention_applied(t)]
    if any(verified(c, False, strict=True) and verified(t, True, strict=True) for c, t in pairs):
        return "confirmed_causal"
    if pairs:
        return "supported_causal"
    if any(item.get("status") in {"censored", "failed", "cancelled"} or (item.get("status") == "completed" and mapping(mapping(item.get("result")).get("verification")).get("valid") is not True) for item in experiments):
        return "infra_censored"
    if treatments:
        return "recoverable_not_causal"
    return "inconclusive" if testable or experiments else "not_testable"
