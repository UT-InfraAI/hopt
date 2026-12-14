"""End-to-end rehearsal of python3 -m hopt.study on a toy harness, with no model or API spend.

The CLIs are tests/rehearsal/fake_agent.py (first on PATH as claude and codex) and the Anthropic API is a local fake
that returns fixed usage. Docker is real, and so is the arm isolation (hopt.sandbox, bubblewrap): every fake agent
runs in the mount namespace a real one would get. Run from the repository root:
  python3 -m tests.rehearsal.run [WORKDIR] [--no-isolation]
It prints each stage's outcome and exits non-zero at the first stage that fails. --no-isolation runs the stages
without bubblewrap, to tell an isolation problem from any other."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

from tests.helpers import init_git_repo

HERE = Path(__file__).resolve().parent
STAGES = ("C", "discovery", "A", "B", "assess", "audit")


class FakeAnthropic(BaseHTTPRequestHandler):
    calls = 0

    seen = set()

    def do_POST(self):
        """A prefix cache in miniature: a system prompt seen before (same model) is read, a new one is written."""
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        FakeAnthropic.calls += 1
        prefix = (body.get("model"), json.dumps(body.get("system"), sort_keys=True), json.dumps(body.get("tools")))
        hit = prefix in FakeAnthropic.seen
        FakeAnthropic.seen.add(prefix)
        size = len(json.dumps(body)) // 4
        reply = json.dumps({"id": f"msg_{FakeAnthropic.calls}", "type": "message", "role": "assistant",
                            "model": body.get("model"), "content": [{"type": "text", "text": "ok"}],
                            "stop_reason": "end_turn",
                            "usage": {"input_tokens": 20, "cache_creation_input_tokens": 0 if hit else size,
                                      "cache_read_input_tokens": size if hit else 0, "output_tokens": 1}}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *args):
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workdir", nargs="?", type=Path)
    parser.add_argument("--agent", choices=("claude", "opencode"), default="claude")
    parser.add_argument("--no-isolation", action="store_true", help="run the agents without bubblewrap")
    args = parser.parse_args(argv)
    work = (args.workdir or Path.home() / "hopt-ga-work" / f"rehearsal-{int(time.time())}").resolve()
    work.mkdir(parents=True, exist_ok=True)
    repo = init_git_repo(work / "toy")
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeAnthropic)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    bin_dir = work / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name in ("claude", "codex", "opencode"):
        link = bin_dir / name
        link.unlink(missing_ok=True)
        link.symlink_to(HERE / "fake_agent.py")
    (HERE / "fake_agent.py").chmod(0o755)
    config = work / "config.json"
    log = work / "agent-log" / "agents.jsonl"
    log.parent.mkdir(exist_ok=True)
    # The fake CLIs and their call log sit in the run dir, which the isolation hides: keep exactly those visible.
    isolated = not args.no_isolation and args.agent == "claude"  # isolation does not support the OpenCode CLI
    isolation = {"mode": "bwrap", "expose": [str(bin_dir), str(log.parent)]} if isolated else {"mode": "none"}
    config.write_text(json.dumps({"root": str(work / "study"), "harness": "rehearsal__toy", "repo": str(repo),
                                  "isolation": isolation,
                                  "language": "Python", "goal": "Reduce repeated-input cost in the toy harness.",
                                  "seeds": [], "api_upstream": f"http://127.0.0.1:{server.server_address[1]}",
                                  # The study freezes its version: pin the toy commit; a rehearsal may run on a work tree.
                                  "commit": subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                                                           capture_output=True, text=True).stdout.strip(),
                                  "allow_dirty_hopt": True,
                                  "hopt_base_commit": subprocess.run(["git", "rev-parse", "HEAD"], check=True, cwd=HERE,
                                                                     capture_output=True, text=True).stdout.strip(),
                                  **({"agent": {"cli": "opencode"}} if args.agent == "opencode" else {})}))
    key = work / "key"
    key.write_text("sk-rehearsal\n")
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "REHEARSAL_LOG": str(log),
           "ANTHROPIC_API_KEY": "sk-must-not-reach-claude", "PYTHONPATH": str(Path.cwd())}
    for stage in STAGES:
        command = [sys.executable, "-m", "hopt.study", stage, str(config)] + ([] if stage == "audit" else
                                                                             ["--key-file", str(key)])
        started = time.monotonic()
        done = subprocess.run(command, env=env, capture_output=True, text=True, timeout=1800)
        print(f"== {stage}: exit {done.returncode} in {time.monotonic() - started:.0f}s")
        if done.returncode:
            print(done.stdout[-3000:], done.stderr[-6000:], sep="\n")
            return 1
        state = work / "study" / stage / "stage.json"
        if state.exists():
            value = json.loads(state.read_text())
            print("   spent", value["spent"], "cap_bound", value["cap_bound"], "stop", value["stop"][:200])
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    print(f"== agent calls: {len(calls)} ({sum(c['cli'] == 'claude' for c in calls)} claude), "
          f"API key seen by claude: {any(c['api_key'] for c in calls if c['cli'] == 'claude')}, "
          f"fake API calls: {FakeAnthropic.calls}")
    for family in ("A", "B", "C"):
        submission = json.loads((work / "study" / family / "production" / "submission.json").read_text())
        print(f"   {family}: {len(submission['items'])} items, outcomes "
              f"{sorted({i['outcome'] for i in submission['items']})}")
    claims = json.loads((work / "study" / "assessment-private" / "claim-accuracy.json").read_text())
    print("== claim accuracy:", [(c["family"], c["claimed_saving_pct"], c["measured_saving_pct"]) for c in claims])
    api_calls, agent_log = FakeAnthropic.calls, log.read_bytes()
    resumed = subprocess.run([sys.executable, "-m", "hopt.study", "assess", str(config), "--key-file", str(key)],
                             env=env, capture_output=True, text=True, timeout=1800)
    if resumed.returncode:
        print(resumed.stdout[-3000:], resumed.stderr[-6000:], sep="\n")
        return 1
    unchanged_claims = json.loads((work / "study" / "assessment-private" / "claim-accuracy.json").read_text()) == claims
    server.shutdown()
    # The paths a real run depends on, each exercised at least once.
    records = "".join((work / "study" / f / "inv" / "records.jsonl").read_text() for f in ("B", "C"))
    checks = {"verified": "VERIFY verified" in records, "replicated": "REPLICATION replicated" in records,
              "both generations measured": any(c["measured_saving_pct"] is not None for c in claims),
              "a claim compared": any(c["gap_points"] is not None for c in claims),
              "claude never saw an API key": not any(c["api_key"] for c in calls if c["cli"] == "claude"),
              "A resumed the discovery session": (any("--resume" in c["argv"] for c in calls) if args.agent == "claude"
                else sum("--session" in c["argv"] and c["argv"][c["argv"].index("--session") + 1] ==
                         "ses_fixture" for c in calls) == 1),
              "assessment resume spent nothing and kept results": FakeAnthropic.calls == api_calls
              and log.read_bytes() == agent_log and unchanged_claims}
    if isolated:
        sessions = list((work / "study").rglob("session.json"))
        checks["every agent session ran isolated"] = bool(sessions) and all(
            (path.parent / "sandbox.json").exists() or not (path.parent / "events.jsonl").exists() for path in sessions)
        checks["claude state stayed inside the study"] = (work / "study" / ".isolation" / "C" / "claude").is_dir()
    print("== checks:", checks)
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
