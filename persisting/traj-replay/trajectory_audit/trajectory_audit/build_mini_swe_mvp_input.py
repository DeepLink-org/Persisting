#!/usr/bin/env python3
"""Build the fixed, provenance-checked Stage 2 mini-swe MVP JSONL."""

from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any

if __package__:
    from .ingestion.normalizers import normalize_record
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from trajectory_audit.ingestion.normalizers import normalize_record


SCHEMA_VERSION = "trajectory-audit-mini-swe-mvp-manifest/v1"
DEFAULT_MANIFEST = Path(__file__).with_name("manifests") / "mini_swe_mvp.json"
DEFAULT_OUTPUT = Path(__file__).parent / "data" / "mini_swe" / "mini_swe_audit_mvp.jsonl"


class BuildError(RuntimeError):
    pass


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_manifest(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BuildError(f"cannot read manifest {path}: {exc}") from exc
    if not isinstance(value, dict) or value.get("schema_version") != SCHEMA_VERSION:
        raise BuildError(f"unsupported manifest schema in {path}")
    samples = value.get("samples")
    if not isinstance(samples, list) or not samples:
        raise BuildError("manifest samples must be a non-empty list")
    if value.get("expected_count") != len(samples):
        raise BuildError("manifest expected_count does not match samples")
    if [sample.get("selection_index") for sample in samples] != list(range(len(samples))):
        raise BuildError("selection_index values must be contiguous and ordered")
    task_ids = [sample.get("task_id") for sample in samples]
    files = [sample.get("file") for sample in samples]
    if len(set(task_ids)) != len(task_ids) or len(set(files)) != len(files):
        raise BuildError("manifest contains duplicate task ids or files")
    counts = dict(Counter(sample.get("category") for sample in samples))
    if counts != value.get("category_counts"):
        raise BuildError(f"category counts do not match: {counts}")
    return value


def _resolve_source_root(manifest: dict[str, Any], override: Path | None) -> Path:
    raw = override if override is not None else Path(str(manifest.get("source_root") or ""))
    root = raw.expanduser().resolve()
    if not root.is_dir():
        raise BuildError(f"mini-swe source root does not exist: {root}")
    return root


def _validated_records(root: Path, samples: list[dict[str, Any]]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for sample in samples:
        filename = sample.get("file")
        if not isinstance(filename, str) or Path(filename).name != filename:
            raise BuildError(f"unsafe source filename: {filename!r}")
        path = (root / filename).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise BuildError(f"source detail does not exist: {path}")
        actual_hash = _file_sha256(path)
        if actual_hash != sample.get("sha256"):
            raise BuildError(
                f"SHA-256 mismatch for {filename}: expected {sample.get('sha256')}, got {actual_hash}"
            )
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BuildError(f"cannot read source detail {path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise BuildError(f"source detail is not an object: {path}")
        if raw.get("task_id") != sample.get("task_id"):
            raise BuildError(f"task_id mismatch for {filename}")
        if raw.get("correct") is not sample.get("correct"):
            raise BuildError(f"correct label mismatch for {filename}")
        normalized = normalize_record(
            raw,
            {
                "source_type": "agentcompass_detail_json",
                "locator": str(path),
                "raw_sha256": actual_hash,
                "metadata": {"source_attempt": 1},
            },
        )
        if normalized.get("capabilities", {}).get("replay_tier") != "R2_reconstructed_prefix":
            raise BuildError(f"source is not SandboxReplay-compatible: {filename}")
        replayable = sum(
            boundary.get("phase") == "before_action" and boundary.get("replayable") is True
            for boundary in normalized.get("boundaries") or []
            if isinstance(boundary, dict)
        )
        minimum = sample.get("minimum_replayable_batches")
        if replayable < minimum:
            raise BuildError(
                f"replayable boundary count regressed for {filename}: expected >= {minimum}, got {replayable}"
            )
        records.append(raw)
    return records


def _write_atomic(path: Path, records: list[dict[str, Any]]) -> tuple[str, int]:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    digest = hashlib.sha256()
    try:
        with tempfile.NamedTemporaryFile(
            "wb", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as stream:
            temporary = Path(stream.name)
            os.chmod(temporary, 0o600)
            for record in records:
                line = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
                stream.write(line)
                digest.update(line)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return digest.hexdigest(), len(records)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--source-root", type=Path, default=None)
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"destination JSONL path (default: {DEFAULT_OUTPUT})",
    )
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--summary", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    output = args.output.expanduser().resolve()
    try:
        manifest = _load_manifest(args.manifest.expanduser().resolve())
        source_root = _resolve_source_root(manifest, args.source_root)
        if output.exists() and not args.overwrite:
            raise BuildError(f"output already exists (pass --overwrite to replace it): {output}")
        records = _validated_records(source_root, manifest["samples"])
        output_hash, count = _write_atomic(output, records)
    except (BuildError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.summary:
        print(json.dumps({
            "schema_version": "trajectory-audit-mini-swe-mvp-build/v1",
            "manifest": str(args.manifest.expanduser().resolve()),
            "source_root": str(source_root),
            "output": str(output),
            "output_sha256": output_hash,
            "record_count": count,
            "category_counts": manifest["category_counts"],
            "task_ids": [sample["task_id"] for sample in manifest["samples"]],
        }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
