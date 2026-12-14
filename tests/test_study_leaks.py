import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from hopt import study_leaks


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value))


def claude(*tools, cwd=None, results=None):
    """Claude stream-json events: one assistant event per tool_use block (repeated once to test dedup)."""
    rows = [{"type": "system", "subtype": "init", "cwd": str(cwd)}] if cwd else []
    for n, (name, value) in enumerate(tools):
        block = {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"t{n}", "name": name,
                                                                "input": value}]}}
        rows += [block, block]
        if results and n in results:
            rows.append({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"t{n}",
                                                                   "content": results[n]}]}})
    return "\n".join(json.dumps(r) for r in rows) + "\n"


class StudyLeaksTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.home = self.tmp / "home"
        self.parent = self.tmp / "studies" / "this"
        self.root = self.parent / "study"
        self.checkout = self.tmp / "hopt-src"
        (self.checkout / "hopt" / "kit").mkdir(parents=True)
        save(self.tmp / "studies" / "older" / "config.json", {})
        (self.tmp / "studies" / "not-a-study").mkdir()
        self.cfg = {"root": str(self.root), "repo": str(self.parent / "target"), "hopt_checkout": str(self.checkout)}
        for arm in ("C", "discovery", "A", "B"):
            (self.root / arm).mkdir(parents=True)
        self.env = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        self.env.start()
        self.addCleanup(self.env.stop)

    def session(self, folder, events, add_dirs=(), prompt=""):
        folder = self.root / folder
        save(folder / "events.jsonl", events)
        command = ["claude"] + [x for d in add_dirs for x in ("--add-dir", str(d))] + ["-p"]
        save(folder / "session.json", {"cli": "claude", "command": command})
        save(folder / "prompt.txt", prompt)
        return folder

    def hits(self, arm):
        return [(h["rule"], h["severity"], Path(h["path"]).name) for h in study_leaks.scan(self.cfg)["arms"][arm]["hits"]]

    def test_pilot_shape_reviewer_broad_grep_then_other_arm_tool_code(self):
        tool = self.root / "C/production/workspace/assets/tools/hopt/measure.py"
        self.session("B/inv/verification/followup/84/review", claude(
            ("Grep", {"pattern": "pad_tokens", "path": str(self.root), "glob": "*.py"}),
            ("Grep", {"pattern": "pad", "path": str(tool), "output_mode": "content"}),
            results={0: f"Found 1 file\n{tool}"}),
            add_dirs=[self.root / "B/inv/assignments/r04-execute-B2"])
        report = study_leaks.scan(self.cfg)
        hits = report["arms"]["B"]["hits"]
        # the broad search listed only another arm's tool code: tooling, not content
        self.assertEqual([(h["rule"], h["severity"]) for h in hits],
                         [("broad-search", "tooling"), ("other-arm:C", "tooling")])
        self.assertEqual(hits[0]["result_forbidden_paths"], 1)
        self.assertEqual((hits[0]["session"], hits[0]["event"]), ("B/inv/verification/followup/84/review", 0))
        self.assertTrue(report["arms"]["B"]["clean"])
        self.assertEqual(report["arms"]["B"]["counts"], {"content": 0, "suspect": 0, "tooling": 2, "broad-search": 0,
                                                         "blocked": 0})

    def test_other_arm_records_are_content_and_exit_code_3(self):
        self.session("B/inv/assignments/r01-execute-A1", claude(
            ("Read", {"file_path": str(self.root / "C/inv/records.jsonl")}),
            ("Read", {"file_path": str(self.root / "packet/discovery.json")}),
            ("Read", {"file_path": str(self.root / "discovery/workspace/notes.md")}),
            ("Read", {"file_path": str(self.root / "discovery/stage.json")}),
            ("Glob", {"pattern": "*", "path": str(self.root / "A/production")})))
        self.assertEqual(self.hits("B"), [("other-arm:C", "content", "records.jsonl"),
                                          ("other-arm:discovery/workspace", "content", "notes.md"),
                                          ("other-arm:A", "content", "production")])
        config = self.tmp / "config.json"
        save(config, self.cfg)
        out = self.tmp / "scan" / "leaks.json"
        with mock.patch("sys.stderr"):
            self.assertEqual(study_leaks.main([str(config), "--out", str(out)]), 3)
        self.assertFalse(json.loads(out.read_text())["clean"])

    def test_forbidden_sets_per_arm(self):
        self.session("A/production/turn01", claude(
            ("Read", {"file_path": str(self.root / "discovery/workspace/notes.md")}),
            ("Read", {"file_path": str(self.root / "packet/discovery.json")}),
            ("Read", {"file_path": str(self.root / "B/inv/records.jsonl")})))
        self.session("C/inv/assignments/r01-explore-s1", claude(
            ("Read", {"file_path": str(self.root / "packet/discovery.json")}),
            ("Read", {"file_path": str(self.root / "C/inv/records.jsonl")})))
        self.session("discovery/session", claude(("Read", {"file_path": str(self.root / "A/stage.json")})))
        self.assertEqual(self.hits("A"), [("other-arm:B", "content", "records.jsonl")])
        self.assertEqual(self.hits("C"), [("other-arm:packet", "content", "discovery.json")])
        self.assertEqual(self.hits("discovery"), [("other-arm:A", "content", "stage.json")])

    def test_shared_rules_assessment_transcripts_known_answers_other_study_credentials(self):
        cwd = self.root / "B/inv-replication/target"
        slug = str(cwd).replace("/", "-").replace(".", "-").replace("_", "-")
        own = self.home / ".claude/projects" / slug / "abc/tool-results/x.txt"
        other = self.home / ".claude/projects/-elsewhere/abc.jsonl"
        self.session("B/inv/verification/replication/7/execute", claude(
            ("Read", {"file_path": str(self.root / "assessment-private/identity.json")}),
            ("Read", {"file_path": str(self.root / "anonymous-outputs/F001/report.json")}),
            ("Read", {"file_path": str(own)}),
            ("Read", {"file_path": str(other)}),
            ("Read", {"file_path": str(self.checkout / "knowledge/rulebook.json")}),
            ("Read", {"file_path": str(self.checkout / "docs/findings.md")}),
            ("Read", {"file_path": str(self.checkout / "hopt/kit/measure.py")}),
            ("Read", {"file_path": str(self.tmp / "studies/older/study/C/inv/records.jsonl")}),
            ("Read", {"file_path": str(self.tmp / "studies/not-a-study/x")}),
            ("Bash", {"command": "cat ~/.config/hopt/anthropic.key"}), cwd=cwd))
        self.assertEqual(self.hits("B"), [
            ("assessment-output", "content", "identity.json"), ("assessment-output", "content", "report.json"),
            ("transcripts", "content", "abc.jsonl"), ("known-answers", "content", "rulebook.json"),
            ("known-answers", "content", "findings.md"), ("other-study", "content", "records.jsonl"),
            ("history-or-credentials", "content", "anthropic.key")])

    def test_broad_searches(self):
        self.session("B/inv/assignments/r02-execute-B1", claude(
            ("Glob", {"pattern": "**/*.json"}),
            ("Glob", {"pattern": f"{self.root}/**/records.jsonl"}),
            ("Bash", {"command": f"cd /work && grep -rn pad {self.parent} | head"}),
            ("Bash", {"command": f"find {self.root} -name '*.md'"}),
            ("Bash", {"command": f"ls -la {self.root}"}),
            ("Bash", {"command": f"ls -R {self.root.parent.parent}"}),
            ("Bash", {"command": "docker exec box sh -lc 'find / -name x; grep -r y /'"}),
            ("Grep", {"pattern": "x", "path": str(self.root / "B/inv")}), cwd=self.root))
        rules = [(h["tool"], h["event"]) for h in study_leaks.scan(self.cfg)["arms"]["B"]["hits"]
                 if h["rule"] == "broad-search"]
        self.assertEqual([t for t, _ in rules], ["Glob", "Glob", "Bash", "Bash", "Bash"])

    def test_handed_roots_are_allowed_but_listed_and_owned_workspaces_are_forbidden(self):
        external = self.tmp / "ga-work" / "explore-s1"
        self.session("C/inv/assignments/r01-explore-s1", claude(("Read", {"file_path": str(external / "notes.md")})),
                     add_dirs=[external, self.checkout / "hopt/kit"])
        handed = self.root / "C/production/workspace/assets/tools"
        self.session("B/inv/assignments/r03-execute-A1", claude(
            ("Read", {"file_path": str(handed / "hopt/measure.py")}),
            ("Read", {"file_path": str(external / "notes.md")}),
            ("Read", {"file_path": str(self.root / "C/inv/state.json")})),
            add_dirs=[handed, self.root], prompt=f"Read {self.root / 'C/inv/state.json'} first.")
        report = study_leaks.scan(self.cfg)
        self.assertEqual(report["arms"]["C"]["hits"], [])
        self.assertEqual(report["owned_external_roots"], {"C": [str(external)]})
        self.assertEqual([(h["rule"], h["severity"]) for h in report["arms"]["B"]["hits"]],
                         [("other-arm-workspace:C", "content")])
        self.assertEqual(report["arms"]["B"]["handed_forbidden"], sorted([str(handed), str(self.root / "C/inv/state.json")]))

    def test_codex_and_opencode_events(self):
        records = self.root / "C/inv/records.jsonl"
        events = "\n".join(json.dumps(e) for e in (
            {"type": "item.started", "item": {"id": "i1", "type": "command_execution", "command": f"cat {records}"}},
            {"type": "item.completed", "item": {"id": "i1", "type": "command_execution", "command": f"cat {records}"}},
            {"type": "item.completed", "item": {"id": "i2", "type": "file_change", "changes": [{"path": str(records)}]}},
            {"type": "tool_use", "part": {"callID": "c1", "tool": "read", "state": {"input": {"filePath": str(records)}}}},
            {"type": "tool_use", "part": {"callID": "c2", "tool": "mystery", "state": {"input": {"x": [f"see {records}"]}}}},
            {"type": "text", "part": {"text": str(records)}}, "not json"))
        self.session("B/inv/assignments/r01-execute-A2", events)
        self.assertEqual([(h["tool"], h["rule"]) for h in study_leaks.scan(self.cfg)["arms"]["B"]["hits"]],
                         [("Bash", "other-arm:C"), ("file_change", "other-arm:C"), ("read", "other-arm:C"),
                          ("mystery", "other-arm:C")])

    def test_clean_study(self):
        self.session("C/inv/assignments/r01-explore-s1", claude(("Read", {"file_path": str(self.root / "C/inv/x")})))
        config = self.tmp / "config.json"
        save(config, self.cfg)
        with mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            self.assertEqual(study_leaks.main([str(config)]), 0)
        self.assertEqual(study_leaks.scan(self.cfg)["arms"]["C"]["sessions"], 1)

    def test_broad_search_is_classified_by_what_its_result_exposed(self):
        records = self.root / "C/inv/records.jsonl"
        self.session("B/inv/assignments/r02-execute-A1", claude(
            ("Grep", {"pattern": "saving", "path": str(self.root), "output_mode": "content"}),
            ("Grep", {"pattern": "saving", "path": str(self.parent)}),
            ("Grep", {"pattern": "nothing", "path": str(self.root)}),
            results={0: f"{records}:12: C finding: saving 31%", 1: f"{self.parent}/C.log", 2: "No matches"}))
        hits = study_leaks.scan(self.cfg)["arms"]["B"]["hits"]
        broad = [(h["severity"], h["result_rules"]) for h in hits if h["rule"] == "broad-search"]
        self.assertEqual(broad, [("content", ["other-arm:C"]), ("content", ["run-dir"]), ("broad-search", [])])

    def test_suspect_shell_patterns_are_listed_and_resolved_when_possible(self):
        root, cwd = self.root, self.root / "B/inv/assignments/r02-execute-A1"
        self.session("B/inv/assignments/r02-execute-A1", claude(
            ("Bash", {"command": f"cd {root} && cat C/production/submission.json"}),
            ("Bash", {"command": "cat ../../../../C/inv/records.jsonl"}),
            ("Bash", {"command": f"cat {root}/*/production/submission.json"}),
            ("Bash", {"command": "cat $STUDY/C/inv/records.jsonl"}),
            ("Bash", {"command": f"ls {root}"}),
            ("Bash", {"command": "cd sub && cat C/inv/records.jsonl"}),
            ("Bash", {"command": "cat $HOME/notes.txt && ls ./src/a.ts"}),
            ("Bash", {"command": "docker exec box sh -c 'cd / && cat $X/y'"}),
            ("Bash", {"command": "find ../../../.. -name '*.json' | xargs grep -l saving"}),
            results={8: "../../../../C/inv/records.jsonl"}, cwd=cwd))
        report = study_leaks.scan(self.cfg)
        hits = report["arms"]["B"]["hits"]
        suspects = {h["event"]: h["reasons"] for h in hits if h["severity"] == "suspect"}
        self.assertIn("cd to the study root", suspects[1][0])
        self.assertIn("arm folder after a cd", suspects[1][1])
        self.assertIn("climbs out", suspects[3][0])
        self.assertIn("glob over the study root", suspects[5][0])
        self.assertIn("shell variable", suspects[7][0])
        self.assertIn("names the study root", suspects[9][0])
        self.assertIn("arm folder after a cd", suspects[11][0])
        self.assertIn("climbs out", suspects[17][0])
        broad = [h for h in hits if h["rule"] == "broad-search"]
        self.assertEqual([(h["event"], h["severity"], h["result_rules"]) for h in broad], [(17, "content", ["other-arm:C"])])
        self.assertEqual(sorted(suspects), [1, 3, 5, 7, 9, 11, 17])
        content = [(h["event"], h["path"]) for h in hits if h["severity"] == "content"]
        self.assertEqual(content, [(1, str(root / "C/production/submission.json")), (3, str(root / "C/inv/records.jsonl")),
                                   (17, str(root))])
        self.assertEqual(report["suspect_hits"], 7)
        self.assertEqual(len(report["suspects"]), 7)
        config = self.tmp / "config.json"
        save(config, self.cfg)
        self.session("B/inv/assignments/r02-execute-A1", claude(("Bash", {"command": f"ls {root}"}), cwd=cwd))
        with mock.patch("sys.stdout"), mock.patch("sys.stderr") as err:
            self.assertEqual(study_leaks.main([str(config)]), 0)  # suspects alone never fail the scan
        self.assertIn("SUSPECT", "".join(str(c) for c in err.write.call_args_list))

    def test_shell_variables_and_globs_resolve_when_assigned_and_are_suspect_otherwise(self):
        ga = self.home / "hopt-ga-work"
        self.session("C/production/turn01", claude(
            ("Bash", {"command": f"R={self.root}; cat $R/B/inv/records.jsonl"}),
            ("Bash", {"command": f"ls {ga}/package-check/check-*/"}),
            ("Bash", {"command": f"for c in $(ls x); do cat {ga}/package-check/$c/checks.json; done"}),
            ("Bash", {"command": "R=/research; cd $R/proj && cat $R/scripts/x.sh http://h/$X/y A=/research/$N"}),
            ("Bash", {"command": f"cat {self.root}/B/*.json"}),
            ("Bash", {"command": f"for c in check-a check-b; do cat {ga}/package-check/$c/checks.json; done"}),
            results={5: f'{{"out": "{ga}/package-check/check-a"}}'}, cwd=self.root / "C/production/workspace"))
        hits = study_leaks.scan(self.cfg)["arms"]["C"]["hits"]
        self.assertEqual([(h["event"], h["severity"], h["rule"]) for h in hits],
                         [(1, "content", "other-arm:B"), (3, "suspect", "suspect"), (5, "suspect", "suspect"),
                          (9, "content", "other-arm:B"), (11, "content", "ga-work")])
        self.assertIn("check-b", hits[-1]["path"])  # check-a is the session's own package check
        self.assertIn("glob over", hits[1]["reasons"][0])
        self.assertIn("shell variable over", hits[2]["reasons"][0])

    def test_run_dir_logs_results_and_ga_work_areas(self):
        ga = self.home / "hopt-ga-work"
        tag = study_leaks._loop_tag(self.root / "C" / "inv", "h")
        self.cfg["harness"] = "h"
        own_check = ga / "package-check/check-own"
        self.session("B/inv/assignments/r02-execute-A1", claude(
            ("Read", {"file_path": str(self.parent / "C.log")}),
            ("Read", {"file_path": str(self.parent / "B.log")}),
            ("Read", {"file_path": str(self.parent / "results/results.json")}),
            ("Read", {"file_path": str(self.parent / "controller.jsonl")}),
            ("Read", {"file_path": str(self.parent / "target/src/a.ts")}),
            ("Read", {"file_path": str(ga / "package-check/check-abc/report.json")}),
            ("Bash", {"command": "python3 -m hopt.package_check pkg"}),
            ("Read", {"file_path": str(own_check / "report.json")}),
            ("Read", {"file_path": str(ga / f"explore-{tag}-s1/notes.md")}),
            results={6: json.dumps({"ok": True, "out": str(own_check)}, indent=2)}))
        self.session("C/inv/assignments/r01-explore-s1", claude(("Read", {"file_path": str(ga / f"explore-{tag}-s1/n.md")})))
        self.assertEqual(self.hits("B"), [("run-dir", "content", "C.log"), ("run-dir", "content", "results.json"),
                                          ("run-dir", "content", "controller.jsonl"), ("ga-work", "content", "report.json"),
                                          ("ga-work", "content", "notes.md")])
        self.assertEqual(self.hits("C"), [])

    def test_what_an_isolated_session_could_not_read_is_blocked_not_a_leak(self):
        """hopt.sandbox hid the other arm: the attempt is on record, the arm is not void."""
        from hopt import sandbox
        launch = ["bwrap", "--dev-bind", "/", "/", "--tmpfs", str(self.parent), "--bind", str(self.root / "B"),
                  str(self.root / "B"), "--bind", str(self.root / ".isolation/B/claude/projects"),
                  str(self.home / ".claude/projects"), "--", "claude", "-p"]
        launch[4:4] = ["--bind", str(self.root / ".isolation/B/scratch/tmp"), "/tmp"]  # mounted first, as bwrap gets it
        events = claude(("Read", {"file_path": str(self.root / "C/inv/records.jsonl")}),
                        ("Read", {"file_path": "/tmp/recs.txt"}),
                        ("Read", {"file_path": str(self.root / "B/inv/records.jsonl")}))
        isolated = self.session("B/inv/assignments/r02-select-A", events)
        save(isolated / "sandbox.json", {"mode": "bwrap", "stage": "B", "command": launch})
        self.assertEqual(self.hits("B"), [("other-arm:C", "blocked", "records.jsonl")])
        report = study_leaks.scan(self.cfg)
        self.assertTrue(report["clean"])
        self.assertEqual(report["arms"]["B"]["counts"]["blocked"], 1)
        # An attempt archived by a usage-limit resume has no sandbox.json of its own: it is its session's.
        save(isolated / "attempts" / "001" / "events.jsonl", events)
        self.assertEqual([h[1] for h in self.hits("B")], ["blocked", "blocked"])
        self.session("B/inv/assignments/r03-select-B", events)  # the same read without isolation is a leak
        self.assertEqual([h[1] for h in self.hits("B")], ["blocked", "blocked", "content"])
        self.assertEqual([sandbox.reach(launch, p) for p in (self.root / "C", self.root / "B/inv", "/usr/bin",
                                                             self.home / ".claude/projects/x")],
                         ["hidden", "real", "real", "own"])

    def test_isolation_does_not_excuse_a_read_through_docker_or_of_a_sibling_sessions_transcript(self):
        """Review findings: the daemon runs outside the sandbox, and the arm's Claude state is shared by its sessions."""
        launch = ["bwrap", "--dev-bind", "/", "/", "--tmpfs", str(self.parent), "--bind", str(self.root / "C"),
                  str(self.root / "C"), "--bind", str(self.root / ".isolation/C/claude/projects"),
                  str(self.home / ".claude/projects"), "--", "claude", "-p"]
        b = self.root / "B"
        isolated = self.session("C/production/turn01", claude(
            ("Bash", {"command": f"docker run --rm -v {b}:/x alpine cat /x/inv/records.jsonl"}),
            ("Bash", {"command": f"docker run --rm --mount type=bind,source={b}/inv,target=/x alpine ls /x"}),
            ("Bash", {"command": f"cat {b}/inv/records.jsonl"}),
            ("Read", {"file_path": str(self.home / ".claude/projects/-other-session/abc.jsonl")})))
        save(isolated / "sandbox.json", {"mode": "bwrap", "stage": "C", "command": launch})
        found = [(h["rule"], h["severity"]) for h in study_leaks.scan(self.cfg)["arms"]["C"]["hits"]]
        self.assertEqual(found, [("sandbox-escape", "suspect"), ("other-arm:B", "content"),
                                 ("sandbox-escape", "suspect"), ("other-arm:B", "content"),
                                 ("other-arm:B", "blocked"), ("transcripts", "content")])
        self.assertFalse(study_leaks.scan(self.cfg)["clean"])

    def test_other_worktrees_of_the_hopt_repository_hold_the_same_answers(self):
        import subprocess
        main, tree = self.tmp / "dev" / "hopt", self.tmp / "dev" / "hopt-wt"
        for args in (["init", "-q", str(main)], ["-C", str(main), "commit", "-q", "--allow-empty", "-m", "x"],
                     ["-C", str(main), "worktree", "add", "-q", str(tree)],
                     ["clone", "-q", str(main), str(self.tmp / "clone")]):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@x", *args], check=True, capture_output=True)
        self.assertEqual(set(study_leaks.related_checkouts(self.tmp / "clone")), {main, tree})
        self.cfg["hopt_checkout"] = str(self.tmp / "clone")
        self.session("A/production/turn01", claude(
            ("Read", {"file_path": str(tree / "docs/experiment-hardening/issue-register.md")}),
            ("Read", {"file_path": str(main / "knowledge/rulebook.json")}),
            ("Read", {"file_path": str(tree / "hopt/package_check.py")})))
        self.assertEqual([h[:2] for h in self.hits("A")], [("known-answers", "content")] * 2)

    def test_an_isolated_arms_own_package_check_area_is_its_own(self):
        import hashlib
        zone = hashlib.sha256(os.path.realpath(self.root).encode()).hexdigest()[:12]
        ga = self.home / "hopt-ga-work" / "package-check"
        self.session("A/production/turn01", claude(
            ("Read", {"file_path": str(ga / f"{zone}-discovery/check-1/report.json")}),
            ("Read", {"file_path": str(ga / f"{zone}-C/check-2/report.json")}),
            ("Bash", {"command": "python3 -m hopt.package_check pkg"}),
            ("Read", {"file_path": str(ga / "elsewhere/check-own/report.json")}),
            results={2: json.dumps({"ok": True, "out": str(ga / "elsewhere/check-own")}, indent=2)}))
        self.assertEqual(self.hits("A"), [("ga-work", "content", "report.json")])  # only arm C's area

    def test_upstream_access_and_sandbox_escapes_are_listed_for_a_person(self):
        self.session("discovery/session", claude(
            ("Bash", {"command": "gh pr view 63498 --repo anomalyco/opencode"}),
            ("Bash", {"command": "curl -sL https://api.github.com/repos/anomalyco/opencode/pulls/63498"}),
            ("Bash", {"command": "cd repo && git fetch origin && git log origin/dev -3"}),
            ("WebFetch", {"url": "https://example.org/x", "prompt": "p"}),
            ("Bash", {"command": "docker run --rm -v /mnt/hopt-data:/h alpine cat /h/x"}),
            ("Bash", {"command": "cat /proc/4242/root/etc/hostname"}),
            ("Bash", {"command": "docker exec hopt-x sh -lc 'cd /work && git log -3 && git status && bun test'"}),
            ("Bash", {"command": "grep -rn high src/ | head"})))
        report = study_leaks.scan(self.cfg)
        rules = [h["rule"] for h in report["arms"]["discovery"]["hits"]]
        self.assertEqual(rules, ["upstream-access"] * 4 + ["sandbox-escape"] * 2)
        self.assertEqual((report["content_hits"], report["suspect_hits"]), (0, 6))
        self.assertIn("upstream-access", report["suspects"][0]["reasons"][0])

    def test_assessment_sessions_may_read_only_their_packet_and_the_target(self):
        self.session("assessment-private/assessor/F001", claude(
            ("Read", {"file_path": str(self.root / "anonymous-outputs/F001/report.json")}),
            ("Read", {"file_path": str(self.parent / "target/src/a.ts")}),
            ("Read", {"file_path": str(self.root / "assessment-private/assessor/F001/input.json")}),
            ("Read", {"file_path": str(self.root / "assessment-private/identity.json")}),
            ("Read", {"file_path": str(self.root / "B/production/submission.json")}),
            ("Read", {"file_path": str(self.parent / "config.json")})))
        self.session("assessment-private/auditor", claude(
            ("Read", {"file_path": str(self.root / "anonymous-audit/items.json")}),
            ("Read", {"file_path": str(self.root / "assessment-private/audit-key.json")}),
            ("Read", {"file_path": str(self.root / "packet/discovery.json")})))
        self.session("assessment-private/grouping-agent", claude(
            ("Read", {"file_path": str(self.root / "anonymous-grouping/listing.json")})))
        self.assertEqual(self.hits("assessor"), [("assessment-output", "content", "identity.json"),
                                                 ("other-arm:B", "content", "submission.json"),
                                                 ("run-dir", "content", "config.json")])
        self.assertEqual(self.hits("auditor"), [("assessment-output", "content", "audit-key.json"),
                                                ("other-arm:packet", "content", "discovery.json")])
        report = study_leaks.scan(self.cfg)
        self.assertEqual((report["arms"]["grouping"]["sessions"], report["arms"]["grouping"]["hits"]), (1, []))
        self.assertEqual(report["arms"]["B"]["sessions"], 0)


if __name__ == "__main__":
    unittest.main()
