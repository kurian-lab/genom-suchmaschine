"""Offline progress reporting from caller-owned, last-confirmed snapshots."""

import asyncio
import math
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Any


_COLLECTION_PHASES = {"collection", "collect", "collecting", "cataloguing", "cataloging"}
_VERIFICATION_PHASES = {"verification", "verify", "verifying", "verifier"}


def _stderr(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _duration(seconds: float) -> str:
    hours, remainder = divmod(max(0, int(seconds)), 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def _count(value: int | None) -> str:
    return "unknown" if value is None else f"{value:,}"


class ProgressReporter:
    """Poll a synchronous snapshot callable; emit one formatted string per report.

    Snapshots contain phase/activity strings, discovered/catalogued/pending/failed
    counts (integers or None), discovery_complete, and optionally verification
    counts (total/attempted/verified/failed/pending) plus status. Call report()
    synchronously to notify transitions: phase changes bypass the interval;
    activity/count updates are throttled. force=True bypasses throttling too.

    Collection phase names are collection/collect/collecting/cataloguing/cataloging;
    verification names are verification/verify/verifying/verifier. Other phases
    have no phase ETA. Rates use only progress observed within the current phase,
    never failed counts or previously completed work. No I/O except emit is done.
    """

    def __init__(
        self,
        snapshot: Callable[[], dict[str, Any]],
        *,
        interval: float = 30.0,
        enabled: bool = True,
        emit: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError("interval must be finite and greater than zero")
        self.snapshot = snapshot
        self.interval = interval
        self.enabled = enabled
        self.emit = _stderr if emit is None else emit
        self.clock = clock
        self._task: asyncio.Task[None] | None = None
        self._started: float | None = None
        self._last_emit: float | None = None
        self._phase: str | None = None
        self._baseline: int | None = None
        self._baseline_time: float | None = None
        self._last_completed: int | None = None

    async def __aenter__(self) -> "ProgressReporter":
        if self._task is not None:
            raise RuntimeError("ProgressReporter is already running")
        if self.enabled:
            self._started = self._last_emit = None
            self._phase = None
            self._baseline = self._baseline_time = self._last_completed = None
            self.report(force=True)
            self._task = asyncio.create_task(self._heartbeat())
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        task, self._task = self._task, None
        try:
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        finally:
            self.report(force=True)

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(self.interval)
            self.report(force=True)

    def report(self, force: bool = False) -> None:
        """Sample now, emitting if forced, the phase changed, or interval elapsed."""
        if not self.enabled:
            return
        snapshot = self.snapshot()
        now = self.clock()
        if self._started is None:
            self._started = now
        phase = snapshot["phase"]
        phase_changed = phase != self._phase
        verification = snapshot.get("verification") or {}
        phase_kind = phase.strip().lower()
        completed = (
            snapshot.get("catalogued") if phase_kind in _COLLECTION_PHASES
            else verification.get("attempted") if phase_kind in _VERIFICATION_PHASES
            else None
        )
        # Lost counts or a counter reset must not inherit an earlier rate.
        if (phase_changed or completed is None or self._baseline is None
                or (self._last_completed is not None and completed < self._last_completed)):
            self._baseline = completed
            self._baseline_time = now
        self._last_completed = completed
        self._phase = phase
        if (not force and not phase_changed and self._last_emit is not None
                and now - self._last_emit < self.interval):
            return

        parts = [
            f"elapsed {_duration(now - self._started)}",
            f"phase={phase}",
            f"activity={snapshot['activity']}",
            "last confirmed counts: " + ", ".join(
                f"{key}={_count(snapshot.get(key))}"
                for key in ("discovered", "catalogued", "pending", "failed")
            ),
            f"discovery_complete={bool(snapshot['discovery_complete'])}",
        ]
        if snapshot.get("scope"):
            parts.append(f"collection scope={snapshot['scope']}")
        active_export = snapshot.get("active_export")
        if active_export:
            parts.append("active SeqOut export (not yet committed to ledger): " + ", ".join(
                f"{key}={_count(active_export.get(key))}"
                for key in ("search_pages", "search_hits", "projects_written")
            ))
        input_rows = snapshot.get("input_processing") or {}
        if input_rows.get("status") not in {None, "untracked"}:
            parts.append("input rows (model-reported, not independently verified): " + ", ".join(
                f"{key}={_count(input_rows.get(key))}"
                for key in ("total_rows", "submitted_rows", "completed", "unresolved", "failed", "pending")
            ) + f", batches={_count(input_rows.get('batches_finished'))}/{_count(input_rows.get('batches_total'))}")
        usage = snapshot.get("model_usage") or {}
        if usage:
            parts.append("model usage (provider-reported): " + ", ".join(
                f"{key}={_count(usage.get(key))}"
                for key in ("calls", "input_tokens", "output_tokens", "cached_input_tokens", "total_tokens")
            ))
            if usage.get("cost_usd") is not None:
                parts.append(f"configured-rate cost estimate USD={usage['cost_usd']:.6f}")
            elif usage.get("calls", 0):
                parts.append("cost estimate=unknown (usage/pricing unavailable)")
        cache = snapshot.get("metadata_cache") or {}
        if cache:
            parts.append(f"metadata cache: web_hits={_count(cache.get('hits'))}, rdp_hits={_count(cache.get('rdp_hits'))}")
        if snapshot.get("context_compactions"):
            parts.append(f"context compactions={snapshot['context_compactions']:,}")
        if verification:
            parts.append("verification: " + ", ".join(
                f"{key}={_count(verification.get(key))}"
                for key in ("total", "attempted", "verified", "failed", "pending")
            ) + f", status={verification.get('status', 'unknown')}")
        if phase_kind in _COLLECTION_PHASES:
            label = "cataloguing ETA (known backlog)"
            if not snapshot["discovery_complete"]:
                label += " (provisional; discovery incomplete)"
            parts.append(f"{label}: {self._eta(now, completed, snapshot.get('pending'))}")
        elif phase_kind in _VERIFICATION_PHASES:
            parts.append("verification ETA (phase-only): " + self._eta(
                now, completed, verification.get("pending"),
            ))
        parts.append("whole-workflow ETA unavailable: report/source totals unknown")
        self.emit(" | ".join(parts))
        self._last_emit = now

    def _eta(self, now: float, completed: int | None, pending: int | None) -> str:
        if pending is None or pending < 0:
            return "unavailable (pending unknown)"
        if completed is None or self._baseline is None or self._baseline_time is None:
            return "estimating"
        elapsed = now - self._baseline_time
        increase = completed - self._baseline
        if elapsed < 5 or increase < 2:
            return "estimating"
        return _duration(math.ceil(pending * elapsed / increase))
