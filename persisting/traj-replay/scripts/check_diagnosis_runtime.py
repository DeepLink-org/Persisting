"""Check Pi RPC and offline extension loading without a model request."""
import json
import os
from pathlib import Path

from run_offline_diagnosis import ROOT, TOOLS, OFFLINE_PROMPT, build_extension, write_generic_pi_model_config
from trajectory_audit.runtime.rpc_client import PiRpcClient


root = ROOT / "runs/diagnosis-runtime-check"
root.mkdir(parents=True, exist_ok=True)
modules = ROOT / ".runtime/node_modules"
if not (root / "node_modules").exists():
    (root / "node_modules").symlink_to(modules, target_is_directory=True)
extension = root / "offline_extension.ts"
build_extension(extension)
write_generic_pi_model_config(config_dir=root / "config", provider="offline-check",
    model="no-inference", base_url="http://127.0.0.1:1/v1", api_key_ref="OFFLINE_CHECK_KEY",
    context_window=131072, max_tokens=8192, multimodal=False, deferred_tools_mode="none")
env = dict(os.environ, PATH=str(modules / ".bin") + os.pathsep + os.environ.get("PATH", ""),
    PI_CODING_AGENT_DIR=str(root / "config"), OFFLINE_CHECK_KEY="EMPTY", PI_TELEMETRY="0",
    AUDIT_SUPERVISOR_URL="http://127.0.0.1:1", AUDIT_SUPERVISOR_TOKEN="runtime-check", AUDIT_ID="runtime-check")
client = PiRpcClient([str(modules / ".bin/pi"), "--mode", "rpc", "--offline", "--no-session",
    "--provider", "offline-check", "--model", "no-inference", "--extension", str(extension),
    "--no-extensions", "--no-builtin-tools", "--tools", ",".join(TOOLS), "--no-mcp",
    "--no-skills", "--no-prompt-templates", "--no-context-files", "--no-approve",
    "--system-prompt", OFFLINE_PROMPT], cwd=root, env=env)
try:
    info = client.start(timeout=30)
    errors = client.stderr_text
    if errors.strip():
        raise RuntimeError(f"Pi startup emitted diagnostics: {errors}")
    result = {"rpc_ready": True, "model_id": (info.model or {}).get("id"),
              "model_requests": 0, "extension": str(extension), "allowed_tools": list(TOOLS)}
    (root / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))
finally:
    client.terminate(grace_timeout=2, kill_timeout=2)
