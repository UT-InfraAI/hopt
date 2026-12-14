import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hopt import measure, pairs
from hopt.repro import pair_diff

WIRE = "anthropic-messages"


def first_text(b):
    """The first user text of a request; the padding calibration requests carry a plain string."""
    content = b["messages"][0]["content"]
    return content if isinstance(content, str) else content[0].get("text")


def body(first_text, thinking=None, tail=None):
    b = {"model": "claude-haiku-4-5", "max_tokens": 100, "system": [{"type": "text", "text": "sys"}],
         "tools": [{"name": "read", "description": "d", "input_schema": {"type": "object"}}],
         "messages": [{"role": "user", "content": [{"type": "text", "text": first_text}]}, *(tail or [])]}
    if thinking:
        b["thinking"] = thinking
    return b


class PairDiffTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def write(self, name, value):
        (self.dir / name).write_text(json.dumps(value))

    def test_only_the_requests_the_patch_touches_differ_and_each_difference_has_its_path(self):
        on = {"type": "enabled", "budget_tokens": 32000}
        self.write("bug-1.json", body("git: M a.ts", on))
        self.write("fixed-1.json", body("git: M b.ts", on))  # contamination inside messages[0]
        self.write("bug-2.json", body("hi", None))
        self.write("fixed-2.json", body("hi", on))  # the intended change: a parameter
        self.write("bug-3.json", body("same", on))
        self.write("fixed-3.json", body("same", on))
        report = pair_diff(self.dir, WIRE)
        self.assertTrue(report["comparable"])
        self.assertEqual([r["request"] for r in report["differing"]], [1, 2])
        first, second = report["differing"]
        self.assertEqual(first["params"], [])
        self.assertTrue(first["blocks"][0]["where"].startswith("messages[0]"))
        self.assertIn("a.ts", first["blocks"][0]["before"])
        self.assertEqual(second["params"], ["thinking"])
        self.assertEqual(second["blocks"], [])
        self.assertEqual(report["identical"], 1)

    def test_a_count_mismatch_is_not_comparable(self):
        self.write("bug-1.json", body("a"))
        self.write("fixed-1.json", body("a"))
        self.write("fixed-2.json", body("b"))
        report = pair_diff(self.dir, WIRE)
        self.assertFalse(report["comparable"])
        self.assertEqual(report["counts"], {"bug": 1, "fixed": 2})

    def test_extra_or_moved_blocks_count_as_differences(self):
        self.write("bug-1.json", body("a", tail=[{"role": "assistant", "content": "x"}]))
        self.write("fixed-1.json", body("a"))
        [row] = pair_diff(self.dir, WIRE)["differing"]
        self.assertNotEqual(row["block_counts"]["bug"], row["block_counts"]["fixed"])


class MeasureBreakdownTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.sent = []

    def post(self, url, body, key, betas=()):
        self.sent.append((body, tuple(betas)))
        return {"content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": 10, "output_tokens": 1, "cache_read_input_tokens": 0,
                          "cache_creation_input_tokens": 0}}

    def write(self, name, value):
        (self.dir / name).write_text(json.dumps(value))

    def test_rows_are_returned_and_a_request_with_its_own_headers_uses_its_own_betas(self):
        for arm in ("bug", "fixed"):
            self.write(f"{arm}-1.json", body("a"))
            self.write(f"{arm}-2.json", body("b"))
        self.write("betas.json", {"betas": ["folder-beta"]})
        self.write("bug-2.headers.json", {"content-type": "application/json"})  # sent without any beta
        result = measure.measure_pair(self.dir, "k", self.post)
        self.assertEqual(len(result["rows"]["bug"]), 2)
        self.assertEqual(len(result["rows"]["fixed"]), 2)
        replayed = [betas for b, betas in self.sent if first_text(b) in ("a", "b")]
        self.assertEqual(replayed, [("folder-beta",), (), ("folder-beta",), ("folder-beta",)])
        self.assertIsNone(result["bound"])

    def test_dropped_thinking_in_the_bug_arm_makes_the_saving_a_lower_bound(self):
        on = {"type": "enabled", "budget_tokens": 32000}
        orphan = [{"role": "assistant", "content": [{"type": "thinking", "thinking": "", "signature": "s"},
                                                    {"type": "text", "text": "x"}]},
                  {"role": "user", "content": "next"}]
        self.write("bug-1.json", body("a", on, tail=orphan))
        self.write("fixed-1.json", body("a", on))
        self.assertEqual(measure.measure_pair(self.dir, "k", self.post)["bound"], "lower")
        self.write("bug-1.json", body("a", on))
        self.write("fixed-1.json", body("a", on, tail=orphan))
        self.assertEqual(measure.measure_pair(self.dir, "k", self.post)["bound"], "upper")


class PairsCommandTests(unittest.TestCase):
    def test_persisted_report_keeps_per_request_rows_and_their_replay_conventions(self):
        d = Path(tempfile.mkdtemp())
        for arm in ("bug", "fixed"):
            for n in (2, 10):
                (d / f"{arm}-{n}.json").write_text(json.dumps(body("a")))
        rows = {arm: [{"input": n, "write": 0, "read": 0, "output": 1} for n in (10, 20)]
                for arm in ("bug", "fixed")}
        measured = {"rows": rows, "pad_tokens": 128, "cost_usd": .12, "model": "claude-haiku-4-5",
                    "thinking": None, "bound": None}
        with patch("hopt.pairs.measure.measure_pair", return_value=measured):
            pairs.check(d, key="offline-test")
        saved = json.loads((d / "pairs-report.json").read_text())
        self.assertEqual(saved["measurement"], measured)
        self.assertEqual(saved["basis"]["row_requests"],
                         {arm: [f"{arm}-2.json", f"{arm}-10.json"] for arm in ("bug", "fixed")})
        self.assertIn("zero-based", saved["basis"]["row_indexing"])
        self.assertIn("pad_tokens", saved["basis"]["padding_convention"])
        self.assertIn("do not establish cold-cache", saved["basis"]["cold_cache_control"])

    def test_report_has_isolation_savings_by_label_and_basis(self):
        d = Path(tempfile.mkdtemp())
        for arm in ("bug", "fixed"):
            (d / f"{arm}-1.json").write_text(json.dumps(body("main")))
        (d / "bug-2.json").write_text(json.dumps(body("fork")))
        (d / "fixed-2.json").write_text(json.dumps(body("fork", {"type": "enabled", "budget_tokens": 32000})))
        (d / "labels.json").write_text(json.dumps({"bug": ["main", "fork"], "fixed": ["main", "fork"]}))

        def post(url, b, key, betas=()):
            forked = first_text(b) == "fork"
            read, write = (0, 100) if forked and not b.get("thinking") else (100, 0)
            return {"content": [], "usage": {"input_tokens": 5, "output_tokens": 1,
                                              "cache_read_input_tokens": read, "cache_creation_input_tokens": write}}
        report = pairs.check(d, key="k", post=post)
        self.assertEqual([r["request"] for r in report["isolation"]["differing"]], [2])
        self.assertEqual(report["isolation"]["differing"][0]["params"], ["thinking"])
        self.assertEqual(report["by_label"]["main"]["saving_pct"], 0.0)
        self.assertGreater(report["by_label"]["fork"]["saving_pct"], 50)
        self.assertEqual(report["basis"]["requests"], 2)
        self.assertTrue((d / "pairs-report.json").exists())

    def test_without_a_key_only_isolation_is_checked(self):
        d = Path(tempfile.mkdtemp())
        for arm in ("bug", "fixed"):
            (d / f"{arm}-1.json").write_text(json.dumps(body("a")))
        report = pairs.check(d)
        self.assertEqual(report["isolation"]["differing"], [])
        self.assertNotIn("measurement", report)


class PackTests(unittest.TestCase):
    def test_mock_captures_become_a_pair_folder_with_headers_and_labels(self):
        root = Path(tempfile.mkdtemp())
        for arm in ("bug", "fix"):
            cap = root / arm
            cap.mkdir()
            for i, kind in enumerate(["main-T1-0", "suggestion"], 1):
                (cap / f"req-{i:03d}.json").write_text(json.dumps(body(f"{arm}{i}")))
                (cap / f"req-{i:03d}.headers.json").write_text(json.dumps({"anthropic-beta": "b1"}))
            (cap / "kinds.tsv").write_text("001\tmain-T1-0\t-\t1\n002\tsuggestion\t-\t3\n")
        out = root / "pair"
        pairs.pack(root / "bug", root / "fix", out)
        self.assertEqual(sorted(p.name for p in out.iterdir()),
                         ["bug-1.headers.json", "bug-1.json", "bug-2.headers.json", "bug-2.json",
                          "fixed-1.headers.json", "fixed-1.json", "fixed-2.headers.json", "fixed-2.json", "labels.json"])
        self.assertEqual(json.loads((out / "labels.json").read_text()),
                         {"bug": ["main", "suggestion"], "fixed": ["main", "suggestion"]})
        self.assertEqual(first_text(json.loads((out / "fixed-2.json").read_text())), "fix2")


if __name__ == "__main__":
    unittest.main()
