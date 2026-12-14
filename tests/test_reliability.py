"""Offline regressions for failures observed in the DeepSeek A/B/C study."""
import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from hopt import loop, measure, production, repro, study, three_arm, verification


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def save(self, path, value):
        three_arm.save(path, value)

    def test_frozen_arm_without_stage_refuses_work_before_admission(self):
        for arm, fn in [('A', study.stage_a), ('B', study.stage_b), ('C', study.stage_c)]:
            with self.subTest(arm=arm):
                self.save(self.root / arm / 'production/submission.json', {'items': []})
                with patch('hopt.study.new_policy') as policy, patch('hopt.study.caps') as caps:
                    with self.assertRaisesRegex(RuntimeError, 'frozen|checkpoint'):
                        fn({'root': str(self.root), 'harness': 'h', 'repo': 'unused', 'language': 'TypeScript'}, 'unused')
                    policy.assert_not_called()
                    caps.assert_not_called()

    def test_unknown_usage_closes_evidence_but_still_blocks_production(self):
        folder = self.root / 'C'
        session = folder / 'inv/assignments/x'
        self.save(session / 'usage.json', {'total_cost_usd': None})
        policy = study.new_policy(folder / 'policy.json', 300, 60)
        conf = three_arm.read(policy);conf['sessions'] = [str(session)];self.save(policy, conf)
        study._finish(folder, policy, folder / 'ledger.jsonl', 300, 10)
        status = three_arm.read(folder / 'stage-status.json')
        self.assertEqual(status['status'], 'closed-accounting-unknown')
        self.assertIsNone(status['spent']['sub'])
        self.assertFalse(three_arm.read(folder / 'stage.json')['accounting_known'])
        with self.assertRaises(production.ProductionStop):
            production.admit(policy, folder / 'new')

    def test_verification_resume_charges_only_new_usage_and_is_idempotent(self):
        inv = self.root / 'inv';inv.mkdir()
        where = inv / 'verification/1'
        self.save(where / 'review/usage.json', {'total_cost_usd': 2, 'cost_status': 'reported'})
        loop._verification_cost(inv, 'test', where, None)
        self.save(where / 'review/usage.json', {'total_cost_usd': 2.5, 'cost_status': 'reported'})
        loop._verification_cost(inv, 'test', where, None)
        loop._verification_cost(inv, 'test', where, None)
        self.assertEqual(loop.load_state(inv)['agent_cost_usd'], 2.5)

    def test_unknown_verification_usage_cannot_be_silently_zero(self):
        where = self.root / 'verification/1'
        self.save(where / 'review/usage.json', {'total_cost_usd': None})
        with self.assertRaises(production.ProductionStop):
            loop._verification_cost(self.root, 'test', where, None)
        self.assertEqual(loop.load_state(self.root)['ingested'], [])

    def test_nested_docs_are_found_without_changing_executable_paths(self):
        package = self.root / 'package'
        for name in ['patch.diff', 'work/run.sh', 'work/regression.sh', 'work/work/README.md', 'work/work/PR.md']:
            p = package / name;p.parent.mkdir(parents=True, exist_ok=True);p.write_text('evidence')
        required = three_arm.required_files(package)
        self.assertTrue(all(required.values()))
        self.assertEqual(required['work/PR.md'], 'work/work/PR.md')
        (package / 'work/PR.md').symlink_to(self.root / 'outside')
        with self.assertRaises(ValueError):
            three_arm.required_files(package)

    def test_ambiguous_nested_docs_are_not_chosen_silently(self):
        # Only loop snapshot layouts are candidates; differing copies there are ambiguous, arbitrary folders are not docs.
        p = self.root
        for name, text in [('work/work/PR.md', 'one'), ('work/submissions/R1/work/PR.md', 'two')]:
            f=p/name;f.parent.mkdir(parents=True,exist_ok=True);f.write_text(text)
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            three_arm.required_files(p)
        for name in ['work/a/PR.md', 'work/b/PR.md']:
            f=p/name;f.parent.mkdir(parents=True,exist_ok=True);f.write_text('different')
        (p/'work/submissions/R1/work/PR.md').write_text('one')
        self.assertEqual(three_arm.required_files(p)['work/PR.md'], 'work/work/PR.md')

    def test_declared_parent_baseline_requires_matching_hash_and_containment(self):
        p=self.root; (p/'work').mkdir(); parent=p/'work/parent.diff';parent.write_text('parent patch')
        metadata={'patch':'work/parent.diff','sha256':hashlib.sha256(parent.read_bytes()).hexdigest()}
        self.save(p/'baseline.json',metadata)
        self.assertEqual(three_arm.baseline_patch(p),parent.resolve())
        parent.write_text('changed')
        with self.assertRaisesRegex(ValueError,'hash'):
            three_arm.baseline_patch(p)
        metadata['patch']='../outside';self.save(p/'baseline.json',metadata)
        with self.assertRaises(ValueError):three_arm.baseline_patch(p)

    def test_incompatible_generation_is_rejected_before_any_request(self):
        body={'model':'claude-sonnet-4-5','thinking':{'type':'adaptive'},
              'messages':[{'role':'user','content':'hi'},{'role':'assistant','content':'prefix'}]}
        for arm in ['bug','fixed']:self.save(self.root/f'{arm}-1.json',body)
        with patch('hopt.measure.pad_tokens') as paid:
            with self.assertRaisesRegex(RuntimeError,'generation'):
                measure.measure_pair(self.root,'unused',post=lambda *a, **k: self.fail('unexpected network transport'),models=['claude-haiku-4-5','claude-haiku-5-5'])
            paid.assert_not_called()

    def test_failed_replay_is_checkpointed_and_never_repaid_on_resume(self):
        folder=self.root/'verify';folder.mkdir()
        report={'status':'prepared','measurement':None,'package':str(self.root),'wire_format':'anthropic-messages'}
        with patch('hopt.verification.pairs.check',side_effect=RuntimeError('HTTP 400: unsupported')) as paid:
            result=verification._measure_and_review(folder,report,'unused',None,'h',self.root,None,None)
            self.assertEqual(result['reason_kind'],'unmeasurable')  # a 4xx is the replay's limit, not a verdict
            cached,final=verification._resume(folder,'unused')
            self.assertTrue(final)
            self.assertEqual(cached['status'],'rejected')
            self.assertEqual(paid.call_count,1)

    def test_interrupted_replay_without_report_refuses_blind_retry(self):
        folder=self.root/'verify';folder.mkdir()
        report={'status':'prepared','measurement':None,'package':str(self.root),'wire_format':'anthropic-messages'}
        self.save(folder/'replay-started.json',{'status':'started'})
        with patch('hopt.verification.pairs.check') as paid:
            result=verification._measure_and_review(folder,report,'unused',None,'h',self.root,None,None)
            paid.assert_not_called()
        # Unknown spend is never retried blindly, and is a recorded infrastructure stop rather than a crash every round.
        self.assertEqual((result['status'],result['reason_kind']),('rejected','infrastructure'))
        self.assertRegex(result['reasons'][0],'interrupted replay')
        self.assertTrue((folder/'replay-started.json').exists())

    def test_same_harness_in_different_arms_has_distinct_container_tags(self):
        self.assertNotEqual(loop._tag(self.root/'B/inv', {'harness':'h'}),
                            loop._tag(self.root/'C/inv', {'harness':'h'}))

    def test_cached_completion_rejects_changed_investigation(self):
        inv=self.root/'inv';inv.mkdir();(inv/'records.jsonl').write_text('original\n')
        out=self.root/'production'
        three_arm.freeze_output(out,{'items':[]},inv)
        (inv/'records.jsonl').write_text('new investigation result\n')
        with self.assertRaisesRegex(three_arm.AssessmentStateError,'input|investigation'):
            three_arm.completion(out,None,None,inv,None)

    def test_timeout_retains_known_cost_without_treating_incomplete_call_as_zero(self):
        from hopt import opencode
        events=[{'type':'step_finish','part':{'messageID':'known','cost':0.2}},
                {'type':'step_start','part':{'messageID':'incomplete'}}]
        with patch.object(opencode,'events',return_value=events),patch.object(opencode,'messages',return_value=[]):
            usage=opencode.usage(self.root,final=True)
        self.assertIsNone(usage['total_cost_usd'])
        self.assertEqual(usage['attempt_reported_cost_usd'],0.2)
        self.assertEqual(usage['unaccounted_message_ids'],['incomplete'])

    def test_finalization_after_accounting_repair_never_starts_more_work(self):
        inv=self.root/'C/inv';inv.mkdir(parents=True)
        (inv/'records.jsonl').write_text('frozen input\n')
        out=self.root/'C/production'
        three_arm.freeze_output(out,{'items':[],'stop':'interrupted'},inv)
        policy=study.new_policy(self.root/'C/policy.json',300,60)
        cfg={'root':str(self.root),'repo':'unused'}
        self.save(self.root/'config.json',cfg)
        with patch('hopt.agents.ask') as ask,patch('hopt.loop.run') as run,patch('hopt.meter.Meter') as meter:
            study.main(['C',str(self.root/'config.json'),'--finalize-only'])
            ask.assert_not_called();run.assert_not_called();meter.assert_not_called()
        self.assertTrue((self.root/'C/stage.json').exists())
        self.assertEqual(three_arm.read(policy)['deadline']-three_arm.read(policy)['started_at'],60)

    def test_completed_review_without_usage_cannot_be_skipped(self):
        where=self.root/'verification/1'
        self.save(where/'review/process.json',{'returncode':130,'elapsed_seconds':1200})
        with self.assertRaises(production.ProductionStop):
            loop._verification_cost(self.root,'review',where,None)
        self.assertEqual(loop.load_state(self.root)['ingested'],[])

    def test_finalization_refuses_changed_frozen_submission_manifest(self):
        inv=self.root/'C/inv';inv.mkdir(parents=True)
        (inv/'records.jsonl').write_text('evidence\n')
        out=self.root/'C/production'
        three_arm.freeze_output(out,{'items':[]},inv)
        self.save(out/'submission.json',{'items':[],'notes':'unbound edit'})
        with self.assertRaisesRegex(three_arm.AssessmentStateError,'manifest'):
            study.finalize_only({'root':str(self.root),'repo':'unused'},'C')
        self.assertFalse((self.root/'C/stage.json').exists())
