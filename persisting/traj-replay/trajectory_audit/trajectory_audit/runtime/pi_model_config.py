"""Generate isolated Pi model configuration for OpenAI-compatible endpoints."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


PI_HTTP_IDLE_TIMEOUT_MS = 3_630_000


def write_generic_pi_model_config(
    *,
    config_dir: Path,
    provider: str,
    model: str,
    base_url: str,
    api_key_ref: str,
    context_window: int,
    max_tokens: int,
    multimodal: bool,
    deferred_tools_mode: str,
) -> Path:
    """Create a private Pi provider config for an OpenAI-compatible deployment."""

    config_dir.mkdir(parents=True, exist_ok=True)
    compat: dict[str, Any] = {
        "supportsDeveloperRole": False,
        "supportsReasoningEffort": False,
        "supportsUsageInStreaming": False,
        "maxTokensField": "max_tokens",
        "thinkingFormat": "chat-template",
        "chatTemplateKwargs": {"thinking": {"$var": "thinking.enabled"}},
    }
    if deferred_tools_mode != "none":
        compat["deferredToolsMode"] = deferred_tools_mode
    model_compat = (
        {"deferredToolsMode": deferred_tools_mode}
        if deferred_tools_mode != "none"
        else {}
    )
    thinking_levels = {
        "off": "off",
        "minimal": "minimal",
        "low": "low",
        "medium": "medium",
        "high": "high",
        "xhigh": "xhigh",
        "max": "max",
    }
    model_entry: dict[str, Any] = {
        "id": model,
        "name": f"{model} replay endpoint",
        "reasoning": True,
        "thinkingLevelMap": thinking_levels,
        "input": ["text", "image"] if multimodal else ["text"],
        "contextWindow": max(1, int(context_window)),
        "maxTokens": max(1, int(max_tokens)),
        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
    }
    if model_compat:
        model_entry["compat"] = model_compat
    payload = {
        "providers": {
            provider: {
                "baseUrl": base_url,
                "api": "openai-completions",
                "apiKey": api_key_ref,
                "compat": compat,
                "models": [model_entry],
            }
        }
    }

    path = config_dir / "models.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (config_dir / "settings.json").write_text(
        json.dumps({"httpIdleTimeoutMs": PI_HTTP_IDLE_TIMEOUT_MS}, indent=2) + "\n",
        encoding="utf-8",
    )
    return path
