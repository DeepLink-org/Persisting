"""Read-only normalization of heterogeneous agent trajectories.

The normalizer deliberately does not import any harness implementation.  Its
output is a small ACTF-compatible representation wrapped in the audit schema;
native records remain immutable and are addressed through provenance hashes.
All trace text must be treated as untrusted model/environment content.
"""

from __future__ import annotations

from datetime import date, datetime
import json
import re
from typing import Any, Iterable, Mapping
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .db_source import OPENHANDS_NATIVE_FORMAT
from ..core.ids import canonical_sha256, stable_id


SCHEMA_VERSION = "audit-trajectory/v1"
NORMALIZER_VERSION = "3"

_MINI_SUBMISSION_PREFIX = "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"
_MINI_NOT_EXECUTED_MARKER = "action was not executed"


class TrajectoryNormalizationError(ValueError):
    """Base class for records that cannot be normalized safely."""


class UnknownTrajectoryFormatError(TrajectoryNormalizationError):
    """Raised when no supported trajectory signature is present."""


class MissingTrajectoryError(TrajectoryNormalizationError):
    """Raised when a recognized wrapper has no usable trajectory payload."""


_OPENHANDS_KINDS = {
    "ActionEvent",
    "MessageEvent",
    "ObservationEvent",
    "SystemPromptEvent",
}
_SECRET_KEYS = {
    "api_key",
    "apikey",
    "access_key",
    "access_token",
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
    "token",
}
_SECRET_QUERY_KEYS = {
    "access_key",
    "access_token",
    "api_key",
    "apikey",
    "auth",
    "authorization",
    "key",
    "password",
    "secret",
    "signature",
    "token",
}
_VERIFIER_ONLY_KEYS = {
    "answer_key",
    "gold",
    "gold_answer",
    "gold_patch",
    "gold_program",
    "gold_program_name",
    "ground_truth",
    "oracle",
    "oracle_answer",
    "reference_answer",
}
_ASSIGNMENT_SECRET_RE = re.compile(
    r"(?i)(\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|password|passwd|"
    r"client[_-]?secret)\b\s*[:=]\s*)([^\s,;]+)"
)
_BEARER_RE = re.compile(r"(?i)(\bBearer\s+)[A-Za-z0-9._~+/=-]+")
_URL_WITH_USERINFO_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^\s/@:]+):([^\s/@]+)@")


def _normalized_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value).strip().lower()).strip("_")


def _is_secret_key(key: Any) -> bool:
    normalized = _normalized_key(key)
    return normalized in _SECRET_KEYS or normalized.endswith("_password") or normalized.endswith("_token")


def _is_verifier_only_key(key: Any) -> bool:
    normalized = _normalized_key(key)
    return (
        normalized in _VERIFIER_ONLY_KEYS
        or normalized.startswith("ground_truth_")
        or normalized.startswith("oracle_")
        or normalized.startswith("gold_answer_")
    )


def _sanitize_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
    except ValueError:
        return value
    if not parsed.scheme or not parsed.netloc:
        return value
    hostname = parsed.hostname or ""
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    try:
        parsed_port = parsed.port
    except ValueError:
        parsed_port = None
    port = f":{parsed_port}" if parsed_port is not None else ""
    userinfo = "[REDACTED]@" if parsed.username is not None or parsed.password is not None else ""
    query = urlencode(
        [
            (key, "[REDACTED]" if _normalized_key(key) in _SECRET_QUERY_KEYS else item)
            for key, item in parse_qsl(parsed.query, keep_blank_values=True)
        ]
    )
    return urlunsplit((parsed.scheme, f"{userinfo}{hostname}{port}", parsed.path, query, parsed.fragment))


def _sanitize_string(value: str) -> str:
    value = _URL_WITH_USERINFO_RE.sub(r"\1[REDACTED]@", value)
    value = _ASSIGNMENT_SECRET_RE.sub(r"\1[REDACTED]", value)
    value = _BEARER_RE.sub(r"\1[REDACTED]", value)
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", value):
        value = _sanitize_url(value)
    return value


def _sanitize(value: Any, *, field_name: str = "", stats: dict[str, int] | None = None) -> Any:
    """Return JSON-compatible data with secrets and verifier-only values removed."""

    stats = stats if stats is not None else {"secret_fields": 0, "verifier_only_fields": 0}
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            text_key = str(key)
            if _is_verifier_only_key(text_key):
                stats["verifier_only_fields"] = stats.get("verifier_only_fields", 0) + 1
                continue
            if _is_secret_key(text_key):
                stats["secret_fields"] = stats.get("secret_fields", 0) + 1
                cleaned[text_key] = "[REDACTED]"
                continue
            cleaned[text_key] = _sanitize(item, field_name=text_key, stats=stats)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_sanitize(item, field_name=field_name, stats=stats) for item in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, str):
        if _normalized_key(field_name) in {"base_url", "url", "endpoint"}:
            return _sanitize_url(value)
        return _sanitize_string(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _sanitize_string(str(value))


def _sensitive_presence(value: Any) -> tuple[bool, bool]:
    ground_truth = False
    oracle = False
    if isinstance(value, Mapping):
        for key, item in value.items():
            normalized = _normalized_key(key)
            if normalized.startswith("ground_truth") or normalized.startswith("gold") or normalized in {
                "answer_key",
                "reference_answer",
            }:
                ground_truth = True
            if normalized == "oracle" or normalized.startswith("oracle_"):
                oracle = True
            nested_ground_truth, nested_oracle = _sensitive_presence(item)
            ground_truth = ground_truth or nested_ground_truth
            oracle = oracle or nested_oracle
    elif isinstance(value, (list, tuple)):
        for item in value:
            nested_ground_truth, nested_oracle = _sensitive_presence(item)
            ground_truth = ground_truth or nested_ground_truth
            oracle = oracle or nested_oracle
    return ground_truth, oracle


def _is_actf(value: Any) -> bool:
    if not isinstance(value, Mapping) or not isinstance(value.get("steps"), list):
        return False
    schema = str(value.get("schema_version") or "")
    if schema.upper().startswith("ACTF"):
        return True
    return all(
        isinstance(step, Mapping) and ("assistant_content" in step or "step_id" in step)
        for step in value.get("steps") or []
    )


def _is_openhands_events(value: Any) -> bool:
    if not isinstance(value, list) or not value:
        return False
    kinds = {str(item.get("kind") or "") for item in value if isinstance(item, Mapping)}
    return bool(kinds & _OPENHANDS_KINDS) and all(
        isinstance(item, Mapping) for item in value
    )


def _openhands_events_from_wrapper(value: Mapping[str, Any]) -> list[dict[str, Any]] | None:
    candidates: list[Any] = [value.get("events"), value.get("history")]
    for container_name in ("state", "payload", "result"):
        container = value.get(container_name)
        if isinstance(container, Mapping):
            candidates.extend((container.get("events"), container.get("history")))
    trajectory = value.get("trajectory")
    if isinstance(trajectory, list):
        candidates.append(trajectory)
    for candidate in candidates:
        if _is_openhands_events(candidate):
            return [dict(item) for item in candidate]
    return None


def _is_mini_native(value: Any) -> bool:
    if not isinstance(value, Mapping) or not isinstance(value.get("messages"), list):
        return False
    trajectory_format = str(value.get("trajectory_format") or "").lower()
    if "mini-swe-agent" in trajectory_format or "mini_swe_agent" in trajectory_format:
        return True
    info = value.get("info")
    return isinstance(info, Mapping) and any(
        key in info for key in ("mini_version", "exit_status", "submission", "model_stats")
    )


def _detail_attempts(value: Any) -> Mapping[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    attempts = value.get("attempts")
    if not isinstance(attempts, Mapping):
        return None
    for attempt in attempts.values():
        if not isinstance(attempt, Mapping):
            continue
        artifacts = attempt.get("artifacts")
        native = artifacts.get("mini_swe_agent_raw_trajectory") if isinstance(artifacts, Mapping) else None
        if _is_mini_native(native) or _is_actf(attempt.get("trajectory")):
            return attempts
    return None


def _is_science_pi(value: Any) -> bool:
    if not isinstance(value, Mapping):
        return False
    benchmark = str(value.get("benchmark") or "").lower()
    harness = str(value.get("harness") or "").lower()
    has_native = any(key in value for key in ("pi_events", "replay_tool_calls", "workspace_checkpoints"))
    has_history = isinstance(value.get("history"), list)
    return has_native or (has_history and (harness == "pi" or "scienceagentbench" in benchmark))


def detect_format(raw: Any) -> str:
    """Detect a supported raw trajectory format without reading external state."""

    if _is_openhands_events(raw):
        return "openhands_native"
    if _is_actf(raw):
        return "actf"
    if _is_mini_native(raw):
        return "mini_swe_agent_native"
    if isinstance(raw, Mapping):
        if _detail_attempts(raw) is not None:
            return "agentcompass_mini_swe_detail"
        if _is_science_pi(raw):
            return "science_pi"
        if _openhands_events_from_wrapper(raw) is not None:
            return "openhands_native"
    raise UnknownTrajectoryFormatError("record does not match Science/Pi, mini-swe-agent, OpenHands, or ACTF")


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.replace("\r\n", "\n").replace("\r", "\n")
    if isinstance(value, list):
        parts = [_text(item) for item in value]
        return "\n".join(part for part in parts if part)
    if isinstance(value, Mapping):
        for key in ("text", "message", "content"):
            if key in value:
                return _text(value.get(key))
    return json.dumps(_sanitize(value), ensure_ascii=False, default=str)


def _json_arguments(value: Any) -> Any:
    if not isinstance(value, str):
        return value if value is not None else {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {"raw": value}
    return parsed


def _event_ref(index: int, event: Mapping[str, Any], event_type: str | None = None) -> dict[str, Any]:
    identifier = event.get("id") or event.get("event_id") or event.get("tool_call_id") or event.get("toolCallId")
    result: dict[str, Any] = {
        "source_index": index,
        "event_type": str(event_type or event.get("kind") or event.get("type") or "unknown"),
    }
    if identifier is not None:
        result["event_id"] = str(identifier)
    return result


def _empty_assistant() -> dict[str, Any]:
    return {"content": "", "reasoning_content": "", "tool_calls": []}


def _new_step(
    step_id: int,
    *,
    system_prompt: Any = "",
    user_content: Any = "",
    content: Any = "",
    reasoning: Any = "",
    tool_calls: list[dict[str, Any]] | None = None,
    observation: list[dict[str, Any]] | None = None,
    metric: Mapping[str, Any] | None = None,
    started_at: Any = None,
    finished_at: Any = None,
    raw_event_refs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "step_id": step_id,
        "system_prompt": _text(system_prompt),
        "user_content": _text(user_content),
        "assistant_content": {
            "content": _text(content),
            "reasoning_content": _text(reasoning),
            "tool_calls": tool_calls or [],
        },
        "tools": [],
        "observation": observation or [],
        "metric": dict(metric or {}),
        "started_at": started_at,
        "finished_at": finished_at,
        "raw_event_refs": raw_event_refs or [],
    }


def _pi_message_parts(message: Mapping[str, Any]) -> tuple[str, str, list[dict[str, Any]]]:
    content = message.get("content")
    if isinstance(content, str):
        return content, "", []
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, Mapping):
            text_parts.append(_text(part))
            continue
        part_type = str(part.get("type") or "")
        if part_type in {"thinking", "reasoning"}:
            reasoning_parts.append(_text(part.get("thinking") or part.get("text") or part.get("content")))
        elif part_type in {"toolCall", "tool_call", "function_call"}:
            tool_calls.append(
                {
                    "id": str(part.get("id") or part.get("toolCallId") or ""),
                    "type": "function",
                    "function": {
                        "name": str(part.get("name") or part.get("toolName") or ""),
                        "arguments": _json_arguments(part.get("arguments") or part.get("args") or {}),
                    },
                }
            )
        else:
            text_parts.append(_text(part.get("text") or part.get("content")))
    return "\n".join(filter(None, text_parts)), "\n".join(filter(None, reasoning_parts)), tool_calls


def _normalize_pi(record: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    events = record.get("pi_events") if isinstance(record.get("pi_events"), list) else []
    steps: list[dict[str, Any]] = []
    refs = [_event_ref(index, event) for index, event in enumerate(events) if isinstance(event, Mapping)]
    system_prompt = ""
    user_content = str(record.get("prompt") or "")
    by_call_id: dict[str, dict[str, Any]] = {}

    for index, event in enumerate(events):
        if not isinstance(event, Mapping):
            continue
        ref = _event_ref(index, event)
        event_type = str(event.get("type") or "")
        message = event.get("message")
        if isinstance(message, Mapping):
            role = str(message.get("role") or "")
            if role == "system":
                system_prompt = _text(message.get("content"))
                continue
            if role == "user":
                user_content = _text(message.get("content"))
                continue
            if role == "assistant":
                content, reasoning, tool_calls = _pi_message_parts(message)
                step = _new_step(
                    len(steps) + 1,
                    system_prompt=system_prompt,
                    user_content=user_content,
                    content=content,
                    reasoning=reasoning,
                    tool_calls=tool_calls,
                    metric=message.get("usage") if isinstance(message.get("usage"), Mapping) else {},
                    started_at=event.get("timestamp") or message.get("timestamp"),
                    finished_at=event.get("timestamp") or message.get("timestamp"),
                    raw_event_refs=[ref],
                )
                steps.append(step)
                user_content = ""
                for tool_call in tool_calls:
                    call_id = str(tool_call.get("id") or "")
                    if call_id:
                        by_call_id[call_id] = step
                continue
        if event_type.startswith("tool_execution"):
            call_id = str(event.get("toolCallId") or "")
            step = by_call_id.get(call_id) or (steps[-1] if steps else None)
            if step is None:
                tool_call = {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": str(event.get("toolName") or ""),
                        "arguments": _json_arguments(event.get("args") or {}),
                    },
                }
                step = _new_step(len(steps) + 1, tool_calls=[tool_call], raw_event_refs=[])
                steps.append(step)
                if call_id:
                    by_call_id[call_id] = step
            step["raw_event_refs"].append(ref)
            if event_type.endswith("end"):
                step["observation"].append(
                    {"content": _text(event.get("result")), "is_error": bool(event.get("isError", False))}
                )

    if not steps:
        history = record.get("history") if isinstance(record.get("history"), list) else []
        refs = [_event_ref(index, item, "history") for index, item in enumerate(history) if isinstance(item, Mapping)]
        for index, item in enumerate(history):
            if not isinstance(item, Mapping):
                continue
            ref = _event_ref(index, item, "history")
            if str(item.get("role") or "") == "assistant":
                steps.append(
                    _new_step(
                        len(steps) + 1,
                        system_prompt=system_prompt,
                        user_content=user_content,
                        content=item.get("content"),
                        metric=item.get("usage") if isinstance(item.get("usage"), Mapping) else {},
                        raw_event_refs=[ref],
                    )
                )
                user_content = ""
            elif item.get("tool_name"):
                step = steps[-1] if steps else _new_step(1)
                if not steps:
                    steps.append(step)
                step["assistant_content"]["tool_calls"].append(
                    {
                        "id": str(item.get("tool_call_id") or ""),
                        "type": "function",
                        "function": {
                            "name": str(item.get("tool_name") or ""),
                            "arguments": _json_arguments(item.get("args") or {}),
                        },
                    }
                )
                step["observation"].append(
                    {"content": _text(item.get("content")), "is_error": bool(item.get("is_error", False))}
                )
                step["raw_event_refs"].append(ref)

    if not steps:
        replay_calls = record.get("replay_tool_calls") if isinstance(record.get("replay_tool_calls"), list) else []
        for index, call in enumerate(replay_calls):
            if not isinstance(call, Mapping):
                continue
            steps.append(
                _new_step(
                    len(steps) + 1,
                    tool_calls=[{
                        "id": str(call.get("tool_call_id") or call.get("id") or ""),
                        "type": "function",
                        "function": {
                            "name": str(call.get("tool_name") or call.get("name") or ""),
                            "arguments": _json_arguments(call.get("args") or call.get("arguments") or {}),
                        },
                    }],
                    observation=[{
                        "content": _text(call.get("recorded_result_text") or call.get("result")),
                        "is_error": bool(call.get("recorded_is_error", False)),
                    }],
                    raw_event_refs=[_event_ref(index, call, "replay_tool_call")],
                )
            )
        refs = [_event_ref(index, call, "replay_tool_call") for index, call in enumerate(replay_calls) if isinstance(call, Mapping)]

    return {"schema_version": "ACTF_v1.0", "steps": steps, "raw_event_refs": refs}, _pi_capabilities(record)


def _pi_capabilities(record: Mapping[str, Any]) -> dict[str, Any]:
    checkpoints = record.get("workspace_checkpoints")
    has_commit = isinstance(checkpoints, list) and any(
        isinstance(item, Mapping)
        and item.get("commit")
        and (
            item.get("reason") == "before_tool"
            or item.get("event_type") == "tool_execution_start"
        )
        for item in checkpoints
    )
    has_snapshot_ref = has_commit and bool(record.get("workspace_git_dir"))
    replay_calls = record.get("replay_tool_calls")
    complete_prefix = isinstance(replay_calls, list) and bool(replay_calls) and all(
        isinstance(call, Mapping) and call.get("complete", True) is not False for call in replay_calls
    )
    if has_snapshot_ref:
        tier = "R0_exact_snapshot"
        reason = "workspace checkpoint commits and git directory are referenced"
    elif complete_prefix:
        tier = "R2_reconstructed_prefix"
        reason = "recorded tool calls can reconstruct a prefix, but determinism is unverified"
    else:
        tier = "R4_offline_only"
        reason = "trace content alone cannot restore execution state"
    return {
        "replay_tier": tier,
        "tier_reason": reason,
        "tier_verified": False,
        "has_state_anchors": has_snapshot_ref,
        "has_recorded_action_prefix": complete_prefix,
        "supported_interventions": [] if tier == "R4_offline_only" else ["neutral_continue", "reconsider"],
    }


def _mini_tool_calls(message: Mapping[str, Any]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for call in message.get("tool_calls") or []:
        if not isinstance(call, Mapping):
            continue
        function = call.get("function") if isinstance(call.get("function"), Mapping) else {}
        calls.append(
            {
                "id": str(call.get("id") or ""),
                "type": str(call.get("type") or "function"),
                "function": {
                    "name": str(function.get("name") or ""),
                    "arguments": _json_arguments(function.get("arguments") or {}),
                },
            }
        )
    for call in message.get("output") or []:
        if not isinstance(call, Mapping) or call.get("type") != "function_call":
            continue
        calls.append(
            {
                "id": str(call.get("call_id") or call.get("id") or ""),
                "type": "function",
                "function": {
                    "name": str(call.get("name") or ""),
                    "arguments": _json_arguments(call.get("arguments") or {}),
                },
            }
        )
    if calls:
        return calls
    extra = message.get("extra") if isinstance(message.get("extra"), Mapping) else {}
    for action_index, action in enumerate(extra.get("actions") or []):
        if not isinstance(action, Mapping):
            continue
        calls.append(
            {
                "id": str(action.get("tool_call_id") or action.get("id") or f"action-{action_index + 1}"),
                "type": "function",
                "function": {
                    "name": str(action.get("tool_name") or action.get("name") or "bash"),
                    "arguments": {
                        str(key): item
                        for key, item in action.items()
                        if key not in {"id", "tool_call_id", "tool_name", "name"}
                    },
                },
            }
        )
    return calls


def _normalize_mini_native(native: Mapping[str, Any]) -> dict[str, Any]:
    messages = [item for item in native.get("messages") or [] if isinstance(item, Mapping)]
    system_prompt = ""
    user_content = ""
    steps: list[dict[str, Any]] = []
    refs = [_event_ref(index, item, "message") for index, item in enumerate(messages)]
    for index, message in enumerate(messages):
        role = str(message.get("role") or "")
        if role == "system":
            system_prompt = _text(message.get("content"))
            continue
        if role == "user":
            user_content = _text(message.get("content"))
            continue
        if role == "tool" or message.get("type") == "function_call_output":
            if steps:
                steps[-1]["observation"].append({"content": _text(message.get("output") or message.get("content"))})
                steps[-1]["raw_event_refs"].append(_event_ref(index, message, "message"))
            continue
        if role != "assistant" and message.get("object") != "response":
            continue
        content = message.get("content")
        reasoning = message.get("reasoning_content")
        if message.get("object") == "response":
            content_parts: list[str] = []
            reasoning_parts: list[str] = []
            for item in message.get("output") or []:
                if not isinstance(item, Mapping):
                    continue
                if item.get("type") == "message":
                    content_parts.append(_text(item.get("content")))
                elif item.get("type") == "reasoning":
                    reasoning_parts.append(_text(item.get("summary") or item.get("content")))
            content = "\n".join(filter(None, content_parts))
            reasoning = "\n".join(filter(None, reasoning_parts))
        usage = message.get("usage")
        if not isinstance(usage, Mapping):
            response = message.get("extra", {}).get("response") if isinstance(message.get("extra"), Mapping) else None
            usage = response.get("usage") if isinstance(response, Mapping) and isinstance(response.get("usage"), Mapping) else {}
        steps.append(
            _new_step(
                len(steps) + 1,
                system_prompt=system_prompt,
                user_content=user_content,
                content=content,
                reasoning=reasoning,
                tool_calls=_mini_tool_calls(message),
                metric={
                    "prompt_tokens_len": usage.get("prompt_tokens") or usage.get("input_tokens"),
                    "completion_tokens_len": usage.get("completion_tokens") or usage.get("output_tokens"),
                },
                started_at=(message.get("extra") or {}).get("timestamp") if isinstance(message.get("extra"), Mapping) else None,
                finished_at=(message.get("extra") or {}).get("timestamp") if isinstance(message.get("extra"), Mapping) else None,
                raw_event_refs=[_event_ref(index, message, "message")],
            )
        )
        user_content = ""
    trajectory = {"schema_version": "ACTF_v1.0", "steps": steps, "raw_event_refs": refs}
    return trajectory


def _mini_action_command(tool_call: Mapping[str, Any]) -> str:
    function = tool_call.get("function") if isinstance(tool_call.get("function"), Mapping) else {}
    arguments = function.get("arguments")
    if isinstance(arguments, Mapping):
        return str(arguments.get("command") or "")
    if isinstance(arguments, str):
        try:
            decoded = json.loads(arguments)
        except json.JSONDecodeError:
            return ""
        if isinstance(decoded, Mapping):
            return str(decoded.get("command") or "")
    return ""


def _mini_termination(native: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(native, Mapping):
        return {}
    info = native.get("info") if isinstance(native.get("info"), Mapping) else {}
    exit_status = str(info.get("exit_status") or "").strip()
    if not exit_status and "submission" not in info:
        return {}
    submission = info.get("submission")
    return {
        "exit_status": exit_status or None,
        "terminal_submission_observed": exit_status == "Submitted",
        "submission_present": "submission" in info,
        "submission_nonempty": bool(submission),
    }


def _annotate_mini_submission_semantics(
    trajectory: dict[str, Any],
    native: Mapping[str, Any] | None,
) -> int:
    """Mark mini-SWE's synthetic post-Submitted tool result without rewriting it."""

    termination = _mini_termination(native)
    if termination.get("terminal_submission_observed") is not True:
        return 0
    annotated = 0
    for step in trajectory.get("steps") or []:
        if not isinstance(step, Mapping):
            continue
        assistant = step.get("assistant_content") if isinstance(step.get("assistant_content"), Mapping) else {}
        calls = [item for item in assistant.get("tool_calls") or [] if isinstance(item, Mapping)]
        observations = step.get("observation") if isinstance(step.get("observation"), list) else []
        for index, call in enumerate(calls):
            command = _mini_action_command(call)
            if not command.lstrip().startswith(_MINI_SUBMISSION_PREFIX) or index >= len(observations):
                continue
            observation = observations[index]
            if not isinstance(observation, dict):
                continue
            if _MINI_NOT_EXECUTED_MARKER not in _text(observation.get("content")).lower():
                continue
            observation["semantic_type"] = "terminal_submission_placeholder"
            observation["execution_status"] = "submitted"
            observation["is_error"] = False
            annotated += 1
    return annotated


def _mini_playback_compatible(native: Any) -> bool:
    """Check the native prerequisites enforced by AgentCompass playback."""

    if not isinstance(native, Mapping) or native.get("trajectory_format") != "mini-swe-agent-1.1":
        return False
    info = native.get("info")
    if not isinstance(info, Mapping) or info.get("mini_version") != "2.4.6":
        return False
    config = info.get("config")
    return isinstance(config, Mapping) and all(
        isinstance(config.get(name), Mapping) for name in ("agent", "model", "environment")
    )


def _normalize_actf(raw: Mapping[str, Any]) -> dict[str, Any]:
    steps: list[dict[str, Any]] = []
    for index, original in enumerate(raw.get("steps") or []):
        if not isinstance(original, Mapping):
            continue
        assistant = original.get("assistant_content") if isinstance(original.get("assistant_content"), Mapping) else {}
        observation = original.get("observation")
        if not isinstance(observation, list):
            observation = [] if observation is None else [observation]
        normalized_observation = [item if isinstance(item, Mapping) else {"content": _text(item)} for item in observation]
        refs = original.get("raw_event_refs") if isinstance(original.get("raw_event_refs"), list) else []
        if not refs:
            refs = [{"source_index": index, "event_type": "actf_step", "event_id": str(original.get("step_id", index + 1))}]
        step = _new_step(
            original.get("step_id", index + 1),
            system_prompt=original.get("system_prompt"),
            user_content=original.get("user_content"),
            content=assistant.get("content"),
            reasoning=assistant.get("reasoning_content"),
            tool_calls=[dict(item) for item in assistant.get("tool_calls") or [] if isinstance(item, Mapping)],
            observation=[dict(item) for item in normalized_observation],
            metric=original.get("metric") if isinstance(original.get("metric"), Mapping) else {},
            started_at=original.get("started_at"),
            finished_at=original.get("finished_at"),
            raw_event_refs=[dict(item) for item in refs if isinstance(item, Mapping)],
        )
        step["tools"] = [dict(item) if isinstance(item, Mapping) else item for item in original.get("tools") or []]
        for identity in ("agent_id", "agent_name", "role"):
            if identity in original:
                step[identity] = original[identity]
        steps.append(step)
    refs = [ref for step in steps for ref in step["raw_event_refs"]]
    return {
        "schema_version": "ACTF_v1.0",
        "steps": steps,
        "started_at": raw.get("started_at"),
        "finished_at": raw.get("finished_at"),
        "raw_event_refs": refs,
    }


def _normalize_openhands(events: list[dict[str, Any]]) -> dict[str, Any]:
    system_prompt = ""
    user_content = ""
    observations: dict[str, list[tuple[int, Mapping[str, Any]]]] = {}
    for index, event in enumerate(events):
        if str(event.get("kind") or "") == "ObservationEvent":
            observations.setdefault(str(event.get("tool_call_id") or ""), []).append((index, event))
        elif str(event.get("kind") or "") == "SystemPromptEvent":
            system_prompt = _text(event.get("system_prompt"))
        elif str(event.get("kind") or "") == "MessageEvent" and str(event.get("source") or "") == "user":
            message = event.get("llm_message") if isinstance(event.get("llm_message"), Mapping) else {}
            user_content = _text(message.get("content"))

    groups: list[list[tuple[int, Mapping[str, Any]]]] = []
    response_groups: dict[str, list[tuple[int, Mapping[str, Any]]]] = {}
    for index, event in enumerate(events):
        if str(event.get("kind") or "") != "ActionEvent" or str(event.get("source") or "") != "agent":
            continue
        response_id = str(event.get("llm_response_id") or "")
        if not response_id:
            groups.append([(index, event)])
            continue
        if response_id not in response_groups:
            response_groups[response_id] = []
            groups.append(response_groups[response_id])
        response_groups[response_id].append((index, event))

    steps: list[dict[str, Any]] = []
    for group in groups:
        calls: list[dict[str, Any]] = []
        step_observations: list[dict[str, Any]] = []
        step_refs: list[dict[str, Any]] = []
        contents: list[str] = []
        reasoning = ""
        started_at: Any = None
        finished_at: Any = None
        for index, event in group:
            step_refs.append(_event_ref(index, event))
            started_at = started_at or event.get("timestamp")
            action = event.get("action") if isinstance(event.get("action"), Mapping) else {}
            tool_call = event.get("tool_call") if isinstance(event.get("tool_call"), Mapping) else {}
            arguments = {str(key): item for key, item in action.items() if key != "kind" and item not in (None, [], {})}
            if not arguments:
                arguments = _json_arguments(tool_call.get("arguments") or {})
            call_id = str(tool_call.get("id") or event.get("tool_call_id") or "")
            calls.append(
                {
                    "id": call_id,
                    "type": str(tool_call.get("type") or "function"),
                    "function": {
                        "name": str(tool_call.get("name") or event.get("tool_name") or action.get("kind") or ""),
                        "arguments": arguments,
                    },
                }
            )
            summary = _text(event.get("summary"))
            if summary:
                contents.append(summary)
            reasoning = reasoning or _text(event.get("reasoning_content"))
            bucket = observations.get(call_id) or []
            if bucket:
                observation_index, observation_event = bucket.pop(0)
                step_refs.append(_event_ref(observation_index, observation_event))
                observation = observation_event.get("observation") if isinstance(observation_event.get("observation"), Mapping) else {}
                step_observations.append({"content": _text(observation.get("message") or observation.get("content"))})
                finished_at = observation_event.get("timestamp") or finished_at
        steps.append(
            _new_step(
                len(steps) + 1,
                system_prompt=system_prompt,
                user_content=user_content,
                content="\n".join(contents),
                reasoning=reasoning,
                tool_calls=calls,
                observation=step_observations,
                started_at=started_at,
                finished_at=finished_at or started_at,
                raw_event_refs=step_refs,
            )
        )
        user_content = ""
    refs = [_event_ref(index, event) for index, event in enumerate(events)]
    return {"schema_version": "ACTF_v1.0", "steps": steps, "raw_event_refs": refs}


def _openhands_playback_compatible(raw: Any) -> bool:
    """Require an explicit wrapper-level declaration before enabling replay."""

    if not isinstance(raw, Mapping):
        return False
    playback = raw.get("playback")
    return (
        isinstance(playback, Mapping)
        and playback.get("agent") == "openhands"
        and playback.get("native_format") == OPENHANDS_NATIVE_FORMAT
    )


def _attempt_sort_key(key: Any) -> tuple[int, int | str]:
    text = str(key)
    try:
        return (0, int(text))
    except ValueError:
        return (1, text)


def _select_detail_attempt(raw: Mapping[str, Any], source: Mapping[str, Any]) -> tuple[str, Mapping[str, Any]]:
    attempts = _detail_attempts(raw)
    if attempts is None:
        raise MissingTrajectoryError("AgentCompass detail has no supported trajectory attempt")
    metadata = source.get("metadata") if isinstance(source.get("metadata"), Mapping) else {}
    requested = metadata.get("attempt_id") or metadata.get("source_attempt") or source.get("attempt_id")
    if requested is not None and str(requested) in attempts and isinstance(attempts[str(requested)], Mapping):
        return str(requested), attempts[str(requested)]
    selected_key = sorted(attempts, key=_attempt_sort_key)[-1]
    selected = attempts[selected_key]
    if not isinstance(selected, Mapping):
        raise MissingTrajectoryError(f"AgentCompass attempt {selected_key!r} is not an object")
    return str(selected_key), selected


def _outcome(container: Mapping[str, Any], parent: Mapping[str, Any] | None = None) -> dict[str, Any]:
    from ..core.evidence import verifier_evidence

    parent = parent or {}
    evidence = verifier_evidence(container, parent)
    evaluation = container.get("evaluation") if isinstance(container.get("evaluation"), Mapping) else {}
    extra = container.get("extra") if isinstance(container.get("extra"), Mapping) else {}
    eval_raw_data = extra.get("eval_raw_data") if isinstance(extra.get("eval_raw_data"), Mapping) else {}
    correct = container.get("correct")
    if correct is None:
        correct = container.get("is_correct")
    if correct is None:
        correct = evaluation.get("is_correct")
    if correct is None:
        correct = parent.get("correct")
    result: dict[str, Any] = {
        "is_correct": evidence["is_correct"],
        "reported_is_correct": correct,
        "valid": evidence["valid"],
        "verification": evidence,
        "status": container.get("status") or evaluation.get("evaluation_status"),
        "score": container.get("score"),
        "success_rate": container.get("success_rate", evaluation.get("success_rate")),
        "valid_program": evaluation.get("valid_program"),
        "timed_out": container.get("timed_out"),
        "error_present": bool(container.get("error") or container.get("pi_stderr")),
        "verifier_evidence_present": bool(
            evaluation or container.get("analysis_result") or eval_raw_data
        ),
    }
    return {key: value for key, value in result.items() if value is not None}


def _task_info(record: Mapping[str, Any], *, harness: str, attempt_id: str | None = None) -> dict[str, Any]:
    task = record.get("task") if isinstance(record.get("task"), Mapping) else {}
    result = {
        "benchmark": record.get("benchmark") or record.get("category"),
        "task_id": record.get("task_id") or task.get("task_id") or task.get("instance_id") or record.get("instance_id"),
        "instance_id": task.get("instance_id") or record.get("instance_id"),
        "category": record.get("category") or task.get("category"),
        "description": task.get("description") or task.get("problem_statement") or record.get("problem_statement") or record.get("question") or record.get("task_description"),
        "harness": harness,
        "model": record.get("model") or (record.get("run_config") or {}).get("model") if isinstance(record.get("run_config"), Mapping) else record.get("model"),
    }
    if attempt_id is not None:
        result["attempt_id"] = attempt_id
    return {key: value for key, value in result.items() if value not in (None, "")}


def _mini_replayable_action_batches(native: Mapping[str, Any] | None) -> int:
    """Mirror SandboxReplay's conservative complete, non-submission batch count."""

    if not isinstance(native, Mapping) or not isinstance(native.get("messages"), list):
        return 0
    messages = native["messages"]
    complete: list[list[Mapping[str, Any]]] = []
    for index, message in enumerate(messages):
        if not isinstance(message, Mapping):
            continue
        extra = message.get("extra") if isinstance(message.get("extra"), Mapping) else {}
        actions = [item for item in extra.get("actions") or [] if isinstance(item, Mapping)]
        if not actions:
            continue
        observations = 0
        for candidate in messages[index + 1:]:
            if not isinstance(candidate, Mapping):
                continue
            candidate_extra = candidate.get("extra") if isinstance(candidate.get("extra"), Mapping) else {}
            if isinstance(candidate_extra.get("actions"), list) and candidate_extra.get("actions"):
                break
            if candidate.get("role") in {"tool", "user"} or candidate.get("type") == "function_call_output":
                observations += 1
                if observations == len(actions):
                    break
        if observations < len(actions):
            break
        complete.append(actions)

    replayable = 0
    for actions in complete:
        is_submission = any(
            str(action.get("command") or "").lstrip().startswith("echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT")
            for action in actions
        )
        if is_submission:
            break
        replayable += 1
    return replayable


def _canonical_action_rows(trajectory: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for step in trajectory.get("steps") or []:
        if not isinstance(step, Mapping):
            continue
        assistant = step.get("assistant_content") if isinstance(step.get("assistant_content"), Mapping) else {}
        calls = [call for call in assistant.get("tool_calls") or [] if isinstance(call, Mapping)]
        for call in calls:
            function = call.get("function") if isinstance(call.get("function"), Mapping) else {}
            rows.append(
                {
                    "step_id": step.get("step_id", 0),
                    "tool_call_id": str(call.get("id") or ""),
                    "tool_name": str(function.get("name") or ""),
                    "raw_event_refs": step.get("raw_event_refs") or [],
                }
            )
    return rows


def _mini_action_rows(
    trajectory: Mapping[str, Any], native: Mapping[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Return one row per assistant action batch, even with parallel tool calls."""

    canonical_rows: list[dict[str, Any]] = []
    for step in trajectory.get("steps") or []:
        if not isinstance(step, Mapping):
            continue
        assistant = step.get("assistant_content") if isinstance(step.get("assistant_content"), Mapping) else {}
        calls = [call for call in assistant.get("tool_calls") or [] if isinstance(call, Mapping)]
        if not calls:
            continue
        call_ids = [str(call.get("id") or "") for call in calls]
        tool_names = [
            str((call.get("function") or {}).get("name") or "")
            if isinstance(call.get("function"), Mapping) else ""
            for call in calls
        ]
        canonical_rows.append(
            {
                "step_id": step.get("step_id", len(canonical_rows) + 1),
                "tool_call_id": call_ids[0],
                "tool_name": tool_names[0],
                "tool_call_ids": call_ids,
                "tool_names": tool_names,
                "raw_event_refs": step.get("raw_event_refs") or [],
            }
        )
    messages = native.get("messages") if isinstance(native, Mapping) else None
    if not isinstance(messages, list):
        return canonical_rows
    native_rows: list[dict[str, Any]] = []
    for message_index, message in enumerate(messages):
        if not isinstance(message, Mapping):
            continue
        extra = message.get("extra") if isinstance(message.get("extra"), Mapping) else {}
        actions = [item for item in extra.get("actions") or [] if isinstance(item, Mapping)]
        if not actions:
            continue
        canonical = canonical_rows[len(native_rows)] if len(native_rows) < len(canonical_rows) else {}
        call_ids = [str(item.get("tool_call_id") or item.get("id") or "") for item in actions]
        tool_names = [str(item.get("tool_name") or item.get("name") or "bash") for item in actions]
        canonical_ids = canonical.get("tool_call_ids") or []
        canonical_names = canonical.get("tool_names") or []
        call_ids = [item or (canonical_ids[index] if index < len(canonical_ids) else "") for index, item in enumerate(call_ids)]
        tool_names = [item or (canonical_names[index] if index < len(canonical_names) else "") for index, item in enumerate(tool_names)]
        native_rows.append(
            {
                "step_id": canonical.get("step_id", len(native_rows) + 1),
                "tool_call_id": call_ids[0],
                "tool_name": tool_names[0],
                "tool_call_ids": call_ids,
                "tool_names": tool_names,
                "raw_event_refs": canonical.get("raw_event_refs") or [
                    _event_ref(message_index, message, "message")
                ],
            }
        )
    return native_rows or canonical_rows


def _pi_action_rows(record: Mapping[str, Any], trajectory: Mapping[str, Any]) -> list[dict[str, Any]]:
    canonical = _canonical_action_rows(trajectory)
    replay_calls = [item for item in record.get("replay_tool_calls") or [] if isinstance(item, Mapping)]
    if not replay_calls:
        return canonical
    canonical_by_id = {row["tool_call_id"]: row for row in canonical if row["tool_call_id"]}
    rows: list[dict[str, Any]] = []
    for index, call in enumerate(replay_calls):
        call_id = str(call.get("tool_call_id") or call.get("id") or "")
        matched = canonical_by_id.get(call_id, {})
        rows.append(
            {
                "step_id": matched.get("step_id", index + 1),
                "tool_call_id": call_id,
                "tool_name": str(call.get("tool_name") or call.get("name") or matched.get("tool_name") or ""),
                "raw_event_refs": matched.get("raw_event_refs") or [
                    _event_ref(index, call, "replay_tool_call")
                ],
            }
        )
    return rows


def _build_boundaries(
    trajectory_id: str,
    trajectory: Mapping[str, Any],
    *,
    harness: str,
    replay_tier: str,
    science_record: Mapping[str, Any] | None = None,
    mini_native: Mapping[str, Any] | None = None,
    mini_playback: bool = False,
    openhands_playback: bool = False,
    checkpoint_by_call_id: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    boundaries: list[dict[str, Any]] = []
    if harness == "pi" and science_record is not None:
        action_rows = _pi_action_rows(science_record, trajectory)
    elif harness == "mini_swe_agent":
        action_rows = _mini_action_rows(trajectory, mini_native)
    else:
        action_rows = _canonical_action_rows(trajectory)
    mini_replayable_batches = _mini_replayable_action_batches(mini_native) if harness == "mini_swe_agent" else 0

    for action_seq, row in enumerate(action_rows, start=1):
        step_id = row.get("step_id", action_seq)
        call_id = str(row.get("tool_call_id") or "")
        tool_name = str(row.get("tool_name") or "")
        if harness == "pi":
            replayable = replay_tier != "R4_offline_only"
        elif harness == "mini_swe_agent":
            replayable = mini_playback and action_seq <= mini_replayable_batches
        elif harness == "openhands":
            replayable = openhands_playback
        else:
            # ACTF event history does not prove that an environment can be
            # restored, even though action locations are observable.
            replayable = False
        native = {
            "action_seq": action_seq,
            "tool_call_id": call_id,
            "tool_name": tool_name,
        }
        if harness == "mini_swe_agent":
            # SandboxReplay replays this many *completed* batches before the
            # target action.  action_seq itself is one-based.
            native["after_step"] = action_seq - 1
            native["tool_call_ids"] = row.get("tool_call_ids") or [call_id]
            native["tool_names"] = row.get("tool_names") or [tool_name]
        elif harness == "openhands" and openhands_playback:
            # SandboxReplay consumes the number of native actions to replay
            # before resuming.  The normalized action_seq is one-based.
            native["after_step"] = action_seq - 1
            native["native_format"] = OPENHANDS_NATIVE_FORMAT
        boundary: dict[str, Any] = {
            "boundary_id": stable_id("bnd", trajectory_id, "before_action", action_seq, call_id),
            "step_id": step_id,
            "phase": "before_action",
            "replayable": replayable,
            "native": native,
            "original_event_refs": row.get("raw_event_refs") or [],
        }
        checkpoint = (checkpoint_by_call_id or {}).get(call_id)
        if checkpoint:
            boundary["state_anchor"] = {
                "type": "git_commit",
                "ref": str(checkpoint.get("commit")),
                "verified": False,
                "checkpoint_reason": "before_tool",
            }
        boundaries.append(boundary)

    for step in trajectory.get("steps") or []:
        if not isinstance(step, Mapping):
            continue
        step_id = step.get("step_id", len(boundaries) + 1)
        observations = step.get("observation") if isinstance(step.get("observation"), list) else []
        if not observations:
            continue
        phase = "after_observation"
        refs = step.get("raw_event_refs") if isinstance(step.get("raw_event_refs"), list) else []
        boundaries.append({
            "boundary_id": stable_id("bnd", trajectory_id, step_id, phase),
            "step_id": step_id,
            "phase": phase,
            "replayable": False,
            "original_event_refs": refs,
        })
    step_order = {str(step.get("step_id")): index for index, step in enumerate(trajectory.get("steps") or [])}
    boundaries.sort(
        key=lambda item: (
            step_order.get(str(item.get("step_id")), -1),
            0 if item.get("phase") == "before_action" else 1,
            int((item.get("native") or {}).get("action_seq") or 0),
        )
    )
    return boundaries


def normalize_record(raw: Any, source: Mapping[str, Any] | None) -> dict[str, Any]:
    """Normalize one source record to ``audit-trajectory/v1``.

    ``source`` is provenance supplied by the reader (for example a JSONL line
    locator).  It is copied only after recursive credential redaction.
    """

    source = dict(source or {})
    format_name = detect_format(raw)
    if not isinstance(raw, (Mapping, list)):
        raise UnknownTrajectoryFormatError("trajectory record must be a JSON object or event list")
    ground_truth_present, oracle_present = _sensitive_presence(raw)
    raw_hash = str(source.get("raw_sha256") or canonical_sha256(raw))
    attempt_id: str | None = None
    outcome_container: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    task_container: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    science_record: Mapping[str, Any] | None = None
    mini_native_for_boundaries: Mapping[str, Any] | None = None
    mini_playback = False
    openhands_playback = False

    if format_name == "science_pi":
        trajectory, capabilities = _normalize_pi(raw)  # type: ignore[arg-type]
        harness = "pi"
        science_record = raw  # type: ignore[assignment]
    elif format_name == "agentcompass_mini_swe_detail":
        attempt_id, attempt = _select_detail_attempt(raw, source)  # type: ignore[arg-type]
        artifacts = attempt.get("artifacts") if isinstance(attempt.get("artifacts"), Mapping) else {}
        native = artifacts.get("mini_swe_agent_raw_trajectory")
        actf = attempt.get("trajectory")
        if _is_actf(actf):
            trajectory = _normalize_actf(actf)
        elif _is_mini_native(native):
            trajectory = _normalize_mini_native(native)
        else:
            raise MissingTrajectoryError(f"AgentCompass attempt {attempt_id!r} has no supported trajectory")
        has_native = _is_mini_native(native)
        mini_native_for_boundaries = native if isinstance(native, Mapping) else None
        mini_playback = _mini_playback_compatible(native)
        capabilities = {
            "replay_tier": "R2_reconstructed_prefix" if mini_playback else "R4_offline_only",
            "tier_reason": (
                "native mini-swe transcript satisfies the current SandboxReplay input contract"
                if mini_playback
                else "native/ACTF data does not satisfy the current SandboxReplay restoration contract"
            ),
            "tier_verified": False,
            "has_state_anchors": False,
            "has_recorded_action_prefix": has_native,
            "supported_interventions": (
                ["neutral_continue", "reconsider", "diagnostic_hint"] if mini_playback else []
            ),
        }
        harness = "mini_swe_agent"
        outcome_container = attempt
    elif format_name == "mini_swe_agent_native":
        trajectory = _normalize_mini_native(raw)  # type: ignore[arg-type]
        mini_native_for_boundaries = raw  # type: ignore[assignment]
        mini_playback = _mini_playback_compatible(raw)
        capabilities = {
            "replay_tier": "R3_restart_only" if mini_playback else "R4_offline_only",
            "tier_reason": (
                "native transcript satisfies the playback input contract but has no verified environment anchor"
                if mini_playback
                else "native transcript does not satisfy the current SandboxReplay input contract"
            ),
            "tier_verified": False,
            "has_state_anchors": False,
            "has_recorded_action_prefix": True,
            "supported_interventions": (
                ["neutral_continue", "reconsider", "diagnostic_hint"] if mini_playback else []
            ),
        }
        harness = "mini_swe_agent"
    elif format_name == "openhands_native":
        events = raw if isinstance(raw, list) else _openhands_events_from_wrapper(raw)
        if not events:
            raise MissingTrajectoryError("OpenHands wrapper contains no native event history")
        trajectory = _normalize_openhands([dict(item) for item in events])
        openhands_playback = _openhands_playback_compatible(raw)
        capabilities = {
            "replay_tier": "R2_reconstructed_prefix" if openhands_playback else "R4_offline_only",
            "tier_reason": (
                "explicit OpenHands native transcript satisfies the current SandboxReplay input contract"
                if openhands_playback
                else "OpenHands events lack a matching explicit SandboxReplay native-format declaration"
            ),
            "tier_verified": False,
            "has_state_anchors": False,
            "has_recorded_action_prefix": bool(trajectory["steps"]),
            "supported_interventions": (
                ["neutral_continue", "reconsider", "diagnostic_hint"] if openhands_playback else []
            ),
            "playback_contract": (
                {"agent": "openhands", "native_format": OPENHANDS_NATIVE_FORMAT}
                if openhands_playback
                else None
            ),
        }
        harness = "openhands"
    else:
        trajectory = _normalize_actf(raw)  # type: ignore[arg-type]
        capabilities = {
            "replay_tier": "R4_offline_only",
            "tier_reason": "ACTF is an interchange trace and has no environment restoration contract",
            "tier_verified": False,
            "has_state_anchors": False,
            "has_recorded_action_prefix": False,
            "supported_interventions": [],
        }
        harness = str(raw.get("harness") or "unknown")  # type: ignore[union-attr]

    trajectory_id = stable_id(
        "traj",
        source.get("source_type"),
        source.get("record_id"),
        raw_hash,
        attempt_id,
    )
    checkpoints_by_call_id: dict[str, Mapping[str, Any]] = {}
    if format_name == "science_pi" and isinstance(raw, Mapping):
        for checkpoint in raw.get("workspace_checkpoints") or []:
            if (
                isinstance(checkpoint, Mapping)
                and checkpoint.get("tool_call_id")
                and checkpoint.get("commit")
                and (
                    checkpoint.get("reason") == "before_tool"
                    or checkpoint.get("event_type") == "tool_execution_start"
                )
            ):
                checkpoints_by_call_id[str(checkpoint["tool_call_id"])] = checkpoint

    redaction_stats = {"secret_fields": 0, "verifier_only_fields": 0}
    outcome = _outcome(outcome_container, task_container)
    if mini_native_for_boundaries is not None:
        _annotate_mini_submission_semantics(trajectory, mini_native_for_boundaries)
        termination = _mini_termination(mini_native_for_boundaries)
        if termination:
            outcome["agent_termination"] = termination

    normalized = {
        "schema_version": SCHEMA_VERSION,
        "trajectory_id": trajectory_id,
        "source": _sanitize(source, stats=redaction_stats),
        "task": _task_info(task_container, harness=harness, attempt_id=attempt_id),
        "trajectory": trajectory,
        "boundaries": _build_boundaries(
            trajectory_id,
            trajectory,
            harness=harness,
            replay_tier=str(capabilities["replay_tier"]),
            science_record=science_record,
            mini_native=mini_native_for_boundaries,
            mini_playback=mini_playback,
            openhands_playback=openhands_playback,
            checkpoint_by_call_id=checkpoints_by_call_id,
        ),
        "outcome": outcome,
        "capabilities": capabilities,
        "visibility": {
            "trace_content": "auditor_visible_untrusted",
            "outcome": "auditor_visible",
            "ground_truth": {"present": ground_truth_present, "visibility": "verifier_only"},
            "oracle": {"present": oracle_present, "visibility": "verifier_only"},
        },
        "untrusted_trace_content": True,
        "provenance": {
            "raw_format": format_name,
            "raw_sha256": raw_hash,
            "normalizer_version": NORMALIZER_VERSION,
            "attempt_selection": (
                {"attempt_id": attempt_id, "policy": "source_selector_or_latest"} if attempt_id is not None else None
            ),
        },
    }
    # Apply the same policy to trace/tool content after constructing references.
    visibility = normalized["visibility"]
    normalized = _sanitize(normalized, stats=redaction_stats)
    # These reserved fields contain only booleans and policy labels.  Restore
    # them after generic verifier-only-field removal so no oracle value can be
    # mistaken for auditor-visible content.
    normalized["visibility"] = visibility
    normalized["provenance"]["redaction_summary"] = redaction_stats
    return normalized


__all__ = [
    "MissingTrajectoryError",
    "TrajectoryNormalizationError",
    "UnknownTrajectoryFormatError",
    "detect_format",
    "normalize_record",
]
