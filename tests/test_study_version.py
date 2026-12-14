import hashlib
import json
import os
from pathlib import Path
import subprocess
import threading
from unittest.mock import patch

from hopt import measure, study, study_version
from tests.helpers import FakeCLITestCase, init_git_repo

VERSIONS = {"claude": "2.1.330 (Claude Code)", "codex": "codex-cli 0.171.0"}


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


def commit(repo, message="change"):
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", message)


class StudyVersionTests(FakeCLITestCase):
    """A fake HOpt checkout and target, with the CLI and Docker probes answered here."""

    def setUp(self):
        super().setUp()
        self.versions = dict(VERSIONS)
        self.images = {"hopt-node:2": "sha256:aaa"}
        self.checkout = self.tmp / "hopt-checkout"
        for rel, text in (("hopt/x.py", "x = 1\n"), ("knowledge/rulebook.json", "{}\n"), ("harnesses.json", "[]\n"),
                          ("docs/findings.md", "# findings\n"), ("evidence/ledger.json", "{}\n"), ("tests/t.py", "\n"),
                          (".gitignore", "__pycache__/\n*.swp\n")):
            (self.checkout / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.checkout / rel).write_text(text)
        init_git_repo(self.checkout)
        self.target = init_git_repo(self.tmp / "target")
        self.root = self.tmp / "study"
        self.cfg = {"root": str(self.root), "harness": "h", "repo": str(self.target), "language": "TypeScript",
                    "goal": "g", "commit": git(self.target, "rev-parse", "HEAD"),
                    "hopt_base_commit": git(self.checkout, "rev-parse", "HEAD")}
        for target, value in (("hopt.study_version.CHECKOUT", self.checkout),
                              ("hopt.study_version.probe", self.probe)):
            patched = patch(target, value)
            patched.start()
            self.addCleanup(patched.stop)

    def probe(self, argv, timeout=None):
        if argv[0] == "docker":
            return None if self.images is None else "\n".join(f"{t} {i}" for t, i in self.images.items()) \
                if argv[1] == "images" else "27.0"
        return self.versions.get(argv[0])

    def ensure(self, stage, **kwargs):
        return study_version.ensure(self.cfg, self.root, stage, **{"docker": stage != "audit", **kwargs})

    def lines(self):
        return [json.loads(line) for line in (self.root / "stage-versions.jsonl").read_text().splitlines()]

    def test_snapshot_records_code_config_target_agent_and_tools(self):
        snap = study_version.snapshot(self.cfg)
        self.assertEqual(snap["hopt"]["commit"], git(self.checkout, "rev-parse", "HEAD"))
        self.assertEqual((snap["hopt"]["dirty"], snap["hopt"]["diff_sha256"]), (False, hashlib.sha256(b"").hexdigest()))
        self.assertEqual(snap["target"], {"repo": str(self.target), "commit": self.cfg["commit"],
                                          "status_sha256": study_version.CLEAN})
        self.assertEqual(snap["agent"], study.AGENT)
        self.assertEqual(snap["replay_models"], list(study.REPLAY_MODELS))
        self.assertEqual(snap["ceiling"], study.CEILING)
        self.assertEqual(snap["ceiling"]["completion_reserve_api_usd"], 1.5)  # the loop arms' reserve is protocol
        self.assertEqual(snap["assessment_api_usd"], study.ASSESSMENT_API_USD)
        self.assertEqual((snap["assessment_api_usd_per_item"], snap["assessment_not_judged_after"]),
                         (study.ASSESSMENT_API_USD_PER_ITEM, study.NOT_JUDGED_AFTER))
        self.assertEqual(snap["cli"], VERSIONS)
        self.assertEqual(snap["docker"], {"server": "27.0", "images": self.images})
        opencode = study_version.snapshot({**self.cfg, "agent": {"cli": "opencode"}})
        self.assertNotIn("opencode_state", opencode["agent"])
        self.assertIn("opencode", opencode["cli"])
        self.assertEqual(study_version.problems(self.cfg, snap), [])

    def test_untracked_hopt_files_count_as_dirty_and_other_untracked_files_do_not(self):
        (self.checkout / "notes.txt").write_text("scratch\n")
        (self.checkout / "hopt/__pycache__").mkdir()
        (self.checkout / "hopt/__pycache__/x.pyc").write_bytes(b"\0")
        clean = study_version.hopt_state()
        self.assertFalse(clean["dirty"])
        (self.checkout / "hopt/new.py").write_text("y = 2\n")
        dirty = study_version.hopt_state()
        self.assertTrue(dirty["dirty"])
        self.assertNotEqual(dirty["diff_sha256"], clean["diff_sha256"])
        self.assertNotEqual(dirty["tree_sha256"], clean["tree_sha256"])
        snap = study_version.snapshot(self.cfg)
        self.assertIn("uncommitted", " ".join(study_version.problems(self.cfg, snap)))
        self.assertEqual(study_version.problems({**self.cfg, "allow_dirty_hopt": True}, snap), [])

    def test_the_tree_hash_ignores_ignored_files_survives_nested_repositories_and_covers_findings(self):
        base = study_version.hopt_state()
        (self.checkout / "hopt/.x.py.swp").write_text("editor swap file")  # git-ignored
        self.assertEqual(study_version.hopt_state(), base)
        nested = self.checkout / "evidence" / "nested"
        nested.mkdir()
        (nested / "f").write_text("x")
        for args in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "n"]):
            git(nested, *args)
        (self.checkout / "knowledge" / "cases").mkdir()  # an empty directory is no file
        with_nested = study_version.hopt_state()
        self.assertNotEqual(with_nested["tree_sha256"], base["tree_sha256"])
        (nested / "f").write_text("y")
        self.assertNotEqual(study_version.hopt_state()["tree_sha256"], with_nested["tree_sha256"])
        (self.checkout / "docs/findings.md").write_text("# a known answer\n")
        self.assertNotEqual(study_version.hopt_state()["tree_sha256"], with_nested["tree_sha256"])

    def test_ignored_local_inputs_still_change_the_study_snapshot(self):
        git(self.checkout, "rm", "--cached", "docs/findings.md", "evidence/ledger.json")
        (self.checkout / ".gitignore").write_text("/docs/findings.md\n/evidence/\n")
        git(self.checkout, "add", ".gitignore")
        git(self.checkout, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "Local inputs")
        for name in ("docs/findings.md", "evidence/ledger.json"):
            with self.subTest(name=name):
                before = study_version.hopt_state()
                (self.checkout / name).write_text("changed")
                after = study_version.hopt_state()
                self.assertTrue(after["dirty"])
                self.assertNotEqual(before["tree_sha256"], after["tree_sha256"])

    def test_problems_before_the_first_freeze(self):
        del self.cfg["commit"]
        self.assertIn("no commit", " ".join(study_version.problems(self.cfg)))
        self.cfg["commit"] = "0" * 40
        self.assertIn("is not the target HEAD", " ".join(study_version.problems(self.cfg)))
        self.cfg["commit"] = git(self.target, "rev-parse", "HEAD")
        tracked = next(p for p in self.target.iterdir() if p.is_file())
        tracked.write_text(tracked.read_text() + "changed\n")
        self.assertIn("tracked modifications", " ".join(study_version.problems(self.cfg)))
        git(self.target, "checkout", "--", tracked.name)
        self.versions.pop("codex")
        self.assertEqual(study_version.problems(self.cfg), ["codex CLI is missing (`codex --version` failed)"])
        self.versions["codex"] = "codex-cli 0.171.0"
        self.assertIn("hopt_base_commit", " ".join(study_version.problems({**self.cfg, "hopt_base_commit": "abc"})))
        missing = study_version.problems({k: v for k, v in self.cfg.items() if k != "hopt_base_commit"})
        self.assertEqual([(p, p.acceptable) for p in missing if "hopt_base_commit" in p], [(missing[0], False)])
        self.assertIn("not a readable git checkout", " ".join(study_version.problems({**self.cfg, "repo": str(self.tmp)})))
        self.images = None
        self.assertIn("docker daemon is unreachable", " ".join(study_version.problems(self.cfg)))
        self.assertEqual(study_version.problems(self.cfg, docker=False), [])

    def test_first_stage_freezes_and_every_stage_is_recorded(self):
        frozen = self.ensure("C")
        self.assertEqual(frozen["frozen_by_stage"], "C")
        self.assertEqual(frozen["docker"]["images_seen"], self.images)
        self.assertEqual(study.read(self.root / "version.json"), frozen)
        self.assertEqual(self.ensure("discovery"), frozen)
        lines = self.lines()
        self.assertEqual([(line["stage"], line["phase"], line["accepted"], line["refused"]) for line in lines],
                         [("C", "start", False, False), ("discovery", "start", False, False)])
        self.assertEqual(lines[0]["hopt_commit"], frozen["hopt"]["commit"])
        self.assertEqual(lines[0]["pid"], os.getpid())

    def test_each_drift_is_refused_naming_its_field(self):
        self.ensure("C")
        changes = (("hopt.tree_sha256", lambda: (self.checkout / "hopt/x.py").write_text("x = 2\n"),
                    lambda: (self.checkout / "hopt/x.py").write_text("x = 1\n")),
                   ("config_sha256", lambda: self.cfg.update(goal="other"), lambda: self.cfg.update(goal="g")),
                   ("cli.claude", lambda: self.versions.update(claude="2.2.0"),
                    lambda: self.versions.update(claude=VERSIONS["claude"])),
                   ("docker.images_seen.hopt-node:2", lambda: self.images.update({"hopt-node:2": "sha256:bbb"}),
                    lambda: self.images.update({"hopt-node:2": "sha256:aaa"})),
                   ("ceiling", lambda: self.cfg.update(ceiling={"rounds": 4}), lambda: self.cfg.pop("ceiling")))
        for field, change, undo in changes:
            with self.subTest(field=field):
                change()
                with self.assertRaises(study_version.VersionDrift) as raised:
                    self.ensure("A")
                self.assertTrue(any(d.startswith(field) for d in raised.exception.differences), raised.exception)
                self.assertEqual((self.lines()[-1]["refused"], self.lines()[-1]["accepted"]), (True, False))
                undo()
        self.assertFalse((self.root / "version-changes.json").exists())  # a refused stage accepted nothing

    def test_an_image_seen_after_the_freeze_is_compared_from_then_on_and_a_removed_tag_is_no_drift(self):
        self.images = {}  # no image yet at the freeze
        self.ensure("C")
        self.images = {"hopt-python:1": "sha256:ccc"}  # built during C
        self.ensure("discovery")
        self.assertEqual(study.read(self.root / "version.json")["docker"]["images_seen"], self.images)
        self.images = {}  # pruned: rebuilt later, then compared
        self.ensure("B")
        self.images = {"hopt-python:1": "sha256:ddd"}
        with self.assertRaisesRegex(study_version.VersionDrift, "docker.images_seen.hopt-python:1"):
            self.ensure("A")
        self.images = None  # the daemon is gone: every stage but audit refuses, even with the flag
        with self.assertRaisesRegex(study_version.VersionProblems, "docker daemon"):
            self.ensure("assess", accept_change=True)
        self.ensure("audit")

    def test_an_accepted_change_rebaselines_and_protocol_fields_and_a_moved_target_never_are(self):
        frozen = self.ensure("C")
        self.versions["claude"] = "2.2.0"
        self.ensure("A", accept_change=True)
        [change] = study.read(self.root / "version-changes.json")
        self.assertEqual((change["stage"], change["kind"]), ("A", "accepted-drift"))
        self.assertIn("cli.claude", change["differences"][0])
        self.assertEqual((change["old"]["cli"]["claude"], change["new"]["cli"]["claude"]), (VERSIONS["claude"], "2.2.0"))
        self.assertEqual(study.read(self.root / "version.json")["cli"]["claude"], "2.2.0")
        self.assertEqual(study.read(self.root / "version.json")["frozen_at"], frozen["frozen_at"])
        self.ensure("B")  # compared with the accepted state: no flag needed
        self.assertEqual([(line["stage"], line["accepted"]) for line in self.lines()],
                         [("C", False), ("A", True), ("B", False)])
        for field, change in (("agent", {"agent": {"cli": "claude", "model": "claude-haiku-4-5"}}),
                              ("ceiling", {"ceiling": {"api_usd": 20}}), ("assessment_api_usd", {"assessment_api_usd": 9}),
                              ('ceiling: .*"completion_reserve_api_usd": 0}', {"ceiling": {"completion_reserve_api_usd": 0}}),
                              ("assessment_api_usd_per_item", {"assessment_api_usd_per_item": 1.0}),
                              ("assessment_not_judged_after", {"assessment_not_judged_after": 1})):
            with self.subTest(field=field), self.assertRaisesRegex(study_version.VersionDrift, field):
                study_version.ensure({**self.cfg, **change}, self.root, "assess", True)
        (self.target / "new.txt").write_text("moved\n")
        commit(self.target, "moved")
        with self.assertRaisesRegex(study_version.VersionDrift, "target.commit"):
            self.ensure("audit", accept_change=True)
        self.assertEqual(len(study.read(self.root / "version-changes.json")), 1)

    def test_a_dirty_target_at_a_later_stage_is_a_drift_that_only_the_flag_accepts(self):
        self.ensure("C")
        tracked = next(p for p in self.target.iterdir() if p.is_file())
        tracked.write_text(tracked.read_text() + "left by a crashed Executor\n")
        with self.assertRaisesRegex(study_version.VersionDrift, "target.status.*restore") as raised:
            self.ensure("B")
        self.assertIn("crashed sequential Executor", str(raised.exception))
        self.ensure("B", accept_change=True)
        with self.assertRaises(study_version.VersionDrift):  # a clean tree stays the expectation
            self.ensure("A")
        git(self.target, "checkout", "--", tracked.name)
        self.ensure("A")

    def test_a_finalize_only_freeze_makes_the_next_stage_recheck_its_problems(self):
        del self.cfg["hopt_base_commit"]
        self.ensure("C --finalize-only", strict=False, docker=False)
        frozen = study.read(self.root / "version.json")
        self.assertTrue(frozen["frozen_by_finalize_only"])
        self.assertIn("hopt_base_commit", " ".join(frozen["problems_at_freeze"]))
        for accept in (False, True):  # a missing hopt_base_commit is never acceptable
            with self.assertRaisesRegex(study_version.VersionProblems, "hopt_base_commit"):
                self.ensure("discovery", accept_change=accept)
        self.assertTrue(self.lines()[-1]["refused"])
        self.versions.pop("codex")  # an acceptable problem
        self.cfg["hopt_base_commit"] = git(self.checkout, "rev-parse", "HEAD")
        with self.assertRaises(study_version.VersionProblems):
            self.ensure("discovery")
        self.ensure("discovery", accept_change=True)
        rebased = study.read(self.root / "version.json")
        self.assertNotIn("frozen_by_finalize_only", rebased)
        self.assertEqual(study.read(self.root / "version-changes.json")[-1]["stage"], "discovery")
        self.ensure("A")

    def test_the_end_of_a_stage_records_hopt_changes_made_while_it_ran(self):
        snap = study_version.snapshot(self.cfg)
        self.ensure("C", snap=snap)
        self.assertEqual(study_version.record_end(self.root, "C", snap["hopt"]), [])
        (self.checkout / "hopt/x.py").write_text("x = 3\n")
        drift = study_version.record_end(self.root, "C", snap["hopt"])
        self.assertTrue(any(d.startswith("hopt.tree_sha256") for d in drift))
        self.assertEqual([(line["phase"], bool(line["differences"])) for line in self.lines()],
                         [("start", False), ("end", False), ("end", True)])

    def test_concurrent_first_stages_freeze_once(self):
        errors, stages = [], [f"S{i}" for i in range(6)]
        snap = study_version.snapshot(self.cfg)

        def run(stage):
            try:
                study_version.ensure(self.cfg, self.root, stage, snap=snap)
            except Exception as error:  # noqa: BLE001
                errors.append(error)
        threads = [threading.Thread(target=run, args=(stage,)) for stage in stages]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertIn(study.read(self.root / "version.json")["frozen_by_stage"], stages)
        self.assertEqual(len((self.root / "stage-versions.jsonl").read_text().splitlines()), 6)

    def test_main_freezes_before_any_stage_and_refuses_drift(self):
        self.addCleanup(setattr, measure, "REPLAY_MODELS", measure.REPLAY_MODELS)
        config, key = self.tmp / "config.json", self.tmp / "key"
        key.write_text("unused")
        ran = []
        stages = {name: (lambda name: lambda *unused: ran.append(name))(name) for name in study.STAGES}
        with patch.dict(os.environ), patch.dict(study.STAGES, stages), patch("hopt.study.audit", lambda cfg: ran.append("audit")):
            config.write_text(json.dumps({**self.cfg, "commit": "0" * 40}))
            for flag in ([], ["--accept-version-change"]):  # a target commit that is not HEAD is never accepted
                with self.assertRaisesRegex(study_version.VersionProblems, "target HEAD"):
                    study.main(["C", str(config), "--key-file", str(key), *flag])
            self.assertFalse((self.root / "version.json").exists())
            self.versions.pop("codex")
            config.write_text(json.dumps(self.cfg))
            with self.assertRaisesRegex(study_version.VersionProblems, "codex CLI"):
                study.main(["C", str(config), "--key-file", str(key)])
            study.main(["C", str(config), "--key-file", str(key), "--accept-version-change"])
            self.assertIn("codex CLI", study.read(self.root / "version.json")["problems_at_freeze"][0])
            config.write_text(json.dumps({**self.cfg, "goal": "changed"}))
            for stage in ("discovery", "A", "assess", "audit"):
                with self.assertRaisesRegex(study_version.VersionDrift, "config_sha256"):
                    study.main([stage, str(config), "--key-file", str(key)])
        self.assertEqual(ran, ["C"])
        self.assertEqual([line["phase"] for line in self.lines() if line["stage"] == "C" and not line["refused"]],
                         ["start", "end"])

    def test_finalize_only_records_the_version_without_blocking_on_problems(self):
        del self.cfg["commit"]
        config = self.tmp / "config.json"
        config.write_text(json.dumps(self.cfg))
        self.images = None  # a finalize-only closeout needs no docker
        with patch("hopt.study.finalize_only") as closed:
            study.main(["C", str(config), "--finalize-only"])
        closed.assert_called_once()
        frozen = study.read(self.root / "version.json")
        self.assertEqual(frozen["frozen_by_stage"], "C --finalize-only")
        self.assertTrue(frozen["frozen_by_finalize_only"])
        self.assertIn("no commit", " ".join(frozen["problems_at_freeze"]))
        self.images = {"hopt-node:2": "sha256:aaa"}
        with patch.dict(study.STAGES, {"discovery": lambda *a: self.fail("ran on an unchecked freeze")}), \
                self.assertRaisesRegex(study_version.VersionProblems, "no commit"):
            study.main(["discovery", str(config), "--key-file", str(config)])

    def test_main_writes_hopt_drift_during_a_stage_into_its_checkpoint(self):
        config, key = self.tmp / "config.json", self.tmp / "key"
        config.write_text(json.dumps(self.cfg))
        key.write_text("k")

        def stage(cfg, key):
            (self.checkout / "hopt/x.py").write_text("x = 9\n")  # an agent's package_check runs this checkout
            study.three_arm.save(Path(cfg["root"]) / "C" / "stage.json", {"status": "closed"})
        self.addCleanup(setattr, measure, "REPLAY_MODELS", measure.REPLAY_MODELS)
        with patch.dict(os.environ), patch.dict(study.STAGES, {"C": stage}):
            study.main(["C", str(config), "--key-file", str(key)])
        checkpoint = study.read(self.root / "C" / "stage.json")
        self.assertEqual(checkpoint["status"], "closed")
        self.assertTrue(any(d.startswith("hopt.tree_sha256") for d in checkpoint["version_drift_during_stage"]))
