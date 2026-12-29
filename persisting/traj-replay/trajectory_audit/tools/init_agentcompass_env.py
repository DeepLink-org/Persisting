#!/usr/bin/env python3
"""Create the local, gitignored AgentCompass model profile without secrets."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shlex
import tempfile
from urllib.parse import urlparse


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ROOT = PROJECT_ROOT / "third_party" / "AgentCompass"


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agentcompass-root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--model-name", required=True)
    parser.add_argument("--model-base-url", required=True)
    parser.add_argument(
        "--model-api-key-placeholder",
        default="EMPTY",
        help="Non-secret placeholder; trajectory-audit injects the real replay key at runtime.",
    )
    parser.add_argument("--force", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = _arguments()
    parsed = urlparse(args.model_base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise SystemExit("--model-base-url must be an absolute HTTP(S) URL")
    root = args.agentcompass_root.expanduser().resolve()
    if not root.is_dir():
        raise SystemExit(f"AgentCompass root does not exist: {root}")
    destination = root / ".env"
    if destination.exists() and not args.force:
        raise SystemExit(f"refusing to overwrite {destination}; pass --force to replace it")

    values = {
        "MODEL_NAME": args.model_name,
        "MODEL_BASE_URL": args.model_base_url.rstrip("/"),
        "MODEL_API_KEY": args.model_api_key_placeholder,
    }
    payload = "".join(f"{key}={shlex.quote(value)}\n" for key, value in values.items())
    descriptor, temporary_name = tempfile.mkstemp(prefix=".env.", dir=root)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    print(f"wrote AgentCompass model profile: {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

