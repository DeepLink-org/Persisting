"""Shared contracts for the auditor, replay workers, and exporters."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class ReplayTier(str, Enum):
    EXACT_SNAPSHOT = "R0_exact_snapshot"
    DETERMINISTIC_PREFIX = "R1_deterministic_prefix"
    RECONSTRUCTED_PREFIX = "R2_reconstructed_prefix"
    RESTART_ONLY = "R3_restart_only"
    OFFLINE_ONLY = "R4_offline_only"


class AuditStatus(str, Enum):
    READY = "ready"
    RUNNING = "running"
    WAITING_REPLAY = "waiting_replay"
    COMPLETED = "completed"
    NOT_FAILED = "not_failed"
    NOT_REPLAYABLE = "not_replayable"
    BUDGET_EXHAUSTED = "budget_exhausted"
    ERROR = "error"


class ExperimentStatus(str, Enum):
    QUEUED = "queued"
    PREPARING = "preparing"
    RUNNING = "running"
    VERIFYING = "verifying"
    COMPLETED = "completed"
    CENSORED = "censored"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_EXPERIMENT_STATUSES = {
    ExperimentStatus.COMPLETED.value,
    ExperimentStatus.CENSORED.value,
    ExperimentStatus.FAILED.value,
    ExperimentStatus.CANCELLED.value,
}


@dataclass(frozen=True, slots=True)
class Budget:
    max_auditor_turns: int = 20
    max_auditor_tokens: int = 50_000
    max_replay_jobs: int = 6
    max_environment_seconds: float = 57_600.0
    max_verifier_calls: int = 6
    max_wall_seconds: float = 43_200.0

    def __post_init__(self) -> None:
        for name, value in asdict(self).items():
            if value < 0:
                raise ValueError(f"budget {name} must be non-negative")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any] | None) -> "Budget":
        value = value or {}
        return cls(**{key: value[key] for key in cls.__dataclass_fields__ if key in value})


@dataclass(slots=True)
class Usage:
    auditor_turns: int = 0
    auditor_tokens: int = 0
    auditor_token_unreported_turns: int = 0
    replay_jobs: int = 0
    environment_seconds: float = 0.0
    verifier_calls: int = 0
    wall_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        unknown = self.auditor_token_unreported_turns > 0 or (self.auditor_turns > 0 and self.auditor_tokens == 0)
        value.update(
            auditor_tokens_total=None if unknown else self.auditor_tokens,
            auditor_token_usage_status="partial_or_unreported" if unknown else "reported",
            auditor_tokens_semantics="reported_lower_bound",
            sandbox_seconds=self.environment_seconds,
            sandbox_seconds_source="sum_adapter_wall_time_upper_bounds",
        )
        return value

    @classmethod
    def from_dict(cls, value: dict[str, Any] | None) -> "Usage":
        value = value or {}
        return cls(**{key: value[key] for key in cls.__dataclass_fields__ if key in value})

    def exceeded(self, budget: Budget) -> list[str]:
        pairs = {
            "auditor_turns": (self.auditor_turns, budget.max_auditor_turns),
            "auditor_tokens": (self.auditor_tokens, budget.max_auditor_tokens),
            "replay_jobs": (self.replay_jobs, budget.max_replay_jobs),
            "environment_seconds": (self.environment_seconds, budget.max_environment_seconds),
            "verifier_calls": (self.verifier_calls, budget.max_verifier_calls),
            "wall_seconds": (self.wall_seconds, budget.max_wall_seconds),
        }
        return [name for name, (used, limit) in pairs.items() if used >= limit]


@dataclass(frozen=True, slots=True)
class ExperimentSpec:
    audit_id: str
    boundary_id: str
    intervention: dict[str, Any]
    arm: str
    seed: int
    trial_index: int
    matched_group_id: str
    hypothesis_ids: tuple[str, ...] = ()
    execution_budget: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.arm not in {"control", "treatment"}:
            raise ValueError("experiment arm must be control or treatment")
        if not self.audit_id or not self.boundary_id or not self.matched_group_id:
            raise ValueError("experiment requires audit, boundary, and matched-group ids")

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["hypothesis_ids"] = list(self.hypothesis_ids)
        return value
