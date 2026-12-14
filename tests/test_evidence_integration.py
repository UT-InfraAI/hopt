"""Evidence integrity through the real callers: three_arm.assess_package (host-rebuilt replay input, pinned readiness
baseline, tree refusal), evidence_package.publish/copy_published with v3_eval's grouping and audit, three_arm's loop
harvest (all-or-nothing, missing parents, host lineage) and frozen_submission. Offline: containers run on host
checkouts, pairs.check and agents are stand-ins, and real 2026-11-14 packages are used only as temporary copies."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch

from hopt import evidence_package, records, three_arm, v3_eval, verification
from tests.helpers import FakeCLITestCase
from tests.test_staging import PackageFixture

ROOT = Path(__file__).resolve().parents[1]
STUDY = ROOT / 'work/deepseek-go-abc-20261114/study'
HARVEST = {'B': STUDY / 'B/production/submission/work/harvest', 'C': STUDY / 'C/production/submission/work/harvest'}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def tree_bytes(root, names=None):
    root = Path(root)
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob('*'))
            if p.is_file() and (names is None or str(p.relative_to(root)).split('/', 1)[0] in names)}


class AssessmentReplayInput(PackageFixture):
    def assess(self, out, package=None, key='k', cache=None):
        a, b, c, d = self.local_checks(out)
        seen = []

        def replay(folder, key, post):
            seen.append({p.name: p.read_bytes() for p in Path(folder).iterdir()})
            return {'measurement': {'saving_pct': 80.0}}
        with a, b, c, d, patch('hopt.pairs.check', side_effect=replay) as paid:
            checks = three_arm.assess_package(package or self.package, self.base, out, None, key, 'Python', cache)
        return checks, seen, paid

    def test_paid_replay_uses_host_rebuilt_bytes_not_submitted_ones(self):
        # The binding ignores request metadata, so a submitted capture can differ from what the build sends.
        forged = self.package / 'requests' / 'bug-1.json'
        body = json.loads(forged.read_text())
        body['metadata'] = {'user_id': 'forged-per-request-token-0001'}
        forged.write_text(json.dumps(body))
        out = self.tmp / 'assessment'
        checks, seen, paid = self.assess(out)
        self.assertTrue(checks['rerun']['ok'], checks['rerun'])
        self.assertEqual(paid.call_count, 1)
        self.assertEqual(paid.call_args.args[0], out / 'replay')
        replayed = seen[0]
        self.assertNotIn(b'forged', replayed['bug-1.json'])
        rebuilt = Path(checks['rerun']['captures'])  # verification's persisted host pair
        self.assertEqual(replayed['bug-1.json'], (rebuilt / 'bug-1.json').read_bytes())
        self.assertEqual(replayed['fixed-1.json'], (rebuilt / 'fixed-1.json').read_bytes())
        self.assertEqual(replayed['bug-1.json'], (out / 'rebuilt/pair/bug-1.json').read_bytes())
        self.assertEqual(replayed['bug-1.headers.json'], (rebuilt / 'bug-1.headers.json').read_bytes())
        manifest = json.loads(replayed['replay-manifest.json'])
        self.assertEqual(manifest['source'], 'host-rebuilt')
        self.assertEqual(manifest['files']['bug-1.json']['from'], 'pair/bug-1.json')
        marker = three_arm.read(out / 'replay-started.json')
        self.assertEqual(marker['checks']['replay_input'], checks['replay_input'])
        self.assertEqual(checks['replay_input']['replay_manifest_sha256'],
                         evidence_package.manifest_digest(manifest))

    def test_no_rebuilt_captures_means_no_replay_and_an_incomplete_item(self):
        out = self.tmp / 'blocked'
        with patch.object(verification, 'rerun_package', return_value={'ok': True, 'detail': ''}):
            checks, _, paid = self.assess(out)
        paid.assert_not_called()
        self.assertIn('submitted captures are never replayed', checks['replay_blocked'])
        self.assertEqual(three_arm.assessment_outcome(checks, {'outcome': 'ready'}), 'incomplete')
        self.assertFalse((out / 'replay-started.json').exists())

    def test_without_a_persisted_pair_the_clone_output_is_used_label_swapped(self):
        real = verification.rerun_package

        def rerun(*args, **kwargs):
            return {k: v for k, v in real(*args, **kwargs).items() if k not in ('captures', 'manifest', 'manifest_path')}
        out = self.tmp / 'clone-layout'
        with patch.object(verification, 'rerun_package', side_effect=rerun):
            checks, seen, _ = self.assess(out)
        self.assertEqual(seen[0]['bug-2.json'], (out / 'rebuilt/base/fixed-2.json').read_bytes())
        self.assertEqual(seen[0]['fixed-2.json'], (out / 'rebuilt/variant/bug-2.json').read_bytes())
        self.assertIn('replay_input', checks)

    def interrupted(self, out, report):
        """A replay that wrote report (or nothing) into its folder and was then interrupted."""
        from hopt import pairs

        def replay(folder, key, post):
            if report is not None:
                (Path(folder) / 'pairs-report.json').write_text(json.dumps(
                    {**report, 'replay_identity': pairs.replay_identity(folder, post=post, paid=True)}))
            raise KeyboardInterrupt
        a, b, c, d = self.local_checks(out)
        with a, b, c, d, patch('hopt.pairs.check', side_effect=replay):
            with self.assertRaises(KeyboardInterrupt):
                three_arm.assess_package(self.package, self.base, out, None, 'k', 'Python', {})
        a, b, c, d = self.local_checks(out)
        with a, b, c, d, patch('hopt.pairs.check') as again:
            try:
                return three_arm.assess_package(self.package, self.base, out, None, 'k', 'Python', {})
            finally:
                again.assert_not_called()

    def test_a_durable_matching_outcome_is_recovered_without_paying_again(self):
        checks = self.interrupted(self.tmp / 'recover', {'measurement': {'saving_pct': 42.0}, 'replay_status': 'measured'})
        self.assertEqual(checks['live']['measurement']['saving_pct'], 42.0)
        self.assertIn('not charged again', checks['recovered'])
        self.assertTrue(checks['rerun']['ok'])

    def test_a_refusal_that_forwarded_nothing_is_recovered_as_budget_limited(self):
        checks = self.interrupted(self.tmp / 'zero', {'replay_status': 'deferred',
                                                       'request_accounting': {'transport': 'none'}})
        self.assertEqual(checks['replay_deferral']['state'], 'zero-forward')
        self.assertEqual(three_arm.assessment_outcome(checks, {'outcome': 'ready'}), 'budget-unknown')

    def test_cached_zero_forward_assessment_can_retry_without_rebuilding(self):
        out = self.tmp / 'retry-zero'
        first = self.interrupted(out, {'replay_status': 'deferred', 'request_accounting': {'transport': 'none'}})
        original = (out / 'checks.json').read_bytes()
        with patch('hopt.pairs.check', side_effect=AssertionError('published outcome must not replay')):
            frozen = three_arm.assess_package(self.package, self.base, out, None, 'k', 'Python', {}, retry_deferred=False)
        self.assertEqual(frozen, first)
        self.assertEqual((out / 'checks.json').read_bytes(), original)
        with patch('hopt.pairs.check', return_value={'measurement': {'saving_pct': 33.0}}) as replay, \
                patch.object(verification, 'rerun_package', side_effect=AssertionError('must not rebuild')):
            result = three_arm.assess_package(self.package, self.base, out, None, 'k', 'Python', {})
        self.assertEqual(result['live']['measurement']['saving_pct'], 33.0)
        self.assertNotIn('budget_limited', result)
        self.assertEqual(replay.call_count, 1)
        self.assertIn(original, [p.read_bytes() for p in (out / 'deferred-checks').glob('*.json')])
        with patch('hopt.pairs.check', side_effect=AssertionError('must not repay')):
            self.assertEqual(three_arm.assess_package(self.package, self.base, out, None, 'k', 'Python', {}), result)

    def test_cached_zero_forward_retry_rechecks_tamper_before_spend(self):
        out = self.tmp / 'retry-tamper'
        self.interrupted(out, {'replay_status': 'deferred', 'request_accounting': {'transport': 'none'}})
        (out / 'replay/bug-1.json').write_text('{}')
        with patch('hopt.pairs.check') as replay, self.assertRaises(three_arm.AssessmentStateError):
            three_arm.assess_package(self.package, self.base, out, None, 'k', 'Python', {})
        replay.assert_not_called()

    def test_unknown_or_absent_outcomes_still_require_reconciliation(self):
        for name, report in (('absent', None), ('unknown', {'replay_status': 'deferred',
                                                            'request_accounting': {'transport': 'unknown'}})):
            with self.subTest(name), self.assertRaisesRegex(three_arm.AssessmentStateError, 'reconcile'):
                self.interrupted(self.tmp / name, report)

    def test_a_budget_refusal_with_unknown_forwarding_is_unknown_cost_not_zero(self):
        from hopt import meter, pairs
        out = self.tmp / 'deferred'

        def replay(folder, key, post):
            (Path(folder) / 'pairs-report.json').write_text(json.dumps(
                {'replay_status': 'deferred', 'request_accounting': {'transport': 'unknown'},
                 'replay_identity': pairs.replay_identity(folder, post=post, paid=True)}))
            raise meter.BudgetDeferred('refused')
        a, b, c, d = self.local_checks(out)
        with a, b, c, d, patch('hopt.pairs.check', side_effect=replay):
            with self.assertRaisesRegex(three_arm.AssessmentStateError, 'unknown'):
                three_arm.assess_package(self.package, self.base, out, None, 'k', 'Python', {})
        saved = three_arm.read(out / 'checks.json')
        self.assertEqual(saved['replay_deferral']['state'], 'unknown')
        self.assertTrue(saved['unknown_cost'])

    def test_a_changed_replay_input_is_never_recovered(self):
        out = self.tmp / 'changed'
        with self.assertRaises(KeyboardInterrupt):
            a, b, c, d = self.local_checks(out)
            with a, b, c, d, patch('hopt.pairs.check', side_effect=KeyboardInterrupt):
                three_arm.assess_package(self.package, self.base, out, None, 'k', 'Python', {})
        (out / 'replay' / 'bug-1.json').write_text('{}')
        with patch('hopt.pairs.check') as again, self.assertRaisesRegex(three_arm.AssessmentStateError, 'reconcile'):
            three_arm.assess_package(self.package, self.base, out, None, 'k', 'Python', {})
        again.assert_not_called()

    def test_the_rerun_is_never_built_on_a_declared_parent(self):
        parent = self.package / 'work' / 'parent.diff'
        parent.write_text('diff --git a/agent.py b/agent.py\n')
        three_arm.save(self.package / 'baseline.json', {'patch': 'work/parent.diff', 'sha256': sha(parent.read_bytes()),
                                                        'source_id': 'R1'})
        real = verification.rerun_package
        with patch.object(verification, 'rerun_package', side_effect=real) as spy:
            checks, _, _ = self.assess(self.tmp / 'stacked')
        self.assertNotIn('parent_patch', spy.call_args.kwargs)
        self.assertEqual(len(spy.call_args.args), 5)
        self.assertEqual(checks['lineage']['declared_parent']['source_id'], 'R1')
        self.assertFalse(checks['lineage']['credited'])

    def test_a_symlinked_package_is_refused_before_any_read_or_build(self):
        os.symlink('/etc/hosts', self.package / 'work' / 'hosts')
        with patch.object(verification, 'patch_check') as applied, patch.object(verification, 'rerun_package') as rerun:
            checks, _, paid = self.assess(self.tmp / 'linked')
        applied.assert_not_called()
        rerun.assert_not_called()
        paid.assert_not_called()
        self.assertIn('symlink', checks['package_error'])
        self.assertEqual(three_arm.assessment_outcome(checks, {'outcome': 'ready'}), 'incomplete')

    def test_old_checkpoints_cannot_be_reused_under_the_new_assessment_identity(self):
        out = self.tmp / 'old'
        checks, _, _ = self.assess(out)
        legacy = {**checks, 'identity': {k: v for k, v in checks['identity'].items() if k != 'assessment'}}
        three_arm.save(out / 'checks.json', legacy)
        with self.assertRaises(three_arm.AssessmentStateError):
            self.assess(out)


class Publication(PackageFixture):
    def assessed(self, name='F001', package=None, cache=None):
        out = self.tmp / 'checks' / name
        a, b, c, d = self.local_checks(out)

        def replay(folder, key, post):
            (Path(folder) / 'pairs-report.json').write_text('{"measurement": {"saving_pct": 80.0}}\n')
            return {'measurement': {'saving_pct': 80.0}}
        with a, b, c, d, patch('hopt.pairs.check', side_effect=replay):
            checks = three_arm.assess_package(package or self.package, self.base, out, None, 'k', 'Python', cache)
        return checks, out

    def publish(self, fid, package, checks, out):
        public = self.tmp / 'anonymous-outputs' / fid
        public.mkdir(parents=True, exist_ok=True)
        digest = evidence_package.publish(package, Path(checks.get('reused_from') or out), public)
        three_arm.save(public / 'report.json', {'finding': {'title': 't', 'mechanism': 'm'}, 'package': 'package'})
        return public, digest

    def test_the_judge_reads_exact_package_bytes_and_the_host_replay_input(self):
        (self.package / 'work' / 'notes.md').write_text('see /Users/someone/vanilla/V1a and hopt-b\n')
        checks, out = self.assessed()
        public, digest = self.publish('F001', self.package, checks, out)
        self.assertEqual(tree_bytes(public / 'package'), tree_bytes(self.package, evidence_package.EVIDENCE))
        self.assertTrue((public / 'host/replay/replay-manifest.json').is_file())
        self.assertTrue((public / 'host/replay/pairs-report.json').is_file())
        self.assertEqual(tree_bytes(public / 'host/rebuilt'), tree_bytes(out / 'rebuilt'))
        self.assertEqual(evidence_package.verify_published(public), [])
        # Resume verifies instead of copying again; a changed source cannot be silently republished.
        self.assertEqual(evidence_package.publish(self.package, out, public), digest)
        (self.package / 'work' / 'README.md').write_text('changed after publication\n')
        with self.assertRaises(evidence_package.EvidenceError):
            evidence_package.publish(self.package, out, public)

    def test_a_cached_replay_publishes_the_first_items_host_evidence(self):
        twin = self.tmp / 'twin'
        shutil.copytree(self.package, twin)
        cache = {}
        first, out1 = self.assessed('F001', cache=cache)
        second, out2 = self.assessed('F002', twin, cache=cache)
        self.assertEqual(second['reused_from'], str(out1))
        _, d1 = self.publish('F001', self.package, first, out1)
        public, d2 = self.publish('F002', twin, second, out2)
        self.assertEqual(d1, d2)
        self.assertTrue((public / 'host/replay/replay-manifest.json').is_file())

    def test_grouping_and_audit_hops_are_verified_before_and_after_agents(self):
        checks, out = self.assessed()
        public, digest = self.publish('F001', self.package, checks, out)
        grouping, audit = self.tmp / 'anonymous-grouping', self.tmp / 'anonymous-audit'
        self.assertEqual(evidence_package.copy_published(public, grouping / 'F001'), digest)
        self.assertEqual(evidence_package.copy_published(public, audit / 'A001'), digest)
        self.assertEqual(evidence_package.copy_published(public, audit / 'A001'), digest)  # resume
        three_arm.save(audit / 'items.json', [{'id': 'A001'}])
        three_arm.save(grouping / 'listing.json', [{'id': 'F001'}])
        evidence_package.seal_packet(audit, 'items.json')
        evidence_package.seal_packet(grouping, 'listing.json')
        verdict = {'verdicts': [{'id': 'A001', 'verdict': 'correct', 'why': 'w', 'evidence': []}]}
        with patch('hopt.agents.ask', return_value=verdict):
            v3_eval.judge_packet(audit, self.tmp / 'auditor')

        def tampering_auditor(*args, **kwargs):
            target = audit / 'A001/package/work/run.sh'
            target.chmod(0o755)
            target.write_text('#!/bin/sh\nexit 0\n')
            return verdict
        with patch('hopt.agents.ask', side_effect=tampering_auditor):
            with self.assertRaisesRegex(evidence_package.EvidenceError, 'after audit'):
                v3_eval.judge_packet(audit, self.tmp / 'auditor')
        with patch('hopt.agents.ask') as ask:
            with self.assertRaisesRegex(evidence_package.EvidenceError, 'before audit'):
                v3_eval.judge_packet(audit, self.tmp / 'auditor')
            ask.assert_not_called()
        with self.assertRaises(evidence_package.EvidenceError):
            evidence_package.copy_published(audit / 'A001', self.tmp / 'again')
        groups = {'groups': [{'id': 'M001', 'description': 'd', 'findings': ['F001'], 'evidence': 'e'}]}
        planted = grouping / 'F001/host/extra'
        planted.mkdir()
        with patch('hopt.agents.ask', return_value=groups) as ask:
            with self.assertRaisesRegex(evidence_package.EvidenceError, 'before grouping'):
                v3_eval.group_packet(grouping, self.tmp / 'grouper')
            ask.assert_not_called()


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True, check=True).stdout


class Harvest(FakeCLITestCase):
    """Loop packages carried into a frozen submission when the final packaging produced none."""

    def package(self, name, patch_text, extra=None):
        folder = self.tmp / 'inv' / 'assignments' / name
        files = {'patch.diff': patch_text, 'requests/bug-1.json': '{}', 'requests/fixed-1.json': '{}',
                 'result.json': '{}', 'work/run.sh': '#!/bin/sh\n', 'work/regression.sh': '#!/bin/sh\n',
                 'work/PR.md': 'pr\n', 'work/README.md': 'readme\n', 'session/auth.json': 'secret'} | (extra or {})
        for rel, text in files.items():
            (folder / rel).parent.mkdir(parents=True, exist_ok=True)
            (folder / rel).write_text(text)
        (folder / 'work/run.sh').chmod(0o755)
        return folder

    def report(self, number, package, stacked_on=None, reasons=('not self-approved',)):
        finding = {'title': f't{number}', 'mechanism': 'm', **({'stacked_on': stacked_on} if stacked_on else {})}
        three_arm.save(self.tmp / 'inv/verification/followup' / str(number) / 'report.json', {
            'package': str(package) if package else '', 'finding': finding, 'reasons': list(reasons),
            'review': {'conditions': 'default'}, 'measurement': {'saving_pct': 12.0}})

    def setUp(self):
        super().setUp()
        self.inv = self.tmp / 'inv'
        parent = self.package('r01-execute-A2', 'parent patch\n')
        self.report(41, parent)
        records.append(self.inv / 'records.jsonl', 'variant', {'summary': 's', 'patch': str(parent / 'patch.diff')})
        self.parent_id = records.load(self.inv / 'records.jsonl')[-1]['id']
        child = self.package('r04-execute-B3', 'child patch\n')  # no work/parent.diff, as in the O8 counterexample
        self.report(190, child, stacked_on=self.parent_id)
        self.report(7, None)  # a report without a package is logged, not silently harvested
        self.out = self.tmp / 'C' / 'production'

    def items(self, output):
        return {i['source_id']: i for i in output['items']}

    def test_stacked_package_without_parent_diff_is_preserved_with_host_lineage(self):
        output = three_arm.freeze_output(self.out, {'items': []}, self.inv)
        items = self.items(output)
        self.assertEqual(sorted(items), ['loop:190', 'loop:41'])
        child = self.out / 'submission' / items['loop:190']['package']
        lineage = three_arm.read(child / 'lineage.json')
        self.assertEqual((lineage['stacked_on'], lineage['parent_item']), (self.parent_id, 'loop:41'))
        self.assertEqual((lineage['readiness_baseline'], lineage['credited']), ('pinned-unmodified', False))
        self.assertEqual((child / 'lineage/parent.diff').read_text(), 'parent patch\n')
        self.assertEqual(three_arm.read(child / 'baseline.json')['patch'], 'lineage/parent.diff')
        self.assertEqual(evidence_package.lineage(child)['errors'], [])
        self.assertFalse((child / 'session').exists())
        self.assertTrue(os.access(child / 'work/run.sh', os.X_OK))
        log = three_arm.read(self.out / 'submission/harvest-log.json')
        self.assertIn({'report': '7', 'harvested': False, 'reason': 'no package with patch.diff'}, log)
        # Judged text is arm-neutral; how the package was produced is private provenance.
        self.assertEqual(items['loop:190']['limitations'], three_arm.PRESERVED)
        self.assertEqual(items['loop:190']['provenance']['reasons'], ['not self-approved'])
        self.assertTrue(three_arm.frozen_submission(self.out)['submission_sha256'])

    def test_a_missing_parent_record_stays_explicit_and_never_raises(self):
        self.report(190, self.inv / 'assignments/r04-execute-B3', stacked_on='R999')
        output = three_arm.freeze_output(self.out, {'items': []}, self.inv)
        child = self.out / 'submission' / self.items(output)['loop:190']['package']
        self.assertEqual(three_arm.read(child / 'lineage.json')['status'], 'parent record or its patch missing')
        self.assertFalse((child / 'baseline.json').exists())
        self.assertTrue((self.out / 'submission.json').exists())

    def test_a_refused_source_tree_becomes_an_explicit_item_and_nothing_partial_is_copied(self):
        os.symlink('/etc/hosts', self.inv / 'assignments/r04-execute-B3/work/hosts')
        output = three_arm.freeze_output(self.out, {'items': []}, self.inv)
        child = self.items(output)['loop:190']
        self.assertEqual(child['package'], '')
        self.assertIn('symlink', child['limitations'])
        self.assertFalse((self.out / 'submission/work/harvest/190').exists())
        self.assertTrue((self.out / 'submission/work/harvest/41/patch.diff').is_file())

    def test_harvest_is_all_or_nothing_across_an_interruption(self):
        real, calls = evidence_package.copy_evidence, []

        def flaky(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise KeyboardInterrupt
            return real(*args, **kwargs)
        with patch.object(evidence_package, 'copy_evidence', side_effect=flaky):
            with self.assertRaises(KeyboardInterrupt):
                three_arm.freeze_output(self.out, {'items': []}, self.inv)
        self.assertFalse((self.out / 'submission/work/harvest').exists())
        self.assertFalse((self.out / 'submission.json').exists())
        output = three_arm.freeze_output(self.out, {'items': []}, self.inv)
        self.assertEqual(len(output['items']), 2)
        self.assertFalse((self.out / 'harvest-staging').exists())

    def test_frozen_submission_binds_outer_and_inner_manifests_and_bytes(self):
        three_arm.freeze_output(self.out, {'items': []}, self.inv)
        three_arm.save(self.out / 'submission/source-checkpoint.json', three_arm.production_inputs(self.inv))
        three_arm.save(self.out / 'frozen-output-hashes.json', three_arm.hashes(self.out / 'submission'))
        binding = three_arm.frozen_submission(self.out)
        self.assertEqual(binding['submission_sha256'], sha((self.out / 'submission.json').read_bytes()))
        target = self.out / 'submission/work/harvest/41/patch.diff'
        target.write_text('edited\n')
        with self.assertRaisesRegex(three_arm.AssessmentStateError, 'evidence changed'):
            three_arm.frozen_submission(self.out)
        target.write_text('parent patch\n')
        three_arm.save(self.out / 'submission.json', {'items': []})
        with self.assertRaisesRegex(three_arm.AssessmentStateError, 'manifest'):
            three_arm.frozen_submission(self.out)


@unittest.skipUnless(STUDY.is_dir(), 'frozen 2026-11-14 study not present')
class RealPackageCopies(FakeCLITestCase):
    """Copies of the disputed 2026-11-14 packages (B loop:11, C loop:216) and the real stacked pair (C 41/190)."""

    def copy(self, family, number):
        target = self.tmp / 'fixtures' / f'{family}-{number}'
        shutil.copytree(HARVEST[family] / str(number), target)
        return target

    def test_duplicate_snapshot_documents_pass_the_free_and_paid_document_checks(self):
        from hopt import package_check
        for family, number in (('B', 11), ('C', 216)):
            with self.subTest(package=f'{family} {number}'):
                package = self.copy(family, number)
                required = three_arm.required_files(package)
                self.assertEqual((required['work/PR.md'], required['work/README.md']),
                                 ('work/work/PR.md', 'work/work/README.md'))
                problems = ' | '.join(package_check._format_problems(package))
                for word in ('PR.md', 'README.md', 'ambiguous', 'refused'):
                    self.assertNotIn(word, problems)
                public = self.tmp / 'public' / f'{family}-{number}'
                public.mkdir(parents=True)
                evidence_package.publish(package, None, public)
                self.assertEqual(tree_bytes(public / 'package'), tree_bytes(package, evidence_package.EVIDENCE))

    def test_real_stacked_pair_is_harvested_exactly_with_its_loop_parent(self):
        inv = self.tmp / 'inv'
        parent, child = self.copy('C', 41), self.copy('C', 190)
        records.append(inv / 'records.jsonl', 'variant', {'summary': 'R43', 'patch': str(parent / 'patch.diff')})
        parent_id = records.load(inv / 'records.jsonl')[-1]['id']
        for number, package, stacked in ((41, parent, None), (190, child, parent_id)):
            three_arm.save(inv / 'verification/followup' / str(number) / 'report.json', {
                'package': str(package), 'reasons': [], 'measurement': {},
                'finding': {'title': 't', 'mechanism': 'm', **({'stacked_on': stacked} if stacked else {})}})
        out = self.tmp / 'C/production'
        three_arm.freeze_output(out, {'items': []}, inv)
        harvested = out / 'submission/work/harvest/190'
        original = tree_bytes(child, evidence_package.HARVEST)
        copied = tree_bytes(harvested, evidence_package.HARVEST)
        self.assertEqual({name: copied.get(name) for name in original}, original)
        self.assertEqual(set(copied) - set(original), {'baseline.json', 'lineage.json', 'lineage/parent.diff'})
        self.assertEqual((harvested / 'lineage/parent.diff').read_bytes(), (parent / 'patch.diff').read_bytes())
        lineage = three_arm.read(harvested / 'lineage.json')
        self.assertTrue(lineage['parent_record_patch_sha256'].startswith('f6c55515'))
        self.assertEqual(lineage['parent_item'], 'loop:41')
        self.assertEqual(lineage['status'], 'parent recorded from the loop record')  # packaged parent.diff agrees
        self.assertEqual(evidence_package.check_package(harvested)['errors'], [])


if __name__ == '__main__':
    unittest.main()
