import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import unittest.mock

FAKE = str(Path(__file__).resolve().parent / "fake_cli.py")
BINARIES = {"claude": FAKE, "codex": FAKE, "opencode": FAKE}


class FakeCLITestCase(unittest.TestCase):
    """Temp dir plus FAKE_CLI_SCRIPT/FAKE_CLI_LOG environment."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        self.script = self.tmp / "script.json"
        self.log = self.tmp / "calls.jsonl"
        old = {k: os.environ.get(k) for k in ("FAKE_CLI_SCRIPT", "FAKE_CLI_LOG")}
        os.environ["FAKE_CLI_SCRIPT"] = str(self.script)
        os.environ["FAKE_CLI_LOG"] = str(self.log)
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
                                 for k, v in old.items()])
        # Prompts name the meter's container URL; answer as Docker Desktop would rather than asking a real daemon.
        endpoint = unittest.mock.patch("hopt.containers.host_endpoint",
                                       return_value=("127.0.0.1", "host.docker.internal", None))
        endpoint.start()
        self.addCleanup(endpoint.stop)
        user = unittest.mock.patch("hopt.containers.user_args", return_value=[])
        user.start()
        self.addCleanup(user.stop)

    def set_script(self, **script):
        self.script.write_text(json.dumps(script))
        self.script.with_suffix(".count").unlink(missing_ok=True)

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]


def make_finding(title="Check clock placement", path="agent.py", start=2, end=2,
                 quote="request = system + clock()", rule_ids=("RULE-001",), kind="opportunity"):
    return {"title": title, "rule_ids": list(rule_ids), "kind": kind, "confidence": "medium",
            "basis": "rule" if rule_ids else "new", "impact_type": "efficiency",
            "unknowns": ["Provider hit behavior"], "falsification": ["Wire requests already match"],
            "evidence": [{"path": path, "start_line": start, "end_line": end, "quote": quote}],
            "mechanism": "A clock changes request content.",
            "proposal": "Move the clock later.", "preconditions": ["Stable body follows."],
            "validation": ["Compare consecutive requests."], "expected_effect": "Unknown until measured."}


def make_result(*findings):
    return {"summary": "s", "findings": list(findings), "already_good": [], "limitations": [],
            "next_experiment": "n"}


def write_agent_repo(root):
    """Two-line source file matching make_finding()'s default citation."""
    (root / "agent.py").write_text('system = "stable"\nrequest = system + clock()\n')
    return root


class FakeGh:
    """gh replacement: maps an argument tuple to stdout text or an exception instance."""

    def __init__(self, responses):
        self.responses = {tuple(k): v for k, v in responses.items()}
        self.calls = []

    def __call__(self, args):
        self.calls.append(tuple(args))
        value = self.responses.get(tuple(args))
        if value is None:
            raise __import__("subprocess").CalledProcessError(1, ["gh", *args], stderr="not found")
        if isinstance(value, Exception):
            raise value
        return value if isinstance(value, str) else json.dumps(value)


def pull_responses(repo="o/r", number=7, merged=True, merge_sha="m1", parent="p1",
                   files=(("src/a.py", 3, 1), ("tests/test_a.py", 5, 0)), diff="diff --git a/x b/x\n+1\n"):
    base = f"repos/{repo}/pulls/{number}"
    return {
        ("api", base): {"merged": merged, "merge_commit_sha": merge_sha if merged else None},
        ("api", "--paginate", f"{base}/files"): [
            {"filename": f, "additions": a, "deletions": d} for f, a, d in files],
        ("api", "-H", "Accept: application/vnd.github.diff", base): diff,
        ("api", f"repos/{repo}/commits/{merge_sha}"): {"parents": [{"sha": parent}]},
    }


def init_git_repo(root):
    """write_agent_repo + one commit, for detection and sweep tests."""
    import subprocess
    root.mkdir(parents=True, exist_ok=True)
    write_agent_repo(root)
    for args in (["init", "-q"], ["add", "."],
                 ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"]):
        subprocess.run(["git", "-C", str(root), *args], check=True)
    return root


RULEBOOK = {"rules": [{"id": "RULE-001", "name": "Volatile prefix"}]}
