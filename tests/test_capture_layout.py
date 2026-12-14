import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hopt import repro, verification


class CaptureLayoutTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve()
        self.nested = self.folder / "work/submissions/candidate"
        self.requests = self.nested / "requests"
        self.requests.mkdir(parents=True)
        (self.nested / "work").mkdir()
        (self.nested / "work/run.sh").write_text("exit 0\n")
        (self.nested / "work/run.sh").chmod(0o755)
        for base in (self.folder, self.nested):
            (base / "patch.diff").write_text("same patch\n")
        refs = {"wire_format": "anthropic-messages"}
        for arm in ("bug", "fixed"):
            refs[f"{arm}_requests"] = []
            for i in range(1, 13):
                name = f"{arm}-{i}.json"
                (self.requests / name).write_text(json.dumps({"model": "test", "messages": [
                    {"role": "user", "content": str(i)}]}))
                (self.requests / f"{arm}-{i}.headers.json").write_text("{}")
                refs[f"{arm}_requests"].append("/work/.hopt-repro/submissions/candidate/requests/" + name)
        self.execution = {"captures": refs, "reproduced": "yes", "variant": {"made": True}}
        (self.folder / "result.json").write_text(json.dumps(self.execution))
        (self.nested / "labels.json").write_text(json.dumps({arm: ["main"] * 12 for arm in ("bug", "fixed")}))

    def test_host_checks_use_declared_nested_package_without_changing_original(self):
        original = {str(p.relative_to(self.folder)): p.read_bytes() for p in self.folder.rglob("*") if p.is_file()}
        report = {}
        with patch.object(verification, "patch_check", return_value={"ok": True}):
            verification._package_checks(report, self.execution, self.folder, self.folder,
                                         "anthropic-messages", False)
        canonical = Path(report["package"])
        self.assertEqual(report["checks"]["isolation"]["counts"], {"bug": 12, "fixed": 12})
        self.assertEqual(canonical, self.folder / "canonical-package")
        self.assertEqual((canonical / "work/run.sh").stat().st_mode & 0o111, 0o111)
        self.assertEqual((canonical / "requests/labels.json").read_bytes(), (self.nested / "labels.json").read_bytes())
        for name, data in original.items():
            self.assertEqual((self.folder / name).read_bytes(), data)
        manifest = json.loads((canonical / "capture-layout.json").read_text())
        for name, item in manifest.items():
            self.assertEqual((canonical / name).read_bytes(), (self.folder / item["source"]).read_bytes())
        self.assertEqual(repro.canonical_package(self.folder, self.execution), canonical)
        (canonical / "requests/bug-1.json").write_text("changed")
        with self.assertRaisesRegex(ValueError, "Canonical package changed"):
            repro.canonical_package(self.folder, self.execution)

    def test_existing_flat_captures_are_not_replaced(self):
        (self.folder / "requests").mkdir()
        (self.folder / "requests/bug-1.json").write_text("{}")
        self.assertEqual(repro.canonical_package(self.folder, self.execution), self.folder)

    def test_missing_header_or_different_patch_is_not_promoted(self):
        header = self.requests / "bug-1.headers.json"
        header.unlink()
        self.assertEqual(repro.canonical_package(self.folder, self.execution), self.folder)
        header.write_text("{}")
        (self.nested / "patch.diff").write_text("another change")
        self.assertEqual(repro.canonical_package(self.folder, self.execution), self.folder)
        self.assertFalse((self.folder / "canonical-package").exists())

    def test_ambiguous_or_escaping_references_are_not_promoted(self):
        refs = self.execution["captures"]["bug_requests"]
        original = refs[0]
        for value in ("/etc/bug-1.json", original.replace("submissions/", "../submissions/"),
                      original.replace("candidate/", "another/"), original.replace("bug-1", "bug-2")):
            with self.subTest(value=value):
                refs[0] = value
                self.assertEqual(repro.canonical_package(self.folder, self.execution), self.folder)

    def test_symlink_and_conflicting_metadata_are_not_promoted(self):
        link = self.nested / "work/link"
        link.symlink_to(self.folder / "result.json")
        self.assertEqual(repro.canonical_package(self.folder, self.execution), self.folder)
        link.unlink()
        (self.requests / "labels.json").write_text("{}")
        self.assertEqual(repro.canonical_package(self.folder, self.execution), self.folder)
