#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'EOF'
Usage: build_replay_runtimes.sh [--component sandbox-replay|mini-swe-agent|all] [--force]

Build the ignored runtime trees consumed by the AgentCompass SWE-Gym launcher.
SandboxReplay uses a checksum-pinned managed Go toolchain when Go is absent.
mini-swe-agent requires access to a Docker daemon because absolute runtime paths
are baked inside a container at build time.

Environment overrides:
  TRAJECTORY_AUDIT_GO                 existing Go executable
  TRAJECTORY_AUDIT_GO_DOWNLOAD_BASE  managed Go mirror
EOF
}

component=all
force=0
while (($#)); do
    case "$1" in
        --component) component=${2:-}; shift ;;
        --force) force=1 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "unsupported argument: $1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done
case "$component" in sandbox-replay|mini-swe-agent|all) ;; *) usage >&2; exit 2 ;; esac

project_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
stack_root="$project_root/third_party"
sandbox_root="$stack_root/SandboxReplay"
sweeval_root="$stack_root/SweEval"
agent_python="$stack_root/AgentCompass/.venv/bin/python"

managed_go() {
    configured=${TRAJECTORY_AUDIT_GO:-}
    if [[ -n "$configured" ]]; then
        test -x "$configured" || { echo "TRAJECTORY_AUDIT_GO is not executable: $configured" >&2; exit 2; }
        printf '%s\n' "$configured"
        return
    fi
    if command -v go >/dev/null 2>&1; then
        command -v go
        return
    fi
    case "$(uname -m)" in
        x86_64) go_arch=amd64; expected=d3847fef834e9db11bf64e3fb34db9c04db14e068eeb064f49af747010454f90 ;;
        aarch64) go_arch=arm64; expected=52ce172f96e21da53b1ae9079808560d49b02ac86cecfa457217597f9bc28ab3 ;;
        *) echo "unsupported Go architecture: $(uname -m)" >&2; exit 2 ;;
    esac
    version=1.23.12
    tools_root="$stack_root/.tools"
    cache_root="$stack_root/.cache"
    destination="$tools_root/go-$version-linux-$go_arch"
    archive="$cache_root/go$version.linux-$go_arch.tar.gz"
    if [[ ! -x "$destination/bin/go" ]]; then
        mkdir -p "$tools_root" "$cache_root"
        if [[ ! -f "$archive" ]] || ! printf '%s  %s\n' "$expected" "$archive" | sha256sum -c - >/dev/null 2>&1; then
            download="$archive.part.$$"
            trap 'rm -f -- "$download"' EXIT
            base=${TRAJECTORY_AUDIT_GO_DOWNLOAD_BASE:-https://mirrors.aliyun.com/golang}
            curl --fail --location --retry 3 --connect-timeout 15 --max-time 900 \
                "$base/go$version.linux-$go_arch.tar.gz" --output "$download"
            printf '%s  %s\n' "$expected" "$download" | sha256sum -c - >/dev/null
            mv -- "$download" "$archive"
            trap - EXIT
        fi
        staging="$tools_root/.go-$version-linux-$go_arch.$$"
        mkdir -p "$staging"
        tar -xzf "$archive" -C "$staging"
        mv -- "$staging/go" "$destination"
        rmdir "$staging"
    fi
    printf '%s\n' "$destination/bin/go"
}

build_sandbox_replay() {
    output="$sandbox_root/runtime/_out"
    if [[ -d "$output" && "$force" -eq 0 ]]; then
        (cd "$output" && sha256sum -c --quiet checksums.sha256)
        "$output/bin/sandbox-replay" --version
        echo "SandboxReplay runtime already verified: $output"
        return
    fi
    go_binary=$(managed_go)
    staging="$sandbox_root/runtime/.trajectory-audit-building"
    if [[ -e "$staging" ]]; then
        echo "stale SandboxReplay staging directory exists: $staging" >&2
        exit 2
    fi
    PATH="$(dirname -- "$go_binary"):$PATH" bash "$sandbox_root/scripts/build-runtime" "$staging"
    (cd "$staging" && sha256sum -c --quiet checksums.sha256)
    if [[ -e "$output" ]]; then
        rm -rf -- "$output"
    fi
    mv -- "$staging" "$output"
    echo "built SandboxReplay runtime: $output"
}

build_mini_swe_agent() {
    test -x "$agent_python" || {
        echo "missing AgentCompass Python; run tools/bootstrap_replay_environment.sh first" >&2
        exit 2
    }
    command -v docker >/dev/null 2>&1 || { echo "docker CLI is required" >&2; exit 2; }
    timeout 15s docker info >/dev/null 2>&1 || {
        echo "Docker daemon is unavailable to this user; build mini-swe-agent on a Docker builder node" >&2
        exit 2
    }
    arguments=(mini-swe-agent)
    [[ "$force" -eq 0 ]] || arguments+=(--force)
    "$agent_python" "$sweeval_root/runtimes/build-runtime" "${arguments[@]}"
    output="$sweeval_root/runtimes/_out/mini-swe-agent"
    test -x "$output/bin/mini-swe-agent"
    test -f "$output/runtime.yaml"
    echo "built mini-swe-agent runtime: $output"
}

if [[ "$component" == sandbox-replay || "$component" == all ]]; then
    build_sandbox_replay
fi
if [[ "$component" == mini-swe-agent || "$component" == all ]]; then
    build_mini_swe_agent
fi
