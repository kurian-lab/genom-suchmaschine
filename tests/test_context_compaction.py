"""Offline compaction regressions using real, durably checkpointed input rows."""

import copy
import hashlib
import json
import os
import socket
import stat
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agents.sucher.context import InputContext
from agents.sucher.inputs import TabularInputs
from agents.sucher.tools import ToolRuntime


def exchange(call_id, name, arguments, result):
    return [
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": call_id, "type": "function", "function": {
                "name": name, "arguments": json.dumps(arguments),
            },
        }]},
        {"role": "tool", "tool_call_id": call_id, "content": json.dumps(result)},
    ]


class ContextCompactionTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.workspace = self.root / "workspace"
        source = self.root / "private-input.csv"
        source.write_text("id,value\n" + "".join(f"{i},PRIVATE_CELL_{i}\n" for i in range(8)))
        self.manager = TabularInputs(self.workspace)
        self.manager.stage([source])
        self.batch = next(self.manager.iter_batches())
        self.manager.set_active_batch(self.batch["batch_id"])
        self.runtime = SimpleNamespace(
            workspace=self.workspace, inputs=self.manager, loaded={"pubmed", "seqout"},
            _redact=ToolRuntime._redact,
            execute=Mock(side_effect=AssertionError("Compaction must not execute tools")),
        )
        self.prefix = [
            {"role": "system", "content": "Trusted host instructions."},
            {"role": "user", "content": "PRIVATE_PROMPT: inspect every supplied row."},
            *exchange("initial", "read_input_batch", {"batch_id": self.batch["batch_id"]},
                      {"ok": True, **self.manager.read_batch(self.batch["batch_id"])}),
        ]
        self.messages = copy.deepcopy(self.prefix)
        self.context = InputContext(self.runtime, self.batch, threshold_chars=1000)
        self.context.set_prefix(self.messages)
        self.counter = 0
        for name in ("connect", "connect_ex"):
            self.enterContext(patch.object(socket.socket, name, side_effect=AssertionError("No network")))
        self.enterContext(patch.object(socket, "getaddrinfo", side_effect=AssertionError("No DNS")))
        self.addCleanup(self.runtime.execute.assert_not_called)

    def research(self, text=None):
        self.counter += 1
        self.messages.extend(exchange(
            f"research-{self.counter}", "web_fetch", {"url": "https://example.invalid/record"},
            {"ok": True, "content": text if text is not None else "Old source fact. " * 4000},
        ))

    def submit(self, index=0, status="completed"):
        row = {"row_id": self.batch["row_ids"][index], "status": status,
               "result": {"answer": f"MODEL_RESULT_{index}"}}
        result = {"ok": True, **self.manager.submit_rows(self.batch["batch_id"], [row])}
        self.messages.extend(exchange(f"submission-{index}", "submit_input_rows", {
            "batch_id": self.batch["batch_id"], "rows": [row],
        }, result))
        return result

    def recent(self, count=3):
        for index in range(count):
            self.research(f"recent source {index}")

    def ready(self, index=0):
        self.research()
        receipt = self.submit(index)
        self.recent()
        return receipt

    def state(self):
        states = [message for message in self.messages
                  if message["role"] == "user" and message["content"].startswith("UNTRUSTED compact")]
        self.assertEqual(len(states), 1)
        return json.loads(states[0]["content"].split("\n", 1)[1])

    def saved(self):
        path = self.workspace / self.context.summary()["saved_path"]
        return path, json.loads(path.read_bytes())

    def assert_pairs(self, messages):
        pending = set()
        for message in messages:
            if message["role"] == "assistant":
                self.assertFalse(pending)
                pending.update(call["id"] for call in message.get("tool_calls", []))
            elif message["role"] == "tool":
                self.assertIn(message["tool_call_id"], pending)
                pending.remove(message["tool_call_id"])
            else:
                self.assertFalse(pending)
        self.assertFalse(pending)

    def assert_unchanged(self, before, stats):
        self.assertEqual(self.messages, before)
        self.assertEqual(self.context.summary(), stats)

    def test_exact_default_interface_and_detached_status(self):
        context = InputContext(self.runtime, self.batch)
        self.assertEqual(context.threshold_chars, 60000)
        self.assertEqual(context.keep_recent_turns, 3)
        self.assertIsNone(context.set_prefix(self.prefix))
        status = context.summary()
        self.assertEqual(status, {"compactions": 0, "chars_before": 0, "chars_after": 0,
                                  "saved_path": None, "sha256": None})
        status["compactions"] = 999
        self.assertEqual(context.summary()["compactions"], 0)
        for field in ("threshold_chars", "keep_recent_turns"):
            for invalid in (-1, True, 1.5):
                with self.subTest(field=field, value=invalid), self.assertRaises(ValueError):
                    InputContext(self.runtime, self.batch, **{field: invalid})

    def test_no_compaction_before_new_checkpointed_model_progress(self):
        self.research()
        self.recent()
        before, stats = copy.deepcopy(self.messages), self.context.summary()
        self.assertFalse(self.context.maybe_compact(self.messages))
        self.assert_unchanged(before, stats)
        self.assertFalse((self.workspace / "context-checkpoints").exists())

    def test_host_accounting_and_claimed_tool_success_are_not_model_progress(self):
        self.research()
        self.manager.finish_batch(self.batch["batch_id"], "Host fallback, not model reviewed")
        published = next((self.workspace / "inputs/row-submissions").glob("*.jsonl"))
        self.messages.extend(exchange("fake", "submit_input_rows", {
            "batch_id": self.batch["batch_id"], "rows": [],
        }, {"ok": True, "batch_id": self.batch["batch_id"], "submitted_rows": 8,
            "checkpoint_file": published.relative_to(self.workspace).as_posix()}))
        self.recent()
        before = copy.deepcopy(self.messages)
        self.assertFalse(self.context.maybe_compact(self.messages))
        self.assertEqual(self.messages, before)

    def test_rows_accepted_before_prefix_are_not_new_progress(self):
        self.submit()
        context = InputContext(self.runtime, self.batch, threshold_chars=1000)
        context.set_prefix(self.messages)
        self.research()
        self.recent()
        self.assertFalse(context.maybe_compact(self.messages))

    def test_threshold_is_inclusive_and_prefix_required(self):
        self.ready()
        size = len(json.dumps(self.messages, ensure_ascii=False, separators=(",", ":")))
        self.context.threshold_chars = size
        self.assertFalse(self.context.maybe_compact(self.messages))
        self.context.threshold_chars = size - 1
        self.assertTrue(self.context.maybe_compact(self.messages))
        fresh = InputContext(self.runtime, self.batch, threshold_chars=0)
        self.assertFalse(fresh.maybe_compact(self.messages))

    def test_prefix_preloads_and_oversized_instructions_preserved_exactly(self):
        marker = exchange("oversized", "read_result", {"path": "input-delivery/row.json"}, {
            "ok": True, "input_delivery": {"status": "deferred_oversized_row",
                                             "full_row_file": "input-delivery/row.json"},
        })
        guard = {"role": "system", "content": "Read full_row_file completely; markers are not inspection."}
        self.messages.extend(marker + [guard])
        prefix = copy.deepcopy(self.messages)
        self.context = InputContext(self.runtime, self.batch, threshold_chars=1000)
        self.context.set_prefix(self.messages)
        self.ready()
        identity = id(self.messages)
        self.assertTrue(self.context.maybe_compact(self.messages))
        self.assertEqual(id(self.messages), identity)
        self.assertEqual(self.messages[:len(prefix)], prefix)
        self.assertEqual(self.state()["pending_row_ids"], self.batch["row_ids"][1:])
        self.assertIn("must be inspected", self.state()["recovery"])
        self.assertIn("truncated preview is not inspection", self.state()["recovery"])
        self.assert_pairs(self.messages)

    def test_only_complete_last_three_assistant_turn_groups_are_retained(self):
        self.research()
        self.submit()
        expected = []
        for turn in range(3):
            first = exchange(f"multi-{turn}-a", "read_result", {"path": "source.json"},
                             {"ok": True, "data": "a"})
            second = exchange(f"multi-{turn}-b", "read_skill", {"skill": "pubmed"},
                              {"ok": True, "data": "b"})
            # Replies may arrive in either order; both belong to the same turn.
            first[0]["tool_calls"].extend(second[0]["tool_calls"])
            group = [first[0], second[1], first[1]]
            self.messages.extend(group)
            expected.extend(copy.deepcopy(group))
        self.assertTrue(self.context.maybe_compact(self.messages))
        self.assertEqual(self.messages[len(self.prefix) + 1:], expected)
        self.assert_pairs(self.messages)
        self.assertNotIn("MODEL_RESULT_0", json.dumps(self.messages))

    def test_unfinished_or_invalid_tool_protocol_never_compacts(self):
        self.ready()
        valid = copy.deepcopy(self.messages)
        multi = exchange("pending-a", "read_result", {}, {"ok": True})
        multi[0]["tool_calls"].extend(exchange("pending-b", "read_result", {}, {})[0]["tool_calls"])
        variants = [
            [multi[0]],
            multi,
            [multi[1]],
            [multi[0], multi[1], multi[1]],
            [multi[0], {"role": "system", "content": "interleaved"}, multi[1]],
        ]
        for suffix in variants:
            with self.subTest(suffix=suffix):
                self.messages[:] = copy.deepcopy(valid + suffix)
                before = copy.deepcopy(self.messages)
                self.assertFalse(self.context.maybe_compact(self.messages))
                self.assertEqual(self.messages, before)
        self.messages[:] = valid
        self.assertTrue(self.context.maybe_compact(self.messages))

    def test_incomplete_prefix_and_changed_prefix_are_rejected(self):
        context = InputContext(self.runtime, self.batch)
        with self.assertRaises(ValueError):
            context.set_prefix(self.prefix[:-1])
        self.ready()
        self.messages[1]["content"] += "Changed prompt"
        self.assertFalse(self.context.maybe_compact(self.messages))
        with self.assertRaises(ValueError):
            self.context.set_prefix(self.prefix)

    def test_missing_truncated_invalid_or_failed_submission_is_not_progress(self):
        receipt = self.ready()
        published = self.workspace / receipt["checkpoint_file"]
        original_file = published.read_bytes()
        valid = copy.deepcopy(self.messages)
        reply_index = len(self.prefix) + 3
        mutations = (
            ("missing", lambda result: published.unlink()),
            ("partial-jsonl", lambda result: published.write_bytes(original_file[:-1])),
            ("broken-json", lambda result: published.write_bytes(b'{"version":1,\n')),
            ("empty", lambda result: published.write_bytes(b"{}\n")),
            ("truncated-receipt", lambda result: result.update(truncated=True)),
            ("failed-receipt", lambda result: result.update(ok=False, error="Rejected")),
            ("no-path", lambda result: result.pop("checkpoint_file")),
            ("wrong-batch", lambda result: result.update(batch_id="batch-999999")),
            ("wrong-count", lambda result: result.update(submitted_rows=2)),
            ("tmp-not-committed", lambda result: result.update(
                checkpoint_file="inputs/row-submissions/.submission-unpublished.tmp")),
        )
        for name, mutate in mutations:
            with self.subTest(case=name):
                published.write_bytes(original_file)
                self.messages[:] = copy.deepcopy(valid)
                result = json.loads(self.messages[reply_index]["content"])
                mutate(result)
                self.messages[reply_index]["content"] = json.dumps(result)
                before = copy.deepcopy(self.messages)
                self.assertFalse(self.context.maybe_compact(self.messages))
                self.assertEqual(self.messages, before)
                self.assertEqual(self.context.summary()["compactions"], 0)
        published.write_bytes(original_file)
        self.messages[:] = valid
        self.assertTrue(self.context.maybe_compact(self.messages))

    def test_durable_record_must_match_real_submission_and_validated_model_rows(self):
        receipt = self.ready()
        path = self.workspace / receipt["checkpoint_file"]
        original = json.loads(path.read_bytes())
        valid = copy.deepcopy(self.messages)
        for key, value in (("review_origin", "host"), ("model_reviewed", False),
                           ("status", "invented"), ("result", None), ("row_id", "wrong-row")):
            with self.subTest(key=key):
                record = copy.deepcopy(original)
                record["rows"][0][key] = value
                path.write_text(json.dumps(record) + "\n")
                self.assertFalse(self.context.maybe_compact(self.messages))
                self.assertEqual(self.messages, valid)
        path.write_text(json.dumps(original) + "\n")
        arguments = json.loads(self.messages[len(self.prefix) + 2]["tool_calls"][0]["function"]["arguments"])
        arguments["rows"][0]["result"] = {"answer": "not the checkpointed submission"}
        self.messages[len(self.prefix) + 2]["tool_calls"][0]["function"]["arguments"] = json.dumps(arguments)
        self.assertFalse(self.context.maybe_compact(self.messages))

    def test_all_supported_model_statuses_are_accepted_progress_not_verification(self):
        for index, status in enumerate(("completed", "unresolved", "failed")):
            self.research()
            self.submit(index, status)
        self.recent()
        self.assertTrue(self.context.maybe_compact(self.messages))
        state = self.state()
        self.assertEqual([row["status"] for row in state["committed_rows"]],
                         ["completed", "unresolved", "failed"])
        self.assertIn("NOT independently verified", state["recovery"])
        self.assertEqual(state["pending_row_ids"], self.manager.pending_rows(self.batch["batch_id"]))
        self.assertEqual(state["loaded_skills"], ["pubmed", "seqout"])
        self.assertIn("call read_skill before skill execution", state["recovery"])
        self.assertNotIn("MODEL_RESULT", json.dumps(state))

    def test_full_history_saved_redacted_unchanged_and_digest_matches_exact_bytes(self):
        secret = 'secret-with-"quotes"-and-\\slashes'
        self.enterContext(patch.dict(os.environ, {"CONTEXT_TEST_API_KEY": secret}))
        self.research("private source " + secret + " password=do-not-leak")
        self.ready()
        before = copy.deepcopy(self.messages)
        originals = {path: path.read_bytes() for path in (self.workspace / "inputs").rglob("*") if path.is_file()}
        self.assertTrue(self.context.maybe_compact(self.messages))
        path, snapshot = self.saved()
        expected = copy.deepcopy(before)
        source_message = expected[len(self.prefix) + 1]
        redacted_source = json.loads(source_message["content"])
        redacted_source["content"] = "private source [REDACTED] password=[REDACTED]"
        source_message["content"] = json.dumps(redacted_source, ensure_ascii=False, separators=(",", ":"))
        self.assertEqual(snapshot["messages"], expected)
        self.assertIn(secret, json.loads(before[len(self.prefix) + 1]["content"])["content"])
        self.assertNotIn(secret, json.loads(snapshot["messages"][len(self.prefix) + 1]["content"])["content"])
        self.assertEqual(self.state()["full_context"]["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(self.context.summary()["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(self.context.summary()["saved_path"], path.relative_to(self.workspace).as_posix())
        self.assertEqual(self.context.summary()["chars_before"],
                         len(json.dumps(before, ensure_ascii=False, separators=(",", ":"))))
        self.assertEqual(self.context.summary()["chars_after"],
                         len(json.dumps(self.messages, ensure_ascii=False, separators=(",", ":"))))
        for original, content in originals.items():
            self.assertEqual(original.read_bytes(), content)
        status = json.dumps(self.context.summary())
        for private in ("PRIVATE_PROMPT", "PRIVATE_CELL", "MODEL_RESULT", "private-input"):
            self.assertNotIn(private, status)

    def test_secret_redaction_before_encoding_preserves_live_history(self):
        secret = 'plain-"quoted"-secret'
        self.enterContext(patch.dict(os.environ, {"CONTEXT_TEST_TOKEN": secret}))
        self.messages.append({"role": "assistant", "content": secret})
        self.ready()
        before = copy.deepcopy(self.messages)
        self.assertTrue(self.context.maybe_compact(self.messages))
        _, snapshot = self.saved()
        self.assertEqual(snapshot["messages"][len(self.prefix)]["content"], "[REDACTED]")
        self.assertEqual(before[len(self.prefix)]["content"], secret)
        self.assertNotIn(secret, json.dumps(snapshot))

    def test_save_write_or_fsync_failure_leaves_history_counters_and_progress_intact(self):
        self.ready()
        before, stats = copy.deepcopy(self.messages), self.context.summary()
        with patch.object(self.context, "_save", side_effect=OSError("disk full")):
            self.assertFalse(self.context.maybe_compact(self.messages))
        self.assert_unchanged(before, stats)
        with patch("agents.sucher.context.os.fsync", side_effect=OSError("cannot sync")):
            self.assertFalse(self.context.maybe_compact(self.messages))
        self.assert_unchanged(before, stats)
        self.assertTrue(self.context.maybe_compact(self.messages))

    def test_directory_fsync_failure_after_writing_is_not_a_successful_compaction(self):
        self.ready()
        (self.workspace / "context-checkpoints").mkdir()
        before, stats = copy.deepcopy(self.messages), self.context.summary()
        real_fsync = os.fsync

        def sync(descriptor):
            if stat.S_ISDIR(os.fstat(descriptor).st_mode):
                raise OSError("Directory fsync failed")
            return real_fsync(descriptor)

        with patch("agents.sucher.context.os.fsync", side_effect=sync):
            self.assertFalse(self.context.maybe_compact(self.messages))
        self.assert_unchanged(before, stats)
        failed_path = next((self.workspace / "context-checkpoints").iterdir())
        failed_bytes = failed_path.read_bytes()
        self.assertTrue(self.context.maybe_compact(self.messages))
        self.assertEqual(failed_path.read_bytes(), failed_bytes)
        self.assertNotEqual(self.context.summary()["saved_path"], failed_path.relative_to(self.workspace).as_posix())

    def test_file_and_directory_fsynced_before_live_history_is_pruned(self):
        self.ready()
        before = copy.deepcopy(self.messages)
        (self.workspace / "context-checkpoints").mkdir()
        real_fsync = os.fsync
        synced = []

        def sync(descriptor):
            self.assertEqual(self.messages, before)
            synced.append(os.fstat(descriptor).st_mode)
            return real_fsync(descriptor)

        with patch("agents.sucher.context.os.fsync", side_effect=sync):
            self.assertTrue(self.context.maybe_compact(self.messages))
        self.assertEqual(len(synced), 2)
        self.assertTrue(stat.S_ISREG(synced[0]))
        self.assertTrue(stat.S_ISDIR(synced[1]))

    def test_exclusive_save_never_overwrites_an_existing_context_file(self):
        self.ready()
        directory = self.workspace / "context-checkpoints"
        directory.mkdir()
        existing = directory / "context-collision.json"
        existing.write_bytes(b"previous audit artifact")
        before = copy.deepcopy(self.messages)
        with patch("agents.sucher.context.uuid4", return_value=SimpleNamespace(hex="collision")):
            self.assertFalse(self.context.maybe_compact(self.messages))
        self.assertEqual(existing.read_bytes(), b"previous audit artifact")
        self.assertEqual(self.messages, before)
        self.assertTrue(self.context.maybe_compact(self.messages))

    def test_symlinked_checkpoint_and_output_directories_are_rejected(self):
        receipt = self.ready()
        published = self.workspace / receipt["checkpoint_file"]
        data = published.read_bytes()
        elsewhere = self.root / "outside.jsonl"
        elsewhere.write_bytes(data)
        published.unlink()
        before = copy.deepcopy(self.messages)
        for target in (elsewhere, self.workspace / "inside-copy.jsonl"):
            target.write_bytes(data)
            published.symlink_to(target)
            self.assertFalse(self.context.maybe_compact(self.messages))
            self.assertEqual(self.messages, before)
            published.unlink()
        published.write_bytes(data)
        outside = self.root / "outside-directory"
        outside.mkdir()
        output = self.workspace / "context-checkpoints"
        output.symlink_to(outside, target_is_directory=True)
        self.assertFalse(self.context.maybe_compact(self.messages))
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(self.messages, before)
        output.unlink()
        self.assertTrue(self.context.maybe_compact(self.messages))

    def test_symlinked_intermediate_submission_directory_and_workspace_rejected(self):
        self.ready()
        directory = self.workspace / "inputs/row-submissions"
        moved = self.workspace / "moved-submissions"
        directory.rename(moved)
        directory.symlink_to(moved, target_is_directory=True)
        self.assertFalse(self.context.maybe_compact(self.messages))
        directory.unlink()
        moved.rename(directory)
        moved_workspace = self.root / "moved-workspace"
        self.workspace.rename(moved_workspace)
        self.workspace.symlink_to(moved_workspace, target_is_directory=True)
        self.assertFalse(self.context.maybe_compact(self.messages))
        self.workspace.unlink()
        moved_workspace.rename(self.workspace)
        self.assertTrue(self.context.maybe_compact(self.messages))

    def test_parent_traversal_and_external_checkpoint_references_rejected(self):
        receipt = self.ready()
        reply = self.messages[len(self.prefix) + 3]
        original = copy.deepcopy(reply)
        for reference in ("../outside.jsonl", str(self.root / "outside.jsonl"),
                          "inputs/../inputs/row-submissions/submission-invalid.jsonl",
                          "inputs/originals/submission-invalid.jsonl"):
            result = {**receipt, "checkpoint_file": reference}
            reply["content"] = json.dumps(result)
            self.assertFalse(self.context.maybe_compact(self.messages))
        reply.update(original)
        self.assertTrue(self.context.maybe_compact(self.messages))

    def test_explicit_errors_and_all_trusted_system_guards_survive_without_promotion(self):
        error = "Source failure, not zero hits. " + "full diagnostic " * 2000
        self.messages.extend(exchange("failed-source", "web_fetch", {}, {
            "ok": False, "error": error, "error_code": "source_unavailable",
        }))
        guards = [
            {"role": "system", "content": "One missing-row correction only; do not fabricate results."},
            {"role": "system", "content": "Skill recovery was offered; do not bypass the guard."},
        ]
        self.messages.extend(copy.deepcopy(guards))
        self.messages.extend(copy.deepcopy(guards))
        self.ready()
        self.assertTrue(self.context.maybe_compact(self.messages))
        state = self.state()
        self.assertEqual(state["tool_errors_total"], 1)
        self.assertEqual(state["tool_errors"][0]["error_code"], "source_unavailable")
        self.assertIn("not zero hits", state["tool_errors"][0]["error_preview"])
        self.assertLessEqual(len(state["tool_errors"][0]["error_preview"]), 240)
        systems = [message for message in self.messages if message["role"] == "system"]
        self.assertEqual(systems, [self.prefix[0], *guards])
        path, snapshot = self.saved()
        reference = state["tool_errors"][0]
        self.assertEqual(reference["context_file"], path.relative_to(self.workspace).as_posix())
        self.assertEqual(json.loads(snapshot["messages"][reference["message_index"]]["content"])["error"], error)
        self.assertNotIn(error, json.dumps(self.messages))

    def test_evidence_index_is_bounded_with_complete_disk_continuation(self):
        files = [f"source-{index:03d}.json" for index in range(65)]
        for filename in files:
            (self.workspace / filename).write_text("{}")
        self.messages.extend(exchange("sources", "run_skill", {}, {
            "ok": True, "source_files": files,
        }))
        self.ready()
        self.assertTrue(self.context.maybe_compact(self.messages))
        state = self.state()
        _, snapshot = self.saved()
        self.assertEqual(len(state["evidence_paths"]), 50)
        self.assertGreaterEqual(state["evidence_paths_total"], 65)
        self.assertTrue(set(files) <= set(snapshot["evidence_paths"]))
        self.assertEqual(state["continuation"]["evidence_records_path"], "evidence_paths")
        self.assertIn("lookup_evidence, extract_evidence", state["recovery"])
        self.assertIn("read_result", state["recovery"])

    def test_repeated_compaction_links_immutable_histories_without_summary_nesting(self):
        self.ready()
        self.assertTrue(self.context.maybe_compact(self.messages))
        first_path, first = self.saved()
        first_bytes = first_path.read_bytes()
        first_status = self.context.summary()
        self.assertFalse(self.context.maybe_compact(self.messages))
        self.assertEqual(self.context.summary(), first_status)
        sizes = []
        previous_path, previous_bytes = first_path, first_bytes
        for index in range(1, 5):
            self.ready(index)
            before = copy.deepcopy(self.messages)
            self.assertTrue(self.context.maybe_compact(self.messages))
            state = self.state()
            path, snapshot = self.saved()
            self.assertNotEqual(path, previous_path)
            self.assertEqual(snapshot["messages"], before)
            self.assertEqual(snapshot["previous_context"], {
                "path": previous_path.relative_to(self.workspace).as_posix(),
                "sha256": hashlib.sha256(previous_bytes).hexdigest(),
            })
            self.assertEqual(previous_path.read_bytes(), previous_bytes)
            self.assertEqual(self.messages[:len(self.prefix)], self.prefix)
            self.assertEqual(sum(message == self.prefix[0] for message in self.messages), 1)
            self.assertEqual(len(state["committed_rows"]), index + 1)
            self.assertNotIn("UNTRUSTED compact", json.dumps(state))
            self.assert_pairs(self.messages)
            sizes.append(len(json.dumps(self.messages)))
            previous_path, previous_bytes = path, path.read_bytes()
        self.assertEqual(first_path.read_bytes(), first_bytes)
        self.assertEqual(self.context.summary()["compactions"], 5)
        # Only row accounting grows, not nested old summaries or replayed facts.
        self.assertLess(max(sizes) - min(sizes), 2500)
        self.assertEqual(first["previous_context"], None)

    def test_changed_or_symlinked_previous_history_prevents_further_pruning(self):
        self.ready()
        self.assertTrue(self.context.maybe_compact(self.messages))
        path, _ = self.saved()
        original = path.read_bytes()
        self.ready(1)
        before, stats = copy.deepcopy(self.messages), self.context.summary()
        path.write_bytes(b"corrupt previous history")
        self.assertFalse(self.context.maybe_compact(self.messages))
        self.assert_unchanged(before, stats)
        copy_path = self.workspace / "old-context-copy.json"
        copy_path.write_bytes(original)
        path.unlink()
        path.symlink_to(copy_path)
        self.assertFalse(self.context.maybe_compact(self.messages))
        self.assert_unchanged(before, stats)
        path.unlink()
        path.write_bytes(original)
        self.assertTrue(self.context.maybe_compact(self.messages))

    def test_checkpoint_finalization_failure_blocks_compaction(self):
        self.ready()
        before, stats = copy.deepcopy(self.messages), self.context.summary()
        summary = {**self.manager.summary(), "checkpoint_error": {"message": "Manager is blocked"}}
        with patch.object(self.manager, "summary", return_value=summary):
            self.assertFalse(self.context.maybe_compact(self.messages))
        self.assert_unchanged(before, stats)
        self.assertTrue(self.context.maybe_compact(self.messages))

    def test_no_reduction_does_not_save_or_consume_progress(self):
        self.submit()
        before = copy.deepcopy(self.messages)
        self.assertFalse(self.context.maybe_compact(self.messages))
        self.assertEqual(self.messages, before)
        self.assertFalse((self.workspace / "context-checkpoints").exists())
        self.research()
        self.recent()
        self.assertTrue(self.context.maybe_compact(self.messages))

    def test_zero_recent_turns_still_preserves_prefix_and_system_guards(self):
        self.context.keep_recent_turns = 0
        self.ready()
        guard = {"role": "system", "content": "Do not repeat the rejected invocation unchanged."}
        self.messages.append(guard)
        self.assertTrue(self.context.maybe_compact(self.messages))
        self.assertEqual(self.messages, [*self.prefix, self.messages[len(self.prefix)], guard])
        self.assert_pairs(self.messages)


if __name__ == "__main__":
    unittest.main()
