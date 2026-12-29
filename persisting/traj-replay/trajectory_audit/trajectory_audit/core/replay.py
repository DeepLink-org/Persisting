"""Replay adapter interface and execution failures."""

from __future__ import annotations

from typing import Any, Protocol


class ReplayExecutionError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        category: str,
        censored: bool,
        result: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.censored = censored
        self.result = result


class ReplayAdapter(Protocol):
    name: str

    def run(
        self,
        *,
        case: dict[str, Any],
        experiment_id: str,
        spec: dict[str, Any],
    ) -> dict[str, Any]: ...


class ReplayRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, ReplayAdapter] = {}

    def register(self, *harnesses: str, adapter: ReplayAdapter) -> None:
        for harness in harnesses:
            key = harness.strip().lower()
            if not key:
                raise ValueError("harness name cannot be empty")
            self._adapters[key] = adapter

    def for_case(self, case: dict[str, Any]) -> ReplayAdapter:
        normalized = case.get("normalized") or {}
        task = normalized.get("task") or {}
        harness = str(task.get("harness") or normalized.get("harness") or "").lower()
        adapter = self._adapters.get(harness)
        if adapter is None:
            raise ReplayExecutionError(
                f"no replay adapter registered for harness {harness!r}",
                category="unsupported_harness",
                censored=True,
            )
        return adapter
