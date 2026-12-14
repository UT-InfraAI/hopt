"""hopt.package_check: the assessment's free checks, given to producing agents so they fix format problems themselves.
Each failure below happened to a pilot package that followed the prose contract and still failed the evaluator."""
import contextlib
import json
from pathlib import Path
from unittest.mock import patch

from hopt import package_check, repro, three_arm
from tests.test_staging import PackageFixture


class PackageCheckTests(PackageFixture):
    def setUp(self):
        super().setUp()
        self.pilot_shaped = self.package
        self.package = self.make_package(self.tmp / "conforming", "#!/bin/sh\ngrep -q request agent.py\n",
                                         force_add=False)

    def check(self):
        out = self.tmp / "check"
        with contextlib.ExitStack() as stack:
            for p in self.local_checks(out):
                stack.enter_context(p)
            return package_check.check(self.package, self.base, "Python", out)

    def problems(self):
        return " | ".join(self.check()["problems"])

    def test_a_conforming_package_passes_every_free_check(self):
        report = self.check()
        self.assertEqual(report["problems"], [])
        self.assertTrue(report["ok"])
        self.assertTrue(report["checks"]["rerun"]["ok"])
        self.assertEqual(report["checks"]["tests"]["returncode"], 0)

    def test_the_target_clones_are_removed_after_the_check_even_when_it_fails(self):
        self.assertTrue(self.check()["ok"])
        out = self.tmp / "check"
        for part in ("rerun", "tests"):
            self.assertEqual({p.name for p in (out / part / self.base.name).iterdir()} - three_arm.CLONE_KEEP, set())
        self.assertTrue((out / "checks.json").is_file())

        def crash(package, base, out, *args, **kwargs):
            (Path(out) / "tests" / Path(base).name / "node_modules").mkdir(parents=True)
            raise RuntimeError("docker died")
        failed = self.tmp / "failed"
        with patch("hopt.three_arm.assess_package", side_effect=crash), self.assertRaises(RuntimeError):
            package_check.check(self.package, self.base, "Python", failed)
        self.assertFalse((failed / "tests" / self.base.name / "node_modules").exists())

    def test_a_wrapped_capture_is_named_as_not_a_raw_request_body(self):
        path = self.package / "requests" / "bug-3.json"
        path.write_text(json.dumps({"body": json.loads(path.read_text()), "headers": {}, "label": "bug"}))
        self.assertIn("bug-3.json is not a raw Messages request body", self.problems())

    def test_files_under_the_work_folder_in_the_patch_are_named(self):
        self.package = self.pilot_shaped
        self.assertIn(f"patch.diff adds {repro.WORK}/regression.sh", self.problems())

    def test_url_media_is_named_because_it_can_never_be_measured(self):
        path = self.package / "requests" / "fixed-2.json"
        body = json.loads(path.read_text())
        body["messages"][0]["content"] = [{"type": "image", "source": {"type": "url", "url": "https://x/y.png"}}]
        path.write_text(json.dumps(body))
        self.assertIn("fixed-2.json has URL media", self.problems())

    def test_a_url_in_a_tool_call_is_text_the_meter_can_bound_not_media(self):
        path = self.package / "requests" / "fixed-2.json"
        body = json.loads(path.read_text())
        body["messages"][0]["content"] = [{"type": "tool_use", "id": "t", "name": "webfetch", "input": {"url": "https://x"}}]
        path.write_text(json.dumps(body))
        self.assertFalse([p for p in self.problems() if "URL media" in p])

    def test_missing_deliverables_and_too_few_requests_are_named(self):
        (self.package / "work" / "PR.md").unlink()
        for arm in ("bug", "fixed"):
            (self.package / "requests" / f"{arm}-12.json").unlink()
            (self.package / "requests" / f"{arm}-12.headers.json").unlink()
        problems = self.problems()
        self.assertIn("missing work/PR.md", problems)
        self.assertIn("11 paired requests; at least 12", problems)

    def test_the_command_line_prints_json_and_fails_on_problems(self):
        (self.package / "work" / "README.md").unlink()
        out = self.tmp / "cli"
        with contextlib.ExitStack() as stack:
            for p in self.local_checks(out):
                stack.enter_context(p)
            code = package_check.main([str(self.package), "--base", str(self.base), "--language", "Python",
                                       "--out", str(out)])
        self.assertEqual(code, 1)

    def test_nested_docs_are_used_by_the_actual_free_assessment(self):
        work = self.package / 'work'
        (work / 'work').mkdir()
        for name in ('PR.md', 'README.md'):
            (work / name).rename(work / 'work' / name)
        result = self.check()
        self.assertTrue(result['ok'], result['problems'])
        self.assertEqual(result['checks']['required_files']['work/PR.md'], 'work/work/PR.md')

    def test_declared_parent_is_lineage_only_and_never_the_rerun_baseline(self):
        # Protocol 4.1: bug captures come from the unmodified pinned commit. A declared parent is recorded, never
        # applied to the baseline, so captures built on the parent cannot bind and the problem says why.
        import hashlib
        from unittest.mock import patch
        from hopt import three_arm, verification
        from tests.test_staging import git
        work = self.package / 'work'
        driver = (work / 'run.sh').read_text().replace(
            'system = "stable system prompt "',
            'system = ("parent " if "# parent" in pathlib.Path("agent.py").read_text() else "base ") + "stable system prompt "')
        (work / 'run.sh').write_text(driver)
        tree = self.tmp / 'tree-conforming'
        original = (self.base / 'agent.py').read_text()
        (tree / 'agent.py').write_text(original + '\n# parent\n')
        parent = work / 'parent.diff'
        parent.write_text(git(tree, 'diff', 'HEAD', '--', 'agent.py'))
        (tree / 'agent.py').write_text(original.replace('clock()', '""') + '\n# parent\n')
        (self.package / 'patch.diff').write_text(git(tree, 'diff', 'HEAD', '--', 'agent.py'))
        for path in (self.package / 'requests').glob('*.json'):
            if '.headers.' not in path.name:
                body = json.loads(path.read_text())
                body['system'][0]['text'] = 'parent ' + body['system'][0]['text']
                path.write_text(json.dumps(body))
        three_arm.save(self.package / 'baseline.json', {
            'patch': 'work/parent.diff', 'sha256': hashlib.sha256(parent.read_bytes()).hexdigest(), 'source_id': 'p'})
        rerun = verification.rerun_package
        with patch.object(verification, 'rerun_package', side_effect=rerun) as spy:
            result = self.check()
        self.assertNotIn('parent_patch', spy.call_args.kwargs)
        self.assertFalse(result['ok'])
        self.assertFalse(result['checks']['rerun']['ok'])
        self.assertIn('parent is recorded as lineage only', ' '.join(result['problems']))
        lineage = result['checks']['lineage']
        self.assertEqual((lineage['credited'], lineage['readiness_baseline']), (False, 'pinned-unmodified'))
        self.assertEqual(lineage['declared_parent']['source_id'], 'p')

    def test_stacked_package_with_pinned_captures_passes_and_keeps_its_lineage(self):
        import hashlib
        from hopt import three_arm
        parent = self.package / 'work' / 'parent.diff'
        parent.write_text('diff --git a/x b/x\n')
        three_arm.save(self.package / 'baseline.json', {
            'patch': 'work/parent.diff', 'sha256': hashlib.sha256(parent.read_bytes()).hexdigest()})
        result = self.check()
        self.assertTrue(result['ok'], result['problems'])
        self.assertEqual(result['checks']['lineage']['declared_parent']['patch'], 'work/parent.diff')

    def test_every_format_problem_is_reported_together(self):
        (self.package / 'work' / 'PR.md').unlink()
        three_arm_save = __import__('hopt.three_arm', fromlist=['save']).save
        three_arm_save(self.package / 'baseline.json', {'patch': '../outside', 'sha256': 'x'})
        problems = self.problems()
        self.assertIn('missing work/PR.md', problems)
        self.assertIn('baseline patch must be a relative path', problems)
        self.assertIn('baseline sha256 is not 64', problems)

    def test_a_symlink_anywhere_is_refused_before_anything_is_read(self):
        import os
        os.symlink('/etc/hosts', self.package / 'work' / 'notes.txt')
        report = self.check()
        self.assertFalse(report['ok'])
        self.assertIn('package tree refused', ' '.join(report['problems']))
        self.assertNotIn('rerun', report['checks'])

    def test_package_root_symlink_is_not_resolved_before_validation(self):
        link = self.tmp / 'linked-package'
        link.symlink_to(self.package, target_is_directory=True)
        report = package_check.check(link, self.base, 'Python', self.tmp / 'root-link-check')
        self.assertFalse(report['ok'])
        self.assertIn('package tree refused', ' '.join(report['problems']))
        self.assertNotIn('rerun', report['checks'])
