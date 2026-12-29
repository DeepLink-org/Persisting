"""Streaming JSONL ingestion into the durable audit store."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Iterator

from ..core.contracts import Budget
from ..core.ids import canonical_sha256, stable_id
from .normalizers import normalize_record
from ..core.store import AuditStore


def file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def iter_jsonl(path: str | Path) -> Iterator[tuple[int, str, Any]]:
    with Path(path).open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            yield line_number, hashlib.sha256(line.encode("utf-8")).hexdigest(), json.loads(line)


def ingest_jsonl(
    store: AuditStore,
    input_path: str | Path,
    *,
    budget: Budget,
    max_records: int | None = None,
) -> dict[str, Any]:
    path = Path(input_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(path)
    input_hash = file_sha256(path)
    counts = {"seen": 0, "created": 0, "existing": 0, "errors": 0}
    errors: list[dict[str, Any]] = []
    audit_ids: list[str] = []
    for line_number, raw_hash, raw in iter_jsonl(path):
        if max_records is not None and counts["seen"] >= max_records:
            break
        counts["seen"] += 1
        source = {
            "source_type": "jsonl",
            "record_id": stable_id("src", input_hash, line_number, raw_hash),
            "raw_sha256": raw_hash,
            "locator": str(path),
            "line_number": line_number,
            "input_sha256": input_hash,
        }
        try:
            normalized = normalize_record(raw, source)
            trajectory_id = str(normalized["trajectory_id"])
            audit_id = stable_id("aud", "active-audit/v1", trajectory_id)
            created = store.create_case(
                audit_id=audit_id,
                trajectory_id=trajectory_id,
                source=source,
                normalized=normalized,
                replay_tier=str(normalized["capabilities"]["replay_tier"]),
                budget=budget,
            )
        except Exception as exc:
            counts["errors"] += 1
            errors.append(
                {
                    "schema_version": "audit-ingest-error/v1",
                    "source": source,
                    "error": {"type": type(exc).__name__, "message": str(exc)},
                }
            )
            continue
        counts["created" if created else "existing"] += 1
        audit_ids.append(audit_id)
    return {
        "schema_version": "audit-ingest-summary/v1",
        "input": {"path": str(path), "sha256": input_hash},
        "budget": budget.to_dict(),
        "counts": counts,
        "audit_ids": audit_ids,
        "errors": errors,
        "summary_sha256": canonical_sha256({"input_hash": input_hash, "counts": counts, "audit_ids": audit_ids}),
    }
