"""Playback recovery at the pairs/verification boundary (offline: fake provider, fake ledger, no paid call).

Covers: a refused-BEFORE-forwarding replay is retryable; a partially charged or unknown replay is not; a durable
completed outcome with the exact input/settings identity is adopted without paying again; the paid replay uses the
host-rebuilt captures, never the submitted ones after a successful rebuild; and rerun_package persists them with a
manifest without touching the submitted bytes."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hopt import measure, meter, pairs, production, verification
from tests.helpers import init_git_repo
from tests.rehearsal.fake_agent import RUN_SH


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=1) + "\n")


def read(path):
    return json.loads(Path(path).read_text())


def body(text):
    return {"model": "claude-haiku-4-5", "max_tokens": 100, "messages": [{"role": "user", "content": text}]}


def captures(folder, n=2):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    for arm in ("bug", "fixed"):
        for i in range(1, n + 1):
            save(folder / f"{arm}-{i}.json", body(f"{arm} {i}"))
    return folder


def checked(saved=10.0):
    return {"isolation": {"comparable": True, "counts": {"bug": 2, "fixed": 2}},
            "measurement": {"saving_pct": saved, "cost_usd": 0.02, "model": "claude-haiku-4-5", "thinking": None,
                            "bound": None, "rows": {"bug": [], "fixed": []}},
            "by_label": {"main": {"saving_pct": saved}}, "by_condition": {}, "bound": None,
            "basis": {"model": "claude-haiku-4-5"}, "request_accounting": {"forwarded": 4, "settled_usd": 0.02}}


def report_for(package):
    return {"status": "prepared", "measurement": None, "package": str(package), "wire_format": "anthropic-messages",
            "finding": {"title": "t", "mechanism": "m"},
            "scope": {"regime": "anthropic-messages", "second_regime_reasons": []},
            "checks": {"applied": True, "reproduced": "yes", "requests": 12, "patch": {"ok": True, "detail": ""},
                       "isolation": {"comparable": True, "counts": {"bug": 12, "fixed": 12}}}}


class FakeLedgerPost:
    """A post with a durable ledger: it writes the rows the real metering proxy would write, then refuses or replies."""

    def __init__(self, ledger, rows=(), error=None):
        self.ledger = Path(ledger)
        self.rows = list(rows)
        self.error = error
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        with self.ledger.open("a") as handle:
            for row in self.rows:
                handle.write(json.dumps(row) + "\n")
        if self.error:
            raise self.error
        return {"content": [], "usage": {"input_tokens": 1, "output_tokens": 1}}


class ReplayRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "verify"
        self.folder.mkdir()
        self.package = captures(self.root / "package")
        self.ledger = self.root / "api-ledger.jsonl"

    def run_replay(self, post, check, **kwargs):
        report = report_for(self.package)
        report.update(kwargs)
        review = {"verdict": "supported", "scenario_fair": True, "why": "ok", "issues": [],
                  "conditions": "", "next_experiment": {"kind": "none", "goal": ""}}
        with patch("hopt.verification.pairs.check", side_effect=check) as paid, \
                patch("hopt.verification.ask", return_value=review):
            result = verification._measure_and_review(self.folder, report, "tok", post, "h", self.root, None, None)
        return result, paid

    def test_pairs_retry_preserves_the_prior_zero_forward_refusal(self):
        saved = {'replay_status': 'deferred', 'request_accounting': {'transport': 'none'},
                 'replay_identity': pairs.replay_identity(self.package, post=None, paid=True)}
        save(self.package / 'pairs-report.json', saved)
        original = (self.package / 'pairs-report.json').read_bytes()
        with patch('hopt.pairs.pair_diff', return_value={'comparable': True}), \
                patch('hopt.measure.measure_pair', return_value=checked()['measurement']):
            result = pairs.check(self.package, 'k', None)
        self.assertEqual(result['replay_status'], 'measured')
        self.assertIn(original, [p.read_bytes() for p in (self.package / 'replay-outcomes').glob('*.json')])

    def test_refused_before_forwarding_is_retryable_and_never_left_wedged(self):
        refusal = meter.BudgetDeferred("this session's API cap is spent; no further calls are forwarded")
        post = FakeLedgerPost(self.ledger, rows=[{"refused": True}], error=refusal)
        first, paid = self.run_replay(post, post)
        self.assertEqual(first["reason_kind"], "budget-deferred")
        self.assertEqual(first["deferral"]["state"], "zero-forward")
        self.assertFalse((self.folder / "replay-started.json").exists())
        self.assertIsNone(first["measurement"])

        funded = FakeLedgerPost(self.root / "funded.jsonl")
        second, paid2 = self.run_replay(funded, lambda *a, **k: checked())
        self.assertIn(second["status"], ("measured", "verified"))
        self.assertEqual(second["measurement"]["saving_pct"], 10.0)
        self.assertEqual(paid2.call_count, 1)
        self.assertFalse((self.folder / "replay-started.json").exists())

    def test_partial_paid_replay_keeps_the_marker_and_refuses_a_blind_retry(self):
        post = FakeLedgerPost(self.ledger, rows=[{"request_id": "r1", "cost_usd": 0.05, "status": 200}],
                              error=meter.BudgetDeferred("cap spent on the second arm"))
        first, _ = self.run_replay(post, post)
        self.assertEqual(first["deferral"]["state"], "partial")
        self.assertAlmostEqual(first["partial_cost_usd"], 0.05)
        self.assertTrue((self.folder / "replay-started.json").exists())

        with patch("hopt.verification.pairs.check", side_effect=AssertionError("must not forward")) as paid:
            again = verification._measure_and_review(self.folder, dict(first), "tok", post, "h", self.root, None, None)
        self.assertEqual(paid.call_count, 0)
        self.assertEqual(again["reason_kind"], "budget-deferred")
        self.assertAlmostEqual(again["partial_cost_usd"], 0.05)  # counted once, not again on the second look
        self.assertEqual(verification._resume(self.folder, "tok")[1], True)  # the recorded stop stays a stop

    def test_unknown_replay_spend_stays_unknown_and_blocks_retry(self):
        post = FakeLedgerPost(self.ledger, rows=[{"request_id": "r1", "unknown_cost": True}],
                              error=meter.BudgetDeferred("provider connection failed"))
        first, _ = self.run_replay(post, post)
        self.assertEqual(first["deferral"]["state"], "unknown")
        self.assertIn("unknown", first["unknown_cost"])
        with patch("hopt.verification.pairs.check", side_effect=AssertionError("must not forward")) as paid:
            again = verification._measure_and_review(self.folder, dict(first), "tok", post, "h", self.root, None, None)
        self.assertEqual(paid.call_count, 0)
        self.assertIn("unknown", again["unknown_cost"])
        self.assertNotIn("partial_cost_usd", again)  # unknown spend is never read as a known zero

    def interrupted(self, rows, **saved):
        """A replay killed mid-flight: the marker holds the ledger offset it started at, the ledger the rows it wrote
        afterwards, and report.json is still the prepared checkpoint."""
        post = FakeLedgerPost(self.ledger)
        save(self.folder / "replay-started.json", {"package": str(self.package), "accounting": measure.ledger_state(post)})
        with self.ledger.open("a") as handle:
            handle.writelines(json.dumps(row) + "\n" for row in rows)
        report = {**report_for(self.package), **saved}
        save(self.folder / "report.json", report)
        return report, post

    def test_an_interrupted_replay_with_settled_spend_counts_it_and_retries_once(self):
        report, post = self.interrupted([{"request_id": "r1", "cost_usd": 0.03, "status": 200}])
        result, paid = self.run_replay(post, lambda *a, **k: checked(), **report)
        self.assertEqual(paid.call_count, 1)
        self.assertIn(result["status"], ("measured", "verified"))
        self.assertAlmostEqual(result["partial_cost_usd"], 0.03)
        self.assertEqual(result["interrupted_retries"], 1)
        self.assertFalse((self.folder / "replay-started.json").exists())
        self.assertAlmostEqual(read(self.folder / "report.json")["partial_cost_usd"], 0.03)

    def test_a_second_interruption_is_a_terminal_infrastructure_stop_not_an_exception(self):
        report, post = self.interrupted([{"request_id": "r2", "cost_usd": 0.02, "status": 200}],
                                        interrupted_retries=1, partial_cost_usd=0.03)
        result, paid = self.run_replay(post, AssertionError("must not forward"), **report)
        self.assertEqual(paid.call_count, 0)
        self.assertEqual((result["status"], result["reason_kind"]), ("rejected", "infrastructure"))
        self.assertTrue(result["reasons"][0].startswith("interrupted replay: partial spend"))
        self.assertAlmostEqual(result["partial_cost_usd"], 0.05)  # both attempts, each counted once
        saved = read(self.folder / "report.json")
        self.assertEqual((saved["status"], saved["reason_kind"]), ("rejected", "infrastructure"))
        self.assertEqual(verification._resume(self.folder, "tok")[1], True)

    def test_an_interrupted_replay_with_unknown_spend_is_terminal_and_never_zero(self):
        report, post = self.interrupted([{"request_id": "r1", "unknown_cost": True}])
        result, paid = self.run_replay(post, AssertionError("must not forward"), **report)
        self.assertEqual(paid.call_count, 0)
        self.assertEqual((result["status"], result["reason_kind"]), ("rejected", "infrastructure"))
        self.assertIn("unknown", result["unknown_cost"])
        self.assertNotIn("partial_cost_usd", result)

    def test_durable_outcome_with_exact_identity_is_adopted_without_paying(self):
        post = FakeLedgerPost(self.ledger)
        identity = pairs.replay_identity(self.package / "requests", "anthropic-messages", post, paid=True)
        saved = checked(12.0)
        saved.update(replay_identity=identity)
        save(self.folder / "replay-started.json",
             {"package": str(self.package), "identity": identity, "accounting": measure.ledger_state(post)})
        save(self.package / "requests" / "pairs-report.json", saved)
        result, paid = self.run_replay(post, AssertionError("must not replay"))
        self.assertIn(result["status"], ("measured", "verified"))
        self.assertEqual(result["measurement"]["saving_pct"], 12.0)
        self.assertEqual(result["replay_reused"]["identity"], "match")
        self.assertEqual(paid.call_count, 0)
        self.assertFalse((self.folder / "replay-started.json").exists())

    def test_durable_outcome_written_before_identities_existed_is_adopted_at_its_old_location(self):
        post = None
        save(self.folder / "replay-started.json", {"package": str(self.package)})
        save(self.package / "pairs-report.json", {"isolation": {"comparable": True},
                                                  "measurement": {"saving_pct": 9.0, "cost_usd": 0.02}})
        result, paid = self.run_replay(post, AssertionError("must not replay"))
        self.assertEqual(result["measurement"]["saving_pct"], 9.0)
        self.assertEqual(result["replay_reused"]["identity"], "legacy")
        self.assertEqual(paid.call_count, 0)

    def test_identity_mismatch_is_not_reused_and_zero_forward_retries(self):
        post = FakeLedgerPost(self.ledger)
        other = captures(self.root / "other")
        stored = checked(99.0)
        stored.update(replay_identity=pairs.replay_identity(other, "anthropic-messages", post, paid=True))
        before = measure.ledger_state(post)
        self.ledger.write_text(json.dumps({"refused": True}) + "\n")
        save(self.folder / "replay-started.json",
             {"package": str(self.package), "identity": stored["replay_identity"], "accounting": before})
        save(self.package / "requests" / "pairs-report.json", stored)
        result, paid = self.run_replay(post, lambda *a, **k: checked(7.0))
        self.assertEqual(result["measurement"]["saving_pct"], 7.0)
        self.assertEqual(paid.call_count, 1)

    def test_paid_replay_uses_the_host_rebuilt_captures(self):
        rebuilt = captures(self.root / "rebuild")
        report = report_for(self.package)
        report["checks"]["rerun"] = {"ok": True, "captures": str(rebuilt),
                                     "manifest": {"path": str(rebuilt), "rebuilt": {"sha256": measure.capture_digest(rebuilt)}}}
        seen = []

        def replay(folder, key, post, wire):
            seen.append(Path(folder))
            return checked()

        review = {"verdict": "supported", "scenario_fair": True, "why": "ok", "issues": [],
                  "conditions": "", "next_experiment": {"kind": "none", "goal": ""}}
        with patch("hopt.verification.pairs.check", side_effect=replay), \
                patch("hopt.verification.ask", return_value=review):
            result = verification._measure_and_review(self.folder, report, "tok", None, "h", self.root, None, None)
        self.assertEqual(seen, [rebuilt])
        self.assertEqual(result["replay_source"], "rebuilt")
        self.assertEqual(result["replay_manifest"]["path"], str(rebuilt))

    def test_submitted_captures_are_only_the_admission_binding(self):
        submitted = self.package / "requests"
        rebuilt = captures(self.root / "rebuild")
        # The submitted bug arm differs per request (a token the binding masks), the rebuild does not.
        for i in range(1, 3):
            save(submitted / f"bug-{i}.json", body(f"clock {i}"))
        self.assertNotEqual(measure.capture_digest(submitted), measure.capture_digest(rebuilt))
        self.assertEqual(verification.replay_captures({"package": str(self.package),
                                                       "checks": {"rerun": {"ok": True, "captures": str(rebuilt)}}}),
                         (rebuilt, "rebuilt"))


class PairsBoundaryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = captures(self.root / "pair")

    def post(self, calls):
        def call(url, value, key, betas=()):
            calls.append(value)
            return {"content": [], "usage": {"input_tokens": 10, "output_tokens": 1,
                                              "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}
        return call

    def test_a_matching_completed_outcome_is_reused_and_a_changed_pair_is_not(self):
        calls = []
        first = pairs.check(self.folder, "k", self.post(calls))
        self.assertEqual(first["replay_status"], "measured")
        charged = len(calls)
        self.assertGreater(charged, 0)
        second = pairs.check(self.folder, "k", lambda *a, **k: self.fail("must not pay again"))
        self.assertEqual(measure.replay_digest(self.folder), second["replay_identity"]["captures"]["sha256"])
        self.assertEqual(second["measurement"]["cost_usd"], first["measurement"]["cost_usd"])
        save(self.folder / "bug-1.json", body("changed prefix"))
        calls2 = []
        pairs.check(self.folder, "k", self.post(calls2))
        self.assertGreater(len(calls2), 0)
        self.assertTrue((self.folder / "replay-outcomes").is_dir())

    def test_isolation_only_never_overwrites_a_measured_report(self):
        calls = []
        pairs.check(self.folder, "k", self.post(calls))
        saved = read(self.folder / "pairs-report.json")
        pairs.check(self.folder, None, self.post([]))
        self.assertEqual(read(self.folder / "pairs-report.json")["measurement"], saved["measurement"])


class RebuiltCapturePersistenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.base = init_git_repo(self.root / "base")
        self.package = self.make_package()

    def make_package(self):
        package = self.root / "package"
        (package / "work").mkdir(parents=True)
        (package / "work" / "run.sh").write_text(RUN_SH)
        for name in ("PR.md", "README.md"):
            (package / "work" / name).write_text("x\n")
        (package / "patch.diff").write_text("diff --git a/agent.py b/agent.py\n")
        requests = package / "requests"
        requests.mkdir()
        for arm in ("bug", "fixed"):
            for i in range(1, 13):
                save(requests / f"{arm}-{i}.json", body(f"same {i}"))
                save(requests / f"{arm}-{i}.headers.json", {"content-type": "application/json"})
        save(requests / "labels.json", {"bug": ["main"] * 12, "fixed": ["main"] * 12})
        return package

    def fake_exec(self, container, command, clone):
        _, script, label, outdir = command.split()
        out = Path(clone) / outdir.removeprefix("/work/")
        out.mkdir(parents=True, exist_ok=True)
        for i in range(1, 13):
            save(out / f"{label}-{i}.json", body(f"same {i}"))
            save(out / f"{label}-{i}.headers.json", {"content-type": "application/json"})
        return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    def test_rebuilt_captures_are_persisted_with_a_manifest_and_submitted_bytes_do_not_change(self):
        before = measure.capture_digest(self.package / "requests")
        submitted_before = {p.name: p.read_bytes() for p in (self.package / "requests").iterdir()}
        with patch("hopt.containers.start", return_value="c"), patch("hopt.containers.stop"), \
                patch.object(verification, "_exec", side_effect=self.fake_exec), \
                patch.object(verification, "apply_over_work", return_value={"ok": True, "conflicts": []}):
            result = verification.rerun_package(self.package, self.base, self.root / "rerun", "Python", "t")
        self.assertTrue(result["ok"], result["detail"])
        rebuilt = Path(result["captures"])
        self.assertTrue((rebuilt / "bug-1.json").exists())
        self.assertTrue((rebuilt / "fixed-1.json").exists())
        manifest = read(rebuilt / "manifest.json")
        self.assertEqual(manifest["counts"], {"bug": 12, "fixed": 12})
        self.assertEqual(manifest["submitted"]["sha256"], before)
        self.assertEqual(manifest["rebuilt"]["sha256"], measure.capture_digest(rebuilt))
        self.assertEqual(manifest["files"]["bug-1.json"],
                         measure.capture_files(rebuilt)["bug-1.json"])
        self.assertEqual(manifest["sidecars"]["labels.json"].split(":")[0], "copied")
        self.assertEqual(measure.capture_digest(self.package / "requests"), before)
        self.assertEqual({p.name: p.read_bytes() for p in (self.package / "requests").iterdir()}, submitted_before)


if __name__ == "__main__":
    unittest.main()


class RequiredRebuildTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "verify"
        self.folder.mkdir()
        self.package = captures(self.root / "package")

    def test_a_paid_production_replay_refuses_to_pay_for_submitted_bytes(self):
        report = report_for(self.package)
        report["checks"]["rerun"] = {"ok": False, "detail": "run.sh produced no captures", "captures": None}
        with patch("hopt.verification.pairs.check") as paid:
            result = verification._measure_and_review(self.folder, report, "tok", None, "h", self.root, None, None,
                                                      require_rebuilt=True)
        self.assertEqual(result["reason_kind"], "rerun")
        self.assertIn("host-rebuilt", " ".join(result["reasons"]))
        self.assertEqual(paid.call_count, 0)
        with self.assertRaisesRegex(ValueError, "host-rebuilt"):
            verification.replay_captures(report, require_rebuilt=True)

    def test_the_unpaid_or_explicit_legacy_path_can_still_read_submitted_captures(self):
        report = report_for(self.package)
        self.assertEqual(verification.replay_captures(report, require_rebuilt=False),
                         (self.package / "requests", "submitted"))


class GuardedPaidValidationTests(unittest.TestCase):
    def setUp(self):
        from hopt import production
        self.production = production
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ledger = self.root / "ledger.jsonl"
        self.policy = self.root / "policy.json"
        self.session = self.root / "session"
        self.session.mkdir()
        save(self.policy, {"started_at": 0, "deadline": 4_000_000_000, "proxy_admission_usd": 5.0,
                           "sessions": [str(self.session)]})
        self.calls = []

        def post(*args, **kwargs):
            self.calls.append(1)
            return {"ok": True}
        post.ledger = self.ledger
        post.upstream = "http://127.0.0.1:1"
        self.post = post

    def test_unknown_subscription_spend_blocks_new_paid_validation_before_forwarding(self):
        save(self.session / "usage.json", {"total_cost_usd": None})
        guarded = self.production.guarded_post(self.post, self.policy)
        self.assertEqual(guarded.ledger, self.ledger)
        self.assertEqual(guarded.upstream, self.post.upstream)
        state = measure.ledger_state(guarded)
        with self.assertRaisesRegex(meter.BudgetDeferred, "unknown"):
            guarded("u", {}, "k")
        self.assertEqual(self.calls, [])
        self.assertEqual(state["transport"], "meter")
        self.assertEqual(measure.deferral_state(state)["state"], "zero-forward")

    def test_a_reached_admission_ceiling_blocks_new_paid_validation(self):
        save(self.session / "usage.json", {"total_cost_usd": 5.0})
        with self.assertRaisesRegex(meter.BudgetDeferred, "ceiling"):
            self.production.guarded_post(self.post, self.policy)("u", {}, "k")
        self.assertEqual(self.calls, [])

    def test_a_funded_policy_forwards_once(self):
        save(self.session / "usage.json", {"total_cost_usd": 1.0})
        guarded = self.production.guarded_post(self.post, self.policy)
        self.assertTrue(guarded("u", {}, "k")["ok"])
        self.assertEqual(len(self.calls), 1)
