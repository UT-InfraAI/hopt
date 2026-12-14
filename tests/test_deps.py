import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest.mock

from tests.helpers import init_git_repo
from hopt import deps


def status(repo):
    return subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True).stdout


class DepsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.repo = init_git_repo(self.tmp / "main")

    def test_the_first_lockfile_picks_the_install_command(self):
        self.assertIsNone(deps.command_for(self.repo))
        (self.repo / "package-lock.json").write_text("{}")
        (self.repo / "pnpm-lock.yaml").write_text("")
        lockfile, command = deps.command_for(self.repo)
        self.assertEqual(lockfile, "pnpm-lock.yaml")
        self.assertIn("--store-dir /work/.pnpm-store", command)  # the store stays inside the shared checkout

    def test_a_python_harness_installs_its_python_dependencies_not_its_web_ui(self):
        (self.repo / "pnpm-lock.yaml").write_text("")
        (self.repo / "pyproject.toml").write_text("[project]\nname='x'\n")
        self.assertEqual(deps.command_for(self.repo, "Python"), ("pyproject.toml", "pip install -e ."))
        (self.repo / "uv.lock").write_text("")
        self.assertEqual(deps.command_for(self.repo, "Python"), ("uv.lock", "uv sync --frozen"))
        self.assertEqual(deps.command_for(self.repo, "TypeScript")[0], "pnpm-lock.yaml")

    def test_installed_dependencies_do_not_make_the_checkout_dirty(self):
        (self.repo / "node_modules" / "x").mkdir(parents=True)
        (self.repo / "node_modules" / "x" / "index.js").write_text("1\n")
        (self.repo / ".pnpm-store").mkdir()
        (self.repo / ".pnpm-store" / "blob").write_text("1\n")
        self.assertTrue(status(self.repo))  # git does not list empty folders, so they hold a file
        deps.exclude(self.repo)
        deps.exclude(self.repo)  # idempotent
        self.assertEqual(status(self.repo), "")
        exclude = (self.repo / ".git" / "info" / "exclude").read_text()
        self.assertEqual(exclude.count("node_modules/"), 1)

    def test_install_runs_once_in_the_main_checkout_and_is_reused(self):
        (self.repo / "package-lock.json").write_text("{}")
        record = self.tmp / "inv" / "deps.json"
        done = subprocess.CompletedProcess([], 0, "added 3 packages", "")
        with unittest.mock.patch.multiple("hopt.containers", start=unittest.mock.DEFAULT, stop=unittest.mock.DEFAULT) \
                as docker, unittest.mock.patch.object(deps, "_exec", return_value=done) as run:
            docker["start"].return_value = "hopt-h-deps"
            first = deps.install(self.repo, "h", "TypeScript", record)
            second = deps.install(self.repo, "h", "TypeScript", record)
        self.assertEqual(run.call_count, 1)
        run.assert_called_once_with("hopt-h-deps", "npm ci")
        docker["start"].assert_called_once_with("h-deps", self.repo, "TypeScript")
        docker["stop"].assert_called_once_with("h-deps")
        self.assertEqual((first["returncode"], first["lockfile"]), (0, "package-lock.json"))
        self.assertEqual(first, second)
        self.assertEqual(json.loads(record.read_text())["command"], "npm ci")

    def test_without_a_lockfile_nothing_runs(self):
        with unittest.mock.patch.object(deps, "_exec") as run:
            result = deps.install(self.repo, "h", "Python", self.tmp / "deps.json")
        run.assert_not_called()
        self.assertIsNone(result["command"])

    def test_a_clone_shares_the_installed_dependencies_and_is_reset_when_reused(self):
        (self.repo / "node_modules" / "lib").mkdir(parents=True)
        (self.repo / "node_modules" / "lib" / "index.js").write_text("module.exports = 1\n")
        deps.exclude(self.repo)
        clone = deps.clone(self.repo, self.tmp / "slots" / "x1" / "main")
        self.assertEqual((clone / "node_modules" / "lib" / "index.js").read_text(), "module.exports = 1\n")
        self.assertEqual(status(clone), "")
        head = lambda r: subprocess.run(["git", "-C", str(r), "rev-parse", "HEAD"],  # noqa: E731
                                        capture_output=True, text=True).stdout
        self.assertEqual(head(clone), head(self.repo))
        (clone / "agent.py").write_text("changed\n")  # an interrupted Executor left a change behind
        (clone / "stray.py").write_text("x\n")
        again = deps.clone(self.repo, clone)
        self.assertEqual(status(again), "")
        self.assertTrue((again / "node_modules" / "lib" / "index.js").exists())  # ignored dependencies stay
        self.assertEqual(status(self.repo), "")  # the main checkout is never touched


class FreshCloneTests(unittest.TestCase):
    def test_a_fresh_clone_drops_ignored_build_output_from_an_earlier_run(self):
        tmp = Path(tempfile.mkdtemp()).resolve()
        repo = init_git_repo(tmp / "main")
        (repo / "node_modules").mkdir()
        (repo / "node_modules" / "dep.js").write_text("1\n")
        deps.exclude(repo)
        (repo / ".git" / "info" / "exclude").write_text((repo / ".git" / "info" / "exclude").read_text() + "dist/\n")
        slot = deps.clone(repo, tmp / "slot" / "main")
        (slot / "dist").mkdir()
        (slot / "dist" / "bundle.js").write_text("built from a patched tree\n")
        reused = deps.clone(repo, slot)
        self.assertTrue((reused / "dist" / "bundle.js").exists())  # a plain reuse keeps ignored output
        fresh = deps.clone(repo, slot, fresh=True)
        self.assertFalse((fresh / "dist").exists())
        self.assertTrue((fresh / "node_modules" / "dep.js").exists())  # shared dependencies come back with it


class CopyCommandTests(unittest.TestCase):
    """The clone copies with the cp on PATH: GNU cp reflinks where the filesystem can, BSD cp clones on APFS, and a
    failing cp falls back to copytree. Either way symlinks stay links and the layout matches the source."""

    def setUp(self):
        deps._gnu_cp.cache_clear()
        self.addCleanup(deps._gnu_cp.cache_clear)
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.source = self.tmp / "main"
        (self.source / ".git").mkdir(parents=True)  # a main checkout (a .git folder), so clone copies it
        (self.source / "node_modules" / "lib").mkdir(parents=True)
        (self.source / "node_modules" / "lib" / "index.js").write_text("1\n")
        os.symlink("lib/index.js", self.source / "node_modules" / "entry.js")
        os.symlink("/nonexistent/outside", self.source / "node_modules" / "dangling")
        os.symlink("node_modules/lib", self.source / "libdir")

    def assert_same_tree(self, dest):
        self.assertEqual((dest / "node_modules" / "lib" / "index.js").read_text(), "1\n")
        for link, target in (("node_modules/entry.js", "lib/index.js"), ("node_modules/dangling", "/nonexistent/outside"),
                             ("libdir", "node_modules/lib")):
            self.assertTrue((dest / link).is_symlink(), link)  # copied as a link, not followed
            self.assertEqual(os.readlink(dest / link), target)
        self.assertFalse((dest / "main").exists())  # not nested into dest
        listing = lambda root: sorted(str(p.relative_to(root)) for p in root.rglob("*"))  # noqa: E731
        self.assertEqual(listing(dest), listing(self.source))

    def test_gnu_cp_reflinks_where_it_can_and_bsd_cp_clones(self):
        with unittest.mock.patch.object(deps, "_gnu_cp", return_value=True):
            gnu = deps._cp_command("s", "d")
        with unittest.mock.patch.object(deps, "_gnu_cp", return_value=False):
            bsd = deps._cp_command("s", "d")
        self.assertEqual(gnu, ["cp", "-R", "-P", "--preserve=mode,timestamps", "--reflink=auto", "s", "d"])
        self.assertEqual(bsd, ["cp", "-c", "-R", "-P", "s", "d"])

    def test_the_cp_on_path_is_detected_by_its_version_output(self):
        gnu = subprocess.CompletedProcess([], 0, "cp (GNU coreutils) 9.4\n", "")
        bsd = subprocess.CompletedProcess([], 64, "", "cp: illegal option -- -\n")
        with unittest.mock.patch.object(deps.subprocess, "run", return_value=gnu):
            self.assertTrue(deps._gnu_cp())
        deps._gnu_cp.cache_clear()
        with unittest.mock.patch.object(deps.subprocess, "run", return_value=bsd):
            self.assertFalse(deps._gnu_cp())
        deps._gnu_cp.cache_clear()
        with unittest.mock.patch.object(deps.subprocess, "run", side_effect=FileNotFoundError):
            self.assertFalse(deps._gnu_cp())

    def test_the_real_cp_keeps_symlinks_and_the_layout(self):
        dest = deps.clone(self.source, self.tmp / "slot" / "main")
        self.assert_same_tree(dest)

    def test_a_failed_cp_falls_back_to_copytree_over_its_partial_output(self):
        real = subprocess.run

        def failing_cp(argv, **kwargs):
            if argv[0] != "cp":
                return real(argv, **kwargs)
            dest = Path(argv[-1])  # like BSD cp -c off APFS: some of the tree is made, then it fails
            (dest / "node_modules").mkdir(parents=True)
            (dest / "node_modules" / "half.js").write_text("partial\n")
            return subprocess.CompletedProcess(argv, 1, "", "clonefile failed")

        dest = self.tmp / "slot" / "main"
        with unittest.mock.patch.object(deps, "_gnu_cp", return_value=False), \
                unittest.mock.patch.object(deps.subprocess, "run", side_effect=failing_cp) as run:
            deps.clone(self.source, dest)
        self.assertTrue(any(call.args[0][0] == "cp" for call in run.call_args_list))
        self.assertFalse((dest / "node_modules" / "half.js").exists())
        self.assert_same_tree(dest)

    def test_a_leftover_partial_copy_is_replaced_not_nested_into(self):
        dest = self.tmp / "slot" / "main"
        (dest / "node_modules").mkdir(parents=True)  # an earlier copy was interrupted before .git arrived
        (dest / "node_modules" / "half.js").write_text("partial\n")
        deps.clone(self.source, dest)
        self.assertFalse((dest / "node_modules" / "half.js").exists())
        self.assert_same_tree(dest)


if __name__ == "__main__":
    unittest.main()
