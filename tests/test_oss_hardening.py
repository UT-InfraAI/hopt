"""Regression tests for open-source release hardening: verification reliability, metering, sandbox, and recovery."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from hopt import (agents, measure, meter, pairs, patch_identity, prefix, recall, repro, sandbox, study_leaks,
                  three_arm, verification)
from tests.helpers import init_git_repo, make_finding


class PatchIdentityTests(unittest.TestCase):
    def test_same_line_edit_in_different_file_has_different_identity(self):
        diff_cli = (
            "diff --git a/cli.py b/cli.py\n"
            "--- a/cli.py\n"
            "+++ b/cli.py\n"
            "@@ -1,3 +1,3 @@\n"
            " def run():\n"
            "-    keep = False\n"
            "+    keep = True\n"
        )
        diff_sdk = (
            "diff --git a/sdk.py b/sdk.py\n"
            "--- a/sdk.py\n"
            "+++ b/sdk.py\n"
            "@@ -1,3 +1,3 @@\n"
            " def run():\n"
            "-    keep = False\n"
            "+    keep = True\n"
        )
        self.assertNotEqual(verification.changed_lines(diff_cli), verification.changed_lines(diff_sdk))
        self.assertNotEqual(patch_identity.source_change(diff_cli), patch_identity.source_change(diff_sdk))

    def test_reordered_lines_and_blank_lines_do_not_collide(self):
        diff_a = (
            "diff --git a/app.py b/app.py\n"
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "@@ -1,2 +1,2 @@\n"
            "+x = 1\n"
            "+y = 2\n"
        )
        diff_b = (
            "diff --git a/app.py b/app.py\n"
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "@@ -1,2 +1,2 @@\n"
            "+y = 2\n"
            "+x = 1\n"
        )
        self.assertNotEqual(verification.changed_lines(diff_a), verification.changed_lines(diff_b))
        # Blank lines in diff text must not be mistaken for '+' or '-' changes.
        self.assertEqual(verification.changed_lines(diff_a), verification.changed_lines(diff_a + "\n\n"))

    def test_non_utf8_patch_does_not_crash_package_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "pkg"
            (pkg / "requests").mkdir(parents=True)
            (pkg / "patch.diff").write_bytes(b"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+\xff\xfe\n")
            check = verification.changed_lines((pkg / "patch.diff").read_bytes().decode(errors="replace"))
            self.assertTrue(check)


class ConditionAndLabelTests(unittest.TestCase):
    def _make_captures(self, folder, n=2):
        body = {"model": "claude-haiku-4-5", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}
        for arm in ("bug", "fixed"):
            for i in range(1, n + 1):
                (folder / f"{arm}-{i}.json").write_text(json.dumps(body))

    def test_adverse_condition_must_exist_in_both_arms(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self._make_captures(folder, 2)
            (folder / "conditions.json").write_text(json.dumps({
                "bug": ["warm", "warm"],
                "fixed": ["warm", "cold-cache"],
                "adverse": ["cold-cache"],
            }))
            result = verification.condition_check(folder)
            self.assertFalse(result["ok"])

    def test_mismatched_declared_conditions_between_arms_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self._make_captures(folder, 2)
            (folder / "conditions.json").write_text(json.dumps({
                "bug": ["warm", "cold-cache"],
                "fixed": ["warm", "warm"],
                "adverse": ["cold-cache"],
            }))
            result = verification.condition_check(folder)
            self.assertFalse(result["ok"])

    def test_matched_adverse_condition_in_both_arms_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self._make_captures(folder, 2)
            (folder / "conditions.json").write_text(json.dumps({
                "bug": ["warm", "cold-cache"],
                "fixed": ["warm", "cold-cache"],
                "adverse": ["cold-cache"],
            }))
            result = verification.condition_check(folder)
            self.assertTrue(result["ok"])

    def test_by_label_returns_none_saving_when_one_arm_lacks_label(self):
        rows = {
            "bug": [{"input": 1000, "write": 0, "read": 0, "output": 10}],
            "fixed": [{"input": 500, "write": 0, "read": 0, "output": 10}],
        }
        out = pairs.by_label(rows, {"bug": ["warm"], "fixed": ["cold-cache"]})
        self.assertIsNone(out["warm"]["saving_pct"])
        self.assertIsNone(out["cold-cache"]["saving_pct"])


class ReplayIdentityAndMeasureTests(unittest.TestCase):
    def test_replay_identity_and_assessment_identity_include_fallback_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "pkg"
            (pkg / "requests").mkdir(parents=True)
            body = {"model": "claude-haiku-4-5", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}
            for arm in ("bug", "fixed"):
                (pkg / "requests" / f"{arm}-1.json").write_text(json.dumps(body))
            repo = init_git_repo(root / "repo")
            with patch.object(measure, "REPLAY_FALLBACK", None):
                p1 = pairs.replay_identity(pkg / "requests", "anthropic-messages", post=None, paid=True)
                a1 = three_arm.assessment_identity(pkg, repo, "Python", key="k")
            with patch.object(measure, "REPLAY_FALLBACK", "claude-sonnet-4-6"):
                p2 = pairs.replay_identity(pkg / "requests", "anthropic-messages", post=None, paid=True)
                a2 = three_arm.assessment_identity(pkg, repo, "Python", key="k")
            self.assertNotEqual(p1, p2)
            self.assertNotEqual(a1, a2)

    def test_thinking_disabled_is_not_treated_as_enabled(self):
        disabled = {"thinking": {"type": "disabled"}, "messages": [{"role": "user", "content": "hi"}]}
        self.assertFalse(measure.thinking_enabled(disabled))
        prepared, _ = measure.prepare_thinking(disabled, "nonce", {})
        self.assertEqual(prepared["max_tokens"], 16)
        self.assertTrue(measure.thinking_enabled({"thinking": {"type": "adaptive"}}))
        self.assertTrue(measure.thinking_enabled({"thinking": {"type": "enabled", "budget_tokens": 1024}}))

    def test_ledger_delta_ignores_not_sent_requests_and_deduplicates_request_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            rows = [
                {"type": "reservation", "request_id": "r1", "reservation_usd": 0.1},
                {"request_id": "r1", "cost_usd": 0.0, "unknown_cost": False, "not_sent": "ConnectionRefusedError"},
            ]
            ledger.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
            state = {"ledger": str(ledger), "offset": 0, "transport": "meter", "hard_cap": True}
            delta = measure.ledger_delta(state)
            self.assertEqual(delta["forwarded"], 0)
            self.assertEqual(delta["not_sent"], 1)
            self.assertEqual(measure.deferral_state(state)["state"], "zero-forward")

    def test_measure_pair_runs_fallback_when_all_kept_models_refused_on_capability(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            body = {"model": "claude-haiku-4-5", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}
            for arm in ("bug", "fixed"):
                (folder / f"{arm}-1.json").write_text(json.dumps(body))
            kept = {
                "claude-haiku-4-5": {"model": "claude-haiku-4-5", "error": "CapabilityError: context too large"},
                "claude-haiku-5-5": {"model": "claude-haiku-5-5", "error": "CapabilityError: budget_tokens unsupported"},
            }
            fake_result = {
                "model": "claude-sonnet-4-6", "saving_pct": 25.0, "cost_usd": 0.01,
                "weighted": {"bug": 100.0, "fixed": 75.0}, "totals": {"bug": {}, "fixed": {}},
                "rows": {"bug": [], "fixed": []}, "breakeven": 2, "bound": None, "thinking": None,
            }
            called = []

            def fake_measure(f, key, post, wire, model):
                called.append(model)
                return fake_result

            with patch.object(measure, "REPLAY_MODELS", ("claude-haiku-4-5", "claude-haiku-5-5")), \
                    patch.object(measure, "REPLAY_FALLBACK", "claude-sonnet-4-6"), \
                    patch.object(measure, "_measure_on", side_effect=fake_measure):
                result = measure.measure_pair(folder, "k", post=None, kept=kept)
            self.assertEqual(called, ["claude-sonnet-4-6"])
            self.assertEqual(result["fallback_model"], "claude-sonnet-4-6")
            self.assertEqual(result["saving_pct"], 25.0)


class MeterAgentsSandboxRecoveryTests(unittest.TestCase):
    def test_meter_reservation_handles_null_tools(self):
        cost = meter.reservation({"model": "claude-haiku-5-5", "max_tokens": 16, "tools": None,
                                  "messages": [{"role": "user", "content": "hi"}]})
        self.assertGreater(cost, 0)

    def test_codex_record_usage_marks_unknown_when_earlier_attempt_lacks_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = Path(tmp) / "s"
            (session / "attempts" / "001").mkdir(parents=True)
            (session / "process.json").write_text(json.dumps({"elapsed_seconds": 1}))
            (session / "events.jsonl").write_text(
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1000, "output_tokens": 500}}) + "\n"
            )
            agents.record_usage(session, "codex", "gpt-6.1-sol")
            usage = json.loads((session / "usage.json").read_text())
            self.assertIsNotNone(usage["attempt_cost_usd"])
            self.assertIsNone(usage["total_cost_usd"])
            self.assertEqual(usage["cost_status"], "unknown")

    def test_sandbox_reach_recognizes_empty_file_ro_bind_mask(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            store = root / "study"
            secret = root / "secret.json"
            secret.write_text("{}")
            empty = store / ".isolation" / "C" / "empty"
            empty.parent.mkdir(parents=True)
            empty.write_text("")
            args = ["--dev-bind", "/", "/", "--ro-bind", str(empty), str(secret), "--", "claude"]
            self.assertEqual(sandbox.reach(args, secret), "hidden")

    def test_repro_prepare_supports_git_worktree_and_archive_partial_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            main_repo = init_git_repo(root / "main")
            wt = root / "wt"
            subprocess.run(["git", "-C", str(main_repo), "worktree", "add", "--detach", str(wt), "HEAD"],
                           check=True, capture_output=True)
            repro.prepare(wt)
            self.assertTrue((wt / repro.WORK / "fixture.png").exists())
            folder = root / "exec"
            folder.mkdir()
            (wt / "agent.py").write_text("attempt 1\n")
            repro.snapshot_and_revert(wt, folder)
            self.assertTrue((folder / "snapshot-manifest.json").exists())
            # Retry without result.json archives attempt 1 and allows attempt 2 cleanly.
            archived = repro.archive_partial_snapshot(wt, folder)
            self.assertIsNotNone(archived)
            self.assertTrue((archived / "patch.diff").exists())
            self.assertFalse((folder / "snapshot-manifest.json").exists())
            repro.prepare(wt)
            (wt / "agent.py").write_text("attempt 2\n")
            repro.snapshot_and_revert(wt, folder)
            self.assertIn("attempt 2", (folder / "patch.diff").read_text())

    def test_prefix_detects_role_change_with_identical_content(self):
        prev = prefix.blocks({"messages": [{"role": "user", "content": "same"}]}, "anthropic-messages")
        nxt = prefix.blocks({"messages": [{"role": "assistant", "content": "same"}]}, "anthropic-messages")
        brk = prefix.first_break(prev, nxt)
        self.assertIsNotNone(brk)
        self.assertIn("role=user", brk["before"])
        self.assertIn("role=assistant", brk["after"])

    def test_recall_empty_session_set_does_not_charge_all_sessions(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "plain" / "session-1").mkdir(parents=True)
            (out / "plain" / "candidates.json").write_text(json.dumps([
                {"id": "p:1", "rung": 0, "sessions": ["session-1"], "finding": make_finding()}
            ]))
            (out / "plain" / "session-1" / "usage.json").write_text(json.dumps({"total_cost_usd": 5.0}))
            case = {"title": "t", "note": "", "diff": "d", "fix_files": set()}
            result = recall.score_harness(out, case, "k", post=None, cache={}, mode="plain", session=set())
            self.assertEqual(result["leads"], 0)
            self.assertEqual(result["detect_cost_usd"], 0.0)


if __name__ == "__main__":
    unittest.main()
