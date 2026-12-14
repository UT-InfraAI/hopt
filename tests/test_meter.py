from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import unittest.mock
import urllib.error
import urllib.request

from hopt import measure, meter, production

MODEL = "claude-sonnet-5-5"
USAGE = {"input_tokens": 1000, "cache_creation_input_tokens": 2000, "cache_read_input_tokens": 3000,
         "output_tokens": 100}


def list_price(usage, model=MODEL):
    p = measure.price_of(model)
    return (usage["input_tokens"] * p["input"] + usage["cache_creation_input_tokens"] * p["write"]
            + usage["cache_read_input_tokens"] * p["read"] + usage["output_tokens"] * p["output"])


class Upstream:
    """A stand-in for the provider: sends the queued replies and records what reached it."""

    def __init__(self):
        self.received, self.replies = [], []
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                upstream.received.append({"path": self.path, "key": self.headers.get("x-api-key"),
                                          "beta": self.headers.get("anthropic-beta"),
                                          "authorization": self.headers.get("authorization"), "body": body})
                status, content_type, payload = upstream.replies.pop(0)
                self.send_response(status)
                self.send_header("content-type", content_type)
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def reply(self, usage=USAGE, status=200):
        self.replies.append((status, "application/json", json.dumps({"type": "message", "usage": usage}).encode()))

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def call(url, token, body=None, auth="x-api-key"):
    headers = {"anthropic-version": "2026-10-21", "anthropic-beta": "b1", "content-type": "application/json",
               **({"x-api-key": token} if auth == "x-api-key" else {"authorization": f"Bearer {token}"})}
    request = urllib.request.Request(url + "/v1/messages", json.dumps(body or {"model": MODEL}).encode(), headers)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


class MeterTests(unittest.TestCase):
    def test_guarded_parent_routes_child_measurement_through_the_shared_meter(self):
        self.up.reply()
        body = {"model": MODEL, "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}]}
        with meter.Meter("provider-test-key", 1, self.log, upstream=self.up.url, hard_cap=True) as parent:
            post = production.guarded_post(parent.measured_post(), None)
            with meter.Meter(parent.token, 1, self.tmp / "child.jsonl", upstream=post.upstream,
                             hard_cap=bool(post.upstream)) as child:
                status, _ = call(child.host_url, child.token, body)
            self.assertEqual(status, 200)
            self.assertGreater(parent.spent_usd, 0)
        self.assertEqual(self.up.received[0]["key"], "provider-test-key")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.up = Upstream()
        self.addCleanup(self.up.close)
        self.log = self.tmp / "s1" / "meter.jsonl"

    def meter(self, cap=1.0):
        m = meter.Meter("sk-real", cap, self.log, upstream=self.up.url)
        m.__enter__()
        self.addCleanup(m.__exit__)
        return m

    def test_a_call_is_forwarded_with_the_real_key_and_priced(self):
        m = self.meter()
        self.up.reply()
        status, body = call(m.host_url, m.token)
        self.assertEqual((status, json.loads(body)["usage"]), (200, USAGE))
        [seen] = self.up.received
        self.assertEqual((seen["key"], seen["beta"], seen["path"]), ("sk-real", "b1", "/v1/messages"))
        self.assertAlmostEqual(m.spent_usd, list_price(USAGE))
        [row] = meter.rows(self.log)
        self.assertEqual((row["model"], row["status"]), (MODEL, 200))
        self.assertAlmostEqual(meter.spent(self.log), list_price(USAGE), places=6)

    def test_docker_desktop_containers_use_the_loopback_listener_via_host_docker_internal(self):
        m = self.meter()
        with unittest.mock.patch("hopt.containers.host_endpoint",
                                 return_value=("127.0.0.1", "host.docker.internal", None)):
            self.assertEqual(m.container_url, f"http://host.docker.internal:{m.port}")
        self.assertIsNone(m.container_server)

    @unittest.skipUnless(sys.platform.startswith("linux"), "binds 127.0.0.2, which only Linux routes by default")
    def test_linux_containers_get_their_own_listener_that_admits_only_container_peers(self):
        # 127.0.0.2 stands in for the bridge gateway; a host connection to it comes from 127.0.0.1.
        for peers, expected in (((ipaddress.ip_network("127.0.0.1/32"),), 200),
                                ((ipaddress.ip_network("172.17.0.0/16"),), 403)):
            self.up.received.clear()
            m = self.meter()
            with unittest.mock.patch("hopt.containers.host_endpoint",
                                     return_value=("127.0.0.2", "127.0.0.2", peers)) as endpoint:
                url = m.container_url
                self.assertEqual(m.container_url, url)
            endpoint.assert_called_once()  # Docker is asked once per meter
            self.assertEqual(url, f"http://127.0.0.2:{m.container_server.server_address[1]}")
            self.assertEqual(m.container_server.server_address[0], "127.0.0.2")  # never 0.0.0.0
            self.up.reply()
            self.assertEqual(call(url, "wrong-token")[0], 401 if expected == 200 else 403)
            status, body = call(url, m.token)
            self.assertEqual(status, expected)
            self.assertEqual(len(self.up.received), expected == 200)
            if expected == 403:
                self.assertEqual(json.loads(body)["error"]["type"], "permission_error")
            self.assertEqual(call(m.host_url, "wrong-token")[0], 401)  # the loopback listener is unchanged
        m.__exit__()
        with self.assertRaises(OSError):
            call(url, m.token)  # closed with the meter

    def test_a_wrong_token_never_reaches_the_provider(self):
        m = self.meter()
        self.assertEqual(call(m.host_url, "sk-real")[0], 401)  # not even the real key works: only the session token
        self.assertEqual(self.up.received, [])
        self.up.reply()
        self.assertEqual(call(m.host_url, m.token, auth="bearer")[0], 200)
        self.assertIsNone(self.up.received[0]["authorization"])  # the session token is not passed on

    def test_calls_are_refused_once_the_cap_is_spent(self):
        m = self.meter(cap=1.5 * list_price(USAGE))
        for _ in range(2):
            self.up.reply()
            self.assertEqual(call(m.host_url, m.token)[0], 200)  # the second starts under the cap: one call over
        status, body = call(m.host_url, m.token)
        self.assertEqual((status, json.loads(body)["error"]["type"]), (403, "budget_exceeded"))
        self.assertEqual(len(self.up.received), 2)
        self.assertEqual((m.calls, m.refused), (2, 1))

    def test_a_stream_is_relayed_unchanged_and_priced_from_its_events(self):
        m = self.meter()
        start = {**USAGE, "output_tokens": 1}
        events = [{"type": "message_start", "message": {"usage": start}},
                  {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hi"}},
                  {"type": "message_delta", "usage": {"output_tokens": 100}}, {"type": "message_stop"}]
        stream = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
        self.up.replies.append((200, "text/event-stream", stream))
        status, body = call(m.host_url, m.token, {"model": MODEL, "stream": True})
        self.assertEqual((status, body), (200, stream))
        self.assertAlmostEqual(m.spent_usd, list_price(USAGE))

    def test_a_provider_error_is_relayed_and_costs_nothing(self):
        m = self.meter()
        self.up.replies.append((400, "application/json", b'{"type":"error","error":{"type":"invalid_request_error"}}'))
        status, body = call(m.host_url, m.token)
        self.assertEqual(status, 400)
        self.assertIn(b"invalid_request_error", body)
        self.assertEqual(m.spent_usd, 0)

    def test_a_rerun_session_keeps_counting_against_the_same_cap(self):
        first = self.meter()
        self.up.reply()
        call(first.host_url, first.token)
        again = self.meter(cap=list_price(USAGE) / 2)
        self.assertAlmostEqual(again.spent_usd, list_price(USAGE), places=6)
        self.assertEqual(call(again.host_url, again.token)[0], 403)

    def test_exempt_retry_spend_frees_the_cap_but_never_the_hard_bound(self):
        """D17: what failed replay attempts cost is taken out of the cap once per attempt, survives a new session on
        the same ledger, and still counts against bound_usd; every dollar stays in the ledger."""
        price, exempt_log = list_price(USAGE), self.tmp / "s1" / "exemptions.jsonl"
        m = meter.Meter("sk-real", 1.5 * price, self.log, upstream=self.up.url, exempt_log=exempt_log,
                        bound_usd=2.5 * price)
        m.__enter__()
        self.addCleanup(m.__exit__)
        for _ in range(2):
            self.up.reply()
            self.assertEqual(call(m.host_url, m.token)[0], 200)
        self.assertEqual(call(m.host_url, m.token)[0], 403)  # the cap is spent
        post = m.measured_post()
        self.assertTrue(post.exempt(price, "F001:0", item="F001"))
        self.assertFalse(post.exempt(price, "F001:0", item="F001"))  # a recovered attempt is exempted once
        self.assertAlmostEqual(meter.exempted(exempt_log), price)
        self.up.reply()
        self.assertEqual(call(m.host_url, m.token)[0], 200)  # the exempted attempt no longer uses the cap
        self.assertTrue(post.exempt(2 * price, "F002:9"))
        self.assertEqual(call(m.host_url, m.token)[0], 403)  # 3 x price spent: over the hard bound whatever is exempt
        self.assertEqual(len(self.up.received), 3)
        self.assertAlmostEqual(meter.spent(self.log), 3 * price)  # every dollar stays in the ledger
        again = meter.Meter("sk-real", 1.5 * price, self.log, upstream=self.up.url, exempt_log=exempt_log)
        self.assertAlmostEqual(again.exempt_usd, 3 * price)
        with meter.Meter("sk-real", 1, self.tmp / "other.jsonl") as plain:
            self.assertFalse(hasattr(plain.measured_post(), "exempt"))  # no exemption log: nothing is ever exempt

    def test_one_hour_cache_writes_cost_twice_the_input_price(self):
        m = self.meter()
        usage = {**USAGE, "cache_creation": {"ephemeral_1h_input_tokens": 2000, "ephemeral_5m_input_tokens": 0}}
        self.up.reply(usage)
        call(m.host_url, m.token)
        p = measure.price_of(MODEL)
        self.assertAlmostEqual(m.spent_usd, list_price(USAGE) - 2000 * p["write"] + 2000 * 2 * p["input"])


class PhaseLimitTests(unittest.TestCase):
    """Decision D3: a loop arm's loop runs under a phase limit below the arm's API cap, so its completion turn keeps a
    reserve; one ledger and one total."""
    BODY = {"model": MODEL, "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}]}

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.up = Upstream()
        self.addCleanup(self.up.close)
        self.log = self.tmp / "api-ledger.jsonl"
        self.bound = meter.reservation(self.BODY)

    def meter(self, cap):
        m = meter.Meter("sk-real", cap, self.log, upstream=self.up.url, hard_cap=True)
        m.__enter__()
        self.addCleanup(m.__exit__)
        return m

    def test_the_phase_cannot_reserve_past_its_limit_and_lifting_it_restores_the_whole_cap(self):
        small = {"input_tokens": 10, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 1}
        m = self.meter(cap=10 * self.bound)
        m.limit_phase("loop", self.bound + list_price(small) / 2)
        self.up.reply(small)
        self.assertEqual(call(m.host_url, m.token, self.BODY)[0], 200)  # within the loop's limit
        self.assertEqual(call(m.host_url, m.token, self.BODY)[0], 403)  # its reservation would pass the limit
        status, body = call(m.host_url, m.token, self.BODY)
        error = json.loads(body)["error"]
        self.assertEqual((status, error["type"], error["refusal_kind"]), (403, "budget_exceeded", "budget"))
        self.assertIn("reserved", error["message"])
        self.assertEqual(measure.http_failure(403, body, "refused")[0], "deferred")  # a deferral, as at the cap
        self.assertEqual(len(self.up.received), 1)
        m.limit_phase(None)
        self.up.reply(small)
        self.assertEqual(call(m.host_url, m.token, self.BODY)[0], 200)  # the completion turn gets the rest
        logged = meter.rows(self.log)
        self.assertEqual([r.get("phase") for r in logged if r.get("type") == "reservation"], ["loop", None])
        self.assertEqual([r.get("phase") for r in logged if r.get("refused")], ["loop", "loop"])
        self.assertEqual([r.get("phase") for r in logged if "cost_usd" in r], ["loop", None])
        self.assertAlmostEqual(meter.spent(self.log), 2 * list_price(small), places=9)

    def test_the_whole_cap_still_refuses_as_before_inside_a_phase(self):
        m = self.meter(cap=self.bound / 2)
        m.limit_phase("loop", self.bound)
        status, body = call(m.host_url, m.token, self.BODY)
        self.assertEqual(status, 403)
        self.assertNotIn("phase", meter.rows(self.log)[0])  # the arm's cap refused it, not the loop's limit
        self.assertIn("API cap", json.loads(body)["error"]["message"])

    def test_a_restarted_phase_counts_what_the_completion_already_spent(self):
        cost = list_price(USAGE)
        m = self.meter(cap=cost + 2 * self.bound)
        self.up.reply()
        self.assertEqual(call(m.host_url, m.token, self.BODY)[0], 200)  # a completion attempt spent part of the reserve
        m.__exit__()
        again = self.meter(cap=cost + 2 * self.bound)
        again.limit_phase("loop", self.bound)  # the restarted stage runs its loop first
        self.assertEqual(call(again.host_url, again.token, self.BODY)[0], 403)
        again.limit_phase(None)
        self.up.reply()
        self.assertEqual(call(again.host_url, again.token, self.BODY)[0], 200)

    def test_reconcile_keeps_the_phase_of_an_orphaned_reservation(self):
        self.log.write_text(json.dumps({"type": "reservation", "request_id": "r1", "reservation_usd": 0.5,
                                        "phase": "loop"}) + "\n")
        [row] = meter.reconcile(self.log)["added"]
        self.assertEqual((row["phase"], row["cost_usd"]), ("loop", 0.5))


if __name__ == "__main__":
    unittest.main()
