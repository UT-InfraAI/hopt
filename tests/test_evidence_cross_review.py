"""Offline regressions for the repaired evidence callers and freeze publication.

Only temporary fixtures are written. Model, meter, Docker and paid replay boundaries
are replaced with local sentinels. These tests do not relax incomplete evidence.
"""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hopt import evidence_package, study, three_arm, verification


class HostBoundaryReached(Exception):
    pass


class OfflineMeter:
    def __init__(self, *args, **kwargs):
        self.token = 'offline-token'

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def measured_post(self):
        def forbidden(*args, **kwargs):
            raise AssertionError('network is forbidden')
        return forbidden


class EvidenceCrossReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def write(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))

    def package(self, path, pairs=0):
        (path/'work').mkdir(parents=True)
        (path/'patch.diff').write_bytes(b'original patch\n')
        for name in ('run.sh','regression.sh','PR.md','README.md'):
            (path/'work'/name).write_bytes(('original '+name+'\n').encode())
        (path/'work/run.sh').chmod(0o755)
        (path/'work/raw.bin').write_bytes(b'\x00\xffunchanged\n')
        for arm in ('bug','fixed'):
            for i in range(1,pairs+1):
                self.write(path/'requests'/f'{arm}-{i}.json',
                           {'model':'fixture','messages':[{'role':'user','content':str(i)}]})
        return path

    def item(self, source='finding-1', package='', limitations=''):
        return {'source_id':source,'title':source,'mechanism':'mechanism','outcome':'ready',
                'package':package,'scope':'default','limitations':limitations,'claimed_saving_pct':None}

    def finding(self, package=''):
        return {'title':'finding','mechanism':'mechanism','evidence':[],'measurement':'none',
                'reach':'default','reproduced':'yes','package':package}

    def frozen_packet(self, root=None, findings=None):
        root = root or self.root
        workspace=root/'workspace';repo=workspace/'repo';repo.mkdir(parents=True)
        self.package(repo/'.hopt-repro/good')
        session=root/'discovery/session';refs=root/'references'
        self.write(session/'run.json',{'workspace':str(workspace),'repo':str(repo)})
        self.write(session/'result.json',{'findings':findings or [self.finding('good')]})
        self.write(refs/'rulebook.json',{'rules':[]})
        packet=root/'packet'
        digest=three_arm.freeze_packet(session,packet,refs)
        return packet,digest,repo

    def evidence_snapshot(self, path):
        return {str(p.relative_to(path)):(p.read_bytes(),p.stat().st_mode & 0o777,
                                         p.stat().st_ino,p.stat().st_mtime_ns)
                for p in path.rglob('*') if p.is_file()}

    def test_bad_and_missing_discovery_packages_preserve_other_findings(self):
        packet,digest,repo=self.frozen_packet(findings=[self.finding('../escape'),
            self.finding('not-created'),self.finding('good')])
        findings=three_arm.read(packet/'discovery.json')['findings']
        self.assertEqual(len(findings),3)
        for i,declared in enumerate(('../escape','not-created')):
            self.assertEqual(findings[i]['package'],'')
            self.assertEqual(findings[i]['declared_package'],declared)
            self.assertTrue(findings[i]['package_error'])
        good=packet/findings[2]['package']
        self.assertEqual((good/'patch.diff').read_bytes(),(repo/'.hopt-repro/good/patch.diff').read_bytes())
        self.assertTrue((packet/'original-result.json').is_file())
        three_arm.verify_packet(packet,digest)

    def test_bad_producer_path_does_not_abort_other_items_and_truthy_invalid_path_falls_back(self):
        packet,digest,_=self.frozen_packet(findings=[self.finding('good'),self.finding(),self.finding()])
        out=self.root/'A/production';valid=self.package(out/'submission/work/valid')
        before=self.evidence_snapshot(valid)
        raw={'items':[self.item('finding-1','../escape'),self.item('finding-2','missing'),
                      self.item('finding-3','valid')],'notes':'original output','stop':''}
        result=study._submission(out,copy.deepcopy(raw),packet)
        rows={x['source_id']:x for x in result['items']}
        inherited=out/'submission'/rows['finding-1']['package']
        original=packet/three_arm.sources(packet)[0]['package']
        self.assertEqual(three_arm.hashes(inherited),three_arm.hashes(original))
        self.assertEqual(rows['finding-1']['outcome'],'incomplete')
        self.assertEqual(rows['finding-2']['package'],'')
        self.assertEqual(rows['finding-2']['outcome'],'incomplete')
        self.assertEqual(rows['finding-3']['package'],'work/valid')
        self.assertEqual(self.evidence_snapshot(valid),before)
        self.assertEqual(raw['items'][0]['package'],'../escape')
        three_arm.frozen_submission(out);three_arm.verify_packet(packet,digest)

    def test_stage_a_rejects_tampered_packet_before_agent_meter_or_container(self):
        packet,digest,repo=self.frozen_packet()
        self.write(self.root/'discovery/stage.json',{'spent':{'sub':1,'api':1},'elapsed_seconds':1,
            'packet_sha256':digest,'session_id':'fixture'})
        self.write(self.root/'discovery/session-id.json',{'session_id':'fixture','tag':'fixture'})
        (packet/'discovery.json').write_text('{"findings":[]}')
        cfg={'root':str(self.root),'repo':str(repo),'language':'Python','harness':'fixture','goal':'goal'}
        with patch.object(study.agents,'ask') as ask,patch.object(study.meter,'Meter') as meter,\
             patch.object(study.containers,'start') as start:
            with self.assertRaisesRegex(ValueError,'packet changed'):
                study.stage_a(cfg,'never-used')
        ask.assert_not_called();meter.assert_not_called();start.assert_not_called()
        self.assertFalse((self.root/'A/production/turn01').exists())

    def test_assessment_uses_host_cap_state_not_producer_budget_words(self):
        # D13: neither producer budget words nor the arm's ceiling label an item without a package budget-unknown.
        for cap_bound in (False,True):
            with self.subTest(cap_bound=cap_bound):
                root=self.root/f'host-cap-{cap_bound}'
                items=[self.item('plain'),self.item('claims-budget',limitations='BudgetStop BudgetDeferred ceiling deadline')]
                for family in ('A','B','C'):
                    self.write(root/family/'stage.json',{'cap_bound':cap_bound,'accounting_known':True})
                    three_arm.freeze_output(root/family/'production',{'items':items if family=='A' else []})
                cfg={'root':str(root),'repo':str(self.root),'language':'Python'}
                with patch.object(study.meter,'Meter',OfflineMeter),patch.object(study.agents,'ask') as ask,\
                     patch.object(three_arm,'assess_package') as replay:
                    study.assess(cfg,'never-used')
                ask.assert_not_called();replay.assert_not_called()
                outcomes={x['source_id']:x['outcome'] for x in study.read(root/'assessment-private/identity.json').values()}
                expected='incomplete'
                self.assertEqual(outcomes,{'plain':expected,'claims-budget':expected})

    def test_production_cap_does_not_censor_a_completed_independent_measurement(self):
        checks={'workload':{'ok':True},'patch':{'ok':True},'required_files':dict.fromkeys('abcde',True),
                'rerun':{'ok':True},'tests':{'returncode':0},'live':{'measurement':{'saving_pct':10}}}
        checked=three_arm.production_budget_checks(self.item(limitations='deadline'),checks,
                                                   {'cap_bound':True,'accounting_known':False,'accounting_errors':['unknown production usage']})
        self.assertNotIn('budget_limited',checked)
        self.assertIn('production_accounting_unknown',checked)
        self.assertEqual(three_arm.assessment_outcome(checked,{'outcome':'ready'}),'ready')

    def test_assessment_requires_twelve_actual_pairs_before_host_execution(self):
        for bug,fixed,allowed in ((11,11,False),(12,12,True),(13,12,False)):
            with self.subTest(bug=bug,fixed=fixed):
                package=self.package(self.root/f'package-{bug}-{fixed}',pairs=min(bug,fixed))
                for i in range(fixed+1,bug+1):
                    self.write(package/'requests'/f'bug-{i}.json',{'model':'fixture','messages':[]})
                # Metadata cannot manufacture the twelfth request.
                self.write(package/'requests/bug-99.headers.json',{'metadata':'not a request'})
                self.write(package/'requests/fixed-99.headers.json',{'metadata':'not a request'})
                before=self.evidence_snapshot(package);out=self.root/f'assess-{bug}-{fixed}'
                with patch.object(three_arm.subprocess,'check_output',return_value='pinned\n'),\
                     patch.object(three_arm,'verification_patch',return_value={'ok':True}),\
                     patch.object(verification,'rerun_package',side_effect=HostBoundaryReached) as rerun,\
                     patch('hopt.pairs.check',side_effect=AssertionError('paid replay forbidden')) as paid,\
                     patch.object(three_arm.containers,'start',side_effect=AssertionError('Docker forbidden')):
                    if allowed:
                        with self.assertRaises(HostBoundaryReached):
                            three_arm.assess_package(package,self.root,out,None,'never-used')
                        self.assertEqual(rerun.call_count,1)
                    else:
                        checked=three_arm.assess_package(package,self.root,out,None,'never-used')
                        self.assertEqual(checked['workload'],{'bug':bug,'fixed':fixed,'minimum':12,'ok':False})
                        self.assertEqual(three_arm.assessment_outcome(checked,{'outcome':'ready'}),'incomplete')
                        rerun.assert_not_called()
                    paid.assert_not_called()
                self.assertEqual(self.evidence_snapshot(package),before)

    def test_freeze_rolls_forward_at_each_metadata_save_boundary_without_overwriting_evidence(self):
        packet,_,repo=self.frozen_packet(findings=[self.finding()])
        names=('freeze-pending.json','submission/source-checkpoint.json','submission/manifest.json',
               'frozen-output-hashes.json','submission.json')
        original=three_arm.save
        for name in names:
            for timing in ('before','after'):
                with self.subTest(file=name,timing=timing):
                    out=self.root/f'freeze-{name.replace("/","-")}-{timing}'
                    package=self.package(out/'submission/work/valid');before=self.evidence_snapshot(package)
                    output={'items':[self.item(package='valid')],'notes':'preserve result','stop':''}
                    hit=[]
                    def fail(path,value):
                        if Path(path)==out/name and not hit:
                            hit.append(True)
                            if timing=='before':raise OSError('storage fault before metadata save')
                            original(path,value)
                            raise OSError('storage fault after metadata save')
                        return original(path,value)
                    with patch.object(three_arm,'save',side_effect=fail):
                        with self.assertRaises(OSError):study._submission(out,copy.deepcopy(output),packet)
                    self.assertEqual(hit,[True])
                    self.assertEqual(self.evidence_snapshot(package),before)
                    with patch.object(three_arm.agents,'ask',side_effect=AssertionError('agent forbidden')),\
                         patch.object(three_arm.deps,'clone',side_effect=AssertionError('new production forbidden')):
                        if (out/'freeze-pending.json').exists():
                            result=three_arm.completion(out,repo,packet,None,None)
                        else:
                            result=study._submission(out,copy.deepcopy(output),packet)
                        again=three_arm.completion(out,repo,packet,None,None)
                    self.assertEqual(result,again)
                    self.assertEqual(three_arm.read(out/'submission.json'),three_arm.read(out/'submission/manifest.json'))
                    self.assertEqual(self.evidence_snapshot(package),before)
                    three_arm.frozen_submission(out)

    def test_partial_freeze_metadata_conflict_is_refused_without_overwriting_existing_bytes(self):
        original=three_arm.save
        for name in ('submission/source-checkpoint.json','submission/manifest.json','frozen-output-hashes.json'):
            with self.subTest(file=name):
                out=self.root/f'conflict-{name.replace("/","-blob-")}'
                package=self.package(out/'submission/work/valid');before=self.evidence_snapshot(package)
                output={'items':[self.item(package='work/valid')]}
                def stop(path,value):
                    if Path(path)==out/'submission.json':raise OSError('stop before output commit')
                    return original(path,value)
                with patch.object(three_arm,'save',side_effect=stop),self.assertRaises(OSError):
                    three_arm.freeze_output(out,copy.deepcopy(output))
                conflicting=b'{"unexpected":"retain for diagnosis"}\n'
                (out/name).write_bytes(conflicting)
                with self.assertRaises(three_arm.AssessmentStateError):three_arm.recover_freeze(out)
                self.assertEqual((out/name).read_bytes(),conflicting)
                self.assertFalse((out/'submission.json').exists())
                self.assertEqual(self.evidence_snapshot(package),before)

    def test_partial_atomic_write_temp_is_preserved_and_does_not_wedge_freeze(self):
        original = three_arm.save
        for name in ('source-checkpoint.json', 'manifest.json'):
            with self.subTest(file=name):
                out = self.root / ('partial-write-' + name)
                package = self.package(out / 'submission/work/valid')
                before = self.evidence_snapshot(package)
                output = {'items': [self.item(package='work/valid')]}
                partial = []
                def interrupted(path, value):
                    path = Path(path)
                    if path == out / 'submission' / name:
                        raw = (json.dumps(value, indent=2) + '\n').encode()
                        partial.append(raw[:max(1, len(raw)//2)])
                        path.with_suffix(path.suffix + '.tmp').write_bytes(partial[-1])
                        raise OSError('process died during temporary metadata write')
                    return original(path, value)
                with patch.object(three_arm, 'save', side_effect=interrupted), self.assertRaises(OSError):
                    three_arm.freeze_output(out, copy.deepcopy(output))
                three_arm.recover_freeze(out)
                self.assertEqual(self.evidence_snapshot(package), before)
                three_arm.frozen_submission(out)
                self.assertIn(partial[0], [p.read_bytes() for p in (out / 'freeze-write-attempts').iterdir()])
                conflict = out / 'submission' / (name + '.tmp')
                conflict.write_bytes(b'conflicting metadata')
                with self.assertRaises(three_arm.AssessmentStateError):
                    three_arm.recover_freeze(out)
                self.assertEqual(conflict.read_bytes(), b'conflicting metadata')


if __name__=='__main__':
    unittest.main()
