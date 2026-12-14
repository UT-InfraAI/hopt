"""Decision D9: an agent session of one arm cannot read another arm's folder. The policy is checked as data, and,
where bubblewrap can create its namespace on this host, with real sandboxed processes."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest

from hopt import agents, sandbox, study
from tests.helpers import BINARIES, FakeCLITestCase

SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}}


def bwrap_works():
    if shutil.which("bwrap") is None:
        return False
    try:
        return subprocess.run(["bwrap", "--dev-bind", "/", "/", "--unshare-pid", "--proc", "/proc", "true"],
                              capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


BWRAP = bwrap_works()


class Layout(FakeCLITestCase):
    """A run dir with a study root, a target, an older study beside it and a HOpt-like checkout, under a fake home."""

    def setUp(self):
        super().setUp()
        self.home = self.tmp / "home"
        self.run = self.tmp / "run"
        self.root = self.run / "study"
        self.repo = self.run / "target"
        self.checkout = self.tmp / "hopt-clone"
        self.old = self.tmp / "old-study"
        for folder in ("C/inv", "discovery/workspace", "A/production", "B/inv", "packet", "assessment-private",
                       "anonymous-outputs/F001", "anonymous-outputs/F002", "anonymous-grouping", "anonymous-audit"):
            (self.root / folder).mkdir(parents=True)
            (self.root / folder / "secret.txt").write_text(f"content of {folder}\n")
        for path in (self.repo / "src.py", self.checkout / "hopt" / "tool.py", self.checkout / "docs" / "answers.md",
                     self.old / "findings.md", self.home / ".config/hopt/anthropic.key", self.home / ".config/gh/hosts.yml",
                     self.home / "hopt-ga-work/explore-other-s1/notes.md", self.run / "controller.jsonl",
                     self.run / "B.log", self.home / ".claude/projects/-other-arm/session.jsonl"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"content of {path.name}\n")
        self.cfg = {"root": str(self.root), "repo": str(self.repo),
                    "isolation": {"mode": "bwrap", "hide": [str(self.old)]}}
        self.addCleanup(sandbox.activate, None)

    def policy(self, stage, **spec):
        cfg = {**self.cfg, "isolation": {**self.cfg["isolation"], **spec}}
        return sandbox.policy(cfg, stage, checkout=self.checkout, home=self.home)

    def readable(self, stage, paths, cwd=None, add_dirs=(), **spec):
        """Which of the paths a sandboxed shell of that stage can read."""
        sandbox.activate(self.policy(stage, **spec))
        script = "; ".join(f"cat {json.dumps(str(p))} >/dev/null 2>&1 && echo {i}" for i, p in enumerate(paths)) + "; true"
        done = subprocess.run(sandbox.wrap(["sh", "-c", script], cwd or self.root / stage, add_dirs),
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return [paths[int(i)] for i in done.stdout.split()]


class PolicyTests(Layout):
    def test_no_isolation_unless_the_config_asks_for_it(self):
        self.assertIsNone(sandbox.policy({"root": str(self.root), "repo": str(self.repo)}, "C"))
        self.assertIsNone(sandbox.policy({**self.cfg, "isolation": {"mode": "none"}}, "C"))
        with self.assertRaises(ValueError):
            sandbox.policy({**self.cfg, "isolation": {"mode": "chroot"}}, "C")
        sandbox.activate(None)
        self.assertEqual(sandbox.wrap(["claude", "-p"], self.root), ["claude", "-p"])
        self.assertEqual(sandbox.env(), {})

    def test_each_stage_sees_only_its_own_arm(self):
        def shown(stage):
            return sorted(os.path.relpath(path, self.root) for path, _ in self.policy(stage)["visible"]
                          if sandbox._under(path, str(self.root)))
        self.assertEqual({stage: shown(stage) for stage in sandbox.VISIBLE}, {
            "C": ["C"], "discovery": ["discovery"], "A": ["A", "discovery"], "B": ["B", "packet"], "assess": [],
            "audit": ["anonymous-audit", "anonymous-grouping"]})
        value = self.policy("B")
        self.assertIn(str(self.run), value["masks"])  # the whole run dir: other arms, logs, controller.jsonl
        self.assertIn((str(self.root / "packet"), True), value["visible"])  # the packet is read-only
        self.assertIn((str(self.repo), True), value["visible"])
        for hidden in (self.checkout, self.old, self.home / ".config/hopt", self.home / ".config/gh",
                       self.home / "hopt-ga-work"):
            self.assertIn(str(hidden), value["masks"])

    def test_a_shares_the_discovery_sessions_claude_state_and_no_other_arm_does(self):
        store = {stage: self.policy(stage)["state"][0][0] for stage in sandbox.VISIBLE}
        self.assertEqual(store["A"], store["discovery"])
        self.assertEqual(len(set(store.values())), len(sandbox.VISIBLE) - 1)
        self.assertTrue(all(source.startswith(str(self.root / ".isolation")) for source in store.values()))

    def test_deeper_mounts_come_later_and_a_read_only_bind_is_kept(self):
        value = self.policy("B")
        args = sandbox.arguments(value, cwd=self.repo, add_dirs=[self.root / "packet", self.root / "B" / "inv"])
        text = " ".join(args)
        self.assertLess(text.index(f"--tmpfs {self.run}"), text.index(f"--bind {self.root / 'B'}"))
        self.assertIn(f"--ro-bind {self.repo} {self.repo}", text)  # the session's cwd, still read-only
        self.assertIn(f"--ro-bind {self.root / 'packet'} {self.root / 'packet'}", text)
        self.assertNotIn(f"--bind {self.repo} ", text)
        self.assertEqual(args[:5], ["--dev-bind", "/", "/", "--unshare-pid", "--proc"])

    def test_a_folder_mounted_in_two_places_is_hidden_in_both(self):
        """A host layout where arm folders and ~/hopt-ga-work are bind mounts from a data volume."""
        table = sandbox.mount_table(
            "1 0 8:3 / / rw - ext4 /dev/sda3 rw\n"
            "2 1 8:4 / /mnt/data rw - xfs /dev/sda4 rw\n"
            "3 1 8:4 /ga-work /home/u/hopt-ga-work rw - xfs /dev/sda4 rw\n"
            "4 1 8:4 /pilot/B /home/u/studies/pilot/study/B rw - xfs /dev/sda4 rw\n"
            "5 1 0:55 / /run/user/1 rw - tmpfs tmpfs rw\n")
        with unittest.mock.patch.object(sandbox, "_real", side_effect=lambda p: os.path.normpath(str(p))):
            self.assertEqual(sandbox.aliases("/home/u/hopt-ga-work", table), ["/mnt/data/ga-work"])
            self.assertEqual(sandbox.aliases("/mnt/data/ga-work", table), ["/home/u/hopt-ga-work"])
            self.assertEqual(sandbox.aliases("/home/u/studies/pilot", table), ["/mnt/data/pilot/B"])  # a mount below it
            self.assertEqual(sandbox.aliases("/mnt/data/pilot", table), ["/home/u/studies/pilot/study/B"])
            self.assertEqual(sandbox.aliases("/mnt/data/studies/new", table), [])
            self.assertEqual(sandbox.aliases("/home/u/.config/gh", table), [])
            value = sandbox.policy({**self.cfg, "isolation": {"mode": "bwrap", "hide": ["/home/u/studies/pilot"]}}, "C",
                                   checkout=self.checkout, home="/home/u", mounts=table)
            self.assertLessEqual({"/mnt/data/ga-work", "/mnt/data/pilot/B", "/home/u/studies/pilot", "/home/u/hopt-ga-work"},
                                 set(value["masks"]))

    def test_a_missing_bwrap_is_reported_before_any_agent_starts(self):
        with self.assertRaises(sandbox.SandboxUnavailable) as error:
            sandbox.check(self.policy("C", bwrap="bwrap-not-installed"))
        self.assertIn("not installed", str(error.exception))

    def test_a_sandbox_that_does_not_start_or_does_not_hide_is_refused(self):
        def exits(code, stderr=""):
            return lambda *a, **k: subprocess.CompletedProcess(a, code, "", stderr)
        value = self.policy("C", bwrap="sh")
        for code, words in ((1, "AppArmor"), (41, "still readable"), (42, "Docker")):
            with self.assertRaises(sandbox.SandboxUnavailable) as error:
                sandbox.check(value, run=exits(code, "setting up uid map: Permission denied"))
            self.assertIn(words, str(error.exception))
        sandbox.check(value, run=exits(0))

    def test_the_stage_refuses_to_start_when_its_isolation_cannot_be_set_up(self):
        config = self.tmp / "config.json"
        config.write_text(json.dumps({**self.cfg, "harness": "h", "language": "Python", "goal": "g", "commit": "x",
                                      "hopt_base_commit": "y",
                                      "isolation": {"mode": "bwrap", "bwrap": "bwrap-not-installed"}}))
        with unittest.mock.patch.object(study, "freeze_version"), \
                unittest.mock.patch.object(study.study_version, "snapshot", return_value={"hopt": {}}), \
                unittest.mock.patch.object(study.study_version, "record_end", return_value=None), \
                unittest.mock.patch.object(study, "_run", side_effect=AssertionError("the stage started")):
            with self.assertRaises(sandbox.SandboxUnavailable):
                study.main(["C", str(config), "--key-file", str(config)])


@unittest.skipUnless(BWRAP, "bubblewrap cannot create a user namespace on this host")
class RealSandboxTests(Layout):
    def secrets(self):
        return {name: self.root / name / "secret.txt" for name in (
            "C/inv", "discovery/workspace", "A/production", "B/inv", "packet", "assessment-private",
            "anonymous-outputs/F001", "anonymous-outputs/F002", "anonymous-grouping", "anonymous-audit")}

    def seen(self, stage, **kwargs):
        secrets = self.secrets()
        got = self.readable(stage, list(secrets.values()), **kwargs)
        return sorted(name for name, path in secrets.items() if path in got)

    def test_no_arm_can_read_another_arms_folder(self):
        self.assertEqual(self.seen("C"), ["C/inv"])
        self.assertEqual(self.seen("discovery"), ["discovery/workspace"])
        self.assertEqual(self.seen("A"), ["A/production", "discovery/workspace"])
        self.assertEqual(self.seen("B"), ["B/inv", "packet"])  # the packet is B's only channel to the discovery
        self.assertEqual(self.seen("assess", cwd=self.root / "anonymous-outputs" / "F001"), ["anonymous-outputs/F001"])
        self.assertEqual(self.seen("audit", cwd=self.root / "anonymous-audit"),
                         ["anonymous-audit", "anonymous-grouping"])

    def test_keys_other_studies_logs_and_known_answers_are_gone(self):
        hidden = [self.home / ".config/hopt/anthropic.key", self.home / ".config/gh/hosts.yml", self.old / "findings.md",
                  self.checkout / "docs" / "answers.md", self.run / "controller.jsonl", self.run / "B.log",
                  self.home / "hopt-ga-work/explore-other-s1/notes.md",
                  self.home / ".claude/projects/-other-arm/session.jsonl"]
        kept = [self.repo / "src.py", self.checkout / "hopt" / "tool.py"]
        self.assertEqual(self.readable("C", hidden + kept), kept)

    def test_what_hopt_hands_a_session_stays_readable(self):
        workspace = self.home / "hopt-ga-work" / "explore-mine-s1"
        workspace.mkdir()
        (workspace / "notes.md").write_text("mine\n")
        got = self.readable("C", [workspace / "notes.md", self.home / "hopt-ga-work/explore-other-s1/notes.md"],
                            cwd=workspace)
        self.assertEqual(got, [workspace / "notes.md"])
        exposed = self.readable("C", [self.old / "findings.md"], expose=[str(self.old)])
        self.assertEqual(exposed, [self.old / "findings.md"])

    def test_a_hidden_folder_shows_no_skeleton_and_a_hidden_file_reads_as_empty(self):
        """A mask nested in a mask would recreate the hidden folder's sub-folder names; a hidden file is an empty
        file, not an unreadable device."""
        nested = self.old / "study" / "B"
        nested.mkdir(parents=True)
        (nested / "records.jsonl").write_text("old answers\n")
        history = self.home / ".bash_history"
        history.write_text("cat old-study/findings.md\n")
        sandbox.activate(self.policy("C", hide=[str(self.old), str(nested), str(history)]))
        script = f"ls -A {self.old} | wc -l; wc -c < {history}; echo late >> {history} 2>/dev/null; echo done"
        done = subprocess.run(sandbox.wrap(["sh", "-c", script], self.root / "C"), capture_output=True, text=True)
        self.assertEqual(done.stdout.split(), ["0", "0", "done"], done.stderr)
        self.assertEqual(history.read_text(), "cat old-study/findings.md\n")

    def test_the_target_and_the_packet_cannot_be_written_and_the_arm_can(self):
        sandbox.activate(self.policy("B"))
        script = (f"touch {self.repo}/x 2>/dev/null; touch {self.root}/packet/x 2>/dev/null; "
                  f"touch {self.root}/B/inv/mine && echo wrote")
        done = subprocess.run(sandbox.wrap(["sh", "-c", script], self.root / "B"), capture_output=True, text=True)
        self.assertEqual(done.stdout.strip(), "wrote")
        self.assertTrue((self.root / "B/inv/mine").exists())  # the arm's own folder is the real one
        self.assertFalse((self.repo / "x").exists() or (self.root / "packet/x").exists())

    def test_claude_state_is_kept_per_arm_and_survives_the_session(self):
        for stage in ("discovery", "B", "A"):
            sandbox.activate(self.policy(stage))
            script = f"ls {self.home}/.claude/projects; echo {stage} > {self.home}/.claude/projects/{stage}.jsonl"
            done = subprocess.run(sandbox.wrap(["sh", "-c", script], self.root / stage), capture_output=True, text=True)
            self.assertEqual(done.stdout.split(), ["discovery.jsonl"] if stage == "A" else [])  # A resumes discovery
        stores = self.root / ".isolation"
        self.assertEqual(sorted(p.name for p in (stores / "discovery/claude/projects").iterdir()),
                         ["A.jsonl", "discovery.jsonl"])
        self.assertEqual([p.name for p in (stores / "B/claude/projects").iterdir()], ["B.jsonl"])
        self.assertEqual([p.name for p in (self.home / ".claude/projects").iterdir()], ["-other-arm"])

    def test_other_processes_cannot_be_walked_through_proc(self):
        sandbox.activate(self.policy("B"))
        script = f"ls /proc | grep -c '^[0-9]'; cat /proc/{os.getpid()}/root{self.root}/C/inv/secret.txt 2>&1 | head -1"
        count, leaked = subprocess.run(sandbox.wrap(["sh", "-c", script], self.root / "B"), capture_output=True,
                                       text=True).stdout.splitlines()
        self.assertLess(int(count), 8)
        self.assertNotIn("content of", leaked)

    def test_the_check_passes_here_without_docker_and_names_the_arms_package_check_area(self):
        value = self.policy("C")
        sandbox.check(value, docker=False)
        area = Path(value["env"][sandbox.CHECKS_ENV])
        self.assertEqual(area.parent, self.home / "hopt-ga-work" / "package-check")
        sandbox.activate(value)
        done = subprocess.run(sandbox.wrap(["sh", "-c", f"touch {area}/check-1 && ls {area.parent}"], self.root / "C"),
                              capture_output=True, text=True)
        self.assertEqual(done.stdout.split(), [area.name])  # only its own area exists, and it is the real folder
        self.assertTrue((area / "check-1").exists())

    def activate_for_fake_cli(self):
        """Stage C's isolation with the real checkout (the fake CLI lives under it) and the fake CLI's script and
        call log, which sit in this test's temp folder, kept visible: /tmp is per arm."""
        cfg = {**self.cfg, "isolation": {**self.cfg["isolation"], "expose": [str(self.tmp)]}}
        sandbox.activate(sandbox.policy(cfg, "C", home=self.home))

    def test_scratch_folders_are_per_arm(self):
        """The pilot's sessions left records and patches in /tmp; every arm could read them."""
        marker = f"hopt-sandbox-test-{os.getpid()}"
        seen = {}
        for stage in ("discovery", "B", "A"):
            sandbox.activate(self.policy(stage))
            script = "; ".join(f"ls {d} | grep -c {marker}; echo {stage} > {d}/{marker}-{stage}"
                               for d in ("/tmp", "/var/tmp", "/dev/shm"))
            done = subprocess.run(sandbox.wrap(["sh", "-c", script], self.root / stage), capture_output=True, text=True)
            seen[stage] = done.stdout.split()
        self.assertEqual(seen, {"discovery": ["0"] * 3, "B": ["0"] * 3, "A": ["1"] * 3})  # A continues the discovery
        for folder in ("/tmp", "/var/tmp", "/dev/shm"):
            self.assertFalse([name for name in os.listdir(folder) if marker in name])  # nothing reached the host's
        self.assertTrue((self.root / ".isolation/discovery/scratch/tmp" / f"{marker}-A").exists())

    def test_an_agent_session_runs_inside_the_isolation(self):
        """agents.ask starts the CLI through bwrap: the fake CLI (under the masked checkout) still runs, its session
        is recorded as isolated, and the usage it streamed is read."""
        self.activate_for_fake_cli()
        self.set_script(result={"answer": "ok"}, cost=0.5)
        session = self.root / "C" / "inv" / "session"
        result = agents.ask("claude", "task", SCHEMA, session, self.root / "C", 60, binaries=BINARIES,
                            add_dirs=[self.repo])
        self.assertEqual(result, {"answer": "ok"})
        recorded = json.loads((session / "sandbox.json").read_text())
        self.assertEqual((recorded["mode"], recorded["stage"], recorded["command"][0]), ("bwrap", "C", "bwrap"))
        self.assertEqual(self.calls()[0]["pwd"], str(self.root / "C"))
        self.assertIsNotNone(json.loads((session / "usage.json").read_text())["total_cost_usd"])

    def test_a_stopped_isolated_session_is_gone_and_its_usage_is_read(self):
        self.activate_for_fake_cli()
        self.set_script(result={"answer": "late"}, sleep=30)
        session = self.root / "C" / "inv" / "slow"
        with self.assertRaises(subprocess.TimeoutExpired):
            agents.ask("claude", "task", SCHEMA, session, self.root / "C", 2, binaries=BINARIES)
        process = json.loads((session / "process.json").read_text())
        self.assertEqual(process["stop_reason"], "timeout")
        with self.assertRaises(OSError):
            os.killpg(process["pgid"], 0)  # nothing of the session is left

    def test_an_isolated_session_that_ignores_sigterm_is_killed_and_seen_as_an_orphan_until_then(self):
        """Review finding: the bwrap launcher dies at SIGTERM while the CLI inside lives on; the launcher's exit was
        taken for the session's, so nothing killed it and the orphan check looked at a dead pid."""
        from hopt import study_run
        sandbox.activate(self.policy("C"))
        session = self.root / "C" / "inv" / "stubborn"
        session.mkdir(parents=True)
        stubborn = ["sh", "-c", "trap '' TERM; while :; do sleep 1; done"]
        launched = subprocess.Popen(sandbox.wrap(stubborn, self.root / "C"), start_new_session=True)
        (session / "process.json").write_text(json.dumps({"pid": launched.pid, "pgid": launched.pid,
                                                          "started_at": __import__("time").time()}))
        (session / "sandbox.json").write_text("{}")
        __import__("time").sleep(0.5)
        os.killpg(launched.pid, __import__("signal").SIGTERM)
        launched.wait(timeout=10)  # the launcher is gone
        os.killpg(launched.pid, 0)  # the session is not
        self.assertEqual([o["pgid"] for o in study_run.agent_orphans(self.root)], [launched.pid])
        agents._drain(launched.pid, seconds=1)
        with self.assertRaises(OSError):
            os.killpg(launched.pid, 0)
        self.assertEqual(study_run.agent_orphans(self.root), [])

    def test_opencode_is_refused_rather_than_run_half_isolated(self):
        sandbox.activate(self.policy("C"))
        with self.assertRaises(sandbox.SandboxUnavailable):
            agents.ask("opencode", "task", SCHEMA, self.root / "C" / "inv" / "oc", self.root / "C", 60,
                       binaries=BINARIES, effort="default")


if __name__ == "__main__":
    unittest.main()
