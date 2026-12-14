import json
import unittest
from unittest import mock

from tests.helpers import BINARIES, RULEBOOK, FakeCLITestCase, init_git_repo, make_finding, make_result
from hopt.probe import WORK, check_capture, numbered, run_probe


def body(system, *texts):
    return {"system": system, "messages": [{"role": "user", "content": [{"type": "text", "text": t}]} for t in texts]}


class ProbeTests(FakeCLITestCase):
    def test_captured_requests_are_checked_mechanically_then_attributed(self):
        repo = init_git_repo(self.tmp / "repo")
        out = self.tmp / "out"
        (out / "scout").mkdir(parents=True)
        (out / "scout" / "inventory.json").write_text(json.dumps({"sources": [{"id": "S17", "what": "summary"}]}))
        # What the driver session leaves behind: two captured requests whose first user message changed.
        scenario = repo / WORK / "compaction"
        scenario.mkdir(parents=True)
        (scenario / "req-1.json").write_text(json.dumps(body("sys", "Summary: old\nhi")))
        (scenario / "req-2.json").write_text(json.dumps(body("sys", "hi", "next")))
        (scenario / "driver.py").write_text("print('drive')\n")
        (repo / WORK / "venv" / "lib").mkdir(parents=True)
        (repo / WORK / "venv" / "lib" / "dep.py").write_text("x = 1\n")
        driver_report = {"wire_format": "anthropic-messages", "real_builder": "context.py:build_messages",
                         "driver_files": [f"{WORK}/compaction/driver.py"], "notes": "",
                         "scenarios": [{"id": "compaction", "state": "after auto-compaction",
                                        "inventory_rows": ["S17"], "how": "lowered TTL", "requests": 2}]}
        self.set_script(mode="claude", results=[driver_report, make_result(make_finding())])
        with mock.patch("hopt.probe.containers.start", return_value="hopt-x"), \
                mock.patch("hopt.probe.containers.stop"):
            candidates = run_probe(out, repo, "x", "Python", RULEBOOK, BINARIES)
        signals = json.loads((out / "probe" / "signals.json").read_text())
        [found] = signals["compaction"]["breaks"]
        self.assertEqual(found["where"], "messages[0].content[0] (user)")
        driver_call, attribution_call = self.calls()
        self.assertIn("docker exec hopt-x", driver_call["prompt"])
        self.assertIn("S17", driver_call["prompt"])
        self.assertIn("Summary: old", attribution_call["prompt"])
        self.assertEqual([c["mode"] for c in candidates], ["probe"])
        self.assertTrue((out / "probe" / "capture" / "compaction" / "req-2.json").exists())
        self.assertTrue((out / "probe" / "capture" / "compaction" / "driver.py").exists())
        self.assertFalse((out / "probe" / "capture" / "venv").exists())
        self.assertFalse((repo / WORK).exists())


class CaptureFolderTests(unittest.TestCase):
    """An agent-written scenario folder may hold side files next to req-N.json; they are not requests."""

    def test_side_files_are_neither_requests_nor_a_crash(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            scenario = Path(tmp) / "capture" / "compaction"
            scenario.mkdir(parents=True)
            for i in (1, 2, 10):
                (scenario / f"req-{i}.json").write_text(json.dumps(body("s", *["q"] * i)))
            (scenario / "helper-1.json").write_text(json.dumps(body("h", "t")))
            for name in ("req-1.headers", "req-meta", "helper-1.headers"):
                (scenario / f"{name}.json").write_text("{}")
            self.assertEqual([p.name for p in numbered(scenario, "req")], ["req-1.json", "req-2.json", "req-10.json"])
            self.assertEqual([p.name for p in numbered(scenario, "helper")], ["helper-1.json"])
            self.assertIn("compaction", check_capture(Path(tmp) / "capture", "anthropic-messages"))


if __name__ == "__main__":
    unittest.main()
