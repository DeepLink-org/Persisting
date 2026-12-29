#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'EOF'
Usage: bootstrap_replay_environment.sh [--check] [--force]

Create the Python 3.12 client environment required by AgentCompass replay.
The RJob server intentionally uses its own environment, prepared by
RjobOpensandbox/scripts/prepare_server_environment.sh.

Environment overrides:
  TRAJECTORY_AUDIT_UV          uv executable
  TRAJECTORY_AUDIT_PYPI_INDEX Python package index
EOF
}

check_only=0
force=0
while (($#)); do
    case "$1" in
        --check) check_only=1 ;;
        --force) force=1 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "unsupported argument: $1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

project_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
stack_root="$project_root/third_party"
agentcompass_root="$stack_root/AgentCompass"
evaluator_root="$agentcompass_root/docker-data/swe_gym_images/SWE-Bench-Fork"
venv="$agentcompass_root/.venv"
python="$venv/bin/python"
uv_command=${TRAJECTORY_AUDIT_UV:-$(command -v uv 2>/dev/null || true)}
index=${TRAJECTORY_AUDIT_PYPI_INDEX:-http://mirrors.i.h.pjlab.org.cn/repository/pypi-proxy/simple/}
cache_root="$stack_root/.cache/uv-client"
python_install_root="$stack_root/.tools/uv-python"
mkdir -p "$cache_root" "$python_install_root"
export UV_CACHE_DIR="$cache_root"
export UV_PYTHON_INSTALL_DIR="$python_install_root"

base_environment_ready() {
    test -x "$python" || return 1
    "$python" - <<'PY' >/dev/null 2>&1
import importlib.util
import sys

required = (
    "agentcompass",
    "build",
    "hatchling",
    "opensandbox",
    "pytest",
    "pytest_asyncio",
    "sandbox_replay",
    "sweeval",
    "trajectory_audit",
)
raise SystemExit(
    0
    if sys.version_info[:2] == (3, 12)
    and all(importlib.util.find_spec(name) is not None for name in required)
    else 1
)
PY
}

check_environment() {
    test -x "$python"
    test -f "$evaluator_root/setup.py"
    "$python" - "$evaluator_root" <<'PY'
import importlib.util
import sys
from pathlib import Path

assert sys.version_info[:2] == (3, 12), sys.version
required = (
    "agentcompass",
    "build",
    "hatchling",
    "opensandbox",
    "pytest",
    "pytest_asyncio",
    "sandbox_replay",
    "swebench",
    "sweeval",
    "trajectory_audit",
)
missing = [name for name in required if importlib.util.find_spec(name) is None]
if missing:
    raise SystemExit("missing client modules: " + ", ".join(missing))
from swebench.harness import constants, run_evaluation
from swebench.harness.grading import get_eval_report
try:
    from swebench.harness.test_spec.test_spec import make_test_spec
except ImportError:
    from swebench.harness.test_spec import make_test_spec

evaluator_root = Path(sys.argv[1]).resolve()
evaluator_source = Path(run_evaluation.__file__).resolve()
if not evaluator_source.is_relative_to(evaluator_root):
    raise SystemExit(
        f"swebench resolves outside the owned evaluator fork: {evaluator_source}"
    )
print(f"replay client environment ready: {sys.executable}")
PY
    test -x "$venv/bin/agentcompass"
    test -x "$venv/bin/trajectory-audit"
}

if [[ "$check_only" -eq 1 ]]; then
    check_environment
    exit 0
fi
if [[ -z "$uv_command" || ! -x "$uv_command" ]]; then
    echo "uv is required; set TRAJECTORY_AUDIT_UV to its absolute path" >&2
    exit 2
fi
if [[ "$force" -eq 1 ]]; then
    "$uv_command" --no-config venv --clear --python 3.12 "$venv"
elif [[ ! -x "$python" ]]; then
    "$uv_command" --no-config venv --python 3.12 "$venv"
fi

if ! base_environment_ready; then
    "$uv_command" --no-config pip install \
        --python "$python" \
        --default-index "$index" \
        --editable "$project_root" \
        --editable "$agentcompass_root[mini-swe-agent]" \
        --editable "$stack_root/SandboxReplay[dev]" \
        --editable "$stack_root/SweEval[opensandbox,dev]" \
        'build>=1.2' 'hatchling>=1.25'
fi

# Keep the SWE-Gym evaluator separate from the base SDK transaction. Re-running
# bootstrap after building a SweEval runtime must not make Hatch scan the large,
# mount-targeted runtime output just to add this local evaluator dependency.
"$uv_command" --no-config pip install \
    --python "$python" \
    --default-index "$index" \
    --editable "$evaluator_root"

check_environment
