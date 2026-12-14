"""Storage fault tests for hopt.ingestion_journal. Caller coverage is in test_ingestion_integration."""
from pathlib import Path
import errno
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from hopt import ingestion_journal as j

HERE = Path(__file__).resolve().parent
_scratch = tempfile.TemporaryDirectory(prefix='ingestion-storage-tests-')
SCRATCH = Path(_scratch.name)


def record(number, *, assignment='seed', links=None, text='evidence'):
    return {'id':f'R{number}','type':'observation','body':{'summary':text},
            'assignment':assignment,'links':links or {},'created_at':1000+number}


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.base = j.encode(record(1))
        (self.root/'records.jsonl').write_bytes(self.base)
        self.before = {'ingested':['seed'],'executed':['R1'],'agent_cost_usd':2.0,'spent_usd':0.3}
        (self.root/'state.json').write_bytes(j.encode(self.before))
        self.input = self.root/'result.json'; self.input.write_text('{"result":"ready"}');self.input_hash=j.digest(self.input.read_bytes())
        self.store = j.Journal(self.root)
        self.key='r02-execute-A1'
        self.tail=j.encode(record(2,assignment=self.key,links={'about':['R1']},text='한글 evidence'))+j.encode(record(3,assignment=self.key,links={'consumed':['R2']},text='linked result'))
        self.after={**self.before,'ingested':['seed',self.key],'executed':['R1','R2'],'agent_cost_usd':2.25,'spent_usd':0.4}
        self.notes={'assignments/r02-execute-A1/assignment.json':j.encode({'kind':'execute','question':'R1','why':'한글'})}
        self.charges={'agent_cost_usd':0.25,'spent_usd':0.1}
        self.expected={'records_sha256':j.digest(self.base),'state_sha256':j.digest(j.encode(self.before))}

    def prepare(self, **kw):
        options={'charges':self.charges,'expected':self.expected,'notes':self.notes,'inputs':[(self.root,'result.json',self.input_hash)]};options.update(kw)
        return self.store.prepare(self.key,self.tail,self.after,**options)

    def assert_final(self):
        self.assertEqual((self.root/'records.jsonl').read_bytes(),self.base+self.tail)
        self.assertEqual(j.decode((self.root/'state.json').read_bytes()),self.after)
        for name, data in self.notes.items():self.assertEqual((self.root/name).read_bytes(),data)
        self.assertEqual(j.decode((self.root/'records.jsonl').read_bytes().splitlines()[-1])['links'],{'consumed':['R2']})

    def crash(self, phase, action='commit'):
        proc=subprocess.run([sys.executable,str(HERE/'ingestion_fault_worker.py'),str(self.root),self.key,phase,action],capture_output=True,timeout=10)
        self.assertEqual(proc.returncode,91,proc.stderr.decode())

    def test_prepare_has_no_live_effects_and_repeated_commit_never_recharges(self):
        self.prepare()
        self.assertEqual((self.root/'records.jsonl').read_bytes(),self.base)
        self.assertEqual(j.decode((self.root/'state.json').read_bytes()),self.before)
        self.store.commit(self.key);self.store.commit(self.key);self.prepare();self.store.recover()
        self.assert_final()

    def test_subprocess_crashes_at_publication_boundaries(self):
        phases=['tail:0','tail:1','tail:75','after:records-fsync','before:note','after:note','before:state','after:state',
                'before:state-rename','after:state-rename','before:committed','after:committed']
        for phase in phases:
            with self.subTest(phase=phase):
                # Restore this test-owned scratch fixture, never source or experiment data.
                shutil.rmtree(self.root/'.ingestion');(self.root/'records.jsonl').write_bytes(self.base)
                (self.root/'state.json').write_bytes(j.encode(self.before))
                if (self.root/'assignments').exists():shutil.rmtree(self.root/'assignments')
                self.store=j.Journal(self.root);self.prepare();self.crash(phase)
                self.store.recover();self.store.commit(self.key);self.assert_final()

    def test_every_possible_torn_tail_byte_prefix_including_utf8(self):
        self.prepare()
        for n in range(len(self.tail)+1):
            with self.subTest(prefix=n):
                (self.store.location(self.key)/'committed.json').unlink(missing_ok=True)
                (self.root/'records.jsonl').write_bytes(self.base+self.tail[:n])
                (self.root/'state.json').write_bytes(j.encode(self.before))
                for name in self.notes:(self.root/name).unlink(missing_ok=True)
                self.store.recover();self.assert_final()

    def test_recovery_can_be_interrupted_again(self):
        self.prepare();self.crash('tail:75');self.crash('after:note',action='recover')
        self.store.recover();self.store.recover();self.assert_final()

    def test_short_writes_are_completed_for_staging_and_publication(self):
        write=os.write
        with patch.object(os,'write',side_effect=lambda fd,data:write(fd,data[:3])) as calls:
            self.prepare();self.store.commit(self.key)
        self.assertGreater(calls.call_count,100);self.assert_final()

    def test_zero_write_is_not_an_infinite_retry(self):
        with patch.object(os,'write',return_value=0),self.assertRaises(OSError):self.prepare()
        self.assertEqual((self.root/'records.jsonl').read_bytes(),self.base)
        self.store.recover()

    def test_enospc_before_prepare_publishes_no_effects(self):
        with patch.object(os,'write',side_effect=OSError(errno.ENOSPC,'full')),self.assertRaises(OSError):self.prepare()
        self.store.recover()
        self.assertEqual(j.decode((self.root/'state.json').read_bytes()),self.before)
        self.prepare();self.store.commit(self.key);self.assert_final()
        self.assertTrue(list(self.store.home.glob('.unprepared-*')))

    def test_enospc_after_partial_append_rolls_forward_without_new_plan(self):
        self.prepare();original=j.write_all
        def full(fd,data):
            if os.fstat(fd).st_ino==(self.root/'records.jsonl').stat().st_ino:
                original(fd,data[:75]);raise OSError(errno.ENOSPC,'full')
            original(fd,data)
        with patch.object(j,'write_all',full),self.assertRaises(OSError):self.store.commit(self.key)
        self.store.recover();self.assert_final()

    def test_failed_fsync_leaves_recoverable_intent(self):
        self.prepare();fsync=os.fsync
        def fail(fd):
            if os.fstat(fd).st_ino==(self.root/'records.jsonl').stat().st_ino:raise OSError(errno.EIO,'sync failure')
            fsync(fd)
        with patch.object(os,'fsync',fail),self.assertRaises(OSError):self.store.commit(self.key)
        self.store.recover();self.assert_final()

    def test_changed_input_refuses_before_live_effects(self):
        self.prepare();self.input.write_text('{"result":"different"}')
        with self.assertRaisesRegex(j.Conflict,'input changed'):self.store.recover()
        self.assertEqual((self.root/'records.jsonl').read_bytes(),self.base)

    def test_changed_state_refuses_without_losing_the_update(self):
        self.prepare();other={**self.before,'round':99};(self.root/'state.json').write_bytes(j.encode(other))
        with self.assertRaisesRegex(j.Conflict,'pre-state'):self.store.recover()
        self.assertEqual(j.decode((self.root/'state.json').read_bytes()),other)

    def test_changed_note_refuses_before_record_publication(self):
        self.prepare();note=self.root/next(iter(self.notes));note.parent.mkdir(parents=True);note.write_text('{"other":true}')
        with self.assertRaisesRegex(j.Conflict,'note conflict'):self.store.recover()
        self.assertEqual((self.root/'records.jsonl').read_bytes(),self.base)

    def test_graph_conflicts_never_truncate_or_overwrite(self):
        self.prepare()
        for data in [b'X'+self.base[1:],self.base[:-1],self.base+b'unrelated',self.base+self.tail+b'extra']:
            with self.subTest(data=data[-10:]):
                (self.root/'records.jsonl').write_bytes(data)
                with self.assertRaises(j.Conflict):self.store.recover()
                self.assertEqual((self.root/'records.jsonl').read_bytes(),data)

    def test_unknown_version_and_corrupt_effect_hash_refuse(self):
        self.prepare();path=self.store.location(self.key)/'prepared.json';raw=path.read_bytes();m=j.decode(raw)
        path.write_bytes(j.encode({**m,'version':99}))
        with self.assertRaisesRegex(j.Conflict,'version'):self.store.recover()
        path.write_bytes(raw);(path.parent/'records.append.jsonl').write_bytes(self.tail+b'x')
        with self.assertRaisesRegex(j.Conflict,'hash'):self.store.recover()

    def test_unknown_nonfinite_negative_and_inconsistent_costs_refuse(self):
        for value in [None,True,float('nan'),float('inf'),-1,0.3]:
            with self.subTest(value=value),self.assertRaises((j.Conflict,ValueError)):
                self.prepare(charges={**self.charges,'agent_cost_usd':value})
        self.assertEqual((self.root/'records.jsonl').read_bytes(),self.base)

    def test_recovery_validates_costs_even_if_corrupt_hashes_are_recomputed(self):
        self.prepare();d=self.store.location(self.key);m=j.decode((d/'prepared.json').read_bytes())
        bad=j.encode({**self.after,'spent_usd':None});(d/'state.after.json').write_bytes(bad)
        m['blobs']['state.after.json']=j.digest(bad);m['fingerprint']['post_state_sha256']=j.digest(bad)
        (d/'prepared.json').write_bytes(j.encode(m))
        with self.assertRaisesRegex(j.Conflict,'cost'):self.store.recover()

    def test_paths_and_symlinked_ancestors_are_rejected(self):
        for name in ['../escape','/absolute','assignments/../state.json','state.json','assignments/x/other.json','assignments//x/assignment.json']:
            with self.subTest(name=name),self.assertRaises(j.Conflict):self.prepare(notes={name:b'{}'})
        outside=self.root/'outside';outside.mkdir();(self.root/'assignments').symlink_to(outside,target_is_directory=True)
        with self.assertRaisesRegex(j.Conflict,'symlink'):self.prepare()
        self.assertEqual(list(outside.iterdir()),[])

    def test_staged_symlink_and_root_symlink_refuse(self):
        self.prepare();d=self.store.location(self.key);p=d/'state.after.json';p.unlink();p.symlink_to(self.root/'state.json')
        with self.assertRaisesRegex(j.Conflict,'symlink'):self.store.recover()
        alias=self.root/'alias';alias.symlink_to(self.root,target_is_directory=True)
        with self.assertRaisesRegex(j.Conflict,'symlink'):j.Journal(alias)

    def test_unauthorized_or_symlinked_inputs_refuse(self):
        outer=self.root/'allowed';outer.mkdir();(outer/'result.json').write_text('{}')
        with self.assertRaisesRegex(j.Conflict,'authorized'):self.prepare(inputs=[(outer,'result.json',j.digest(b'{}'))])
        self.store=j.Journal(self.root,input_roots=[outer]);self.prepare(inputs=[(outer,'result.json',j.digest(b'{}'))])
        (outer/'result.json').unlink();(outer/'result.json').symlink_to(self.input)
        with self.assertRaisesRegex(j.Conflict,'symlink'):self.store.recover()

    def test_legacy_marker_or_matching_records_without_journal_refuse(self):
        (self.root/'state.json').write_bytes(j.encode({**self.before,'ingested':['seed',self.key]}))
        self.expected['state_sha256']=j.digest((self.root/'state.json').read_bytes())
        with self.assertRaisesRegex(j.Conflict,'legacy'):self.prepare()
        (self.root/'state.json').write_bytes(j.encode(self.before))
        (self.root/'records.jsonl').write_bytes(j.encode(record(1,assignment=self.key)))
        self.expected={'records_sha256':j.digest((self.root/'records.jsonl').read_bytes()),'state_sha256':j.digest(j.encode(self.before))}
        with self.assertRaisesRegex(j.Conflict,'legacy'):self.prepare()

    def test_record_ids_and_graph_links_are_validated(self):
        for tail in [j.encode(record(9)),j.encode(record(2,links={'about':['R3']})),j.encode(record(2,links={'unknown':['R1']}))]:
            with self.subTest(tail=tail),self.assertRaises(j.Conflict):
                self.store.prepare(self.key,tail,self.after,charges=self.charges,expected=self.expected)

    def test_multiple_pending_journals_are_not_guessed(self):
        self.prepare();other=self.store.home/('f'*64);shutil.copytree(self.store.location(self.key),other)
        with self.assertRaisesRegex(j.Conflict,'multiple'):self.store.recover()

    def test_pre_or_post_state_are_both_recoverable_without_double_charge(self):
        self.prepare();(self.root/'state.json').write_bytes(j.encode(self.after))
        self.store.recover();self.store.commit(self.key);self.assert_final()

    def test_committed_old_operation_does_not_overwrite_a_later_transaction(self):
        self.prepare();self.store.commit(self.key)
        second='next';after={**self.after,'ingested':self.after['ingested']+[second],'agent_cost_usd':2.5}
        tail=j.encode(record(4,assignment=second,links={'about':['R3']}))
        self.store.prepare(second,tail,after,charges={'agent_cost_usd':0.25,'spent_usd':0},expected={'records_sha256':j.digest(self.base+self.tail),'state_sha256':j.digest(j.encode(self.after))},notes={next(iter(self.notes)):b'{"new":true}\n'})
        self.store.commit(second);self.store.commit(self.key)
        self.assertEqual((self.root/'records.jsonl').read_bytes(),self.base+self.tail+tail)
        self.assertEqual(j.decode((self.root/'state.json').read_bytes()),after)
        self.assertEqual((self.root/next(iter(self.notes))).read_bytes(),b'{"new":true}\n')
        with self.assertRaisesRegex(j.Conflict,'different effects'):
            self.store.prepare(self.key,self.tail,{**self.after,'round':9},charges=self.charges,expected=self.expected,notes=self.notes,inputs=[(self.root,'result.json',self.input_hash)])


    def test_subprocess_interrupts_preparation_without_running_any_builder_on_recovery(self):
        (self.root/'effect-spec.json').write_bytes(j.encode({'post':self.after,'charges':self.charges,'expected':self.expected,'input_hash':self.input_hash,
            'notes':{n:v.decode() for n,v in self.notes.items()}}))
        (self.root/'planned-tail.jsonl').write_bytes(self.tail)
        for phase in ['after:staged-records','before:prepared','after:prepared']:
            with self.subTest(phase=phase):
                shutil.rmtree(self.store.home)
                (self.root/'records.jsonl').write_bytes(self.base)
                (self.root/'state.json').write_bytes(j.encode(self.before))
                self.store=j.Journal(self.root);self.crash(phase,action='prepare')
                self.assertEqual((self.root/'records.jsonl').read_bytes(),self.base)
                self.store.recover()
                if phase == 'after:prepared':
                    self.assert_final()
                else:
                    self.assertEqual((self.root/'records.jsonl').read_bytes(),self.base)
                    self.prepare();self.store.commit(self.key);self.assert_final()
                shutil.rmtree(self.root/'assignments')

    def test_complete_tail_is_fsynced_again_after_failed_fsync(self):
        self.prepare();original=os.fsync
        inode=(self.root/'records.jsonl').stat().st_ino
        def fail_graph(fd):
            if os.fstat(fd).st_ino==inode:raise OSError(errno.EIO,'flush failure')
            original(fd)
        with patch.object(os,'fsync',fail_graph),self.assertRaises(OSError):self.store.commit(self.key)
        self.assertEqual((self.root/'records.jsonl').read_bytes(),self.base+self.tail)
        with patch.object(os,'fsync',fail_graph),self.assertRaises(OSError):self.store.recover()
        self.assertFalse((self.store.location(self.key)/'committed.json').exists())
        self.store.recover();self.assert_final()

    def test_equal_post_state_and_notes_still_flush_directories_before_commit(self):
        self.prepare();self.crash('before:committed')
        original=j.sync_dir;seen=[]
        def sync(path):seen.append(path);original(path)
        with patch.object(j,'sync_dir',sync):self.store.recover()
        self.assertIn(self.root,seen)
        self.assertIn((self.root/next(iter(self.notes))).parent,seen)
        self.assertIn(self.root/'assignments',seen)
        self.assertIn(self.store.location(self.key),seen)
        self.assert_final()

    def test_two_processes_commit_same_prepared_batch_once(self):
        self.prepare()
        args=[sys.executable,str(HERE/'ingestion_fault_worker.py'),str(self.root),self.key,'none','commit_once']
        children=[subprocess.Popen(args,stdout=subprocess.PIPE,stderr=subprocess.PIPE) for _ in range(2)]
        for child in children:
            out,err=child.communicate(timeout=10)
            self.assertEqual(child.returncode,0,err.decode())
        self.assert_final()

    def test_exact_post_state_bytes_are_preserved(self):
        raw=(json.dumps(self.after,indent=3,ensure_ascii=False)+'\n\n').encode()
        self.store.prepare(self.key,self.tail,raw,charges=self.charges,expected=self.expected,notes=self.notes)
        self.store.recover();self.store.commit(self.key)
        self.assertEqual((self.root/'state.json').read_bytes(),raw)
        self.assert_final()

    def test_zero_record_note_and_state_batch_is_idempotent(self):
        self.store.prepare(self.key,b'',self.after,charges=self.charges,expected=self.expected,notes=self.notes)
        self.store.recover();self.store.commit(self.key)
        self.assertEqual((self.root/'records.jsonl').read_bytes(),self.base)
        self.assertEqual(j.decode((self.root/'state.json').read_bytes()),self.after)
        for n,v in self.notes.items():self.assertEqual((self.root/n).read_bytes(),v)

    def test_missing_state_with_existing_graph_is_not_zero_cost(self):
        (self.root/'state.json').unlink()
        after={**self.after,'ingested':[self.key],'agent_cost_usd':0.25,'spent_usd':0.1}
        self.expected['state_sha256']=None
        with self.assertRaisesRegex(j.Conflict,'missing state'):
            self.store.prepare(self.key,self.tail,after,charges=self.charges,expected=self.expected)
        self.assertEqual((self.root/'records.jsonl').read_bytes(),self.base)

    def test_boolean_version_and_prepared_note_path_escape_refuse(self):
        self.prepare();path=self.store.location(self.key)/'prepared.json';m=j.decode(path.read_bytes())
        path.write_bytes(j.encode({**m,'version':True}))
        with self.assertRaisesRegex(j.Conflict,'version'):self.store.recover()
        m['notes'][0]['path']='../assignment.json'
        path.write_bytes(j.encode(m))
        with self.assertRaises(j.Conflict):self.store.recover()
        self.assertEqual((self.root/'records.jsonl').read_bytes(),self.base)


    def test_stale_planning_snapshot_cannot_overwrite_unrelated_state_changes(self):
        other={**self.before,'round':99};(self.root/'state.json').write_bytes(j.encode(other))
        with self.assertRaisesRegex(j.Conflict,'since effect planning'):self.prepare()
        self.assertEqual(j.decode((self.root/'state.json').read_bytes()),other)
        self.assertEqual((self.root/'records.jsonl').read_bytes(),self.base)

    def test_stale_planning_graph_and_missing_snapshot_refuse(self):
        (self.root/'records.jsonl').write_bytes(self.base+j.encode(record(2)))
        with self.assertRaisesRegex(j.Conflict,'since effect planning'):self.prepare()
        with self.assertRaisesRegex(j.Conflict,'snapshot'):self.prepare(expected={})

    def test_original_failure_and_correction_validation_is_preserved(self):
        for kind in ['failure','correction']:
            tail=j.encode({**record(2),'type':kind})
            with self.subTest(kind=kind),self.assertRaises(j.Conflict):
                self.store.prepare(self.key,tail,self.after,charges=self.charges,expected=self.expected)


    def test_input_changed_between_building_effects_and_prepare_refuses(self):
        self.input.write_text('{"result":"changed during planning"}')
        with self.assertRaisesRegex(j.Conflict,'input changed since planning'):self.prepare()
        self.assertEqual((self.root/'records.jsonl').read_bytes(),self.base)


    def test_snapshot_recovers_before_exposing_graph_and_state_to_planning(self):
        self.prepare();self.crash('tail:75')
        view=self.store.snapshot()
        self.assertEqual(view['records_bytes'],self.base+self.tail)
        self.assertEqual(j.decode(view['state_bytes']),self.after)
        self.assertEqual(view['expected']['records_sha256'],j.digest(self.base+self.tail))
        self.assertEqual(view['expected']['state_sha256'],j.digest(view['state_bytes']))
        self.assert_final()

    def test_empty_fresh_root_can_initialize_explicit_seed_batch(self):
        (self.root/'records.jsonl').unlink();(self.root/'state.json').unlink()
        view=self.store.snapshot()
        state={'agent_cost_usd':0,'spent_usd':0,'ingested':['init'],'executed':[]}
        self.store.prepare('init',self.base,state,charges={'agent_cost_usd':0,'spent_usd':0},expected=view['expected'])
        self.store.recover();self.store.commit('init')
        self.assertEqual((self.root/'records.jsonl').read_bytes(),self.base)
        self.assertEqual(j.decode((self.root/'state.json').read_bytes()),state)


if __name__ == '__main__':unittest.main()
