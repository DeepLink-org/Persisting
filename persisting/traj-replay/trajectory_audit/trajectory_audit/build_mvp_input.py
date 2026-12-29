#!/usr/bin/env python3
"""Build a verified, ordered MVP JSONL subset from a trajectory audit manifest."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any


SCHEMA_VERSION = "trajectory-audit-mvp-manifest/v1"
DEFAULT_MANIFEST = Path(__file__).with_name("manifests") / "science_pi_mvp.json"
REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


class BuildError(RuntimeError):
    pass


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_manifest(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            manifest = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise BuildError(f"cannot read manifest {path}: {exc}") from exc

    if not isinstance(manifest, dict) or manifest.get("schema_version") != SCHEMA_VERSION:
        raise BuildError(f"unsupported manifest schema in {path}")
    if manifest.get("path_base") != "repository_root":
        raise BuildError("manifest path_base must be 'repository_root'")

    samples = manifest.get("samples")
    if not isinstance(samples, list) or not samples:
        raise BuildError("manifest samples must be a non-empty list")
    expected_count = manifest.get("expected_count")
    if expected_count != len(samples):
        raise BuildError(
            f"manifest expected_count={expected_count!r}, but contains {len(samples)} samples"
        )

    selection_indices = [sample.get("selection_index") for sample in samples]
    if selection_indices != list(range(len(samples))):
        raise BuildError("sample selection_index values must be ordered and contiguous from zero")

    instance_ids = [str(sample.get("instance_id")) for sample in samples]
    task_ids = [sample.get("task_id") for sample in samples]
    if len(set(instance_ids)) != len(instance_ids):
        raise BuildError("manifest contains duplicate instance_id values")
    if len(set(task_ids)) != len(task_ids):
        raise BuildError("manifest contains duplicate task_id values")

    actual_categories = Counter(sample.get("category") for sample in samples)
    expected_categories = manifest.get("category_counts")
    if not isinstance(expected_categories, dict) or dict(actual_categories) != expected_categories:
        raise BuildError(
            f"category counts do not match: expected {expected_categories}, got {dict(actual_categories)}"
        )
    return manifest


def _resolve_artifacts(manifest: dict[str, Any]) -> dict[str, tuple[Path, dict[str, Any]]]:
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, dict) or "evaluated" not in artifacts:
        raise BuildError("manifest must define an evaluated artifact")

    resolved: dict[str, tuple[Path, dict[str, Any]]] = {}
    for name, metadata in artifacts.items():
        if not isinstance(metadata, dict):
            raise BuildError(f"artifact {name!r} metadata must be an object")
        relative_path = metadata.get("path")
        expected_hash = metadata.get("sha256")
        if not isinstance(relative_path, str) or not relative_path:
            raise BuildError(f"artifact {name!r} has no path")
        if not isinstance(expected_hash, str) or len(expected_hash) != 64:
            raise BuildError(f"artifact {name!r} has no valid SHA-256")
        path = (REPOSITORY_ROOT / relative_path).resolve()
        try:
            path.relative_to(REPOSITORY_ROOT)
        except ValueError as exc:
            raise BuildError(f"artifact {name!r} escapes the repository root") from exc
        if not path.is_file():
            raise BuildError(f"artifact {name!r} does not exist: {path}")
        resolved[name] = (path, metadata)
    return resolved


def _validate_artifact_hashes(
    artifacts: dict[str, tuple[Path, dict[str, Any]]]
) -> None:
    for name, (path, metadata) in artifacts.items():
        actual_hash = _sha256_file(path)
        if actual_hash != metadata["sha256"]:
            raise BuildError(
                f"artifact {name!r} SHA-256 mismatch: expected {metadata['sha256']}, "
                f"got {actual_hash}"
            )


def _extract_records(
    evaluated_path: Path,
    evaluated_metadata: dict[str, Any],
    samples: list[dict[str, Any]],
) -> list[bytes]:
    sample_by_instance = {str(sample["instance_id"]): sample for sample in samples}
    records: dict[str, bytes] = {}
    record_count = 0

    with evaluated_path.open("rb") as handle:
        for line_number, line in enumerate(handle, 1):
            record_count = line_number
            payload = line.rstrip(b"\r\n")
            if not payload:
                raise BuildError(f"blank JSONL record at evaluated line {line_number}")
            try:
                record = json.loads(payload)
                instance_id = str(record["task"]["instance_id"])
            except (json.JSONDecodeError, KeyError, TypeError) as exc:
                raise BuildError(f"invalid evaluated record at line {line_number}: {exc}") from exc

            sample = sample_by_instance.get(instance_id)
            if sample is None:
                continue
            if instance_id in records:
                raise BuildError(f"duplicate selected instance_id {instance_id!r} in evaluated JSONL")
            if line_number != sample.get("evaluated_line"):
                raise BuildError(
                    f"instance {instance_id} moved to evaluated line {line_number}; "
                    f"manifest expects {sample.get('evaluated_line')}"
                )
            if record.get("task_id") != sample.get("task_id"):
                raise BuildError(f"task_id mismatch for instance {instance_id}")
            if record.get("input_index") != sample.get("input_index"):
                raise BuildError(f"input_index mismatch for instance {instance_id}")
            actual_record_hash = hashlib.sha256(payload).hexdigest()
            if actual_record_hash != sample.get("evaluated_record_sha256"):
                raise BuildError(f"record SHA-256 mismatch for instance {instance_id}")
            records[instance_id] = payload

    expected_record_count = evaluated_metadata.get("record_count")
    if record_count != expected_record_count:
        raise BuildError(
            f"evaluated record count mismatch: expected {expected_record_count}, got {record_count}"
        )
    missing = [str(sample["instance_id"]) for sample in samples if str(sample["instance_id"]) not in records]
    if missing:
        raise BuildError(f"selected instances missing from evaluated JSONL: {', '.join(missing)}")
    return [records[str(sample["instance_id"])] for sample in samples]


def _validate_output(path: Path, samples: list[dict[str, Any]]) -> tuple[str, int]:
    digest = hashlib.sha256()
    actual_ids: list[str] = []
    count = 0
    with path.open("rb") as handle:
        for count, line in enumerate(handle, 1):
            digest.update(line)
            payload = line.rstrip(b"\r\n")
            try:
                record = json.loads(payload)
                instance_id = str(record["task"]["instance_id"])
            except (json.JSONDecodeError, KeyError, TypeError) as exc:
                raise BuildError(f"invalid output record at line {count}: {exc}") from exc
            sample = samples[count - 1] if count <= len(samples) else None
            if sample is None:
                raise BuildError("output contains more records than the manifest")
            if hashlib.sha256(payload).hexdigest() != sample["evaluated_record_sha256"]:
                raise BuildError(f"output record hash mismatch at line {count}")
            actual_ids.append(instance_id)

    expected_ids = [str(sample["instance_id"]) for sample in samples]
    if count != len(samples):
        raise BuildError(f"output record count mismatch: expected {len(samples)}, got {count}")
    if actual_ids != expected_ids:
        raise BuildError(f"output order mismatch: expected {expected_ids}, got {actual_ids}")
    return digest.hexdigest(), count


def _write_atomic(
    output_path: Path,
    records: list[bytes],
    samples: list[dict[str, Any]],
) -> tuple[str, int]:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=output_path.parent, prefix=f".{output_path.name}.", delete=False
        ) as handle:
            temporary_path = Path(handle.name)
            for payload in records:
                handle.write(payload)
                handle.write(b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        output_hash, count = _validate_output(temporary_path, samples)
        os.replace(temporary_path, output_path)
        temporary_path = None
        return output_hash, count
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Extract the ordered Science/Pi MVP subset after provenance validation."
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=DEFAULT_MANIFEST,
        help=f"manifest path (default: {DEFAULT_MANIFEST})",
    )
    parser.add_argument("--output", type=Path, required=True, help="destination JSONL path")
    parser.add_argument(
        "--overwrite", action="store_true", help="replace an existing destination file"
    )
    parser.add_argument(
        "--summary", action="store_true", help="print a machine-readable build summary"
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    manifest_path = args.manifest.expanduser().resolve()
    output_path = args.output.expanduser().resolve()
    try:
        manifest = _load_manifest(manifest_path)
        artifacts = _resolve_artifacts(manifest)
        protected_paths = {manifest_path, *(path for path, _ in artifacts.values())}
        if output_path in protected_paths:
            raise BuildError("output path must not overwrite the manifest or a referenced artifact")
        if output_path.exists() and not args.overwrite:
            raise BuildError(f"output already exists (pass --overwrite to replace it): {output_path}")

        _validate_artifact_hashes(artifacts)
        evaluated_path, evaluated_metadata = artifacts["evaluated"]
        samples = manifest["samples"]
        records = _extract_records(evaluated_path, evaluated_metadata, samples)
        output_hash, count = _write_atomic(output_path, records, samples)
    except (BuildError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.summary:
        print(
            json.dumps(
                {
                    "manifest": str(manifest_path),
                    "output": str(output_path),
                    "output_sha256": output_hash,
                    "record_count": count,
                    "instance_ids": [str(sample["instance_id"]) for sample in samples],
                    "category_counts": manifest["category_counts"],
                },
                sort_keys=True,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
