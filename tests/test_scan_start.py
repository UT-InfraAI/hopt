"""Run IDs, selected revisions and local validation before any checkout."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from hopt import sweep


class ScanStartTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "knowledge").mkdir()
        (self.root / "knowledge/rulebook.json").write_text('{"rules":[]}')
        self.enterContext(patch.object(sweep, "ROOT", self.root))
        self.run = self.enterContext(patch.object(sweep, "run_sweep", return_value={}))
        self.resolve = self.enterContext(patch("hopt.targets.resolve"))
        self.entry = {"name": "demo__project", "repo": "demo/project", "commit": "a" * 40}
        self.resolve.return_value = self.entry

    def scan(self, *flags):
        self.assertEqual(sweep.main(["scan", "demo/project", *flags]), 0)
        return self.run.call_args.args[1]

    def test_default_id_follows_revision_and_same_revision_resumes(self):
        path = self.scan()
        self.assertEqual(self.scan(), path)
        self.resolve.return_value = dict(self.entry, commit="b" * 40)
        new = self.scan()
        self.assertNotEqual(path, new)
        self.assertEqual(json.loads((new / "harnesses.json").read_text())[0]["commit"], "b" * 40)

    def test_named_run_cannot_silently_switch_commits(self):
        self.scan("--id", "first")
        self.resolve.return_value = dict(self.entry, commit="b" * 40)
        with self.assertRaises(SystemExit):
            self.scan("--id", "first")
        self.run.assert_called_once()

    def test_unusable_key_files_and_invalid_names_stop_before_lookup(self):
        for flags in (["--anthropic-key-file", str(self.root)], ["--id", "../outside"]):
            with self.assertRaises(SystemExit):
                self.scan(*flags)
        self.resolve.assert_not_called()

    def test_only_explicit_key_reaches_measurement(self):
        self.scan()
        self.assertIsNone(self.run.call_args.kwargs["api_key"])
        key = self.root / "test.key"
        key.write_text("offline-sentinel")
        key.chmod(0o600)
        path = self.scan("--anthropic-key-file", str(key))
        self.assertEqual(self.run.call_args.kwargs["api_key"], "offline-sentinel")
        for f in path.glob("*.json"):
            self.assertNotIn("offline-sentinel", f.read_text())
