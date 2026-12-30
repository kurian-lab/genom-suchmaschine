"""Offline usage accounting contracts; all writes use temporary workspaces."""

import json
import math
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from openai.types.chat import ChatCompletion

from agents.usage import BudgetExceeded, UsageAccountingError, UsageBudgetExceeded, UsageTracker


def response(usage=None, **extra):
    return SimpleNamespace(id="chatcmpl-offline", model="actual-model", usage=usage, **extra)


def reported(prompt=100, completion=20, **extra):
    return {"prompt_tokens": prompt, "completion_tokens": completion,
            "total_tokens": prompt + completion, **extra}


class UsageTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "workspace"

    def tracker(self, **settings):
        return UsageTracker(self.root, **settings)

    def record(self, tracker, usage=None, *, model="requested-model", phase="research", **extra):
        tracker.record(response(usage, **extra), model=model, phase=phase)

    def events(self):
        return [json.loads(line) for line in (self.root / "model-usage.jsonl").read_text().splitlines()]

    def test_explicit_prices_cache_subsets_and_reasoning_are_not_double_counted(self):
        tracker = self.tracker(input_price_per_million=2, output_price_per_million=8,
                               cached_input_price_per_million=0.5)
        self.record(tracker, reported(1000, 200,
                    prompt_tokens_details={"cached_tokens": 400, "cache_write_tokens": 100},
                    completion_tokens_details={"reasoning_tokens": 150}))
        summary = tracker.summary()
        self.assertEqual((summary["input_tokens"], summary["output_tokens"], summary["total_tokens"]), (1000, 200, 1200))
        self.assertEqual((summary["cached_input_tokens"], summary["cache_write_input_tokens"]), (400, 100))
        self.assertAlmostEqual(summary["cost_usd"], (600 * 2 + 400 * 0.5 + 200 * 8) / 1e6)
        self.assertEqual(summary["per_model"]["actual-model"]["calls"], 1)
        self.assertEqual(summary["per_phase"]["research"]["total_tokens"], 1200)
        event = self.events()[0]
        self.assertEqual((event["model"], event["requested_model"], event["response_id"]),
                         ("actual-model", "requested-model", "chatcmpl-offline"))
        self.assertEqual(json.loads((self.root / "usage.json").read_text()), summary)

    def test_cache_price_defaults_to_normal_input_and_rates_apply_to_all_models(self):
        tracker = self.tracker(input_price_per_million=3, output_price_per_million=9)
        self.record(tracker, reported())
        tracker.record({"model": "verifier-model", "usage": reported()}, model="verification", phase="verification")
        summary = tracker.summary()
        self.assertEqual(summary["calls"], 2)
        self.assertAlmostEqual(summary["cost_usd"], 2 * (100 * 3 + 20 * 9) / 1e6)
        self.assertEqual(summary["pricing"]["cached_input_price_per_million"], 3)
        self.assertIsNone(summary["cached_input_tokens"])
        self.assertEqual(summary["unreported_cached_input_tokens_calls"], 2)
        self.assertIn("matching configured rates", " ".join(summary["limitations"]))

    def test_no_hardcoded_or_provider_reported_price(self):
        tracker = self.tracker()
        self.record(tracker, reported(cost=123.45))
        summary = tracker.summary()
        self.assertIsNone(summary["cost_usd"])
        self.assertEqual(summary["unknown_cost_calls"], 1)
        self.assertEqual(summary["known_cost_usd"], 0)
        self.assertTrue(all(value is None for value in summary["pricing"].values()))
        self.assertNotIn("123.45", (self.root / "model-usage.jsonl").read_text())

    def test_missing_and_partial_are_unknown_not_zero_but_reported_parts_are_retained(self):
        tracker = self.tracker()
        tracker.record(Mock(), model="requested-model", phase="research")
        self.record(tracker, {"prompt_tokens": 30})
        self.record(tracker, reported(0, 0), phase="verification")
        summary = tracker.summary()
        self.assertEqual((summary["calls"], summary["missing_usage_calls"], summary["partial_usage_calls"]), (3, 1, 1))
        self.assertIsNone(summary["input_tokens"])
        self.assertIsNone(summary["output_tokens"])
        self.assertIsNone(summary["total_tokens"])
        self.assertEqual(summary["known_input_tokens"], 30)
        self.assertEqual(summary["per_phase"]["verification"]["total_tokens"], 0)
        self.assertTrue(summary["per_phase"]["verification"]["usage_complete"])
        self.assertFalse(summary["usage_complete"])
        tracker.before_request("any", "any")  # No configured budget.

    def test_provider_compatible_input_output_and_cache_fields(self):
        tracker = self.tracker()
        self.record(tracker, {"input_tokens": 90, "output_tokens": 10,
                              "input_tokens_details": {"cached_tokens": 40, "cache_creation_tokens": 5}})
        self.assertEqual(tracker.summary()["total_tokens"], 100)
        self.assertEqual(self.events()[0]["total_tokens_source"], "input_plus_output")
        self.assertEqual(tracker.summary()["cached_input_tokens"], 40)
        self.assertEqual(tracker.summary()["cache_write_input_tokens"], 5)

    def test_native_separate_cache_input_is_normalized_only_from_reported_parts(self):
        tracker = self.tracker(max_tokens=1000)
        self.record(tracker, {"input_tokens": 10, "output_tokens": 5,
                              "cache_read_input_tokens": 50, "cache_creation_input_tokens": 20})
        event = self.events()[0]
        self.assertEqual((event["reported_input_tokens"], event["input_tokens"], event["total_tokens"]), (10, 80, 85))
        self.assertEqual(event["input_accounting"], "separate_cache_input")
        tracker.before_request("any", "verification")
        self.record(tracker, {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 50})
        self.assertIsNone(self.events()[1]["input_tokens"])
        with self.assertRaises(UsageBudgetExceeded):
            tracker.before_request("any", "verification")

    def test_real_sdk_usage_and_extra_cache_fields(self):
        tracker = self.tracker()
        completion = ChatCompletion.model_validate({
            "id": "chatcmpl-sdk", "model": "sdk-model", "object": "chat.completion", "created": 0,
            "choices": [], "usage": {**reported(), "cache_write_input_tokens": 10,
                                      "prompt_tokens_details": {"cached_tokens": 30}},
        })
        tracker.record(completion, model="requested", phase="verification")
        event = self.events()[0]
        self.assertEqual(event["cache_write_input_tokens"], 10)
        self.assertEqual(event["cached_input_tokens"], 30)
        self.assertEqual(event["response_id"], "chatcmpl-sdk")

    def test_sensitive_payloads_never_appear_in_either_log(self):
        tracker = self.tracker()
        private = "secret prompt body and api key sk-private-credential"
        tracker.record({"id": private, "model": private, "usage": reported(secret=private),
                        "choices": [{"message": {"content": private}}], "api_key": private,
                        "headers": {"Authorization": private}, "prompt": private},
                       model="safe-model", phase="verification")
        tracker.record({"id": "sk-sensitive", "usage": reported()}, model="safe-model", phase="verification")
        for name in ("usage.json", "model-usage.jsonl"):
            text = (self.root / name).read_text()
            for forbidden in (private, "sk-sensitive", "Authorization", "api_key", "choices", "secret prompt"):
                self.assertNotIn(forbidden, text)
        self.assertIsNone(self.events()[0]["response_id"])
        self.assertEqual(self.events()[0]["model"], "safe-model")

    def test_token_threshold_is_shared_and_checked_only_before_next_request(self):
        tracker = self.tracker(max_tokens=100)
        tracker.before_request("research-model", "research")
        self.assertEqual(tracker.summary()["calls"], 0)
        self.record(tracker, reported(80, 30))  # In flight request crosses threshold.
        self.assertEqual(tracker.summary()["total_tokens"], 110)
        self.assertEqual(len(self.events()), 1)
        with self.assertRaises(UsageBudgetExceeded):
            tracker.before_request("verifier-model", "verification")
        self.assertEqual(tracker.summary()["limits"]["kind"], "pre_request_stop_threshold")
        self.assertTrue(tracker.summary()["limits"]["in_flight_may_exceed"])
        self.assertIs(BudgetExceeded, UsageBudgetExceeded)

    def test_cost_threshold_and_equal_token_threshold_stop_next_request(self):
        tracker = self.tracker(max_cost_usd=0.0003, input_price_per_million=1, output_price_per_million=10)
        self.record(tracker, reported())
        self.assertEqual(tracker.summary()["cost_usd"], 0.0003)
        with self.assertRaisesRegex(UsageBudgetExceeded, "cost stop threshold"):
            tracker.before_request("other", "verification")
        other = UsageTracker(self.root / "other", max_tokens=120)
        self.record(other, reported())
        with self.assertRaisesRegex(UsageBudgetExceeded, "token stop threshold"):
            other.before_request("other", "verification")

    def test_any_budget_fails_closed_after_missing_or_partial_core_usage(self):
        for settings in ({"max_tokens": 1000}, {"max_cost_usd": 1}):
            for usage in (None, {"total_tokens": 50}, {"prompt_tokens": 25}):
                with self.subTest(settings=settings, usage=usage), TemporaryDirectory() as directory:
                    tracker = UsageTracker(Path(directory), **settings)
                    self.record(tracker, usage)
                    self.assertEqual(tracker.summary()["calls"], 1)
                    with self.assertRaisesRegex(UsageBudgetExceeded, "missing or partial"):
                        tracker.before_request("other", "verification")
                    self.assertEqual(len((Path(directory) / "model-usage.jsonl").read_text().splitlines()), 1)

    def test_unknown_cost_or_discounted_cache_count_fails_closed_for_cost_budget(self):
        for rates in ({}, {"input_price_per_million": 1, "output_price_per_million": 2,
                           "cached_input_price_per_million": 0.1}):
            with self.subTest(rates=rates), TemporaryDirectory() as directory:
                tracker = UsageTracker(Path(directory), max_cost_usd=1, **rates)
                self.record(tracker, reported())
                self.assertIsNone(tracker.summary()["cost_usd"])
                with self.assertRaisesRegex(UsageBudgetExceeded, "pricing is unknown"):
                    tracker.before_request("other", "verification")

    def test_invalid_usage_values_and_inconsistent_totals_are_not_accepted_as_zero(self):
        for usage in ({"prompt_tokens": -1, "completion_tokens": math.nan, "total_tokens": True},
                      {"prompt_tokens": "10", "completion_tokens": math.inf},
                      {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 100},
                      reported(prompt_tokens_details={"cached_tokens": 101})):
            with self.subTest(usage=usage), TemporaryDirectory() as directory:
                tracker = UsageTracker(Path(directory), max_tokens=1000)
                self.record(tracker, usage)
                self.assertFalse(tracker.summary()["usage_complete"])
                with self.assertRaises(UsageBudgetExceeded):
                    tracker.before_request("any", "research")

    def test_validation_is_early_and_allows_explicit_zero_rates(self):
        for name in ("max_cost_usd", "input_price_per_million", "output_price_per_million", "cached_input_price_per_million"):
            for invalid in (-1, math.nan, math.inf, -math.inf, True, "1"):
                with self.subTest(name=name, invalid=invalid), self.assertRaises(ValueError):
                    self.tracker(**{name: invalid})
        for invalid in (0, -1, 1.5, math.inf, math.nan, True):
            with self.subTest(max_tokens=invalid), self.assertRaises(ValueError):
                self.tracker(max_tokens=invalid)
        with self.assertRaises(ValueError):
            self.tracker(max_cost_usd=0)
        self.assertFalse(self.root.exists())
        tracker = self.tracker(input_price_per_million=0, output_price_per_million=0,
                               cached_input_price_per_million=0)
        self.record(tracker, reported())
        self.assertEqual(tracker.summary()["cost_usd"], 0)

    def test_journal_is_append_only_and_authoritative_after_restart(self):
        tracker = self.tracker(input_price_per_million=2, output_price_per_million=3)
        self.record(tracker, reported())
        original = (self.root / "model-usage.jsonl").read_bytes()
        (self.root / "usage.json").write_text("stale summary")
        restored = self.tracker(max_tokens=240)
        self.assertEqual(restored.summary()["calls"], 1)
        self.assertEqual(restored.summary()["cost_usd"], tracker.summary()["cost_usd"])
        self.assertEqual(json.loads((self.root / "usage.json").read_text()), restored.summary())
        self.record(restored, reported(), phase="verification")
        self.assertTrue((self.root / "model-usage.jsonl").read_bytes().startswith(original))
        self.assertEqual(len(self.events()), 2)
        self.assertIsNone(restored.summary()["cost_usd"])
        self.assertGreater(restored.summary()["known_cost_usd"], 0)
        with self.assertRaises(UsageBudgetExceeded):
            restored.before_request("any", "verification")
        self.assertEqual(json.loads((self.root / "usage.json").read_text()), restored.summary())

    def test_returned_request_survives_summary_write_failure_without_conflicting_retry(self):
        tracker = self.tracker()
        with (patch.object(tracker, "_save_summary", side_effect=OSError("private filesystem details")),
              self.assertRaisesRegex(UsageAccountingError, "after the request was journaled")):
            self.record(tracker, reported())
        journal = (self.root / "model-usage.jsonl").read_bytes()
        self.assertEqual(tracker.summary()["calls"], 1)
        self.assertFalse(tracker.summary()["accounting_healthy"])
        self.assertNotIn("private filesystem details", json.dumps(tracker.summary()))
        for phase in ("research", "verification"):
            with self.assertRaises(UsageAccountingError):
                tracker.before_request("any", phase)
        with self.assertRaises(UsageAccountingError):
            self.record(tracker, reported())
        self.assertEqual((self.root / "model-usage.jsonl").read_bytes(), journal)
        restored = self.tracker()
        self.assertTrue(restored.summary()["accounting_healthy"])
        self.assertEqual(restored.summary()["total_tokens"], 120)
        self.assertEqual((self.root / "model-usage.jsonl").read_bytes(), journal)
        self.assertEqual(json.loads((self.root / "usage.json").read_text()), restored.summary())
        restored.before_request("any", "verification")
        with self.assertRaises(UsageAccountingError):
            tracker.before_request("any", "verification")

    def test_journal_append_failure_is_sticky_without_any_configured_budget(self):
        tracker = self.tracker()
        original_open = os.open

        def fail_append(path, flags, *args, **kwargs):
            if path == "model-usage.jsonl" and flags & os.O_APPEND:
                raise OSError("private filesystem details")
            return original_open(path, flags, *args, **kwargs)

        with (patch("agents.usage.os.open", side_effect=fail_append),
              self.assertRaisesRegex(UsageAccountingError, "journal persistence failed")):
            self.record(tracker, reported())
        self.assertEqual(tracker.summary()["calls"], 0)
        self.assertFalse(tracker.summary()["accounting_healthy"])
        self.assertFalse((self.root / "model-usage.jsonl").exists())
        for phase in ("research", "verification"):
            with self.assertRaises(UsageAccountingError):
                tracker.before_request("any", phase)
        with self.assertRaises(UsageAccountingError):
            self.record(tracker, reported())
        self.assertFalse((self.root / "model-usage.jsonl").exists())
        self.assertNotIn("private filesystem details", json.dumps(tracker.summary()))

    def test_uncertain_journal_fsync_never_blindly_reappends_a_returned_request(self):
        tracker = self.tracker()
        with (patch("agents.usage.os.fsync", side_effect=OSError("fsync error")),
              self.assertRaises(UsageAccountingError)):
            self.record(tracker, reported())
        self.assertFalse(tracker.summary()["accounting_healthy"])
        with self.assertRaises(UsageAccountingError):
            self.record(tracker, reported())
        # flush completed before fsync failed: restoration must replay this
        # complete journal line once, not retry an uncertain append in-place.
        self.assertEqual(self.tracker().summary()["calls"], 1)
        self.assertEqual(len(self.events()), 1)

    def test_summary_replace_failure_keeps_journal_and_previous_summary(self):
        tracker = self.tracker()
        self.record(tracker, reported())
        original_summary = (self.root / "usage.json").read_bytes()
        with (patch("agents.usage.os.replace", side_effect=OSError("replace failed")),
              self.assertRaises(UsageAccountingError)):
            self.record(tracker, reported(), phase="verification")
        self.assertEqual(tracker.summary()["calls"], 2)
        self.assertEqual(len(self.events()), 2)
        self.assertEqual((self.root / "usage.json").read_bytes(), original_summary)
        self.assertEqual(list(self.root.glob(".usage-*.tmp")), [])
        with self.assertRaises(UsageAccountingError):
            tracker.before_request("any", "verification")
        restored = self.tracker()
        self.assertEqual(restored.summary()["calls"], 2)
        self.assertEqual(json.loads((self.root / "usage.json").read_text()), restored.summary())

    def test_corrupt_or_missing_journal_is_not_silently_reset(self):
        self.root.mkdir()
        (self.root / "usage.json").write_text("{}")
        with self.assertRaisesRegex(RuntimeError, "without its request journal"):
            self.tracker()
        (self.root / "model-usage.jsonl").write_text('{"partial":')
        with self.assertRaisesRegex(RuntimeError, "Invalid model usage journal"):
            self.tracker()

    def test_cumulative_large_costs_stay_json_safe_and_budget_still_stops(self):
        tracker = self.tracker(input_price_per_million=1e308, output_price_per_million=0,
                               max_cost_usd=1.5e308)
        self.record(tracker, reported(1_000_000, 0))
        tracker.before_request("any", "verification")
        self.record(tracker, reported(1_000_000, 0))
        summary = tracker.summary()
        self.assertIsNone(summary["cost_usd"])  # Cannot be represented as a finite JSON float.
        self.assertIsNone(summary["known_cost_usd"])
        json.dumps(summary, allow_nan=False)
        with self.assertRaises(UsageBudgetExceeded):
            tracker.before_request("any", "verification")

    @staticmethod
    def snapshot(directory):
        return {path.relative_to(directory): path.read_bytes() for path in directory.rglob("*") if path.is_file()}

    def test_constructor_rejects_workspace_and_ancestor_symlinks_before_reading(self):
        outside = self.root.parent / "outside"
        outside.mkdir()
        (outside / "model-usage.jsonl").write_text("Do not read this external journal")
        (outside / "usage.json").write_text("Do not replace this external summary")
        original = self.snapshot(outside)
        self.root.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(UsageAccountingError, "symlinks"):
            self.tracker()
        with self.assertRaisesRegex(UsageAccountingError, "symlinks"):
            UsageTracker(self.root / "missing-child")
        self.assertEqual(self.snapshot(outside), original)
        self.assertFalse((outside / "missing-child").exists())

    def test_workspace_symlink_retarget_is_rejected_before_requests_and_writes(self):
        for exists in (False, True):
            for action in ("before_request", "record"):
                with self.subTest(exists=exists, action=action), TemporaryDirectory() as directory:
                    root = Path(directory) / "workspace"
                    outside = Path(directory) / "outside"
                    outside.mkdir()
                    (outside / "model-usage.jsonl").write_text("external journal")
                    (outside / "usage.json").write_text("external summary")
                    if exists:
                        root.mkdir()
                    tracker = UsageTracker(root)
                    if exists:
                        root.rename(Path(directory) / "original-workspace")
                    root.symlink_to(outside, target_is_directory=True)
                    original = self.snapshot(outside)
                    with self.assertRaisesRegex(UsageAccountingError, "symlinks"):
                        if action == "before_request":
                            tracker.before_request("any", "research")
                        else:
                            self.record(tracker, reported())
                    self.assertFalse(tracker.summary()["accounting_healthy"])
                    self.assertEqual(self.snapshot(outside), original)
                    with self.assertRaises(UsageAccountingError):
                        tracker.before_request("any", "verification")

    def test_ancestor_symlink_retarget_is_rejected_even_before_first_workspace_mkdir(self):
        for exists in (False, True):
            for action in ("before_request", "record"):
                with self.subTest(exists=exists, action=action), TemporaryDirectory() as directory:
                    ancestor = Path(directory) / "ancestor"
                    ancestor.mkdir()
                    root = ancestor / "workspace"
                    if exists:
                        root.mkdir()
                    tracker = UsageTracker(root)
                    outside = Path(directory) / "outside"
                    outside.mkdir()
                    (outside / "sentinel").write_text("untouched")
                    original = self.snapshot(outside)
                    ancestor.rename(Path(directory) / "original-ancestor")
                    ancestor.symlink_to(outside, target_is_directory=True)
                    with self.assertRaisesRegex(UsageAccountingError, "symlinks"):
                        if action == "before_request":
                            tracker.before_request("any", "research")
                        else:
                            self.record(tracker, reported())
                    self.assertEqual(self.snapshot(outside), original)
                    self.assertFalse((outside / "workspace").exists())

    def test_existing_workspace_replacement_with_normal_directory_is_rejected(self):
        self.root.mkdir()
        tracker = self.tracker()
        self.root.rename(self.root.parent / "original-workspace")
        self.root.mkdir()
        (self.root / "sentinel").write_text("replacement directory")
        original = self.snapshot(self.root)
        with self.assertRaisesRegex(UsageAccountingError, "identity changed"):
            self.record(tracker, reported())
        self.assertEqual(self.snapshot(self.root), original)
        with self.assertRaises(UsageAccountingError):
            tracker.before_request("any", "research")

    def test_ancestor_replacement_is_rejected_even_if_workspace_inode_is_preserved(self):
        ancestor = self.root.parent / "ancestor"
        root = ancestor / "workspace"
        root.mkdir(parents=True)
        tracker = UsageTracker(root)
        identity = root.stat().st_ino
        moved = self.root.parent / "original-ancestor"
        ancestor.rename(moved)
        ancestor.mkdir()
        (moved / "workspace").rename(root)
        self.assertEqual(root.stat().st_ino, identity)
        with self.assertRaisesRegex(UsageAccountingError, "identity changed"):
            tracker.before_request("any", "research")
        with self.assertRaises(UsageAccountingError):
            self.record(tracker, reported())
        self.assertEqual(list(root.iterdir()), [])

    def test_first_normal_mkdir_is_allowed_and_then_workspace_identity_is_pinned(self):
        tracker = self.tracker()
        self.root.mkdir()
        tracker.before_request("any", "research")
        self.record(tracker, reported())
        original = self.root.parent / "original-workspace"
        self.root.rename(original)
        self.root.mkdir()
        with self.assertRaisesRegex(UsageAccountingError, "identity changed"):
            self.record(tracker, reported())
        self.assertEqual(len((original / "model-usage.jsonl").read_text().splitlines()), 1)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_disappeared_anchored_workspace_is_not_silently_recreated(self):
        self.root.mkdir()
        tracker = self.tracker()
        self.root.rmdir()
        with self.assertRaisesRegex(UsageAccountingError, "disappeared"):
            self.record(tracker, reported())
        self.assertFalse(self.root.exists())

    def test_retarget_between_constructor_check_and_journal_read_is_rejected(self):
        tracker = self.tracker()
        self.record(tracker, reported())
        outside = self.root.parent / "outside"
        outside.mkdir()
        (outside / "model-usage.jsonl").write_bytes((self.root / "model-usage.jsonl").read_bytes())
        (outside / "usage.json").write_text("external summary")
        original = self.snapshot(outside)
        moved = self.root.parent / "original-workspace"
        original_open_workspace = UsageTracker._open_workspace

        def retarget_before_open(instance, *, create=False):
            self.root.rename(moved)
            self.root.symlink_to(outside, target_is_directory=True)
            return original_open_workspace(instance, create=create)

        with (patch.object(UsageTracker, "_open_workspace", new=retarget_before_open),
              self.assertRaisesRegex(UsageAccountingError, "symlinks")):
            self.tracker()
        self.assertEqual(self.snapshot(outside), original)
        self.assertEqual(UsageTracker(moved).summary()["calls"], 1)

    def test_leaf_check_io_failure_is_sticky_before_any_request(self):
        tracker = self.tracker()
        with (patch.object(Path, "is_symlink", side_effect=PermissionError("private path")),
              self.assertRaises(UsageAccountingError)):
            tracker.before_request("any", "research")
        self.assertFalse(tracker.summary()["accounting_healthy"])
        with self.assertRaises(UsageAccountingError):
            tracker.before_request("any", "verification")
        self.assertNotIn("private path", json.dumps(tracker.summary()))

    def test_summary_retarget_and_temporary_cleanup_never_touch_external_files(self):
        tracker = self.tracker()
        outside = self.root.parent / "outside"
        outside.mkdir()
        (outside / "usage.json").write_text("external summary")
        (outside / "model-usage.jsonl").write_text("external journal")
        moved = self.root.parent / "original-workspace"
        original_dump = json.dump
        external_temporary = []

        def retarget_after_dump(*args, **kwargs):
            original_dump(*args, **kwargs)
            self.root.rename(moved)
            self.root.symlink_to(outside, target_is_directory=True)
            temporary = next(moved.glob(".usage-*.tmp"))
            external_temporary.append(outside / temporary.name)
            external_temporary[0].write_text("external temporary sentinel")

        with (patch("agents.usage.json.dump", side_effect=retarget_after_dump),
              self.assertRaisesRegex(UsageAccountingError, "symlinks")):
            self.record(tracker, reported())
        self.assertEqual(tracker.summary()["calls"], 1)
        self.assertFalse(tracker.summary()["accounting_healthy"])
        self.assertEqual((outside / "usage.json").read_text(), "external summary")
        self.assertEqual((outside / "model-usage.jsonl").read_text(), "external journal")
        self.assertEqual(external_temporary[0].read_text(), "external temporary sentinel")
        self.assertEqual(list(moved.glob(".usage-*.tmp")), [])
        self.assertEqual(UsageTracker(moved).summary()["calls"], 1)

    def test_usage_paths_cannot_write_through_symlinks(self):
        self.root.mkdir()
        outside = self.root.parent / "untouched"
        outside.write_text("original")
        (self.root / "model-usage.jsonl").symlink_to(outside)
        with self.assertRaisesRegex(RuntimeError, "symlinks"):
            self.tracker()
        self.assertEqual(outside.read_text(), "original")


if __name__ == "__main__":
    unittest.main()
