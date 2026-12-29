"""Trajectory input normalization and optional database materialization."""

from .db_source import (
    DatabaseSourceError,
    DbColumnMapping,
    DbSourceConfig,
    export_database_to_jsonl,
    load_db_source_config,
    preflight_database_source,
)
from .ingest import ingest_jsonl, iter_jsonl
from .normalizers import (
    MissingTrajectoryError,
    TrajectoryNormalizationError,
    UnknownTrajectoryFormatError,
    normalize_record,
)

__all__ = [
    "DatabaseSourceError",
    "DbColumnMapping",
    "DbSourceConfig",
    "export_database_to_jsonl",
    "load_db_source_config",
    "preflight_database_source",
    "ingest_jsonl",
    "iter_jsonl",
    "MissingTrajectoryError",
    "TrajectoryNormalizationError",
    "UnknownTrajectoryFormatError",
    "normalize_record",
]
