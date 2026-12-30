"""Deterministic, offline progress reporting and task lifecycle tests."""

import asyncio
import io
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from agents.progress import ProgressReporter


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def snapshot():
    return {
        "phase": "collection", "activity": "fetching metadata",
        "discovered": 12000, "catalogued": 1000, "pending": 11000,
        "failed": 3, "discovery_complete": False,
    }


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.state = snapshot()
        self.clock = FakeClock()
        self.messages = []
        self.reporter = ProgressReporter(
            lambda: self.state, clock=self.clock, emit=self.messages.append,
        )

    def test_initial_report_formats_counts_and_eta_limits(self):
        self.reporter.report()
        message = self.messages[-1]
        for text in (
            "elapsed 00:00:00", "phase=collection", "activity=fetching metadata",
            "last confirmed counts", "discovered=12,000", "catalogued=1,000",
            "pending=11,000", "failed=3", "discovery_complete=False",
            "cataloguing ETA (known backlog)", "provisional", "estimating",
            "whole-workflow ETA unavailable: report/source totals unknown",
        ):
            self.assertIn(text, message)

    def test_live_export_counts_are_distinct_from_confirmed_catalogue(self):
        self.state["active_export"] = {"search_pages": 42, "search_hits": 8400, "projects_written": 12}
        self.reporter.report()
        message = self.messages[-1]
        self.assertIn("not yet committed to ledger", message)
        self.assertIn("search_pages=42", message)
        self.assertIn("search_hits=8,400", message)
        self.assertIn("projects_written=12", message)
        self.assertIn("catalogued=1,000", message)

    def test_input_progress_counts_are_separate_and_do_not_disclose_cell_values(self):
        self.state["input_processing"] = {
            "status": "partial", "total_rows": 1889, "submitted_rows": 25,
            "completed": 22, "unresolved": 2, "failed": 1, "pending": 1864,
            "batches_finished": 1, "batches_total": 76,
            "values": {"private_cell": "sensitive input value"},
        }
        self.reporter.report()
        message = self.messages[-1]
        for text in (
            "input rows (model-reported, not independently verified)",
            "total_rows=1,889", "submitted_rows=25", "completed=22",
            "unresolved=2", "failed=1", "pending=1,864", "batches=1/76",
            "catalogued=1,000", "pending=11,000",
        ):
            self.assertIn(text, message)
        self.assertNotIn("sensitive input value", message)
        self.assertNotIn("private_cell", message)
        self.state["input_processing"] = {"status": "untracked"}
        self.reporter.report(force=True)
        self.assertNotIn("input rows", self.messages[-1])

    def test_activity_is_throttled_but_phase_changes_are_immediate(self):
        self.reporter.report()
        self.state["activity"] = "waiting for long operation"
        self.clock.advance(1)
        self.reporter.report()
        self.assertEqual(len(self.messages), 1)
        self.state["phase"] = "writing report"
        self.reporter.report()
        self.assertEqual(len(self.messages), 2)
        self.assertIn("waiting for long operation", self.messages[-1])
        self.assertNotIn("cataloguing ETA", self.messages[-1])
        self.assertIn("whole-workflow ETA unavailable", self.messages[-1])

    def test_unchanged_snapshot_emits_at_interval_and_force_bypasses_it(self):
        self.reporter.report()
        self.clock.advance(29)
        self.reporter.report()
        self.assertEqual(len(self.messages), 1)
        self.clock.advance(1)
        self.reporter.report()
        self.assertEqual(len(self.messages), 2)
        self.assertIn("elapsed 00:00:30", self.messages[-1])
        self.assertIn("catalogued=1,000", self.messages[-1])
        self.assertIn("estimating", self.messages[-1])
        self.reporter.report(force=True)
        self.assertEqual(len(self.messages), 3)

    def test_cataloguing_rate_needs_both_minimum_time_and_progress(self):
        self.reporter.report()
        self.state.update(catalogued=1002, pending=100)
        self.clock.advance(4)
        self.reporter.report(force=True)
        self.assertIn("estimating", self.messages[-1])
        self.clock.advance(1)
        self.reporter.report(force=True)
        self.assertIn(": 00:04:10", self.messages[-1])
        self.assertIn("provisional", self.messages[-1])
        self.state["discovery_complete"] = True
        self.reporter.report(force=True)
        self.assertIn("cataloguing ETA (known backlog): 00:04:10", self.messages[-1])
        self.assertNotIn("provisional", self.messages[-1])

    def test_failed_or_one_catalogued_does_not_create_a_rate(self):
        self.reporter.report()
        self.clock.advance(60)
        self.state.update(catalogued=1001, failed=11002, pending=0)
        self.reporter.report()
        self.assertIn("estimating", self.messages[-1])
        self.assertNotIn("complete=True", self.messages[-1])

    def test_baseline_resets_when_leaving_and_reentering_collection(self):
        self.reporter.report()
        self.clock.advance(60)
        self.state.update(phase="report", catalogued=2000)
        self.reporter.report()
        self.clock.advance(60)
        self.state["phase"] = "collection"
        self.reporter.report()
        self.assertIn("estimating", self.messages[-1])
        self.clock.advance(5)
        self.state.update(catalogued=2002, pending=20)
        self.reporter.report(force=True)
        self.assertIn(": 00:00:50", self.messages[-1])

    def test_counter_reset_does_not_reuse_prior_rate(self):
        self.reporter.report()
        self.clock.advance(5)
        self.state.update(catalogued=1004, pending=20)
        self.reporter.report(force=True)
        self.assertIn(": 00:00:25", self.messages[-1])
        # Even a decrease still above the baseline invalidates the old rate.
        self.state["catalogued"] = 1003
        self.reporter.report(force=True)
        self.assertIn("estimating", self.messages[-1])

    def test_unknown_counts_never_produce_a_fake_duration(self):
        self.state.update(catalogued=None, pending=None, failed=None, discovered=None)
        self.reporter.report()
        self.clock.advance(60)
        self.reporter.report()
        self.assertIn("discovered=unknown", self.messages[-1])
        self.assertIn("unavailable (pending unknown)", self.messages[-1])
        self.state.update(catalogued=100, pending=20)
        self.reporter.report(force=True)
        self.assertIn("estimating", self.messages[-1])
        self.clock.advance(5)
        self.state["catalogued"] = 102
        self.reporter.report(force=True)
        self.assertIn(": 00:00:50", self.messages[-1])

    def test_verification_uses_attempted_not_verified_and_is_phase_only(self):
        self.state.update(phase="verification", verification={
            "total": 2000, "attempted": 1000, "verified": 4,
            "failed": 7, "pending": 1000, "status": "running",
        })
        self.reporter.report()
        self.clock.advance(5)
        self.state["verification"].update(attempted=1002, failed=9, pending=998)
        self.reporter.report(force=True)
        message = self.messages[-1]
        self.assertIn("verification ETA (phase-only): 00:41:35", message)
        for text in ("total=2,000", "attempted=1,002", "verified=4", "failed=9", "status=running"):
            self.assertIn(text, message)
        self.assertNotIn("cataloguing ETA", message)
        self.assertNotIn("checked=", message)
        self.assertIn("whole-workflow ETA unavailable", message)

    def test_verification_does_not_use_collection_elapsed_or_prior_attempts(self):
        self.reporter.report()
        self.clock.advance(100)
        self.state.update(phase="verification", verification={
            "total": 200, "attempted": 100, "verified": 90,
            "failed": 10, "pending": 100, "status": "running",
        })
        self.reporter.report()
        self.assertIn("verification ETA (phase-only): estimating", self.messages[-1])
        self.clock.advance(5)
        self.state["verification"]["attempted"] += 1
        self.reporter.report(force=True)
        self.assertIn("estimating", self.messages[-1])

    def test_missing_verification_counts_are_unknown_not_complete(self):
        self.state.update(phase="verification", verification={"status": "failed"})
        self.reporter.report()
        self.assertIn("attempted=unknown", self.messages[-1])
        self.assertIn("verified=unknown", self.messages[-1])
        self.assertIn("verification ETA (phase-only): unavailable", self.messages[-1])

    def test_elapsed_formats_hours(self):
        self.reporter.report()
        self.clock.advance(3661)
        self.reporter.report()
        self.assertIn("elapsed 01:01:01", self.messages[-1])

    def test_disabled_report_does_not_sample_or_emit(self):
        def unexpected():
            self.fail("disabled reporter sampled")
        reporter = ProgressReporter(unexpected, enabled=False, emit=self.messages.append)
        reporter.report(force=True)
        self.assertEqual(self.messages, [])

    def test_default_emitter_prints_and_flushes_stderr(self):
        stream = io.StringIO()
        with redirect_stderr(stream), patch.object(stream, "flush", wraps=stream.flush) as flush:
            ProgressReporter(lambda: self.state).report()
        self.assertIn("phase=collection", stream.getvalue())
        self.assertTrue(stream.getvalue().endswith("\n"))
        flush.assert_called_once_with()

    def test_interval_must_be_positive_and_finite(self):
        for interval in (0, -1, float("nan"), float("inf")):
            with self.subTest(interval=interval), self.assertRaises(ValueError):
                ProgressReporter(snapshot, interval=interval)


class ProgressAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_enter_heartbeat_and_exit_force_unchanged_snapshots(self):
        state = snapshot()
        clock = FakeClock()
        messages = []
        sleeping = asyncio.Event()
        tick = asyncio.Event()
        sampled = asyncio.Event()
        real_sleep = asyncio.sleep
        delays = []

        async def sleep(delay):
            delays.append(delay)
            sleeping.set()
            await tick.wait()
            tick.clear()

        def emit(message):
            messages.append(message)
            sampled.set()

        reporter = ProgressReporter(lambda: state, interval=30, clock=clock, emit=emit)
        with patch("agents.progress.asyncio.sleep", side_effect=sleep):
            async with reporter as entered:
                self.assertIs(entered, reporter)
                self.assertEqual(len(messages), 1)
                task = reporter._task
                await asyncio.wait_for(sleeping.wait(), 1)
                sampled.clear()
                clock.advance(30)
                tick.set()
                await asyncio.wait_for(sampled.wait(), 1)
                self.assertEqual(len(messages), 2)
                self.assertIn("catalogued=1,000", messages[-1])
                state["activity"] = "final activity"
            self.assertTrue(task.done())
            self.assertTrue(task.cancelled())
            self.assertIsNone(reporter._task)
            self.assertEqual(len(messages), 3)
            self.assertIn("activity=final activity", messages[-1])
            await real_sleep(0)
            self.assertEqual(len(messages), 3)
        self.assertEqual(delays, [30, 30])

    async def test_body_exception_is_preserved_and_task_is_cleaned_up(self):
        messages = []
        reporter = ProgressReporter(snapshot, emit=messages.append)
        with self.assertRaisesRegex(RuntimeError, "body failure"):
            async with reporter:
                task = reporter._task
                await asyncio.sleep(0)
                raise RuntimeError("body failure")
        self.assertTrue(task.done())
        self.assertIsNone(reporter._task)
        self.assertEqual(len(messages), 2)

    async def test_cancelled_body_emits_final_and_leaves_no_heartbeat(self):
        messages = []
        reporter = ProgressReporter(snapshot, emit=messages.append)
        entered = asyncio.Event()

        async def run():
            async with reporter:
                entered.set()
                await asyncio.Event().wait()

        runner = asyncio.create_task(run())
        await entered.wait()
        heartbeat = reporter._task
        runner.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await runner
        self.assertTrue(heartbeat.done())
        self.assertIsNone(reporter._task)
        self.assertEqual(len(messages), 2)

    async def test_disabled_context_creates_no_task_and_never_samples(self):
        def unexpected():
            self.fail("disabled reporter sampled")
        reporter = ProgressReporter(unexpected, enabled=False)
        async with reporter:
            reporter.report(force=True)
            self.assertIsNone(reporter._task)

    async def test_nested_context_rejected_without_leaking_task(self):
        reporter = ProgressReporter(snapshot, emit=lambda message: None)
        async with reporter:
            task = reporter._task
            with self.assertRaisesRegex(RuntimeError, "already running"):
                await reporter.__aenter__()
        self.assertTrue(task.done())
