#!/usr/bin/env bash
set -euo pipefail
ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
KEY_FILE="$ROOT_DIR/.private/deepseek_api_key"
if [[ ! -s "$KEY_FILE" ]]; then
  echo "Missing private credential file: $KEY_FILE" >&2
  exit 2
fi
export AUDIT_MODEL_API_KEY
AUDIT_MODEL_API_KEY="$(cat -- "$KEY_FILE")"
export HTTPS_PROXY="${HTTPS_PROXY:-http://httpproxy-headless.kubebrain.svc.pjlab.local:3128}"
export HTTP_PROXY="${HTTP_PROXY:-$HTTPS_PROXY}"
export NO_PROXY="localhost,127.0.0.1,::1${NO_PROXY:+,$NO_PROXY}"
cd "$ROOT_DIR"
exec python3 -B scripts/run_offline_diagnosis.py \
  attachments/claude-code-2610180120-liudongrui-0914/incomplete__3ebb4737-d0be-474d-85fd-93da8264761f.json \
  --output-dir "${DIAGNOSIS_OUTPUT_DIR:-runs/incomplete-3ebb4737-deepseek-flash}" \
  --max-tokens "${AUDIT_MAX_TOKENS:-1000000}" \
  --pi-bin .runtime/node_modules/.bin/pi \
  --base-url https://api.deepseek.com --model deepseek-flash
