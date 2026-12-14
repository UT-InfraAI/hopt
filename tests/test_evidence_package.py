"""hopt.evidence_package: tree validation, exact copies, anchored documents and lineage metadata. Offline only.

Real-fixture tests read the frozen 2026-11-14 packages read-only (metadata and bytes) and write only into temporary
folders; they skip when the frozen study is absent."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from hopt import evidence_package as ep

ROOT = Path(__file__).resolve().parents[1]
STUDY = ROOT / 'work/deepseek-go-abc-20261114/study'
HARVEST = {'B': STUDY / 'B/production/submission/work/harvest', 'C': STUDY / 'C/production/submission/work/harvest'}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write(root, files, executable=()):
    for rel, content in files.items():
        path = Path(root, rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode() if isinstance(content, str) else content)
        if rel in executable:
            path.chmod(0o755)
    return Path(root)


def package(root, extra=None, drop=()):
    files = {'patch.diff': 'diff --git a/x b/x\n', 'requests/bug-1.json': '{"model":"m","messages":[]}',
             'requests/fixed-1.json': '{"model":"m","messages":[]}', 'result.json': '{}',
             'work/run.sh': '#!/bin/sh\necho run\n', 'work/regression.sh': '#!/bin/sh\necho ok\n',
             'work/PR.md': 'pr\n', 'work/README.md': 'readme\n'} | (extra or {})
    for rel in drop:
        files.pop(rel)
    return write(root, files, executable={'work/run.sh', 'work/regression.sh'})


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.pkg = package(self.tmp / 'pkg')
        self.outside = write(self.tmp / 'outside', {'secret.txt': 'credential\n', 'dir/PR.md': 'evil pr\n'})


class TreeValidation(Base):
    def assert_rejected(self, tag, rel):
        errors = ep.validate_tree(self.pkg)
        self.assertTrue(any(e.startswith('symlink') and tag in e and rel in e for e in errors), errors)
        with self.assertRaises(ep.EvidenceError):
            ep.copy_evidence(self.pkg, self.tmp / 'copy')
        self.assertFalse((self.tmp / 'copy').exists())
        report = ep.check_package(self.pkg)
        self.assertFalse(report['ok'])
        self.assertIsNone(report['documents'])  # nothing was read past an invalid tree

    def test_clean_package_validates(self):
        self.assertEqual(ep.validate_tree(self.pkg), [])
        self.assertTrue(ep.check_package(self.pkg)['ok'])

    def test_internal_file_symlink(self):
        os.symlink('PR.md', self.pkg / 'work/notes.md')
        self.assert_rejected('internal', 'work/notes.md')

    def test_internal_dir_symlink(self):
        os.symlink('../requests', self.pkg / 'work/reqs')
        self.assert_rejected('dir', 'work/reqs')

    def test_external_absolute_symlink(self):
        os.symlink(self.outside / 'secret.txt', self.pkg / 'work/secret.txt')
        self.assert_rejected('external', 'work/secret.txt')

    def test_external_relative_symlink(self):
        os.symlink('../../outside/secret.txt', self.pkg / 'work/secret.txt')
        self.assert_rejected('external', 'work/secret.txt')

    def test_dangling_symlink(self):
        os.symlink('nowhere.txt', self.pkg / 'work/gone.txt')
        self.assert_rejected('dangling', 'work/gone.txt')

    def test_chained_internal_symlink(self):
        os.symlink('PR.md', self.pkg / 'work/a.md')
        os.symlink('a.md', self.pkg / 'work/b.md')
        self.assert_rejected('chained', 'work/b.md')

    def test_chained_symlink_that_escapes(self):
        os.symlink(self.outside / 'secret.txt', self.pkg / 'work/hop1')
        os.symlink('hop1', self.pkg / 'work/hop2')
        errors = ep.validate_tree(self.pkg)
        self.assertTrue(any('work/hop2' in e and 'chained' in e and 'external' in e for e in errors), errors)

    def test_symlink_outside_allowlisted_names_still_rejects(self):
        (self.pkg / 'session').mkdir()
        os.symlink(self.outside / 'secret.txt', self.pkg / 'session/key')
        self.assert_rejected('external', 'session/key')

    def test_package_root_symlink(self):
        os.symlink(self.pkg, self.tmp / 'alias')
        self.assertIn('not a real directory', ep.validate_tree(self.tmp / 'alias')[0])

    def test_hard_link_from_outside(self):
        os.link(self.outside / 'secret.txt', self.pkg / 'work/secret.txt')
        self.assertIn('hard-linked file: work/secret.txt', ep.validate_tree(self.pkg))
        with self.assertRaises(ep.EvidenceError):
            ep.copy_evidence(self.pkg, self.tmp / 'copy')

    def test_special_file(self):
        os.mkfifo(self.pkg / 'work/pipe')
        self.assertIn('special file: work/pipe', ep.validate_tree(self.pkg))

    def test_errors_accumulate_across_entries(self):
        os.symlink(self.outside / 'secret.txt', self.pkg / 'work/a')
        os.symlink('nowhere', self.pkg / 'requests/b')
        self.assertEqual(len(ep.validate_tree(self.pkg)), 2)


class EscapingWorkWorkSymlink(Base):
    """Parent finding: design simulate_docs.py checked d.relative_to(package).parents against cwd."""

    def setUp(self):
        super().setUp()
        for rel in ('work/PR.md', 'work/README.md'):
            (self.pkg / rel).unlink()
        os.symlink(self.outside / 'dir', self.pkg / 'work/work')

    def test_the_draft_simulator_filter_accepted_it(self):
        cwd = os.getcwd()
        os.chdir(self.tmp)  # any cwd that has no work/work symlink of its own
        self.addCleanup(os.chdir, cwd)
        d = self.pkg / 'work/work/PR.md'
        accepted = d.is_file() and not any(x.is_symlink() for x in [d, *d.relative_to(self.pkg).parents]
                                           if str(x) != '.')
        self.assertTrue(accepted)  # the counterexample, kept to show why the anchored check exists

    def test_anchored_resolution_drops_it(self):
        docs, errors = ep.resolve_documents(self.pkg)
        self.assertIsNone(docs['work/PR.md'])
        self.assertIn('missing work/PR.md', errors)
        self.assertTrue(ep.has_link_component(self.pkg, 'work/work/PR.md'))

    def test_full_tree_validation_rejects_it_before_reads(self):
        report = ep.check_package(self.pkg)
        self.assertTrue(any('external' in e and 'work/work' in e for e in report['errors']))
        self.assertIsNone(report['documents'])


class Documents(Base):
    def resolve(self):
        return ep.resolve_documents(self.pkg)

    def test_flat_wins(self):
        write(self.pkg, {'work/work/PR.md': 'other\n'})
        docs, errors = self.resolve()
        self.assertEqual((docs['work/PR.md']['path'], errors), ('work/PR.md', []))

    def test_identical_snapshot_copies_collapse(self):
        (self.pkg / 'work/PR.md').unlink()
        run = (self.pkg / 'work/run.sh').read_text()
        write(self.pkg, {'work/work/PR.md': 'same\n', 'work/work/run.sh': run,
                         'work/submissions/R1/work/PR.md': 'same\n', 'work/submissions/R1/work/run.sh': run})
        docs, errors = self.resolve()
        self.assertEqual(errors, [])
        self.assertEqual(docs['work/PR.md']['path'], 'work/work/PR.md')
        self.assertEqual(docs['work/PR.md']['candidates'], ['work/work/PR.md', 'work/submissions/R1/work/PR.md'])
        self.assertEqual(docs['work/PR.md']['sha256'], sha(b'same\n'))

    def test_differing_snapshot_copies_are_ambiguous(self):
        (self.pkg / 'work/PR.md').unlink()
        write(self.pkg, {'work/work/PR.md': 'one\n', 'work/submissions/R1/work/PR.md': 'two\n'})
        docs, errors = self.resolve()
        self.assertIsNone(docs['work/PR.md'])
        self.assertEqual(len(errors), 1)
        self.assertTrue(errors[0].startswith('ambiguous package document: work/PR.md'))

    def test_copy_beside_a_divergent_driver_is_dropped(self):
        (self.pkg / 'work/PR.md').unlink()
        write(self.pkg, {'work/submissions/R9/work/PR.md': 'other package\n',
                         'work/submissions/R9/work/run.sh': '#!/bin/sh\necho different\n'})
        docs, errors = self.resolve()
        self.assertIsNone(docs['work/PR.md'])
        self.assertEqual(errors, ['missing work/PR.md'])

    def test_divergent_driver_does_not_make_identical_copies_ambiguous(self):
        (self.pkg / 'work/PR.md').unlink()
        write(self.pkg, {'work/work/PR.md': 'mine\n', 'work/submissions/R9/work/PR.md': 'theirs\n',
                         'work/submissions/R9/work/run.sh': 'different\n'})
        docs, errors = self.resolve()
        self.assertEqual((docs['work/PR.md']['path'], errors), ('work/work/PR.md', []))
        self.assertEqual(docs['work/PR.md']['dropped'][0]['path'], 'work/submissions/R9/work/PR.md')

    def test_candidate_with_sibling_driver_but_no_work_run_sh_is_dropped(self):
        (self.pkg / 'work/PR.md').unlink()
        (self.pkg / 'work/run.sh').unlink()
        write(self.pkg, {'work/work/PR.md': 'x\n', 'work/work/run.sh': 'x\n'})
        self.assertIsNone(self.resolve()[0]['work/PR.md'])

    def test_vendored_readme_is_never_a_candidate(self):
        (self.pkg / 'work/README.md').unlink()
        write(self.pkg, {'work/node_modules/pkg/README.md': 'vendored\n', 'work/fixtures/README.md': 'f\n'})
        docs, errors = self.resolve()
        self.assertIsNone(docs['work/README.md'])
        self.assertEqual(errors, ['missing work/README.md'])

    def test_parent_work_docs_are_never_candidates(self):
        (self.pkg / 'work/PR.md').unlink()
        write(self.pkg, {'work/parent-work/PR.md': 'parent\n', 'work/parent-work/work/PR.md': 'parent\n'})
        self.assertEqual(self.resolve()[1], ['missing work/PR.md'])


class Accumulation(Base):
    def test_missing_files_and_baseline_errors_are_all_reported(self):
        (self.pkg / 'work/README.md').unlink()
        (self.pkg / 'work/regression.sh').unlink()
        write(self.pkg, {'lineage/parent.diff': 'parent\n',
                         'baseline.json': json.dumps({'patch': 'lineage/parent.diff', 'sha256': '0' * 64})})
        errors = ep.check_package(self.pkg)['errors']
        self.assertIn('missing work/README.md', errors)
        self.assertIn('missing work/regression.sh', errors)
        self.assertIn('parent baseline hash mismatch', errors)

    def test_malformed_baseline_fields_are_all_reported(self):
        write(self.pkg, {'baseline.json': json.dumps({'patch': '/etc/passwd', 'sha256': 'XYZ', 'source_id': 3})})
        errors = ep.check_package(self.pkg)['errors']
        self.assertEqual(len(errors), 3, errors)

    def test_baseline_patch_traversal_is_rejected_without_reading(self):
        write(self.pkg, {'baseline.json': json.dumps({'patch': '../outside/secret.txt', 'sha256': '0' * 64})})
        self.assertIn('baseline patch must be a relative path inside the package', ep.check_package(self.pkg)['errors'])

    def test_lineage_disagreement(self):
        parent = b'parent\n'
        write(self.pkg, {'lineage/parent.diff': parent,
                         'baseline.json': json.dumps({'patch': 'lineage/parent.diff', 'sha256': sha(parent),
                                                      'source_id': 'R43'}),
                         'lineage.json': json.dumps({'stacked_on': 'R44', 'parent_record_patch_sha256': '1' * 64})})
        errors = ep.check_package(self.pkg)['errors']
        self.assertEqual(len(errors), 2, errors)

    def test_stacked_lineage_without_baseline_is_not_a_format_error(self):
        write(self.pkg, {'lineage.json': json.dumps({'stacked_on': 'R43', 'status': 'parent record or patch missing'})})
        report = ep.check_package(self.pkg)
        self.assertTrue(report['ok'], report['errors'])
        self.assertEqual(report['lineage']['host_lineage']['stacked_on'], 'R43')
        self.assertFalse(report['lineage']['credited'])


class ExactCopy(Base):
    def setUp(self):
        super().setUp()
        parent = b'parent\n'
        write(self.pkg, {'lineage/parent.diff': parent, 'lineage.json': '{"stacked_on": "R43"}',
                         'baseline.json': json.dumps({'patch': 'lineage/parent.diff', 'sha256': sha(parent),
                                                      'source_id': 'R43'}),
                         'patch.diff': 'uses https://api.example/v1/ and vanilla and /Users/x/y\n',
                         'session/auth.json': '{"token": "secret"}', '.hopt-repro/state': 'runtime'})

    def test_exact_bytes_executable_bits_metadata_and_exclusions(self):
        manifest = ep.copy_evidence(self.pkg, self.tmp / 'copy')
        self.assertEqual(manifest['files'], ep.file_manifest(self.pkg, ep.EVIDENCE))
        self.assertEqual(manifest['excluded'], ['.hopt-repro', 'session'])
        self.assertFalse((self.tmp / 'copy/session').exists())
        self.assertEqual((self.tmp / 'copy/patch.diff').read_bytes(), (self.pkg / 'patch.diff').read_bytes())
        self.assertTrue(os.access(self.tmp / 'copy/work/run.sh', os.X_OK))
        self.assertFalse(os.stat(self.tmp / 'copy/work/PR.md').st_mode & 0o222)
        self.assertEqual(manifest['metadata']['baseline']['patch_sha256'], manifest['metadata']['baseline']['declared_sha256'])
        self.assertIsNotNone(manifest['metadata']['lineage'])
        self.assertTrue({'baseline.json', 'lineage.json', 'lineage/parent.diff'} <= manifest['files'].keys())

    def test_baseline_patch_outside_copied_evidence_is_refused(self):
        write(self.pkg, {'notes/parent.diff': 'p\n',
                         'baseline.json': json.dumps({'patch': 'notes/parent.diff', 'sha256': sha(b'p\n')})})
        with self.assertRaises(ep.EvidenceError):
            ep.copy_evidence(self.pkg, self.tmp / 'copy')
        self.assertFalse((self.tmp / 'copy').exists())

    def test_existing_or_overlapping_destination_is_refused(self):
        (self.tmp / 'copy').mkdir()
        with self.assertRaises(FileExistsError):
            ep.copy_evidence(self.pkg, self.tmp / 'copy')
        with self.assertRaises(ep.EvidenceError):
            ep.copy_evidence(self.pkg, self.pkg / 'work/inner')

    def test_hops_preserve_and_detect_tampering(self):
        manifest = ep.copy_evidence(self.pkg, self.tmp / 'public')
        digest = ep.copy_hop(self.tmp / 'public', self.tmp / 'grouping', manifest)
        self.assertEqual(ep.copy_hop(self.tmp / 'grouping', self.tmp / 'audit', manifest), digest)
        self.assertEqual(ep.verify(self.tmp / 'audit', manifest), [])
        target = self.tmp / 'audit/lineage/parent.diff'
        target.chmod(0o644)
        target.write_bytes(b'tampered\n')
        (self.tmp / 'audit/work/run.sh').chmod(0o444)
        write(self.tmp / 'audit', {'requests/bug-2.json': '{}'})
        problems = ep.verify(self.tmp / 'audit', manifest)
        self.assertIn('evidence file changed: lineage/parent.diff', problems)
        self.assertIn('evidence file changed: work/run.sh', problems)
        self.assertIn('unexpected evidence file: requests/bug-2.json', problems)
        self.assertIn('baseline/lineage binding changed', problems)
        with self.assertRaises(ep.EvidenceError):
            ep.copy_hop(self.tmp / 'audit', self.tmp / 'again', manifest)
        self.assertFalse((self.tmp / 'again').exists())

    def test_symlink_planted_in_a_copy_fails_verification(self):
        manifest = ep.copy_evidence(self.pkg, self.tmp / 'public')
        os.symlink(self.outside / 'secret.txt', self.tmp / 'public/work/x')
        self.assertTrue(any('external' in p for p in ep.verify(self.tmp / 'public', manifest)))


def frozen_packages():
    rows = []
    for family in 'ABC':
        production = STUDY / family / 'production'
        for item in json.loads((production / 'submission.json').read_text())['items']:
            if item['package'] and (production / 'submission' / item['package']).is_dir():
                rows.append((family, item['source_id'], production / 'submission' / item['package']))
    return rows


@unittest.skipUnless(STUDY.is_dir(), 'frozen 2026-11-14 study not present')
class RealPackages(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def read_only_copy(self, source):
        before = ep.file_manifest(source)
        manifest = ep.copy_evidence(source, self.tmp / 'copy')
        self.assertEqual(ep.file_manifest(source), before, 'frozen source changed')
        self.assertEqual(manifest['files'], ep.file_manifest(source, ep.EVIDENCE))
        return manifest

    def test_disputed_duplicate_documents(self):
        for family, number, prefix, other in (('B', '11', '1dae28d6', 'work/submissions/goal-reminder-head/work/PR.md'),
                                              ('C', '216', 'b3a04792', 'work/submissions/R110/work/PR.md')):
            with self.subTest(package=f'{family} harvest/{number}'):
                source = HARVEST[family] / number
                report = ep.check_package(source)
                self.assertEqual(ep.validate_tree(source), [])
                pr = report['documents']['work/PR.md']
                self.assertEqual(pr['path'], 'work/work/PR.md')
                self.assertTrue(pr['sha256'].startswith(prefix))
                self.assertEqual(pr['candidates'], ['work/work/PR.md', other])
                self.assertEqual(report['documents']['work/README.md']['path'], 'work/work/README.md')
                self.assertTrue(report['ok'], report['errors'])
                shutil.rmtree(self.tmp / 'copy', ignore_errors=True)
                self.read_only_copy(source)

    def test_stacked_190_ignores_parent_documents(self):
        source = HARVEST['C'] / '190'
        docs, errors = ep.resolve_documents(source)
        self.assertEqual((docs['work/PR.md']['path'], errors), ('work/PR.md', []))
        self.read_only_copy(source)
        flat = (source / 'work/PR.md').read_bytes()
        for rel in ('work/PR.md', 'work/README.md'):
            (self.tmp / 'copy' / rel).unlink()
        # TEST_PLAN T4.6 expected "missing" here; the package's own R57 snapshot (identical run.sh and docs) is the
        # correct fallback. What must never happen is a parent-work/** document.
        docs, errors = ep.resolve_documents(self.tmp / 'copy')
        self.assertEqual(docs['work/PR.md']['path'], 'work/submissions/R57-goal-mid-turn-anchor/work/PR.md')
        self.assertEqual(docs['work/PR.md']['sha256'], sha(flat))
        shutil.rmtree(self.tmp / 'copy/work/submissions')
        docs, errors = ep.resolve_documents(self.tmp / 'copy')
        self.assertIsNone(docs['work/PR.md'])
        self.assertIn('missing work/PR.md', errors)  # parent-work/PR.md exists but is never a candidate

    def test_f015_v1_patch_and_captures_stay_exact(self):
        source = HARVEST['C'] / '159'  # identity.json: F015 = C loop:159
        self.assertIn(b'/v1/', (source / 'patch.diff').read_bytes())
        self.read_only_copy(source)
        for rel in ['patch.diff', *(str(p.relative_to(source)) for p in (source / 'requests').glob('*.json'))]:
            self.assertEqual((self.tmp / 'copy' / rel).read_bytes(), (source / rel).read_bytes(), rel)

    def test_f015_legacy_anonymizer_contrast(self):
        from hopt import v3_eval
        source = HARVEST['C'] / '159'
        v3_eval.copy_anonymous_package(source, self.tmp / 'legacy')
        self.assertNotEqual((self.tmp / 'legacy/patch.diff').read_bytes(), (source / 'patch.diff').read_bytes())

    def test_all_frozen_packages(self):
        rows = frozen_packages()
        self.assertEqual(len(rows), 20)
        moved = {}
        for index, (family, source_id, source) in enumerate(rows):
            with self.subTest(package=f'{family} {source_id}'):
                self.assertEqual(ep.validate_tree(source), [])
                manifest = ep.copy_evidence(source, self.tmp / str(index))
                self.assertEqual(ep.verify(self.tmp / str(index), manifest), [])
                docs, errors = ep.resolve_documents(source)
                self.assertEqual(errors, [])
                paths = {name: doc['path'] for name, doc in docs.items()}
                if paths != {name: name for name in ep.DOCS}:
                    moved[f'{family} {source_id}'] = paths
        self.assertEqual(sorted(moved), ['B loop:11', 'C loop:216'])
        self.assertTrue(all(p == {'work/PR.md': 'work/work/PR.md', 'work/README.md': 'work/work/README.md'}
                            for p in moved.values()))


if __name__ == '__main__':
    unittest.main()
