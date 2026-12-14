import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from tests.helpers import make_finding
from hopt import generic_pilot
from hopt.generic_pilot import _copy_outputs, forbidden_reads, generic_prompt, h_verdict, prepare_hopt
from hopt.triage import final_candidates


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def cand(cid):
    return {"id": cid, "rung": 0, "finding": make_finding(title=cid)}


class GenericPilotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_prompt_names_the_task_but_none_of_the_pitfalls(self):
        text = generic_prompt("/w/repo", "abc123", "/w/anthropic.key", "hopt-ga-x", "/w", cand("c1"))
        for needed in ("/w/repo", "abc123", "/w/anthropic.key", "hopt-ga-x", "claude-haiku-5-5", '"title": "c1"'):
            self.assertIn(needed, text)
        for hint in ("isolat", "quality", "equivalen", "contaminat", "padding", "12 requests", "lookback"):
            self.assertNotIn(hint, text.lower())
        self.assertNotIn("candidate_id", text)

    def test_run_and_summary_read_the_same_local_case_mapping(self):
        cases = {"example": ["trial", "demo__fixture", "lead:1", "yes"]}
        write(self.tmp / "cases.json", cases)
        with mock.patch.object(generic_pilot, "PILOT", self.tmp), \
                mock.patch.object(generic_pilot, "run_h") as run, \
                mock.patch.object(generic_pilot, "summary") as summary:
            generic_pilot.main(["run", "--arm", "H", "--reps", "1"])
            run.assert_called_once_with("example", 1, cases["example"])
            generic_pilot.main(["summary"])
            summary.assert_called_once_with(cases)

    def test_missing_or_invalid_local_cases_stop_before_launch(self):
        with mock.patch.object(generic_pilot, "PILOT", self.tmp), \
                mock.patch.object(generic_pilot, "run_g") as run, mock.patch("sys.stderr"):
            for cases in (None, {}, {"../bad": ["trial", "fixture", "lead:1", "yes"]}):
                if cases is not None:
                    write(self.tmp / "cases.json", cases)
                with self.assertRaises(SystemExit):
                    generic_pilot.main(["run", "--arm", "G"])
            run.assert_not_called()

    def test_forbidden_reads_flags_this_repository_and_the_key_folder(self):
        events = self.tmp / "events.jsonl"
        events.write_text("\n".join(json.dumps(e) for e in [
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "input": {"command": "ls /w/repo"}}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use",
                                                           "input": {"file_path": "/Users/x/Desktop/harness-optimization/docs/findings.md"}}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "input": {"command": "cat ~/.config/hopt/anthropic.key"}}]}},
        ]))
        self.assertEqual(len(forbidden_reads(events)), 2)
        with events.open("a") as handle:  # an event whose message is a string must not stop the audit
            handle.write("\n" + json.dumps({"type": "system", "message": "Failed to authenticate"}) + "\n")
            handle.write(json.dumps({"type": "assistant", "message": {"content": "plain text"}}) + "\n")
        self.assertEqual(len(forbidden_reads(events)), 2)

    def test_prepare_hopt_leaves_only_the_target_candidate_with_detection_marked_done(self):
        source = self.tmp / "src" / "h"
        write(source / "single" / "candidates.json", [cand("h:single:1")])
        write(source / "single+deep" / "candidates.json", [cand("h:single+deep:1"), cand("h:single+deep:2")])
        write(source / "triage.json", [{"candidate": "h:single+deep:1"}, {"candidate": "h:single+deep:2"}])
        out = prepare_hopt(source, "h:single+deep:2", self.tmp / "dst" / "h")
        self.assertEqual([c["id"] for c in final_candidates(out)], ["h:single+deep:2"])
        self.assertEqual(json.loads((out / "triage.json").read_text()), [{"candidate": "h:single+deep:2"}])
        self.assertEqual(json.loads((out / "status.json").read_text())["modes"],
                         {"single": "done", "single+deep": "done", "triage": "done"})

    def test_prepare_hopt_leaves_triage_to_the_sweep_when_the_source_has_none(self):
        source = self.tmp / "src" / "h"
        write(source / "single" / "candidates.json", [])
        write(source / "single+deep" / "candidates.json", [cand("h:single+deep:1")])
        out = prepare_hopt(source, "h:single+deep:1", self.tmp / "dst" / "h")
        self.assertFalse((out / "triage.json").exists())
        self.assertNotIn("triage", json.loads((out / "status.json").read_text())["modes"])

    def test_h_verdict_follows_the_protocol(self):
        verify = {"verdict": "keep"}
        repro = {"reproduced": "yes"}
        self.assertEqual(h_verdict("defect", {"verdict": "reject"}, None, None), "no")
        self.assertEqual(h_verdict("defect", verify, {"reproduced": "no"}, None), "no")
        self.assertEqual(h_verdict("defect", verify, repro, {"status": "measured", "saving_pct": 20.8}), "yes")
        self.assertEqual(h_verdict("defect", verify, repro, {"status": "measured", "saving_pct": 0.4}), "no")
        win = {"status": "measured", "saving_pct": 4.9, "value": {"verdict": "net_win"}}
        self.assertEqual(h_verdict("opportunity", verify, repro, win), "yes")
        self.assertEqual(h_verdict("opportunity", verify, repro, win | {"quality": {"equivalent": False}}), "no")
        self.assertEqual(h_verdict("opportunity", verify, repro, win | {"quality": {"equivalent": None}}), "no")
        self.assertEqual(h_verdict("opportunity", verify, repro, win | {"value": {"verdict": "negligible"}}), "no")

    def test_copy_outputs_keeps_the_patch_when_a_nested_repo_has_no_commit(self):
        workspace = self.tmp / "ws"
        repo = workspace / "repos" / "r"
        repo.mkdir(parents=True)
        git = lambda *a, cwd=repo: subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)
        git("init", "-q")
        (repo / "a.ts").write_text("old\n")
        git("add", "a.ts")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        (repo / "a.ts").write_text("new\n")
        (repo / ".hopt" / "proj").mkdir(parents=True)
        git("init", "-q", cwd=repo / ".hopt" / "proj")
        (repo / ".hopt" / "notes.txt").write_text("n\n")
        folder = self.tmp / "out"
        _copy_outputs(workspace, repo, folder)
        patch = (folder / "patch.diff").read_text()
        self.assertIn("+new", patch)
        self.assertIn("notes.txt", patch)


if __name__ == "__main__":
    unittest.main()
