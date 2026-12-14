"""Paid-replay recovery through the real metering proxy and the real verification control flow: a provider stand-in
on 127.0.0.1 (no other network), a real meter.Meter with a hard cap, verification._measure_and_review and loop.run.

Covers: a refused upstream connection is a known zero and the candidate is retried; a transient failure keeps the
report prepared until the third; a killed replay's orphaned reservation is reconciled and the replay resumes; the
accounting latch and account-level API errors stop for the operator with no verdict; a capability-refused generation
does not excuse a loss; a patch whose request the API refuses is rejected; captures the meter can never bound are
unmeasurable before any spend; stale and duplicate marker bookkeeping never strands a report or charges twice."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from hopt import loop, measure, meter, production, verification
from tests.test_loop import synthesis
from tests.test_loop_verification import LoopVerifyHarness
from tests.test_replay_recovery import captures, read, report_for, save
from tests.test_verification import SUPPORTED

ROOT = Path(__file__).resolve().parents[1]
PAD = 6000
OVERLOADED = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
BAD_KEY = {"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}}


def usage(body, loses=False):
    """Usage the stand-in bills: the padding tool adds PAD input tokens; a fixed request reads its prefix from the
    cache, a bug request does not (loses swaps them); anything else is a calibration request."""
    pad = PAD if any(t.get("name") == "hopt_measurement_padding" for t in body.get("tools") or []) else 0
    text = json.dumps(body["messages"])
    cached = "fixed" in text if not loses else "bug" in text
    if "fixed" in text or "bug" in text:
        return ({"input_tokens": 5, "cache_read_input_tokens": 1000 + pad, "output_tokens": 1} if cached
                else {"input_tokens": 1005 + pad, "output_tokens": 1})
    return {"input_tokens": 10 + pad, "output_tokens": 1}


def ok(body, loses=False):
    return 200, {"type": "message", "content": [], "usage": usage(body, loses)}


class Provider:
    """A provider stand-in: answer(body) returns (status, payload) for each request it receives."""

    def __init__(self, answer):
        self.answer, self.received = answer, []
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                provider.received.append(body)
                status, payload = provider.answer(body)
                data = json.dumps(payload).encode()
                try:
                    self.send_response(status)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass  # the caller was killed while this request hung

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()  # nothing listens: a connection is refused before anything is sent
    return f"http://127.0.0.1:{port}"


class EngineBase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ledger = self.root / "api-ledger.jsonl"
        self.package = captures(self.root / "package" / "requests").parent
        self.folder = self.root / "verify"
        save(self.folder / "report.json", report_for(self.package))
        self.provider = Provider(lambda body: ok(body))
        self.addCleanup(self.provider.close)
        for target, value in ((measure, "SLEEP"),):
            patcher = mock.patch.object(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        review = mock.patch("hopt.verification.ask", return_value=SUPPORTED)
        self.review = review.start()
        self.addCleanup(review.stop)

    def meter(self, upstream=None, cap=5.0):
        m = meter.Meter("sk-real", cap, self.ledger, upstream=upstream or self.provider.url, hard_cap=True)
        m.__enter__()
        self.addCleanup(m.__exit__)
        return m

    def replay(self, m, folder=None):
        folder = folder or self.folder
        return verification._measure_and_review(folder, read(folder / "report.json"), m.token, m.measured_post(),
                                                "h", self.root, None, None)

    def marker(self, folder=None):
        return (folder or self.folder) / "replay-started.json"


class TransientTests(EngineBase):
    def test_a_refused_upstream_connection_leaves_the_meter_usable_and_the_candidate_retryable(self):
        m = self.meter(upstream=closed_port())
        first = self.replay(m)
        self.assertEqual((first["status"], first["reason_kind"]), ("prepared", "replay-transient"))
        self.assertEqual(first["transient_failures"], 1)
        self.assertTrue(first["reasons"][0].startswith("transient: HTTP 502"), first["reasons"])
        self.assertNotIn("partial_cost_usd", first)  # nothing was sent: a known zero, not unknown
        self.assertFalse(m.unknown)
        self.assertEqual(meter.spent(self.ledger), 0)
        self.assertFalse(self.marker().exists())
        self.assertEqual(verification._resume(self.folder, m.token), (read(self.folder / "report.json"), False))
        m.upstream = self.provider.url  # the provider is reachable again: the same meter forwards
        second = self.replay(m)
        self.assertEqual(second["status"], "verified")
        self.assertGreater(second["measurement"]["saving_pct"], 50)
        self.assertNotIn("replay_transient", second)
        self.assertEqual(second["transient_failures"], 1)  # the evidence of the earlier attempt stays
        self.assertAlmostEqual(second["measurement"]["cost_usd"], meter.spent(self.ledger))

    def test_a_full_disk_during_a_replay_is_infrastructure_never_a_verify_rejection(self):
        import errno
        with mock.patch("hopt.verification.pairs.check", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            report = self.replay(self.meter())
        self.assertEqual((report["status"], report["reason_kind"]), ("rejected", "infrastructure"))
        self.assertIn("local I/O", report["reasons"][0])

    def test_the_third_transient_failure_is_terminal_infrastructure(self):
        self.provider.answer = lambda body: (529, OVERLOADED)
        m = self.meter()
        for attempt in (1, 2):
            report = self.replay(m)
            self.assertEqual((report["status"], report["reason_kind"], report["transient_failures"]),
                             ("prepared", "replay-transient", attempt))
        report = self.replay(m)
        self.assertEqual((report["status"], report["reason_kind"]), ("rejected", "infrastructure"))
        self.assertEqual(report["transient_failures"], verification.TRANSIENT_ATTEMPTS)
        self.assertEqual(len(self.provider.received), 3 * measure.RETRY_ATTEMPTS)  # the calibration call, retried
        self.assertTrue(verification._resume(self.folder, m.token)[1])
        self.assertFalse(m.unknown)
        self.assertEqual(loop.replication_outcome(report), "not run")

    def test_a_small_saving_with_a_transiently_missing_generation_is_replayed_not_judged(self):
        flaky = {"claude-haiku-4-5": True}

        def answer(body):
            if body["model"] == "claude-haiku-4-5" and flaky["claude-haiku-4-5"]:
                return 529, OVERLOADED
            return 200, {"type": "message", "content": [],
                         "usage": {"input_tokens": 1000, "output_tokens": 1}}  # 5.5 saves nothing
        self.provider.answer = answer
        m = self.meter()
        with mock.patch.object(measure, "REPLAY_MODELS", ("claude-haiku-4-5", "claude-haiku-5-5")):
            first = self.replay(m)
            self.assertEqual((first["status"], first["reason_kind"]), ("prepared", "replay-transient"))
            self.assertIsNone(first["measurement"])
            self.assertTrue(first["reasons"][0].startswith("partial: claude-haiku-4-5: APIError: HTTP 529"))
            self.assertAlmostEqual(first["partial_cost_usd"], meter.spent(self.ledger))  # 5.5's paid calls
            self.assertFalse((self.package / "requests" / "pairs-report.json").exists())  # never re-adopted
            flaky["claude-haiku-4-5"] = False
            second = self.replay(m)
        self.assertEqual((second["status"], second["reason_kind"]), ("rejected", "saving"))
        self.assertAlmostEqual(second["partial_cost_usd"] + second["measurement"]["cost_usd"],
                               meter.spent(self.ledger))


    def test_a_transport_without_a_ledger_retries_and_says_its_spend_is_unaccounted(self):
        def post(url, body, key, betas=()):
            raise RuntimeError("HTTP 529: b'overloaded'")
        report = verification._measure_and_review(self.folder, read(self.folder / "report.json"), "k", post, "h",
                                                  self.root, None, None)
        self.assertEqual((report["status"], report["reason_kind"]), ("prepared", "replay-transient"))
        self.assertIn("no observable ledger", report["unknown_cost"])
        self.assertNotIn("partial_cost_usd", report)


class KilledReplayTests(EngineBase):
    CHILD = ("import json, sys\n"
             "from pathlib import Path\n"
             "from hopt import meter, verification\n"
             "folder, ledger, url = Path(sys.argv[1]), sys.argv[2], sys.argv[3]\n"
             "report = json.loads((folder / 'report.json').read_text())\n"
             "with meter.Meter('sk-real', 5, ledger, upstream=url, hard_cap=True) as m:\n"
             "    verification._measure_and_review(folder, report, m.token, m.measured_post(), 'h', folder, None, None)\n")

    def test_kill_orphaned_reservation_reconcile_and_resume(self):
        hung, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def answer(body):
            if len(self.provider.received) == 4 and not release.is_set():  # the bug arm's second request
                hung.set()
                release.wait(30)
            return ok(body)
        self.provider.answer = answer
        child = subprocess.Popen([sys.executable, "-c", self.CHILD, str(self.folder), str(self.ledger),
                                  self.provider.url], cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT)})
        self.assertTrue(hung.wait(30))
        child.kill()
        child.wait()
        release.set()
        self.assertTrue(self.marker().exists())
        self.assertEqual(read(self.folder / "report.json")["status"], "prepared")
        with self.assertRaisesRegex(ValueError, rf"python3 -m hopt.meter reconcile {self.ledger}`"):
            meter.Meter("sk-real", 5, self.ledger, hard_cap=True)
        [orphan] = meter.reconcile(self.ledger)["added"]
        self.assertEqual(orphan["reconciled"], "orphaned reservation charged at its bound")
        first_span = meter.spent(self.ledger)  # three settled calls and the orphan at its bound
        report = self.replay(self.meter())
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["interrupted_retries"], 1)
        self.assertAlmostEqual(report["partial_cost_usd"], first_span)
        self.assertAlmostEqual(report["partial_cost_usd"] + report["measurement"]["cost_usd"], meter.spent(self.ledger))
        self.assertFalse(self.marker().exists())


class OperatorStopTests(EngineBase):
    def test_the_accounting_latch_stops_for_the_operator_and_resumes_after_reconcile_at_bound(self):
        replies = iter([(200, {"type": "message", "content": []})])  # a success without usage: cost unknown
        self.provider.answer = lambda body: next(replies, None) or ok(body)
        m = self.meter()
        with self.assertRaises(production.OperatorStop) as stop:
            self.replay(m)
        self.assertNotIsInstance(stop.exception, meter.BudgetDeferred)
        self.assertIn("--unknown-at-bound", str(stop.exception))
        self.assertTrue(m.unknown)
        saved = read(self.folder / "report.json")
        self.assertEqual((saved["status"], saved.get("reason_kind")), ("prepared", None))  # no verdict written
        self.assertTrue(self.marker().exists())  # its spend is unknown: resolved after reconciliation
        # Every later candidate stops the same way, without paying and without a per-candidate deferral.
        other = self.root / "other"
        save(other / "report.json", report_for(captures(self.root / "other-package" / "requests").parent))
        with self.assertRaises(production.OperatorStop):
            self.replay(m, other)
        saved_other = read(other / "report.json")
        self.assertEqual(saved_other["status"], "prepared")
        self.assertNotIn("budget_deferred", saved_other)
        self.assertFalse(self.marker(other).exists())  # refused before forwarding: zero-forward, nothing to settle
        m.__exit__()
        with self.assertRaisesRegex(ValueError, "--unknown-at-bound"):
            meter.Meter("sk-real", 5, self.ledger, hard_cap=True)
        self.assertEqual(meter.reconcile(self.ledger)["added"], [])  # the default leaves unknown spend blocking
        [charged] = meter.reconcile(self.ledger, unknown_at_bound=True)["added"]
        self.assertEqual(charged["reconciled"], "unknown cost charged at its reservation bound")
        self.assertAlmostEqual(meter.spent(self.ledger), charged["cost_usd"])
        report = self.replay(self.meter())
        self.assertEqual(report["status"], "verified")
        self.assertAlmostEqual(report["partial_cost_usd"], charged["cost_usd"])
        other_report = self.replay(self.meter(), other)
        self.assertEqual(other_report["status"], "verified")
        self.assertNotIn("partial_cost_usd", other_report)  # the first candidate's estimate is not charged twice

    def test_an_invalid_key_stops_for_the_operator_and_nothing_is_judged(self):
        self.provider.answer = lambda body: (401, BAD_KEY)
        m = self.meter()
        with self.assertRaisesRegex(production.OperatorStop, "API key is not accepted"):
            self.replay(m)
        self.assertEqual(len(self.provider.received), 1)  # no retry, no second generation
        saved = read(self.folder / "report.json")
        self.assertEqual((saved["status"], saved.get("reason_kind")), ("prepared", None))
        self.assertFalse(self.marker().exists())
        self.assertFalse(m.unknown)
        self.assertEqual(meter.spent(self.ledger), 0)
        self.provider.answer = lambda body: ok(body)  # the operator fixed the key
        self.assertEqual(self.replay(m)["status"], "verified")

    def test_account_level_errors_raise_operator_stop_from_replay_failure(self):
        for status, payload in ((403, {"type": "error", "error": {"type": "permission_error"}}),
                                (404, {"type": "error", "error": {"type": "not_found_error", "message": "model"}}),
                                (400, {"type": "error", "error": {"type": "invalid_request_error",
                                                                  "message": "Your credit balance is too low"}}),
                                (429, {"type": "error", "error": {"type": "rate_limit_error",
                                                                  "details": {"error_code": "enforced_spend_limit_reached"}}})):
            error = RuntimeError("no model generation could be measured")
            error.replay_accounting = {"generations": {"claude-haiku-4-5": {
                "model": "claude-haiku-4-5", "error": f"RuntimeError: HTTP {status}: {json.dumps(payload).encode()!r}"}}}
            with self.assertRaises(production.OperatorStop, msg=status):
                verification.replay_failure(error)


class VerdictTests(EngineBase):
    def adaptive_captures(self):
        for arm in ("bug", "fixed"):
            for i in (1, 2):
                save(self.package / "requests" / f"{arm}-{i}.json",
                     {"model": "claude-haiku-4-5", "max_tokens": 100, "thinking": {"type": "adaptive"},
                      "messages": [{"role": "user", "content": f"{arm} {i}"}]})

    def test_a_capability_refused_generation_does_not_excuse_a_loss(self):
        self.adaptive_captures()  # adaptive thinking: 4.5 refuses it, 5.5 replays
        self.provider.answer = lambda body: ok(body, loses=True)
        with mock.patch.object(measure, "REPLAY_MODELS", ("claude-haiku-4-5", "claude-haiku-5-5")):
            report = self.replay(self.meter())
        self.assertEqual((report["status"], report["reason_kind"]), ("rejected", "saving"))
        self.assertLess(report["measurement"]["saving_pct"], -100 * measure.NEGLIGIBLE)
        self.assertEqual(report["measurement"]["generations"]["claude-haiku-4-5"]["failure"], "refused")
        self.assertEqual(loop.replication_outcome(report), "contested")
        self.assertFalse(any(b["model"] == "claude-haiku-4-5" for b in self.provider.received))  # never paid

    def test_a_patch_whose_request_the_api_refuses_is_rejected_not_unmeasurable(self):
        for arm in ("bug", "fixed"):
            for i in (1, 2):
                blocks = [{"type": "text", "text": f"{arm} {i}-{k}",
                           **({"cache_control": {"type": "ephemeral"}} if arm == "fixed" else {})} for k in range(5)]
                save(self.package / "requests" / f"{arm}-{i}.json",
                     {"model": "claude-haiku-4-5", "max_tokens": 50, "messages": [{"role": "user", "content": blocks}]})
        refusal = {"type": "error", "error": {"type": "invalid_request_error",
                                              "message": "A maximum of 4 blocks with cache_control may be provided. Found 5."}}

        def answer(body):
            marks = sum("cache_control" in b for msg in body["messages"] for b in msg["content"]
                        if isinstance(msg["content"], list))
            return (400, refusal) if marks > 4 else ok(body)
        self.provider.answer = answer
        for models in (None, ("claude-haiku-4-5", "claude-haiku-5-5")):
            save(self.folder / "report.json", report_for(self.package))
            with mock.patch.object(measure, "REPLAY_MODELS", models):
                report = self.replay(self.meter())
            self.assertEqual((report["status"], report["reason_kind"]), ("rejected", "replay"), models)
            self.assertTrue(report["reasons"][0].startswith("replay: the patched request is refused by the API"),
                            report["reasons"])
            self.assertIn("A maximum of 4 blocks", report["reasons"][0])

    def test_a_generation_that_refuses_the_patched_request_while_another_measures_is_not_the_patchs_fault(self):
        checks = {"reproduced": "yes", "applied": True, "patch": {"ok": True, "detail": ""}, "requests": 12,
                  "isolation": {"comparable": True, "counts": {"bug": 12, "fixed": 12}}}
        refused = {"model": "claude-haiku-4-5", "error": "APIError: HTTP 400: b'not supported on this model'",
                   "failure": "refused", "status": 400, "arm": "fixed", "origin": "settled"}
        measured = {"saving_pct": 40.0, "generations": {"claude-haiku-4-5": refused,
                                                        "claude-haiku-5-5": {"model": "claude-haiku-5-5", "saving_pct": 40.0}}}
        supported = {"verdict": "supported", "why": ""}
        self.assertEqual(verification.decide(checks, measured, supported)[:2], ("verified", None))
        losing = {**measured, "saving_pct": -5.0, "generations": {**measured["generations"],
                  "claude-haiku-5-5": {"model": "claude-haiku-5-5", "saving_pct": -5.0}}}
        self.assertEqual(verification.decide(checks, losing, supported)[:2], ("rejected", "saving"))
        none = {"saving_pct": None, "generations": {"claude-haiku-4-5": refused, "claude-haiku-5-5": {**refused,
                                                                                          "model": "claude-haiku-5-5"}}}
        self.assertEqual(verification.decide(checks, none, supported)[:2], ("rejected", "replay"))

    def test_requests_the_meter_can_never_bound_are_unmeasurable_before_any_spend(self):
        image = {"type": "image", "source": {"type": "url", "url": "https://example.invalid/a.png"}}
        for arm in ("bug", "fixed"):
            save(self.package / "requests" / f"{arm}-1.json",
                 {"model": "claude-haiku-4-5", "max_tokens": 50,
                  "messages": [{"role": "user", "content": [image, {"type": "text", "text": arm}]}]})
        report = verification._replay_gate(self.folder, read(self.folder / "report.json"))
        self.assertEqual((report["status"], report["reason_kind"]), ("rejected", "unmeasurable"))
        self.assertTrue(report["reasons"][0].startswith("unbounded: bug-1.json: remote media"), report["reasons"])
        self.assertEqual(self.replay(self.meter())["reason_kind"], "unmeasurable")
        self.assertEqual(self.provider.received, [])
        with self.assertRaises(measure.APIError) as refused:  # the meter's own refusal is never a deferral
            self.meter().measured_post()(meter.UPSTREAM + "/v1/messages", read(self.package / "requests" / "bug-1.json"), "k")
        self.assertNotIsInstance(refused.exception, meter.BudgetDeferred)
        self.assertEqual((refused.exception.status, refused.exception.failure), (403, "refused"))

    def test_a_url_in_a_tool_call_input_is_not_remote_media(self):
        call = {"type": "tool_use", "id": "t1", "name": "webfetch", "input": {"url": "https://example.com"}}
        body = {"model": "claude-haiku-4-5", "max_tokens": 50, "messages": [
            {"role": "user", "content": "fetch it"}, {"role": "assistant", "content": [call]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}]}
        self.assertGreater(meter.reservation(body), 0)
        body["messages"][2]["content"][0]["content"] = [{"type": "image", "source": {"type": "url", "url": "u"}}]
        with self.assertRaisesRegex(ValueError, "remote media"):
            meter.reservation(body)


class MarkerTests(EngineBase):
    def settled_rows(self, *costs):
        with self.ledger.open("a") as f:
            for i, cost in enumerate(costs):
                f.write(json.dumps({"type": "reservation", "request_id": f"r{i}", "reservation_usd": 0.5}) + "\n")
                f.write(json.dumps({"request_id": f"r{i}", "cost_usd": cost, "status": 200, "unknown_cost": False}) + "\n")

    def test_a_stale_zero_forward_deferral_does_not_strand_an_interrupted_retry(self):
        m = self.meter()
        stale = {**report_for(self.package), "budget_deferred": "HTTP 403: budget_exceeded (deadline)",
                 "deferral": {"state": "zero-forward", "forwarded": 0, "refused": 1, "settled_usd": 0.0, "unknown": None}}
        save(self.folder / "report.json", stale)
        save(self.marker(), {"package": str(self.package), "accounting": measure.ledger_state(m.measured_post())})
        self.settled_rows(0.04, 0.03)  # the retry forwarded and settled two requests, then the process died
        report = self.replay(m)
        self.assertEqual(report["status"], "verified")
        self.assertAlmostEqual(report["partial_cost_usd"], 0.07)
        self.assertNotIn("budget_deferred", report)

    def test_a_crash_between_saving_the_report_and_removing_the_marker_never_charges_twice(self):
        m = self.meter()
        save(self.marker(), {"package": str(self.package), "accounting": measure.ledger_state(m.measured_post())})
        self.settled_rows(0.04)

        class Crash(BaseException):
            pass
        real = Path.unlink

        def unlink(path, *args, **kwargs):
            if path.name == "replay-started.json":
                raise Crash()
            return real(path, *args, **kwargs)
        with mock.patch.object(Path, "unlink", unlink), self.assertRaises(Crash):
            self.replay(m)
        self.assertAlmostEqual(read(self.folder / "report.json")["partial_cost_usd"], 0.04)
        self.assertTrue(self.marker().exists())
        report = self.replay(m)
        self.assertEqual(report["status"], "verified")
        self.assertAlmostEqual(report["partial_cost_usd"], 0.04)  # the ledger's truth, counted once
        self.assertEqual(report["interrupted_retries"], 1)

    def test_a_marker_with_no_ledger_rows_under_a_hard_cap_meter_is_a_zero_forward(self):
        m = self.meter()
        accounting = measure.ledger_state(m.measured_post())
        self.assertTrue(accounting["hard_cap"])
        save(self.marker(), {"package": str(self.package), "accounting": accounting})
        self.assertEqual(measure.deferral_state(accounting)["state"], "zero-forward")
        report = self.replay(m)
        self.assertEqual(report["status"], "verified")
        self.assertNotIn("partial_cost_usd", report)
        self.assertNotIn("interrupted_retries", report)

    def test_a_reconciled_row_settles_only_the_span_that_reserved_it(self):
        m = self.meter()
        post = m.measured_post()
        orphan_span = measure.ledger_state(post)
        with self.ledger.open("a") as f:
            f.write(json.dumps({"type": "reservation", "request_id": "r1", "reservation_usd": 0.25}) + "\n")
            f.write(json.dumps({"request_id": "r1", "unknown_cost": True, "error": "TimeoutError"}) + "\n")
        later_span = measure.ledger_state(post)
        with self.ledger.open("a") as f:
            f.write(json.dumps({"refused": True, "refusal_kind": "accounting"}) + "\n")
        meter.reconcile(self.ledger, unknown_at_bound=True)
        self.assertEqual(measure.deferral_state(orphan_span)["state"], "partial")
        self.assertEqual(measure.ledger_delta(orphan_span)["settled_usd"], 0.25)
        self.assertEqual(measure.deferral_state(later_span)["state"], "zero-forward")
        self.assertEqual(measure.ledger_delta(later_span)["settled_usd"], 0)


class ClassificationTests(unittest.TestCase):
    def test_failures_are_classified_by_type_and_status_not_by_words(self):
        for error in (ValueError("not a numbered request file: bug-timeout.json"), ValueError("says OSError"),
                      FileNotFoundError(2, "No such file", "/x/bug-1.json"), RuntimeError("timed out somewhere")):
            self.assertEqual(verification.replay_failure(error)[0], "replay", error)
        self.assertEqual(verification.replay_failure(RuntimeError("HTTP 400: b'upstream said HTTP 500'"))[0],
                         "unmeasurable")
        self.assertEqual(verification.replay_failure(TimeoutError("read"))[0], "replay-transient")
        self.assertEqual(verification.replay_failure(measure.APIError(529, b"{}"))[0], "replay-transient")
        with self.assertRaises(production.OperatorStop):
            verification.replay_failure(measure.APIError(401, b"{}"))
        # A full disk or I/O error on this host is infrastructure, never the candidate's replay failure.
        import errno
        for error in (OSError(errno.ENOSPC, "No space left on device"), OSError(errno.EIO, "Input/output error")):
            kind, reasons = verification.replay_failure(error)
            self.assertEqual(kind, "infrastructure", error)
            self.assertTrue(reasons[0].startswith("infrastructure: local I/O"), reasons)
        wrapped = RuntimeError("pairs failed")
        wrapped.__cause__ = OSError(errno.ENOSPC, "No space left on device")
        self.assertEqual(verification.replay_failure(wrapped)[0], "infrastructure")

    def test_the_meter_refuses_fields_that_bill_input_the_body_lacks_or_multiply_the_price(self):
        base = {"model": "claude-haiku-4-5", "max_tokens": 50, "messages": [{"role": "user", "content": "x"}]}
        self.assertGreater(meter.reservation(base), 0)
        self.assertGreater(meter.reservation({**base, "speed": "standard", "inference_geo": "global"}), 0)
        for extra, why in (({"thread": {"type": "continue", "previous_message_id": "msg_1"}}, "thread"),
                           ({"thread": {"type": "create"}}, "thread"), ({"speed": "fast"}, "multiply"),
                           ({"inference_geo": "us"}, "multiply")):
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, why):
                meter.reservation({**base, **extra})

    def test_retry_after_never_crashes_or_sleeps_absurdly(self):
        self.assertEqual(measure._retry_after("7"), 7.0)
        for value in ("nan", "inf", "-5", "", None, "soon"):
            self.assertIsNone(measure._retry_after(value), value)
        self.assertIsNone(measure._retry_after("Wed, 21 Oct 2015 07:28:00 GMT"))  # in the past
        future = measure._retry_after("Fri, 01 Jan 2100 00:00:00 GMT")
        self.assertGreater(future, 0)

        class Reply:
            code, headers = 429, {"retry-after": "nan"}
        self.assertEqual(measure._retry_wait(Reply, b"", 2), 4.0)
        Reply.headers = {"retry-after": "Fri, 01 Jan 2100 00:00:00 GMT"}
        self.assertEqual(measure._retry_wait(Reply, b"", 0), measure.RETRY_WAIT_CAP)

    def test_operator_stop_is_one_class_for_production_and_measure(self):
        self.assertIs(production.OperatorStop, measure.OperatorStop)
        self.assertFalse(issubclass(production.OperatorStop, production.ProductionStop))


class MeasureVariantStopTests(EngineBase):
    def test_an_operator_stop_leaves_the_measurement_unstarted_and_it_resumes(self):
        from hopt import records
        inv = self.root / "inv"
        loop.init(inv, "h", self.root, "Python", "goal")
        variant = records.append(inv / "records.jsonl", "variant", {
            "summary": "V", "requests": str(self.package / "requests"), "wire_format": "anthropic-messages"})
        self.provider.answer = lambda body: (401, BAD_KEY)
        m = self.meter()
        with self.assertRaises(production.OperatorStop):
            loop.measure_variant(inv, variant["id"], m.token, m.measured_post(), budget=5.0)
        state = loop.load_state(inv)
        self.assertFalse(state["done"])
        self.assertEqual(state["spent_usd"], 0)
        self.assertFalse(list((inv / "measurements").glob("*/started.json")))  # no reconciliation needed
        self.provider.answer = lambda body: ok(body)
        observation = loop.measure_variant(inv, variant["id"], m.token, m.measured_post(), budget=5.0)
        self.assertGreater(observation["body"]["saving_pct"], 50)
        self.assertAlmostEqual(loop.load_state(inv)["spent_usd"], meter.spent(self.ledger), places=5)


class MeteredLoopHarness(LoopVerifyHarness):
    """The loop's replay goes through a real hard-cap meter to a provider stand-in that answers like self.post."""

    def setUp(self):
        super().setUp()
        self.outage, self.bad_key, self.synthesis_done = False, False, True
        self.provider = Provider(self.answer)
        self.addCleanup(self.provider.close)
        self.ledger = self.tmp / "api-ledger.jsonl"
        self.meter = self.new_meter()
        sleep = mock.patch.object(measure, "SLEEP")
        sleep.start()
        self.addCleanup(sleep.stop)

    def new_meter(self):
        m = meter.Meter("sk-real", 10, self.ledger, upstream=self.provider.url, hard_cap=True)
        m.__enter__()
        self.addCleanup(m.__exit__)
        return m

    def answer(self, body):
        if self.bad_key:
            return 401, BAD_KEY
        if self.outage:
            return 529, OVERLOADED
        return 200, LoopVerifyHarness.post(self, None, body, None)

    def ask(self, cli, prompt, schema, folder, cwd, timeout, **kwargs):
        if schema is loop.SYNTHESIZE_SCHEMA and not (Path(folder) / "result.json").exists():
            self.outage = False  # the provider recovers after this round's verification
            result = {**synthesis(done=self.synthesis_done), "connections": []}
            Path(folder).mkdir(parents=True, exist_ok=True)
            (Path(folder) / "result.json").write_text(json.dumps(result))
            (Path(folder) / "usage.json").write_text(json.dumps({"total_cost_usd": 0.1}))
            return result
        return super().ask(cli, prompt, schema, folder, cwd, timeout, **kwargs)

    def run_loop(self, key=None, budget=10, rounds=2):
        return loop.run(self.inv, rounds, key=self.meter.token, post=self.meter.measured_post(), budget=budget)

    def observations(self):
        return [r["body"]["summary"].split(":")[0] for r in self.recs()
                if r["type"] == "observation" and r["body"].get("report")]


class MeteredLoopTests(MeteredLoopHarness):
    def test_an_overload_in_round_two_is_retried_and_verified_in_round_three(self):
        self.outage, self.synthesis_done = True, False
        self.run_loop(rounds=3)
        report = self.report()
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["transient_failures"], 1)
        self.assertEqual(self.observations(), ["VERIFY prepared", "VERIFY verified"])
        self.assertTrue(any(r["body"].get("verified") for r in self.recs() if r["type"] == "variant"))
        self.assertFalse([r for r in self.recs() if r["type"] == "failure"])
        self.assertAlmostEqual(loop.load_state(self.inv)["spent_usd"], meter.spent(self.ledger), places=5)
        self.assertFalse(self.meter.unknown)

    def test_a_verification_left_prepared_by_the_last_round_gets_one_more_attempt_when_the_loop_ends(self):
        self.outage, self.synthesis_done = True, False
        self.run_loop(rounds=2)  # the harness starts after round 1: one round runs
        self.assertEqual(self.report()["status"], "verified")
        self.assertEqual(self.observations(), ["VERIFY prepared", "VERIFY verified"])
        self.assertEqual(loop.load_state(self.inv)["round"], 2)  # no new round
        self.assertAlmostEqual(loop.load_state(self.inv)["spent_usd"], meter.spent(self.ledger), places=5)

    def test_an_invalid_key_stops_the_loop_unclosed_and_it_resumes(self):
        self.bad_key = True
        with self.assertRaises(production.OperatorStop):
            self.run_loop()
        state = loop.load_state(self.inv)
        self.assertFalse(state["done"])
        self.assertEqual(state["round"], 1)  # the round did not close
        self.assertEqual(self.report()["status"], "prepared")
        self.assertFalse([r for r in self.recs() if r["type"] == "observation" and r["body"].get("report")])
        self.bad_key = False
        self.run_loop()
        self.assertEqual(self.report()["status"], "verified")
        self.assertEqual(self.observations(), ["VERIFY verified"])

    def test_a_capability_refused_generation_with_a_loss_is_a_counterexample(self):
        self.loss, self.expect_verification = True, False
        with mock.patch.object(measure, "REPLAY_MODELS", ("claude-haiku-4-5", "claude-haiku-5-5")):
            self.run_loop()  # budget thinking: 5.5 refuses it before any paid call; 4.5 measures a loss
        report = self.report()
        self.assertEqual((report["status"], report["reason_kind"]), ("rejected", "saving"))
        self.assertEqual(report["measurement"]["generations"]["claude-haiku-5-5"]["failure"], "refused")
        failures = [r["body"]["class"] for r in self.recs() if r["type"] == "failure"]
        self.assertEqual(failures, ["counterexample"])
        self.assertEqual(self.observations(), ["VERIFY rejected"])


if __name__ == "__main__":
    unittest.main()
