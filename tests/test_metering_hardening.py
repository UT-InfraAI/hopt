"""Cost accuracy and paid-call robustness: one-hour cache writes, transient-error retries, error responses through the
meter, and reconciliation of reservations orphaned by a killed process. No network beyond 127.0.0.1."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from hopt import measure, meter, pairs, production

MODEL = "claude-haiku-5-5"
USAGE = {"input_tokens": 1000, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 10}
BODY = {"model": MODEL, "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}
OVERLOADED = json.dumps({"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}).encode()


class Upstream:
    """A provider stand-in whose queued replies carry headers (retry-after)."""

    def __init__(self):
        self.received, self.replies = [], []
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                upstream.received.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
                status, headers, payload = upstream.replies.pop(0)
                self.send_response(status)
                for k, v in {"content-type": "application/json", **headers}.items():
                    self.send_header(k, v)
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def ok(self, usage=USAGE):
        self.replies.append((200, {}, json.dumps({"type": "message", "content": [], "usage": usage}).encode()))

    def fail(self, status=529, headers=None, payload=OVERLOADED):
        self.replies.append((status, headers or {}, payload))

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.log = self.tmp / "api-ledger.jsonl"
        self.up = Upstream()
        self.addCleanup(self.up.close)
        patcher = mock.patch.object(measure, "SLEEP")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def meter(self, cap=1.0, upstream=None, log=None):
        m = meter.Meter("sk-real", cap, log or self.log, upstream=upstream or self.up.url, hard_cap=True)
        m.__enter__()
        self.addCleanup(m.__exit__)
        return m

    def direct(self):
        return measure.post_json(self.up.url + "/v1/messages", BODY, "k")


class OneHourWriteTests(unittest.TestCase):
    def test_one_hour_writes_weigh_twice_input(self):
        row = measure.usage_of({"usage": {"input_tokens": 0, "cache_creation_input_tokens": 1000, "output_tokens": 1,
                                          "cache_creation": {"ephemeral_5m_input_tokens": 0,
                                                             "ephemeral_1h_input_tokens": 1000}}})
        self.assertEqual((row["write"], row["write_1h"]), (1000, 1000))  # write stays every cache-creation token
        self.assertEqual(measure.weighted(row), 2000)
        mixed = measure.usage_of({"usage": {"cache_creation_input_tokens": 1000, "cache_creation": {
            "ephemeral_5m_input_tokens": 600, "ephemeral_1h_input_tokens": 400}}})
        self.assertEqual(measure.weighted(mixed), 600 * 1.25 + 400 * 2)

    def test_a_response_without_the_breakdown_is_unchanged(self):
        u = {"input_tokens": 10, "cache_creation_input_tokens": 30, "cache_read_input_tokens": 20, "output_tokens": 3}
        for usage in (u, {**u, "cache_creation": {"ephemeral_5m_input_tokens": 30, "ephemeral_1h_input_tokens": 0}}):
            row = measure.usage_of({"usage": usage})
            self.assertEqual(row, {"input": 10, "write": 30, "read": 20, "output": 3})
            self.assertEqual(measure.weighted(row), 10 + 30 * 1.25 + 2)
            self.assertEqual(measure.total([row, row]), {"input": 20, "write": 60, "read": 40, "output": 6})

    def test_request_cost_charges_one_hour_writes_at_twice_input(self):
        p = measure.price_of(MODEL)
        row = {"input": 0, "write": 1000, "write_1h": 400, "read": 0, "output": 0}
        self.assertAlmostEqual(measure.request_cost(MODEL, row), 600 * p["write"] + 400 * 2 * p["input"])

    def test_padding_comes_out_of_the_one_hour_share_first(self):
        # Longer TTLs must come first, so a request that wrote one-hour tokens wrote the leading padding at one hour.
        row = {"input": 5, "write": 1500, "write_1h": 800, "read": 0, "output": 1}
        self.assertEqual(measure.strip_pad(row, 500), {**row, "write": 1000, "write_1h": 300})
        self.assertEqual(measure.strip_pad({**row, "write_1h": 300}, 500), {**row, "write": 1000, "write_1h": 0})
        self.assertEqual(measure.strip_pad({**row, "read": 900}, 500), {**row, "read": 400})

    def test_labels_keep_the_one_hour_share(self):
        rows = {"bug": [{"input": 0, "write": 1000, "read": 0, "output": 0}],
                "fixed": [{"input": 0, "write": 1000, "write_1h": 1000, "read": 0, "output": 0}]}
        out = pairs.by_label(rows, {"bug": ["main"], "fixed": ["main"]})
        self.assertEqual(out["main"]["fixed"]["write_1h"], 1000)
        self.assertEqual(out["main"]["saving_pct"], -60.0)  # 1250 -> 2000 input-equivalents

    def test_moving_five_minute_writes_to_one_hour_writes_is_not_counted_as_a_saving(self):
        # bug: two 5-minute writes of 1000 (2500). fixed: one 1-hour write of 1000, then a read (2000 + 100).
        # Charged at the 5-minute weight, the fixed arm looked like a 46% saving; it is 16%.
        folder = Path(tempfile.mkdtemp())
        for arm in ("bug", "fixed"):
            for i in (1, 2):
                (folder / f"{arm}-{i}.json").write_text(json.dumps({**BODY, "messages": [
                    {"role": "user", "content": f"{arm}-{i}"}]}))

        def post(url, body, key, betas=()):
            if any(t["name"] == "noop" for t in body["tools"]):
                return {"usage": {"input_tokens": 50, "output_tokens": 1}}  # padding calibrates to 0
            text = body["messages"][0]["content"]
            if text.startswith("bug"):
                return {"usage": {"input_tokens": 0, "cache_creation_input_tokens": 1000, "output_tokens": 1,
                                  "cache_creation": {"ephemeral_5m_input_tokens": 1000, "ephemeral_1h_input_tokens": 0}}}
            if text == "fixed-1":
                return {"usage": {"input_tokens": 0, "cache_creation_input_tokens": 1000, "output_tokens": 1,
                                  "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 1000}}}
            return {"usage": {"input_tokens": 0, "cache_read_input_tokens": 1000, "output_tokens": 1}}
        result = measure._measure_on(folder, "k", post, model=MODEL)
        self.assertEqual(result["weighted"], {"bug": 2500.0, "fixed": 2100.0})
        self.assertEqual(result["saving_pct"], 16.0)
        self.assertEqual(result["totals"]["fixed"]["write_1h"], 1000)


class RetryTests(Base):
    def test_succeeds_after_one_429_honouring_retry_after(self):
        self.up.fail(429, {"retry-after": "7"}, b'{"type":"error","error":{"type":"rate_limit_error"}}')
        self.up.ok()
        self.assertEqual(self.direct()["usage"], USAGE)
        self.sleep.assert_called_once_with(7.0)
        self.assertEqual(len(self.up.received), 2)

    def test_gives_up_after_the_attempt_limit_with_the_same_exception_shape(self):
        for _ in range(measure.RETRY_ATTEMPTS):
            self.up.fail(529)
        with self.assertRaisesRegex(RuntimeError, r"^HTTP 529: b'.*overloaded_error"):
            self.direct()
        self.assertEqual(len(self.up.received), measure.RETRY_ATTEMPTS)
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [1.0, 2.0, 4.0, 8.0])

    def test_each_wait_and_the_total_are_bounded(self):
        for _ in range(measure.RETRY_ATTEMPTS):
            self.up.fail(503, {"retry-after": "3600"})
        with self.assertRaisesRegex(RuntimeError, r"^HTTP 503: "):
            self.direct()
        waits = [c.args[0] for c in self.sleep.call_args_list]
        self.assertTrue(waits and all(w == measure.RETRY_WAIT_CAP for w in waits))
        self.assertLessEqual(sum(waits), measure.RETRY_TOTAL_CAP)

    def test_permanent_errors_and_a_spent_cap_are_not_retried(self):
        spend_cap = b'{"type":"error","error":{"type":"rate_limit_error","details":{"error_code":"enforced_spend_limit_reached"}}}'
        self.up.fail(400, {}, b'{"type":"error"}')
        with self.assertRaisesRegex(measure.APIError, r"^HTTP 400: ") as refused:
            self.direct()
        self.assertEqual((refused.exception.status, refused.exception.failure), (400, "refused"))
        for status, payload in ((429, spend_cap), (403, b'{"type":"error"}')):  # the account, not the request
            self.up.fail(status, {}, payload)
            with self.assertRaisesRegex(production.OperatorStop, rf"operator action needed: .*HTTP {status}: "):
                self.direct()
        self.up.fail(529, {"x-should-retry": "false"})
        with self.assertRaisesRegex(RuntimeError, r"^HTTP 529: "):
            self.direct()
        self.sleep.assert_not_called()
        self.assertEqual(len(self.up.received), 4)

    def test_through_the_meter_every_attempt_is_reserved_and_settled(self):
        self.up.fail(529, {"retry-after": "2"})
        self.up.ok()
        post = self.meter().measured_post()
        self.assertEqual(post(meter.UPSTREAM + "/v1/messages", BODY, "ignored")["usage"], USAGE)
        self.sleep.assert_called_once_with(2.0)
        logged = meter.rows(self.log)
        self.assertEqual(sum(r.get("type") == "reservation" for r in logged), 2)
        settlements = [r for r in logged if "cost_usd" in r]
        self.assertEqual([(r["status"], r["cost_usd"] == 0, r.get("error_response")) for r in settlements],
                         [(529, True, True), (200, False, None)])
        self.assertAlmostEqual(meter.spent(self.log), measure.request_cost(MODEL, measure.usage_of({"usage": USAGE})))

    def test_through_the_meter_it_gives_up_with_the_same_exception_and_a_settled_ledger(self):
        for _ in range(measure.RETRY_ATTEMPTS):
            self.up.fail(529)
        post = self.meter().measured_post()
        with self.assertRaisesRegex(RuntimeError, r"^HTTP 529: "):
            post(meter.UPSTREAM + "/v1/messages", BODY, "ignored")
        self.assertEqual(len(self.up.received), measure.RETRY_ATTEMPTS)
        self.assertEqual(meter.spent(self.log), 0)
        self.assertEqual(sum("cost_usd" in r for r in meter.rows(self.log)), measure.RETRY_ATTEMPTS)

    def test_a_budget_refusal_is_never_retried(self):
        post = self.meter(cap=1e-9).measured_post()
        with self.assertRaises(meter.BudgetDeferred):
            post(meter.UPSTREAM + "/v1/messages", BODY, "ignored")
        self.assertEqual(self.up.received, [])
        self.sleep.assert_not_called()

    def test_an_unknown_cost_reply_and_the_accounting_refusal_after_it_stop_for_the_operator(self):
        self.up.fail(502, {"content-type": "text/html"}, b"<html>bad gateway</html>")
        post = self.meter().measured_post()
        with self.assertRaisesRegex(production.OperatorStop, r"cannot price.*HTTP 502: "):
            post(meter.UPSTREAM + "/v1/messages", BODY, "ignored")
        with self.assertRaises(production.OperatorStop) as refused:  # the latch: never a per-candidate deferral
            post(meter.UPSTREAM + "/v1/messages", BODY, "ignored")
        self.assertNotIsInstance(refused.exception, meter.BudgetDeferred)
        self.assertIn(f"python3 -m hopt.meter reconcile {self.log} --unknown-at-bound", str(refused.exception))
        self.assertEqual(len(self.up.received), 1)
        self.sleep.assert_not_called()

    def test_a_refused_upstream_connection_is_a_known_zero_and_is_retried(self):
        closed = Upstream()
        closed.close()  # nothing listens there any more: the connection is refused, nothing is sent
        m = self.meter(upstream=closed.url)
        with self.assertRaisesRegex(measure.APIError, r"^HTTP 502: .*before the request was sent") as failed:
            m.measured_post()(meter.UPSTREAM + "/v1/messages", BODY, "ignored")
        self.assertTrue(failed.exception.transient)
        self.assertEqual(self.sleep.call_count, measure.RETRY_ATTEMPTS - 1)
        self.assertFalse(m.unknown)
        settled = [r for r in meter.rows(self.log) if "cost_usd" in r]
        self.assertEqual([(r["cost_usd"], r["unknown_cost"], r["not_sent"]) for r in settled],
                         [(0.0, False, "ConnectionRefusedError")] * measure.RETRY_ATTEMPTS)
        self.assertEqual(meter.spent(self.log), 0)
        self.assertEqual(meter.reconcile(self.log)["added"], [])
        self.up.ok()  # the provider is back: the same meter forwards again
        m.upstream = self.up.url
        self.assertEqual(m.measured_post()(meter.UPSTREAM + "/v1/messages", BODY, "ignored")["usage"], USAGE)

    def test_only_a_refused_connection_or_failed_lookup_proves_nothing_was_sent(self):
        import socket
        import urllib.error
        for error in (ConnectionRefusedError(), urllib.error.URLError(ConnectionRefusedError()),
                      urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))):
            self.assertTrue(meter._not_sent(error), error)
        for error in (TimeoutError(), urllib.error.URLError(TimeoutError()), ConnectionResetError(),
                      urllib.error.URLError("unknown url type"), OSError("ssl")):
            self.assertFalse(meter._not_sent(error), error)

    def test_a_timeout_waiting_for_the_response_stays_unknown(self):
        import socket
        import time
        silent = socket.socket()  # accepts the connection (the request is sent) and never answers
        silent.bind(("127.0.0.1", 0))
        silent.listen()
        self.addCleanup(silent.close)
        m = self.meter(upstream="http://127.0.0.1:%d" % silent.getsockname()[1])
        m._deadline = time.time() + 1  # the meter's wait for the provider ends at the deadline
        with self.assertRaises(production.OperatorStop):
            measure.post_json(m.host_url + "/v1/messages", BODY, m.token)
        self.assertTrue(m.unknown)
        with self.assertRaisesRegex(ValueError, "--unknown-at-bound"):
            meter.spent(self.log)


class ErrorResponseTests(Base):
    def test_an_overloaded_error_settles_at_zero_and_later_calls_are_admitted(self):
        m = self.meter()
        post = m.measured_post()
        self.up.fail(529)
        with self.assertRaisesRegex(RuntimeError, r"^HTTP 529: "), mock.patch.object(measure, "RETRY_ATTEMPTS", 1):
            post(meter.UPSTREAM + "/v1/messages", BODY, "ignored")
        self.assertEqual(meter.spent(self.log), 0)
        [row] = [r for r in meter.rows(self.log) if "cost_usd" in r]
        self.assertEqual((row["cost_usd"], row["unknown_cost"], row["error_response"]), (0, False, True))
        self.assertFalse(m.unknown)
        self.up.ok()
        self.assertEqual(post(meter.UPSTREAM + "/v1/messages", BODY, "ignored")["usage"], USAGE)
        meter.Meter("sk-real", 1, self.log)  # a restart still reads the ledger

    def test_a_gateway_page_still_latches_unknown(self):
        m = self.meter()
        self.up.fail(502, {"content-type": "text/html"}, b"<html>502 Bad Gateway</html>")
        with self.assertRaises(production.OperatorStop):
            m.measured_post()(meter.UPSTREAM + "/v1/messages", BODY, "ignored")
        self.assertTrue(m.unknown)
        with self.assertRaises(ValueError):
            meter.spent(self.log)

    def test_a_success_without_usage_still_latches_unknown(self):
        m = self.meter()
        self.up.replies.append((200, {}, b'{"type":"message","content":[]}'))
        m.measured_post()(meter.UPSTREAM + "/v1/messages", BODY, "ignored")
        self.assertTrue(m.unknown)
        with self.assertRaises(ValueError):
            meter.spent(self.log)

    def test_a_nested_meter_does_not_settle_its_parents_unknown_reply_at_zero(self):
        parent = self.meter()
        child = self.meter(upstream=parent.measured_post().upstream, log=self.tmp / "child.jsonl")
        child.key = parent.token
        self.up.fail(502, {"content-type": "text/html"}, b"<html>502</html>")
        with self.assertRaises(production.OperatorStop):
            measure.post_json(child.host_url + "/v1/messages", BODY, child.token)
        self.assertTrue(parent.unknown and child.unknown)
        self.sleep.assert_not_called()


    def test_a_nested_meter_relays_its_parents_budget_refusal_as_a_deferral(self):
        parent = self.meter(cap=1e-9)
        child = self.meter(upstream=parent.measured_post().upstream, log=self.tmp / "child.jsonl")
        child.key = parent.token
        with self.assertRaises(meter.BudgetDeferred):
            child.measured_post()(meter.UPSTREAM + "/v1/messages", BODY, "ignored")
        self.assertEqual(self.up.received, [])


def orphan(log, rid="r1", bound=0.25, **owner):
    with Path(log).open("a") as f:
        f.write(json.dumps({"time": 1, "type": "reservation", "request_id": rid, "reservation_usd": bound,
                            "path": "/v1/messages", "model": MODEL, **owner}) + "\n")


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self.log = Path(tempfile.mkdtemp()) / "api-ledger.jsonl"
        self.log.write_text(json.dumps({"request_id": "r0", "cost_usd": 0.5, "unknown_cost": False}) + "\n")

    def dead_owner(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        return {**meter._owner(), "pid": child.pid}

    def test_an_orphaned_reservation_is_charged_at_its_bound_once(self):
        orphan(self.log, **self.dead_owner())
        with self.assertRaises(ValueError):
            meter.spent(self.log)
        with self.assertRaises(ValueError):
            meter.Meter("k", 1, self.log)  # the restart that used to be blocked forever
        [row] = meter.reconcile(self.log)["added"]
        self.assertEqual((row["request_id"], row["cost_usd"], row["estimated"]), ("r1", 0.25, True))
        self.assertAlmostEqual(meter.spent(self.log), 0.75)
        self.assertEqual(meter.reconcile(self.log)["added"], [])  # idempotent
        self.assertAlmostEqual(meter.spent(self.log), 0.75)
        self.assertAlmostEqual(meter.Meter("k", 1, self.log).spent_usd, 0.75)

    def test_a_legacy_reservation_without_an_owner_is_reconciled_on_request(self):
        orphan(self.log)
        self.assertEqual(len(meter.reconcile(self.log)["added"]), 1)
        self.assertAlmostEqual(meter.spent(self.log), 0.75)

    def test_a_reservation_whose_process_is_alive_is_skipped_unless_forced(self):
        orphan(self.log, **meter._owner())  # this very process: it could still settle it
        result = meter.reconcile(self.log)
        self.assertEqual((result["added"], result["skipped_live"]), ([], ["r1"]))
        with self.assertRaises(ValueError):
            meter.spent(self.log)
        self.assertEqual(len(meter.reconcile(self.log, force=True)["added"]), 1)
        self.assertAlmostEqual(meter.spent(self.log), 0.75)

    def test_unknown_cost_rows_are_charged_at_their_bound_only_on_request(self):
        orphan(self.log, "r2", **self.dead_owner())
        with self.log.open("a") as f:
            f.write(json.dumps({"request_id": "r2", "unknown_cost": True, "error": "TimeoutError"}) + "\n")
        with self.assertRaisesRegex(ValueError, f"python3 -m hopt.meter reconcile {self.log} --unknown-at-bound"):
            meter.Meter("k", 1, self.log)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(meter.main(["reconcile", str(self.log), "--unknown-at-bound"]), 0)
        self.assertAlmostEqual(meter.spent(self.log), 0.75)
        self.assertEqual(meter.reconcile(self.log, unknown_at_bound=True)["added"], [])  # idempotent
        self.assertAlmostEqual(meter.Meter("k", 1, self.log).spent_usd, 0.75)

    def test_unknown_cost_rows_stay_blocking(self):
        orphan(self.log, "r2", **self.dead_owner())
        with self.log.open("a") as f:
            f.write(json.dumps({"request_id": "r2", "unknown_cost": True, "error": "TimeoutError"}) + "\n")
        result = meter.reconcile(self.log)
        self.assertEqual((result["added"], result["unknown_cost"]), ([], ["r2"]))
        with self.assertRaises(ValueError):
            meter.spent(self.log)

    def test_the_cli_dry_run_prints_the_rows_and_appends_nothing(self):
        orphan(self.log, **self.dead_owner())
        before = self.log.read_text()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = meter.main(["reconcile", str(self.log), "--dry-run"])
        self.assertEqual(code, 1)  # still unsettled
        self.assertEqual(json.loads(out.getvalue())["added"][0]["cost_usd"], 0.25)
        self.assertEqual(self.log.read_text(), before)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(meter.main(["reconcile", str(self.log)]), 0)
        self.assertAlmostEqual(meter.spent(self.log), 0.75)

    def test_replay_accounting_reads_the_estimate_as_settled_spend(self):
        state = {"ledger": str(self.log), "offset": 0, "transport": "meter"}
        orphan(self.log, **self.dead_owner())
        self.assertEqual(measure.ledger_delta(state)["unknown"], "a reservation has no settlement")
        meter.reconcile(self.log)
        delta = measure.ledger_delta(state)
        self.assertIsNone(delta["unknown"])
        self.assertEqual(delta["settled_usd"], 0.75)
        self.assertEqual(measure.deferral_state(state)["state"], "partial")

    def test_a_killed_meter_process_leaves_a_reservation_that_reconcile_settles(self):
        # A real proxy process blocks inside its paid call and is killed there.
        script = (
            "import sys, time, threading\n"
            "from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer\n"
            "from hopt import meter\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def do_POST(self):\n"
            "        print('in-flight', flush=True); time.sleep(60)\n"
            "s = ThreadingHTTPServer(('127.0.0.1', 0), H); threading.Thread(target=s.serve_forever, daemon=True).start()\n"
            "m = meter.Meter('k', 1, sys.argv[1], upstream='http://127.0.0.1:%d' % s.server_address[1], hard_cap=True)\n"
            "m.__enter__(); post = m.measured_post()\n"
            "post(meter.UPSTREAM + '/v1/messages', {'model': 'claude-haiku-5-5', 'max_tokens': 16,"
            " 'messages': [{'role': 'user', 'content': 'hi'}]}, 'x')\n")
        log = self.log.with_name("killed.jsonl")
        child = subprocess.Popen([sys.executable, "-c", script, str(log)], stdout=subprocess.PIPE, text=True,
                                 cwd=Path(__file__).resolve().parents[1], env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])})
        self.assertEqual(child.stdout.readline().strip(), "in-flight")
        child.kill()
        child.wait()
        child.stdout.close()
        with self.assertRaises(ValueError):
            meter.spent(log)
        [row] = meter.reconcile(log)["added"]
        [reserved] = [r for r in meter.rows(log) if r.get("type") == "reservation"]
        self.assertEqual(row["cost_usd"], reserved["reservation_usd"])
        self.assertAlmostEqual(meter.spent(log), reserved["reservation_usd"])


if __name__ == "__main__":
    unittest.main()
