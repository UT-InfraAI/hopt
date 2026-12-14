import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from hopt import preflight

GB = preflight.GB


def by_id(rep, id, config=None):
    found = [c for c in rep["checks"] if c["id"] == id and (config is None or c.get("config") == str(config))]
    assert found, f"no check {id}"
    return found[0]


class FakeHost(preflight.Host):
    def __init__(self, tmp, env=None, answers=None, mountinfo="", fstab=""):
        etc, proc, home, hopt = (tmp / n for n in ("etc", "proc", "home", "hopt"))
        for d in (etc / "apt/apt.conf.d", proc / "self", home / ".claude", hopt):
            d.mkdir(parents=True, exist_ok=True)
        (proc / "self/mountinfo").write_text(mountinfo)
        (etc / "fstab").write_text(fstab)
        (proc / "meminfo").write_text("MemAvailable:   16777216 kB\n")
        (home / ".claude/.credentials.json").write_text("{}")
        (hopt / "harnesses.json").write_text(json.dumps([{"name": "owner__repo"}]))
        base = {"DOCKER_HOST": "unix:///run/docker.sock", "USER": "me", "HOME": str(home), "DISABLE_AUTOUPDATER": "1"}
        super().__init__(env={**base, **(env or {})}, home=home, etc=etc, proc=proc, hopt_root=hopt)
        self.answers = {"git -C %s rev-parse HEAD" % hopt: (0, "a" * 40),
                        "git -C %s status --porcelain --untracked-files=normal" % hopt: (0, ""),
                        "docker info --format {{.ServerVersion}}": (0, "29.1.3"),
                        "docker info --format {{.DockerRootDir}}": (0, str(tmp)),
                        "docker ps -a --format {{.Names}}": (0, ""),
                        "docker images --format {{.Repository}}:{{.Tag}} {{.ID}}": (0, "hopt-node:1 abc"),
                        "claude --version": (0, "2.1.330 (Claude Code)"), "codex --version": (0, "codex-cli 0.171.0"),
                        "codex login status": (0, "Logged in using ChatGPT"),
                        "timedatectl show -p NTPSynchronized --value": (0, "yes"),
                        "loginctl show-user me -p Linger": (0, "Linger=yes"), **(answers or {})}
        self.calls = []
        self.free = lambda path: 100 * GB
        self.dev = lambda path: 1
        self.ismount = lambda path: True
        self.size = lambda path: 1 * GB
        self.nofile = lambda: 65536
        self.load = lambda: (1.0, 8)
        self.sandbox = lambda cfg, hopt_root: None
        self.python = (3, 14, 0)

    def run(self, cmd, timeout=60):
        self.calls.append(cmd)
        line = " ".join(cmd)
        for key, value in self.answers.items():
            if line == key or line.startswith(key):
                return value
        return 127, "not found"


class PreflightTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        self.data = self.tmp / "data"
        self.data.mkdir()
        self.repo = self.tmp / "target"
        self.repo.mkdir()
        self.key = self.tmp / "anthropic.key"
        self.key.write_text("sk-secret-value\n")
        self.key.chmod(0o600)
        self.cfg = {"root": str(self.data / "study"), "harness": "owner__repo", "repo": str(self.repo),
                    "language": "Python", "goal": "g", "commit": "c" * 40, "seeds": [], "hopt_base_commit": "a" * 40,
                    "isolation": {"mode": "bwrap"}}
        self.config = self.write("config.json", self.cfg)
        self.host = FakeHost(self.tmp, answers={f"git -C {self.repo} rev-parse HEAD": (0, "c" * 40),
                                                f"git -C {self.repo} status": (0, "")})
        nover = patch("hopt.preflight.study_version", return_value=None)
        nover.start()
        self.addCleanup(nover.stop)

    def write(self, name, data):
        path = self.tmp / name
        path.write_text(json.dumps(data))
        return path

    def report(self, paths=None, **kw):
        return preflight.report(paths or [self.config], self.key, host=self.host, data_volume=str(self.data), **kw)

    def test_a_ready_machine_passes_and_never_prints_the_key(self):
        rep = self.report()
        self.assertTrue(rep["ok"], [c for c in rep["checks"] if c["status"] == "fail"])
        text = json.dumps(rep) + preflight.render(rep)
        self.assertNotIn("sk-secret", text)
        self.assertIn("not validated", by_id(rep, "cred.key-file")["detail"])
        self.assertEqual(by_id(rep, "version.snapshot")["status"], "skip")
        self.assertEqual({by_id(rep, i)["status"] for i in ("host.lease", "usage.snapshot")}, {"manual"})
        self.assertEqual(rep["docker_images"], ["hopt-node:1 abc"])
        self.assertFalse(any(c[0] in ("docker",) and c[1] in ("run", "pull", "build") for c in self.host.calls))

    def test_isolation_is_required_and_must_work_on_this_host(self):
        rep = self.report()
        self.assertEqual({by_id(rep, i)["status"] for i in ("isolation.mode", "isolation.sandbox", "isolation.layout")},
                         {"pass"})
        for spec in (None, {"mode": "none"}, {}):
            cfg = {k: v for k, v in self.cfg.items() if k != "isolation"} | ({} if spec is None else {"isolation": spec})
            rep = self.report([self.write("plain.json", cfg)])
            self.assertFalse(rep["ok"])
            self.assertEqual(by_id(rep, "isolation.mode")["status"], "fail")
            self.assertFalse([c for c in rep["checks"] if c["id"] == "isolation.sandbox"])
        self.host.sandbox = lambda cfg, hopt_root: "bwrap exited 1: setting up uid map: Permission denied"
        rep = self.report()
        self.assertEqual(by_id(rep, "isolation.sandbox")["status"], "fail")
        self.assertIn("uid map", by_id(rep, "isolation.sandbox")["detail"])

    def test_an_earlier_study_agents_could_read_fails_the_layout(self):
        run = self.data / "studies" / "new"
        old = self.data / "studies" / "old"
        (old / "study").mkdir(parents=True)
        cfg = {**self.cfg, "root": str(run / "study")}
        rep = self.report([self.write("new.json", cfg)])
        self.assertEqual(by_id(rep, "isolation.layout")["status"], "fail")
        self.assertIn(str(old), by_id(rep, "isolation.layout")["detail"])
        hidden = {**cfg, "isolation": {"mode": "bwrap", "hide": [str(old)]}}
        self.assertEqual(by_id(self.report([self.write("new.json", hidden)]), "isolation.layout")["status"], "pass")
        missing = {**cfg, "isolation": {"mode": "bwrap", "hide": [str(old), str(self.tmp / "gone")]}}
        self.assertIn("does not exist", by_id(self.report([self.write("new.json", missing)]), "isolation.layout")["detail"])

    def test_another_checkout_of_hopt_agents_could_read_fails_the_layout(self):
        """Review finding: worktrees of the HOpt repository carry the same documents and knowledge."""
        hopt, other = self.host.hopt_root, self.tmp / "hopt-wt"
        other.mkdir()
        self.host.answers[f"git -C {hopt} worktree list --porcelain"] = (
            0, f"worktree {hopt}\nHEAD {'a' * 40}\n\nworktree {other}\nHEAD {'a' * 40}\n")
        rep = self.report()
        self.assertEqual(by_id(rep, "isolation.layout")["status"], "fail")
        self.assertIn(str(other), by_id(rep, "isolation.layout")["detail"])
        hidden = {**self.cfg, "isolation": {"mode": "bwrap", "hide": [str(other)]}}
        self.assertEqual(by_id(self.report([self.write("config.json", hidden)]), "isolation.layout")["status"], "pass")

    def test_the_upstream_check_needs_gh_and_the_audit_needs_a_codex_login(self):
        self.assertEqual(by_id(self.report(), "upstream.gh")["status"], "skip")  # no GitHub origin
        self.host.answers[f"git -C {self.repo} remote get-url origin"] = (0, "https://github.com/acme/agent.git")
        self.host.answers["gh auth status"] = (1, "You are not logged into any GitHub hosts")
        rep = self.report()
        self.assertEqual(by_id(rep, "upstream.gh")["status"], "fail")
        self.assertFalse(rep["ok"])
        self.host.answers["gh auth status"] = (0, "Logged in to github.com")
        self.assertEqual(by_id(self.report(), "upstream.gh")["status"], "pass")
        self.host.answers["codex login status"] = (1, "Not logged in")
        self.assertEqual(by_id(self.report(), "cli.codex-login")["status"], "fail")
        self.assertEqual(by_id(self.report(stages=("C", "discovery", "A", "B")), "cli.codex-login")["status"], "warn")

    def test_key_file_mode_and_secret_environment_fail(self):
        self.key.chmod(0o644)
        self.host.env["ANTHROPIC_API_KEY"] = "sk-other"
        rep = self.report()
        self.assertEqual(by_id(rep, "cred.key-file")["status"], "fail")
        self.assertIn("644", by_id(rep, "cred.key-file")["detail"])
        self.assertEqual(by_id(rep, "cred.env")["status"], "fail")
        self.assertNotIn("sk-other", json.dumps(rep))
        (self.host.home / ".claude/.credentials.json").unlink()
        self.assertEqual(by_id(self.report(), "cred.login")["status"], "fail")

    def test_config_problems(self):
        bad = self.write("bad.json", {**self.cfg, "commit": "", "harness": "unknown__x", "seeds": [["/r", "h"]],
                                      "ceiling": {"sub_usd": -1, "minutes": 3}, "root": str(self.host.hopt_root / "s"),
                                      "assessment_api_usd_per_item": -1, "assessment_not_judged_after": 0})
        rep = self.report([bad])
        self.assertIn("commit", by_id(rep, "config.keys")["detail"])
        self.assertEqual(by_id(rep, "config.harness")["status"], "warn")
        self.assertEqual(by_id(rep, "config.seeds")["status"], "fail")  # the protocol requires seeds: []
        self.assertIn("minutes", by_id(rep, "config.ceiling")["detail"])
        self.assertIn("assessment_api_usd_per_item=-1", by_id(rep, "config.ceiling")["detail"])
        self.assertIn("assessment_not_judged_after=0", by_id(rep, "config.ceiling")["detail"])
        self.assertEqual(by_id(rep, "config.root")["status"], "fail")
        self.assertEqual(by_id(self.report([self.write("t.json", {**self.cfg, "harness": "a b"})]),
                               "config.harness")["status"], "fail")

    def test_the_completion_reserve_may_be_zero_and_must_stay_below_the_api_cap(self):
        def detail(ceiling, name):
            rep = self.report([self.write(name, {**self.cfg, "ceiling": ceiling})])
            return by_id(rep, "config.ceiling")["status"], by_id(rep, "config.ceiling")["detail"]
        self.assertEqual(detail({"completion_reserve_api_usd": 0}, "r0.json")[0], "pass")
        self.assertEqual(detail({"api_usd": 20, "completion_reserve_api_usd": 12}, "r1.json")[0], "pass")
        for ceiling in ({"completion_reserve_api_usd": 10}, {"api_usd": 1}, {"completion_reserve_api_usd": -1},
                        {"completion_reserve_api_usd": True}):
            with self.subTest(ceiling=ceiling):
                status, text = detail(ceiling, "bad.json")
                self.assertEqual(status, "fail")
                self.assertIn("completion_reserve_api_usd", text)

    def test_configs_that_differ_only_in_the_completion_reserve_are_different_protocols(self):
        from hopt import study

        def snapshot(cfg):
            return {"hopt": {"commit": "a" * 40, "tree_sha256": "t1"}, "agent": "opus", "ceiling": study._ceiling(cfg),
                    "assessment_api_usd": 5, "replay_models": ["h45", "h55"], "target": {"commit": cfg["commit"]},
                    "cli": {"claude": "2.1"}}
        fake = types.SimpleNamespace(snapshot=snapshot, problems=lambda cfg, snap=None: [])
        same = self.write("same.json", {**self.cfg, "root": str(self.data / "s2"), "harness": "h2",
                                        "ceiling": {"completion_reserve_api_usd": 1.5}})
        other = self.write("other.json", {**self.cfg, "root": str(self.data / "s3"), "harness": "h3",
                                          "ceiling": {"completion_reserve_api_usd": 0.5}})
        with patch("hopt.preflight.study_version", return_value=fake):
            self.assertEqual(by_id(self.report([self.config, same]), "version.protocol")["status"], "pass")
            self.assertEqual(by_id(self.report([self.config, other]), "version.protocol")["status"], "fail")

    def test_closed_stages_need_resume(self):
        (self.data / "study/C").mkdir(parents=True)
        (self.data / "study/C/stage.json").write_text("{}")
        self.assertEqual(by_id(self.report(), "config.closed")["status"], "fail")
        self.assertEqual(by_id(self.report(resume=True), "config.closed")["status"], "pass")

    def test_target_must_be_at_the_commit_and_clean(self):
        self.host.answers[f"git -C {self.repo} rev-parse HEAD"] = (0, "d" * 40)
        self.host.answers[f"git -C {self.repo} status"] = (0, " M src/x.py")
        detail = by_id(self.report(), "target.checkout")["detail"]
        self.assertIn("!= commit", detail)
        self.assertIn("1 tracked modification", detail)
        (self.repo / "uv.lock").write_text("")
        self.assertEqual(by_id(self.report(), "target.deps")["status"], "warn")
        (self.repo / ".venv").mkdir()
        self.assertEqual(by_id(self.report(), "target.deps")["status"], "pass")

    def test_storage_free_space_data_volume_and_fstab(self):
        root = self.data / "study"
        self.host.free = lambda path: 20 * GB
        rep = self.report()
        self.assertEqual(by_id(rep, "storage.study-free")["status"], "fail")
        self.assertEqual(by_id(rep, "storage.work-root")["status"], "fail")
        self.assertEqual(by_id(rep, "storage.root-free")["status"], "pass")
        self.assertEqual(by_id(rep, "storage.docker-root")["status"], "pass")
        self.host.free = lambda path: 10 * GB
        self.assertEqual(by_id(self.report(), "storage.docker-root")["status"], "fail")
        root.mkdir()
        self.host.free = lambda path: 100 * GB
        self.host.dev = lambda path: 2 if str(path) == str(self.data) else 1
        self.assertEqual(by_id(self.report(), "storage.data-volume")["status"], "fail")
        self.host.dev = lambda path: 1
        self.host.ismount = lambda path: False  # an empty directory where the volume should be mounted
        rep = self.report()
        self.assertIn("not a mount point", by_id(rep, "storage.data-volume")["detail"])
        self.assertEqual(by_id(rep, "storage.work-root")["status"], "fail")
        self.host.ismount = lambda path: True
        line = "{} 29 8:4 {} {} rw - xfs /dev/sda4 rw\n"
        mountinfo = (line.format(1, "/", "/") + line.format(2, "/", self.data)
                     + line.format(3, "/x/A", root / "A") + line.format(4, "/x/B", root / "B"))
        (self.host.proc / "self/mountinfo").write_text(mountinfo)
        (self.host.etc / "fstab").write_text(f"UUID=1 / ext3 defaults 0 1\nUUID=2 {self.data} xfs defaults 0 2\n"
                                             f"{self.data}/x/A {root}/A none bind 0 0\n")
        check = by_id(self.report(), "storage.fstab")
        self.assertEqual(check["status"], "fail")
        self.assertIn(f"{root}/B", check["detail"])
        self.assertNotIn(f"{root}/A,", check["detail"])
        with (self.host.etc / "fstab").open("a") as f:
            f.write(f"#{root}/B\n{self.data}/x/B {root}/B none bind 0 0\n")
        self.assertEqual(by_id(self.report(), "storage.fstab")["status"], "pass")

    def test_work_root_target_filesystem_and_space_summed_across_configs(self):
        work = self.host.home / "hopt-ga-work"
        self.host.dev = lambda path: 2 if str(path).startswith(str(self.host.home)) else 1
        check = by_id(self.report(), "storage.work-root")
        self.assertEqual(check["status"], "fail")
        self.assertIn("not created yet", check["detail"])
        self.host.dev = lambda path: 1
        work.mkdir()
        line = "{} 29 8:4 {} {} rw - xfs /dev/sda4 rw\n"
        (self.host.proc / "self/mountinfo").write_text(line.format(1, "/", "/") + line.format(2, "/ga", work))
        self.assertIn("not in /etc/fstab", by_id(self.report(), "storage.work-root")["detail"])
        (self.host.etc / "fstab").write_text(f"{self.data}/ga {work} none bind 0 0\n")
        self.assertEqual(by_id(self.report(), "storage.work-root")["status"], "pass")
        self.host.dev = lambda path: 3 if str(path) == str(self.repo) else 1
        self.assertEqual(by_id(self.report(), "storage.target-fs")["status"], "fail")
        self.host.dev = lambda path: 1
        # 8 x a 10 GB target per config, summed over two configs on one filesystem
        self.host.size = lambda path: 10 * GB
        other = self.write("other.json", {**self.cfg, "root": str(self.data / "s2"), "harness": "owner__repo2"})
        self.host.free = lambda path: 150 * GB
        self.assertEqual(by_id(self.report(), "storage.study-free")["status"], "pass")
        check = by_id(self.report([self.config, other]), "storage.study-free")
        self.assertEqual(check["status"], "fail")
        self.assertIn("need 160.0 GB", check["detail"])

    def test_mountinfo_unescapes_and_finds_the_holding_mount(self):
        mounts = preflight.parse_mountinfo("1 0 8:3 / / rw - ext3 /dev/sda3 rw\n"
                                           "2 1 8:4 /d /mnt/my\\040data rw shared:1 - xfs /dev/sda4 rw\n")
        self.assertEqual(mounts[1]["target"], "/mnt/my data")
        self.assertEqual(preflight.containing("/mnt/my data/s", mounts)["source"], "/dev/sda4")
        self.assertEqual(preflight.containing("/mnt/my datax", mounts)["target"], "/")
        self.assertEqual([m["target"] for m in preflight.study_mounts("/mnt/my data/s", mounts)], ["/mnt/my data"])

    def test_docker_needs_docker_host_and_reports_leftovers(self):
        self.host.answers["docker ps -a --format {{.Names}}"] = (0, "hopt-x-1\nother\n")
        check = by_id(self.report(), "docker.leftovers")
        self.assertEqual(check["status"], "warn")
        self.assertIn("hopt-x-1", check["detail"])
        self.assertNotIn("other", check["detail"])
        del self.host.env["DOCKER_HOST"]
        rep = self.report()
        self.assertEqual(by_id(rep, "docker.daemon")["status"], "fail")
        self.assertFalse(rep["ok"])

    def test_cli_autoupdate_and_codex_only_needed_for_audit(self):
        self.assertEqual(by_id(self.report(), "cli.autoupdate")["status"], "pass")
        del self.host.env["DISABLE_AUTOUPDATER"]
        rep = self.report()
        self.assertEqual(by_id(rep, "cli.autoupdate")["status"], "fail")
        self.assertFalse(rep["ok"])
        (self.host.home / ".claude/settings.json").write_text(json.dumps({"autoUpdates": False}))
        self.assertEqual(by_id(self.report(), "cli.autoupdate")["status"], "fail")
        (self.host.home / ".claude/settings.json").write_text(json.dumps({"env": {"DISABLE_AUTOUPDATER": "1"}}))
        self.assertEqual(by_id(self.report(), "cli.autoupdate")["status"], "pass")
        self.host.answers["codex --version"] = (127, "not found")
        self.assertEqual(by_id(self.report(), "cli.codex")["status"], "fail")
        self.assertEqual(by_id(self.report(stages=["C", "discovery", "A", "B"]), "cli.codex")["status"], "warn")

    def test_host_checks(self):
        self.host.answers["loginctl show-user me -p Linger"] = (0, "Linger=no")
        self.host.answers["timedatectl show -p NTPSynchronized --value"] = (0, "no")
        self.host.nofile = lambda: 1024
        self.host.python = (3, 12, 1)
        (self.host.etc / "apt/apt.conf.d/50unattended-upgrades").write_text(
            '//Unattended-Upgrade::Automatic-Reboot "true";\n')
        rep = self.report()
        for id, status in (("host.linger", "fail"), ("host.clock", "warn"), ("host.nofile", "fail"),
                           ("host.python", "fail"), ("host.reboot", "pass")):
            self.assertEqual(by_id(rep, id)["status"], status, id)
        (self.host.etc / "apt/apt.conf.d/99local").write_text('Unattended-Upgrade::Automatic-Reboot "true";\n')
        self.assertEqual(by_id(self.report(), "host.reboot")["status"], "fail")

    def test_usage_pause_is_detected_by_feature(self):
        self.assertEqual(by_id(self.report(), "usage.pause")["status"], "pass")
        with patch("hopt.preflight.importlib.import_module", return_value=types.SimpleNamespace()):
            self.assertEqual(preflight.check_usage()[0]["status"], "fail")

    def test_dirty_hopt_checkout_fails(self):
        self.host.answers[f"git -C {self.host.hopt_root} status --porcelain --untracked-files=normal"] = (
            0, " M hopt/study.py\n?? notes.txt\n?? hopt/new.py")
        check = by_id(self.report(), "version.clean")
        self.assertEqual(check["status"], "fail")
        self.assertIn("hopt/study.py", check["detail"])
        self.assertIn("hopt/new.py", check["detail"])
        self.assertNotIn("notes.txt", check["detail"])

    def test_version_snapshots_compare_base_commit_protocol_and_frozen_version(self):
        def snapshot(cfg):
            return {"hopt": {"commit": "a" * 40, "tree_sha256": "t1"}, "agent": cfg.get("agent", "opus"),
                    "ceiling": {"sub_usd": 300}, "assessment_api_usd": 5, "replay_models": ["h45", "h55"],
                    "target": {"commit": cfg["commit"]}, "cli": {"claude": "2.1"}}
        fake = types.SimpleNamespace(snapshot=snapshot, problems=lambda cfg, snap=None: cfg.get("problems", []))
        other = self.write("other.json", {**self.cfg, "root": str(self.data / "s2"), "harness": "owner__repo2",
                                          "commit": "e" * 40})
        with patch("hopt.preflight.study_version", return_value=fake):
            rep = self.report([self.config, other])
            self.assertEqual(by_id(rep, "version.base-commit")["status"], "pass")
            self.assertEqual(by_id(rep, "version.protocol")["status"], "pass")  # target commits differ per harness
            self.assertEqual(by_id(rep, "concurrency.plan")["status"], "warn")
            self.assertIn(str(self.config), rep["snapshots"])
            drift = self.write("drift.json", {**self.cfg, "root": str(self.data / "s3"), "harness": "h3",
                                              "agent": "sonnet", "problems": ["target dirty"], "hopt_base_commit": "b" * 40})
            rep = self.report([self.config, drift])
            self.assertIn("2 distinct hopt_base_commit", by_id(rep, "version.base-commit")["detail"])
            self.assertIn("is not the HOpt HEAD", by_id(rep, "version.base-commit")["detail"])
            self.assertEqual(by_id(rep, "version.protocol")["status"], "fail")
            self.assertEqual(by_id(rep, "version.problems", drift)["status"], "fail")
            seeded = self.write("seeded.json", {**self.cfg, "root": str(self.data / "s4"), "harness": "h4",
                                                "seeds": [["/r", "h"]]})
            self.assertEqual(by_id(self.report([self.config, seeded]), "version.protocol")["status"], "fail")
            # The judge's agent is protocol too; a config without one uses the default (hopt.study.AGENT).
            from hopt import study
            judged = self.write("judged.json", {**self.cfg, "root": str(self.data / "s5"), "harness": "h5",
                                                "assessor": {"cli": "codex", "model": "x"}})
            self.assertEqual(by_id(self.report([self.config, judged]), "version.protocol")["status"], "fail")
            default = self.write("default.json", {**self.cfg, "root": str(self.data / "s6"), "harness": "h6",
                                                  "assessor": study.AGENT})
            self.assertEqual(by_id(self.report([self.config, default]), "version.protocol")["status"], "pass")
            for n, change in enumerate(({"assessment_api_usd_per_item": 1.0}, {"assessment_not_judged_after": 3})):
                other_budget = self.write(f"budget{n}.json", {**self.cfg, "root": str(self.data / f"s7{n}"),
                                                              "harness": f"h7{n}", **change})
                self.assertEqual(by_id(self.report([self.config, other_budget]), "version.protocol")["status"], "fail")
            (self.data / "study").mkdir()
            frozen = {**snapshot(self.cfg), "cli": {"claude": "2.0"}}
            (self.data / "study/version.json").write_text(json.dumps(frozen))
            check = by_id(self.report(), "version.frozen")
            self.assertEqual(check["status"], "fail")
            self.assertIn("cli.claude", check["detail"])
            self.assertEqual(by_id(self.report(), "version.frozen-hopt")["status"], "pass")
            self.assertEqual(by_id(self.report(accept_change=True), "version.frozen")["status"], "warn")
            (self.data / "s2").mkdir()
            (self.data / "s2/version.json").write_text(json.dumps({**snapshot(self.cfg), "hopt": {"commit": "a" * 40,
                                                                                                  "tree_sha256": "t0"}}))
            check = by_id(self.report([self.config, other]), "version.frozen-hopt", other)
            self.assertEqual(check["status"], "fail")
            self.assertIn("tree_sha256", check["detail"])
            (self.data / "study/version.json").write_text(json.dumps(snapshot(self.cfg)))
            self.assertEqual(by_id(self.report(), "version.frozen")["status"], "pass")

    def test_frozen_version_uses_study_version_differences_and_never_accepted_fields(self):
        fake = types.SimpleNamespace(snapshot=lambda cfg: {"hopt": {"tree_sha256": "t"}}, problems=lambda cfg, snap: [],
                                     differences=lambda frozen, now: ["target.commit: \"a\" -> \"b\""],
                                     NEVER_ACCEPTED=("target.commit",))
        (self.data / "study").mkdir()
        (self.data / "study/version.json").write_text("{}")
        with patch("hopt.preflight.study_version", return_value=fake):
            check = by_id(self.report(accept_change=True), "version.frozen")
        self.assertEqual(check["status"], "fail")
        self.assertIn("target.commit", check["detail"])

    def test_shared_root_across_configs_fails(self):
        twin = self.write("twin.json", self.cfg)
        self.assertEqual(by_id(self.report([self.config, twin]), "concurrency.plan")["status"], "fail")

    def test_cli_json_and_exit_status(self):
        out = self.tmp / "report.json"
        with patch("hopt.preflight.Host", return_value=self.host), patch("builtins.print") as printed:
            code = preflight.main([str(self.config), "--key-file", str(self.key), "--json", "--out", str(out),
                                   "--data-volume", str(self.data)])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(printed.call_args[0][0])["ok"])
        self.assertTrue(json.loads(out.read_text())["ok"])
        self.host.free = lambda path: 1 * GB
        with patch("hopt.preflight.Host", return_value=self.host), patch("builtins.print"):
            self.assertEqual(preflight.main([str(self.config), "--key-file", str(self.key),
                                             "--data-volume", str(self.data)]), 1)


if __name__ == "__main__":
    unittest.main()
