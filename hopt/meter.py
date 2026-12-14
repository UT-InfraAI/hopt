"""A metering proxy for Researcher API calls: Researchers get a session token and a local base URL in place of the
real key. The proxy checks the token, forwards each call to the provider with the real key, prices the usage it
returns, logs every call to a JSONL file, and refuses calls once the session's cap is reached. A call that starts
under the cap may finish over it, so the overshoot is at most one call.

The host reaches it at 127.0.0.1. Containers reach it where containers.host_endpoint finds the host for this Docker
setup: through host.docker.internal on Docker Desktop, which forwards to that same loopback listener; otherwise on a
second listener bound to that one address (the bridge gateway for rootful Linux Docker, the host's primary address for
rootless Docker), opened on first use of container_url and accepting only connections from the container side's
source addresses. It never binds 0.0.0.0, and every call still needs the session token."""

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

from hopt import measure

UPSTREAM = "https://api.anthropic.com"
FORWARDED = ("anthropic-version", "anthropic-beta", "content-type", "accept")
RELAYED = ("retry-after", "x-should-retry", "request-id")  # provider reply headers a client needs to retry well
CHUNK = 8192


class BudgetDeferred(RuntimeError):
    """The paid call was refused before forwarding; this is not evidence against the finding."""


def rows(log):
    path = Path(log)
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


def _unknown(logged):
    """Request ids (None for a row without one) whose cost is unknown and that no reconcile row charged."""
    charged = {r["request_id"] for r in logged if r.get("reconciled") and r.get("cost_usd") is not None}
    return [r.get("request_id") for r in logged if r.get("unknown_cost") and r.get("request_id") not in charged]


def spent(log):
    """USD a session's calls cost so far, from its log (which survives an interrupted session). Unknown spend raises
    a ValueError that names the reconcile command which settles it."""
    logged = rows(log)
    reserved = {r["request_id"] for r in logged if r.get("type") == "reservation"}
    settled = {r["request_id"] for r in logged if r.get("request_id") and "cost_usd" in r}
    unknown = _unknown(logged)
    if unknown or reserved - settled:
        raise ValueError(f"Unknown API spend in {log}; reconcile before more paid work: once no process uses this "
                         f"ledger, run `python3 -m hopt.meter reconcile {log}"
                         + (" --unknown-at-bound`, which charges each unknown-cost request at its reservation bound"
                            if unknown else "`, which charges each orphaned reservation at its bound"))
    return sum(r.get("cost_usd") or 0 for r in logged)


def exemptions(log):
    """{exemption id: row} of an exemption log (Meter's exempt_log), the first row of each id winning: spend the cap
    does not count, such as what failed attempts of a retried replay cost. The spend itself stays in the ledger."""
    out = {}
    for row in rows(log) if log else []:
        out.setdefault(row.get("exemption_id"), row)
    out.pop(None, None)
    return out


def exempted(log):
    """USD of spend an exemption log takes out of the cap."""
    return round(sum(row.get("exempt_usd") or 0 for row in exemptions(log).values()), 6)


def _owner():
    """Which process holds a reservation: reconcile charges an orphan only when this process is not provably alive."""
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        boot = None
    host = hashlib.sha256(socket.gethostname().encode()).hexdigest()[:16]  # ledgers are evidence: no machine name
    return {"pid": os.getpid(), "host": host, "boot": boot}


def _alive(row):
    """True when the process that wrote a reservation may still be running (it could settle it later)."""
    here = _owner()
    if "pid" not in row:
        return False  # a legacy row records no owner; an explicit reconcile is the operator's statement that none runs
    if row.get("host") != here["host"]:
        return True  # cannot check another machine
    if row.get("boot") and here["boot"] and row["boot"] != here["boot"]:
        return False  # written before a reboot
    if row["pid"] == here["pid"]:
        return True
    try:
        os.kill(row["pid"], 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # exists, owned by someone else
    return True


def reconcile(log, dry_run=False, force=False, unknown_at_bound=False):
    """Settle reservations left open by a killed process at their upper bound (reservation_usd), so the ledger reads
    as settled known spend again. Explicit only: never run while another process may still settle them; a
    reservation whose recorded process is still alive is skipped unless force. Unknown-cost rows stay blocking
    unless unknown_at_bound: then each is charged at its reservation bound too (estimated, marked reconciled), the
    operator's conservative statement of what it cost. Returns {"added": rows appended (with dry_run, the rows that
    would be), "skipped_live": request ids whose process may still run, "unknown_cost": request ids left blocking}."""
    logged = rows(log)
    settled = {r["request_id"] for r in logged if r.get("request_id") and "cost_usd" in r}
    unknown = {rid for rid in _unknown(logged) if rid}
    bounds = {r["request_id"]: r["reservation_usd"] for r in logged if r.get("type") == "reservation"}
    out = {"added": [], "skipped_live": [], "unknown_cost": []}
    for row in logged:
        rid = row.get("request_id")
        if row.get("type") != "reservation" or (not unknown_at_bound if rid in unknown else rid in settled):
            continue
        if rid not in unknown and _alive(row) and not force:  # an unknown-cost row is final: nobody settles it later
            out["skipped_live"].append(rid)
            continue
        out["added"].append({"time": time.time(), "request_id": rid, "path": row.get("path"), "model": row.get("model"),
                             "cost_usd": bounds[rid], "unknown_cost": False, "estimated": True,
                             "reconciled": "unknown cost charged at its reservation bound" if rid in unknown else
                             "orphaned reservation charged at its bound", "reservation_usd": bounds[rid],
                             **({"phase": row["phase"]} if row.get("phase") else {})})
        settled.add(rid)
        unknown.discard(rid)
    out["unknown_cost"] = sorted(unknown)
    if out["added"] and not dry_run:
        with Path(log).open("a") as f:
            f.writelines(json.dumps(r) + "\n" for r in out["added"])
    return out


def _remote_media(value):
    """Whether a content block anywhere in value takes its bytes from elsewhere (a url or file source), so its size
    is unknown here. A "url" key in a tool call's input is only text."""
    if isinstance(value, list):
        return any(_remote_media(v) for v in value)
    if not isinstance(value, dict):
        return False
    source = value.get("source")
    if isinstance(source, dict) and source.get("type") not in ("base64", "text", "content"):
        return True
    return any(_remote_media(v) for k, v in value.items() if k in ("content", "source"))


def reservation(body):
    """Conservative pre-call bound: at most one token per UTF-8 JSON byte, all input charged as 1h writes."""
    model = body.get("model")
    if model not in measure.MODEL_PRICE or not isinstance(body.get("max_tokens"), int) or body["max_tokens"] <= 0:
        raise ValueError("hard cap requires a known model and positive max_tokens")
    if any(t.get("type", "custom") != "custom" for t in (body.get("tools") or [])):
        raise ValueError("server tools have unobservable charges; use client tools only")
    if _remote_media(body.get("messages", [])):
        raise ValueError("remote media has no bounded input size")
    if body.get("thread") is not None:  # a continued message thread bills its server-stored conversation as input
        raise ValueError("a message thread bills input the request does not contain; send the whole conversation")
    if body.get("speed") not in (None, "standard") or body.get("inference_geo") not in (None, "global"):
        raise ValueError("speed and inference_geo multiply the list price (fast mode 2x, US-only inference 1.1x)")
    p = measure.price_of(model)
    size = len(json.dumps(body, ensure_ascii=False).encode())
    factor = measure.long_context_factor(model, {"input": size})
    return factor * (size * 2 * p["input"] + body["max_tokens"] * p["output"])


def _error_object(text):
    try:
        return json.loads(text).get("type") == "error"
    except (ValueError, AttributeError):
        return False


def usage_from(text, content_type):
    """Token usage of one response: a JSON body, or the message_start and message_delta events of a stream."""
    if "text/event-stream" not in (content_type or ""):
        try:
            raw = json.loads(text).get("usage") or {}
        except (ValueError, AttributeError):
            raw = {}
        return measure.usage_of({"usage": raw}), raw
    raw = {}
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        try:
            event = json.loads(line[5:])
        except ValueError:
            continue
        if event.get("type") == "message_start":
            raw.update((event.get("message") or {}).get("usage") or {})
        elif event.get("type") == "message_delta":
            raw.update({k: v for k, v in (event.get("usage") or {}).items() if v is not None})
    return measure.usage_of({"usage": raw}), raw


def price(model, usage, raw):
    """USD for one call at the model's list price (the most expensive known model when it is unknown). One-hour cache
    writes cost twice the input price, not the five-minute write price."""
    return measure.request_cost(model, usage)  # usage carries the one-hour share as write_1h (measure.usage_of)


class Meter:
    """One session's proxy. Use as a context manager; spent_usd and calls are readable at any time."""

    def __init__(self, key, cap_usd, log, upstream=None, hard_cap=False, deadline=None, evidence_dir=None,
                 provider_endpoint=None, exempt_log=None, bound_usd=None):
        self.key, self.cap_usd, self.log, self.upstream = key, cap_usd, Path(log), upstream or UPSTREAM
        self.provider_endpoint = provider_endpoint or self.upstream
        self.token = f"hopt-meter-{secrets.token_hex(16)}"
        logged = rows(self.log)  # a rerun of an interrupted session keeps counting against the same cap
        self.spent_usd = spent(self.log)  # unknown spend: ValueError naming the reconcile command
        self.calls = sum("cost_usd" in r for r in logged)
        self.refused = sum(bool(r.get("refused")) for r in logged)
        self.lock = threading.Lock()
        self.server, self.container_server, self.container_address = None, None, None
        self.hard_cap, self.reserved_usd, self.unknown = hard_cap, 0.0, False
        self._deadline = deadline  # a time, or a function returning it: a paused policy moves its deadline
        self.evidence_dir = Path(evidence_dir) if evidence_dir else None
        self.phase, self.phase_cap_usd = None, None
        # Spend exempted from the cap (exempt) still counts against bound_usd, the hard limit on everything forwarded.
        self.exempt_log, self.bound_usd = Path(exempt_log) if exempt_log else None, bound_usd
        self.exempt_usd = exempted(self.exempt_log)

    def limit_phase(self, name, cap_usd=None):
        """Until lifted (name None), refuse a reservation that would take the session's total spend past cap_usd (never
        above cap_usd of the session), as a budget refusal whose ledger row names the phase; every row the phase
        forwards names it too. A loop arm's loop runs in phase "loop" so it cannot spend the reserve its completion
        turn keeps (decision D3); the limit is on the total, so a restarted loop never spends what a completion
        attempt already used of the reserve."""
        with self.lock:
            self.phase, self.phase_cap_usd = (name, cap_usd) if name else (None, None)

    @property
    def deadline(self):
        return self._deadline() if callable(self._deadline) else self._deadline

    @property
    def port(self):
        return self.server.server_address[1]

    @property
    def host_url(self):
        return f"http://127.0.0.1:{self.port}"

    @property
    def container_url(self):
        """The base URL inside a sandbox container. On first use this asks Docker where containers find the host and,
        unless that is the loopback listener, opens a second listener there; host-only sessions never ask Docker."""
        with self.lock:
            if self.container_address is None:
                from hopt import containers  # not at load time: Researchers get meter.py copied without it
                bind, host, peers = containers.host_endpoint()
                if bind == "127.0.0.1":
                    self.container_address = host, self.port
                else:
                    self.container_server = self._serve(bind, peers)
                    self.container_address = host, self.container_server.server_address[1]
        return "http://%s:%d" % self.container_address

    def _serve(self, address, peers=None):
        meter = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                meter.forward(self, "POST")

            def do_GET(self):
                meter.forward(self, "GET")

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer((address, 0), Handler)
        server.peers = peers
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def __enter__(self):
        self.server = self._serve("127.0.0.1")
        return self

    def __exit__(self, *exc):
        for server in (self.server, self.container_server):
            if server:
                server.shutdown()
                server.server_close()
        self.container_server = self.container_address = None

    def summary(self):
        return {"spent_usd": round(self.spent_usd, 6), "cap_usd": self.cap_usd, "calls": self.calls,
                "refused": self.refused, "log": str(self.log)}

    def measured_post(self):
        """Host replay and nested Researcher meters share this one durable hard ceiling."""
        def post(url, body, key, betas=()):
            """A budget or deadline refusal raises BudgetDeferred; unknown spend in this meter raises OperatorStop
            (measure.post_json); an unbounded request is the meter's 403 APIError, never a deferral."""
            if not url.startswith(UPSTREAM + "/"):
                raise ValueError("hard budget supports only Anthropic measurement")
            try:
                return measure.post_json(self.host_url + url[len(UPSTREAM):], body, self.token, betas)
            except measure.APIError as error:
                if error.failure == "deferred":
                    raise BudgetDeferred(str(error)) from error
                raise
        post.upstream = self.host_url
        post.provider_endpoint = self.provider_endpoint
        post.ledger = self.log
        post.hard_cap = self.hard_cap  # a reservation row precedes every forward: no row proves no forward
        if self.exempt_log:
            post.exempt = self.exempt
        return post

    def exempt(self, usd, exemption_id, **detail):
        """Take usd of settled spend out of the cap (bound_usd still counts it), once per exemption_id: a retry
        after a kill that records the same attempt again changes nothing. Returns whether a row was written."""
        with self.lock:
            if exemption_id in exemptions(self.exempt_log) or not usd or usd < 0:
                return False
            self.exempt_log.parent.mkdir(parents=True, exist_ok=True)
            with self.exempt_log.open("a") as f:
                f.write(json.dumps({"time": time.time(), "exemption_id": exemption_id,
                                    "exempt_usd": round(usd, 6), **detail}) + "\n")
            self.exempt_usd = exempted(self.exempt_log)
            return True

    def _record(self, row):
        with self.lock:
            self.log.parent.mkdir(parents=True, exist_ok=True)
            with self.log.open("a") as f:
                f.write(json.dumps(row) + "\n")

    @staticmethod
    def _reply(handler, code, kind, message, origin="refused", **extra):
        body = json.dumps({"type": "error", "error": {"type": kind, "message": message, **extra}}).encode()
        handler.send_response(code)
        handler.send_header(measure.METER_HEADER, origin)  # the meter's own reply, never a provider one
        handler.send_header("content-type", "application/json")
        handler.send_header("content-length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def forward(self, handler, method):
        peers = handler.server.peers
        if peers and not any(ipaddress.ip_address(handler.client_address[0]) in net for net in peers):
            return self._reply(handler, 403, "permission_error", "this listener serves only sandbox containers")
        auth = handler.headers.get("authorization", "")
        token = handler.headers.get("x-api-key") or (auth[7:] if auth.lower().startswith("bearer ") else "")
        if token != self.token:
            return self._reply(handler, 401, "authentication_error", "use the session token from the key file")
        body = handler.rfile.read(int(handler.headers.get("content-length") or 0))
        reserve = 0.0
        if self.hard_cap:
            try:
                reserve = reservation(json.loads(body))
            except (ValueError, TypeError, AttributeError) as error:
                return self._reply(handler, 403, "unbounded_request", str(error))
        with self.lock:
            expired = self.deadline is not None and time.time() >= self.deadline
            counted = self.spent_usd - self.exempt_usd  # failed assessment attempts do not use up the cap
            beyond = lambda cap: counted >= cap or counted + self.reserved_usd + reserve > cap  # noqa: E731
            phase, limit = self.phase, self.phase_cap_usd
            whole = expired or self.unknown or beyond(self.cap_usd) or (
                self.bound_usd is not None and self.spent_usd + self.reserved_usd + reserve > self.bound_usd)
            in_phase = not whole and phase is not None and limit is not None and beyond(limit)
            over = whole or in_phase
            self.refused += over
            if not over:
                self.reserved_usd += reserve
        tag = {"phase": phase} if phase else {}
        if over:
            kind = "deadline" if expired else "accounting" if self.unknown else "budget"
            self._record({"time": time.time(), "path": handler.path, "refused": True, "reservation_usd": reserve,
                          "refusal_kind": kind, **(tag if in_phase else {})})
            return self._reply(handler, 403, "budget_exceeded",  # SDKs retry 429; a spent cap stays spent
                               "production deadline reached" if expired else
                               "unknown API spend in this session; stop, then run `python3 -m hopt.meter reconcile "
                               f"{self.log} --unknown-at-bound` before more paid work" if self.unknown else
                               f"the {phase} phase may spend ${limit:g} of this session's API cap of ${self.cap_usd:g}; "
                               "the rest is reserved, so no further calls of this phase are forwarded" if in_phase else
                               f"this session's API cap of ${self.cap_usd:g} is spent; no further calls are forwarded",
                               refusal_kind=kind)
        released = False

        def release():
            nonlocal released
            if not released:
                self.reserved_usd -= reserve
                released = True

        try:
            try:
                model = json.loads(body).get("model") if body else None
            except ValueError:
                model = None
            headers = {k: handler.headers[k] for k in FORWARDED if handler.headers.get(k)}
            request_id = secrets.token_hex(12)
            if self.hard_cap:
                self._record({"time": time.time(), "type": "reservation", "request_id": request_id,
                              "reservation_usd": reserve, "path": handler.path, "model": model, **tag, **_owner()})
            if self.evidence_dir:
                self.evidence_dir.mkdir(parents=True, exist_ok=True)
                (self.evidence_dir / f'{request_id}.request.json').write_bytes(body)
            request = urllib.request.Request(self.upstream + handler.path, data=body or None,
                                             headers={**headers, "x-api-key": self.key}, method=method)
            try:
                response = urllib.request.urlopen(request, timeout=max(.001, min(600, self.deadline - time.time()))
                                                  if self.deadline is not None else 600)
            except urllib.error.HTTPError as error:
                response = error
            except (urllib.error.URLError, TimeoutError, OSError) as error:
                name = type(error).__name__
                if _not_sent(error):  # e.g. URLError(ConnectionRefusedError)  # no connection was made: a known zero, and a retry may connect
                    with self.lock:
                        release()
                        self.calls += 1
                    self._record({"time": time.time(), "request_id": request_id, "path": handler.path, "model": model,
                                  "cost_usd": 0.0, "unknown_cost": False, "reservation_usd": reserve,
                                  "error": name, "not_sent": type(getattr(error, "reason", error)).__name__, **tag})
                    return self._reply(handler, 502, "api_error", "provider connection failed before the request was "
                                       "sent; nothing was charged", "settled")
                with self.lock:
                    release()
                    self.unknown = self.hard_cap
                self._record({"time": time.time(), "request_id": request_id, "unknown_cost": self.hard_cap,
                              "error": name, **tag})
                return self._reply(handler, 502, "api_error", "provider connection failed; reconcile cost before retrying",
                                   "unknown")
            status = getattr(response, "status", None) or response.code
            content_type = response.headers.get("content-type", "")
            received = bytearray()
            try:
                with response:
                    while chunk := response.read(CHUNK):
                        received += chunk
            except Exception as error:
                if self.evidence_dir:
                    (self.evidence_dir / f'{request_id}.partial-response').write_bytes(received)
                with self.lock:
                    release()
                    self.unknown |= self.hard_cap
                self._record({"time": time.time(), "request_id": request_id, "unknown_cost": self.hard_cap,
                              "error": type(error).__name__, **tag})
                return self._reply(handler, 502, "api_error", "incomplete provider response; cost unknown",
                                   "unknown" if self.hard_cap else "settled")
            if self.evidence_dir:
                (self.evidence_dir / f'{request_id}.response.json').write_bytes(received)
            text = received.decode(errors="replace")
            usage, raw = usage_from(text, content_type)
            cost = price(model, usage, raw)
            relayed = response.headers.get(measure.METER_HEADER)  # set when the upstream is another meter
            # A non-2xx Anthropic error object bills nothing: settled at its (zero) usage price. A gateway page, a 2xx
            # without usage, or an upstream meter's unknown-cost reply stays unknown.
            error_response = not 200 <= status < 300 and relayed != "unknown" and _error_object(text)
            unknown = self.hard_cap and (relayed == "unknown" or not error_response and (200 <= status < 300 or status >= 500)
                                         and not all(key in raw for key in ("input_tokens", "output_tokens")))
            # An upstream error's class (measure.http_failure): "account" says no call can succeed until a person acts.
            failure = None if 200 <= status < 300 else measure.http_failure(
                status, bytes(received), relayed if relayed in ("refused", "unknown") else None)[0]
            with self.lock:
                release()
                self.spent_usd += cost
                self.calls += 1
                self.unknown |= unknown
            self._record({"time": time.time(), "request_id": request_id, "path": handler.path, "status": status, "model": model, "usage": usage,
                          "raw_usage": raw, "cost_usd": None if unknown else cost, "unknown_cost": unknown,
                          "reservation_usd": reserve, "bound_exceeded": self.hard_cap and cost > reserve,
                          **({"error_response": True} if error_response else {}), **({"failure": failure} if failure else {}),
                          **tag})
            handler.send_response(status)
            # An upstream meter's own refusal stays one: nothing reached the provider, so a client must not read it as
            # the provider refusing the account.
            handler.send_header(measure.METER_HEADER, "unknown" if unknown else "refused" if relayed == "refused" else "settled")
            for name in RELAYED:
                if response.headers.get(name):
                    handler.send_header(name, response.headers[name])
            handler.send_header("content-type", content_type or "application/json")
            handler.send_header("content-length", str(len(received)))
            handler.end_headers()
            try:
                handler.wfile.write(received)
            except (BrokenPipeError, ConnectionResetError):
                pass  # the request remains charged even when the client disconnects
        finally:
            with self.lock:
                release()


def _not_sent(error):
    """True only when the error proves the request never left this host: the connection was refused or the name
    did not resolve. A timeout, a reset or a TLS failure may follow a sent request, so it proves nothing."""
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    return isinstance(reason, (ConnectionRefusedError, socket.gaierror))


def main(argv=None):
    """python3 -m hopt.meter reconcile LEDGER [--dry-run] [--force] [--unknown-at-bound]: settle orphaned
    reservations (and, with --unknown-at-bound, unknown-cost requests) at their reservation bound."""
    import argparse
    parser = argparse.ArgumentParser(prog="python3 -m hopt.meter")
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("reconcile", help=reconcile.__doc__.splitlines()[0])
    command.add_argument("ledger", type=Path)
    command.add_argument("--dry-run", action="store_true", help="print the rows without appending them")
    command.add_argument("--force", action="store_true", help="also settle reservations of a process still alive")
    command.add_argument("--unknown-at-bound", action="store_true",
                         help="also charge each unknown-cost request at its reservation bound (estimated, conservative)")
    args = parser.parse_args(argv)
    result = reconcile(args.ledger, dry_run=args.dry_run, force=args.force, unknown_at_bound=args.unknown_at_bound)
    print(json.dumps({"dry_run": args.dry_run, **result}, indent=2))
    try:
        spent(args.ledger)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
