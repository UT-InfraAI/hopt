"""Actual loop caller recovery tests. All jobs/providers are local counted fakes."""
import json
import os
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hopt import ingestion_journal as j, loop, records, three_arm
from hopt.production import ProductionStop, UnknownUsage
from tests.test_loop import execution, investigation, action, selection, synthesis


class IngestionIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.inv = self.root / 'inv'
        loop.init(self.inv, 'h', self.root, 'Python', 'goal')

    def write(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))

    def usage(self, folder, amount):
        self.write(folder / 'usage.json', {'cost_status':'known', 'total_cost_usd':amount})

    def question(self):
        return records.append(self.inv/'records.jsonl', 'question',
                              {'summary':'test fix','action':'variant','target':'','rationale':'why'})

    def interrupt_graph(self):
        write = j.write_all
        path = self.inv/'records.jsonl'
        def partial(fd, data):
            if path.exists() and os.fstat(fd).st_ino == path.stat().st_ino:
                write(fd, data[:37])
                raise OSError('simulated interruption during graph append')
            return write(fd, data)
        return patch.object(j, 'write_all', partial)

    def interrupt_prepared(self, key):
        atomic = j.atomic_write
        def stop(path, data):
            result = atomic(path, data)
            if path.name == 'prepared.json' and j.decode(data)['key'] == key:
                raise OSError('interrupted after durable prepared effects')
            return result
        return patch.object(j, 'atomic_write', stop)

    def test_executor_batch_recovers_ids_links_notes_and_cost_without_builder(self):
        q = self.question(); name='r01-execute-A';folder=self.inv/'assignments'/name
        result=execution(failure='counterexample');self.usage(folder,.4)
        self.write(folder/'result.json', result)
        with self.interrupt_graph(), self.assertRaises(OSError):
            loop._record_execution(self.inv,1,'A',q,name,folder,result,None)
        with patch.object(loop,'_ingest_execution',side_effect=AssertionError('builder rerun')):
            _,variant=loop._record_execution(self.inv,1,'A',q,name,folder,result,None)
        rows=loop._recs(self.inv);self.assertEqual([r['id'] for r in rows],['R1','R2','R3','R4','R5','R6'])
        self.assertEqual(rows[-1]['links']['about'],[variant['id']])
        state=loop.load_state(self.inv)
        self.assertEqual(state['executed'],[q['id']]);self.assertEqual(state['agent_cost_usd'],.4)
        self.assertEqual(state['ingested'].count(name),1)
        self.assertEqual(json.loads((folder/'assignment.json').read_text())['question'],q['id'])

    def test_investigator_multi_record_transaction_resumes_without_duplicate_questions(self):
        name='r01-investigate-A';folder=self.inv/'assignments'/name;self.usage(folder,.2)
        result=investigation('claim',action(),action('inspect'));self.write(folder/'result.json',result)
        with self.interrupt_prepared(name),self.assertRaises(OSError):
            loop._once(self.inv,name,lambda b:loop._ingest_investigation(self.inv,name,folder,'A',1,result,b))
        loop._once(self.inv,name,lambda b:self.fail('planner rerun'))
        self.assertEqual([r['type'] for r in loop._recs(self.inv)],['hypothesis','question','question'])
        self.assertEqual(loop.load_state(self.inv)['agent_cost_usd'],.2)

    def test_failure_uses_real_usage_path_and_success_only_charges_retry_delta(self):
        q=self.question();name='r01-execute-A';folder=self.inv/'assignments'/name
        self.usage(folder,.4)
        loop._record_execution(self.inv,1,'A',q,name,folder,None,RuntimeError('failed'))
        self.usage(folder,.6)
        loop._record_execution(self.inv,1,'A',q,name,folder,None,RuntimeError('failed again'))
        self.assertEqual(loop.load_state(self.inv)['agent_cost_usd'],.6)
        self.usage(folder,.9);result=execution(variant=False)
        loop._record_execution(self.inv,1,'A',q,name,folder,result,None)
        self.assertEqual(loop.load_state(self.inv)['agent_cost_usd'],.9)
        self.assertEqual(sum(r['type']=='failure' for r in loop._recs(self.inv)),1)

    def test_unknown_or_absent_failure_usage_blocks_without_zero_charge(self):
        q=self.question();name='r01-execute-A';folder=self.inv/'assignments'/name
        for amount in ['absent',None]:
            if amount is None:self.usage(folder,None)
            with self.assertRaises(UnknownUsage):
                loop._record_execution(self.inv,1,'A',q,name,folder,None,RuntimeError('failed'))
            self.assertNotIn(name+':failure',loop.load_state(self.inv)['ingested'])
            self.assertEqual(len(loop._recs(self.inv)),1)

    def test_cumulative_verification_charge_interruption_and_growth(self):
        where=self.inv/'verification'/'01';self.usage(where/'review',2)
        token='verify:cost-review:'+j.digest(j.encode(2))[:16]
        with self.interrupt_prepared(token),self.assertRaises(OSError):
            loop._verification_cost(self.inv,'verify',where,None)
        loop._verification_cost(self.inv,'verify',where,None)
        self.usage(where/'review',2.5)
        loop._verification_cost(self.inv,'verify',where,None)
        loop._verification_cost(self.inv,'verify',where,None)
        self.assertEqual(loop.load_state(self.inv)['agent_cost_usd'],2.5)
        self.usage(where/'review',1)
        with self.assertRaises(ProductionStop):loop._verification_cost(self.inv,'verify',where,None)

    def test_actual_verification_batch_recovers_without_another_verifier_call(self):
        subject=records.append(self.inv/'records.jsonl','hypothesis',{'summary':'candidate'})
        out=self.inv/'verification';where=out/'01'
        report={'status':'verified','reason_kind':'ok','reasons':[],
                'measurement':{'cost_usd':.2,'saving_pct':10},'claims':{'own':10,'basis_mismatch':False},
                'review':{},'package':str(where/'package'),'scope':{'second_regime_reasons':['second regime']}}
        def verify(out,index):self.write(where/'report.json',report);return report
        args=(self.inv,{},'discovery',subject,{'title':'candidate'},verify,out,1,1,'fake',1)
        with self.interrupt_graph(),self.assertRaises(OSError):loop._verify_record(*args)
        args=(*args[:5],lambda *a:self.fail('verifier rerun'),*args[6:])
        self.assertEqual(loop._verify_record(*args)['status'],'verified')
        rows=loop._recs(self.inv)
        self.assertEqual([r['type'] for r in rows],['hypothesis','observation','variant','question'])
        self.assertEqual(rows[2]['links']['consumed'],['R2'])
        self.assertEqual(rows[3]['links']['about'],['R3'])
        self.assertEqual(loop.load_state(self.inv)['spent_usd'],.2)

    def test_saved_measurement_is_ingested_after_interrupt_without_second_paid_call(self):
        req=self.inv/'captures';self.write(req/'bug-1.json',{});self.write(req/'fixed-1.json',{})
        v=records.append(self.inv/'records.jsonl','variant',{'requests':str(req),'wire_format':'anthropic-messages'})
        measured={'cost_usd':.3,'saving_pct':-5}
        with patch.object(loop.pairs,'check',return_value={'measurement':measured}) as provider:
            with self.interrupt_graph(),self.assertRaises(OSError):
                loop.measure_variant(self.inv,v['id'],'fake',None,1)
            row=loop.measure_variant(self.inv,v['id'],'fake',None,1)
            loop.measure_variant(self.inv,v['id'],'fake',None,1)
        self.assertEqual(provider.call_count,1)
        self.assertEqual(row['type'],'observation')
        self.assertEqual(loop.load_state(self.inv)['spent_usd'],.3)
        self.assertEqual(loop._recs(self.inv)[-1]['links']['consumed'],[row['id']])

    def test_unresolved_measurement_attempt_is_not_replayed_or_zero_filled(self):
        req=self.inv/'captures';self.write(req/'bug-1.json',{});self.write(req/'fixed-1.json',{})
        v=records.append(self.inv/'records.jsonl','variant',{'requests':str(req)})
        with patch.object(loop.pairs,'check',side_effect=RuntimeError('lost paid response')) as provider:
            for _ in range(2):
                with self.assertRaises(ProductionStop):loop.measure_variant(self.inv,v['id'],'fake',None,1)
        self.assertEqual(provider.call_count,1)
        error=next((self.inv/'measurements').glob('*/error.json'))
        self.assertIsNone(json.loads(error.read_text())['cost_usd'])
        self.assertEqual(len(loop._recs(self.inv)),1)

    def test_measure_host_recovers_bookkeeping_without_nested_verification_again(self):
        v=records.append(self.inv/'records.jsonl','variant',{'summary':'v','patch':'fake','requests':'fake'})
        q=records.append(self.inv/'records.jsonl','question',{'summary':'measure','action':'measure','target':v['id']})
        conf={'repo':str(self.root),'harness':'h','goal':'goal','explore':{'executors':1},'rulebook':str(loop.RULEBOOK)}
        def read(inv,conf,name,folder,*args,**kwargs):
            result=selection(q['id']) if 'select' in name else synthesis()
            self.usage(folder,.1);self.write(folder/'result.json',result);return result
        with patch.object(loop,'_read_only',side_effect=read),patch.object(loop,'_upstream',return_value=None),\
             patch.object(loop,'_verify_variant',return_value={'status':'verified'}) as verifier:
            with self.interrupt_prepared('r02-measure-host'),self.assertRaises(OSError):
                loop._round(self.inv,conf,2,None,'fake',None,1,None)
            loop._round(self.inv,conf,2,None,'fake',None,1,None)
        self.assertEqual(verifier.call_count,1)
        self.assertEqual(loop.load_state(self.inv)['executed'].count(q['id']),1)

    def test_packet_adapter_preserves_links_and_recovers_without_rebuilding(self):
        packet=self.root/'packet';finding={'title':'one','mechanism':'m','evidence':[],
            'source_id':'finding-1','measurement':'none','reach':'default'}
        findings=[finding,{**finding,'source_id':'finding-2'}]
        self.write(packet/'discovery.json',{'findings':findings})
        with self.interrupt_prepared('paired-packet'),self.assertRaises(OSError):
            three_arm.ingest_packet(self.inv,packet)
        three_arm.ingest_packet(self.inv,packet)
        rows=loop._recs(self.inv)
        self.assertEqual([r['type'] for r in rows],['hypothesis','question','hypothesis','question'])
        self.assertEqual(rows[1]['links']['about'],['R1']);self.assertEqual(rows[3]['links']['about'],['R3'])

    def test_initialize_seeds_recovers_before_exposing_configuration(self):
        seed=self.root/'seed';self.write(seed/'verify.json',[{'candidate':'c','verdict':'yes'}])
        self.write(seed/'repro.json',[{'candidate':'c','folder':'capture','reproduced':'yes'}])
        inv=self.root/'seeded'
        with self.interrupt_prepared('initialize'),self.assertRaises(OSError):
            loop.init(inv,'h',self.root,'Python','seeded',seeds=[(seed,'other')])
        self.assertFalse((inv/'investigation.json').exists())
        loop.init(inv,'h',self.root,'Python','seeded',seeds=[(seed,'other')])
        rows=loop._recs(inv);self.assertEqual(len(rows),2)
        self.assertEqual(rows[1]['links']['supports'],['R1'])
        self.assertEqual(rows[0]['origin'],'other')
        self.assertTrue((inv/'investigation.json').exists())

    def test_state_writer_recovers_and_refuses_stale_snapshot(self):
        stale=loop.load_state(self.inv)
        with self.interrupt_prepared('bookkeeping'),self.assertRaises(OSError):
            loop._once(self.inv,'bookkeeping',lambda b:b.state.update(round=1),agent_amount=0)
        stale['round']=99
        with self.assertRaisesRegex(j.Conflict,'stale state'):loop.save_state(self.inv,stale)
        self.assertEqual(loop.load_state(self.inv)['round'],1)

    def test_graph_reader_recovers_before_parsing_torn_tail(self):
        q=self.question()
        with self.interrupt_graph(),self.assertRaises(OSError):
            loop._once(self.inv,'graph',lambda b:records.append(b.graph,'observation',{},links={'about':[q['id']]}),agent_amount=0)
        self.assertEqual([r['id'] for r in records.load(self.inv/'records.jsonl')],['R1','R2'])

    def test_separate_arms_do_not_share_default_state_lists(self):
        other=self.root/'other';loop.init(other,'h',self.root,'Python','other')
        loop._once(self.inv,'only-this-arm',lambda b:None,agent_amount=0)
        self.assertNotIn('only-this-arm',loop.load_state(other)['ingested'])

    def test_legacy_read_is_nonmutating_and_write_refuses(self):
        inv=self.root/'legacy';self.write(inv/'state.json',{'ingested':['old'],'executed':[],
            'agent_cost_usd':1,'spent_usd':2})
        before=(inv/'state.json').read_bytes();loop.load_state(inv)
        self.assertFalse((inv/'.ingestion').exists())
        with self.assertRaises(j.Conflict):loop._once(inv,'new',lambda b:None,agent_amount=0)
        self.assertEqual((inv/'state.json').read_bytes(),before)


    def test_measure_auto_bookkeeping_recovers_without_second_replay(self):
        q=self.question();req=self.inv/'captures'
        self.write(req/'bug-1.json',{});self.write(req/'fixed-1.json',{})
        v=records.append(self.inv/'records.jsonl','variant',{'requests':str(req),'summary':'v'})
        conf={'repo':str(self.root),'harness':'h','goal':'goal','rulebook':str(loop.RULEBOOK)}
        def read(inv,conf,name,folder,*args,**kwargs):
            result=(selection(q['id']) if 'select' in name else
                    {'verdict':'supported','why':'same workload','issues':[],'consumed':[]} if 'review' in name else synthesis())
            self.usage(folder,.1);self.write(folder/'result.json',result);return result
        with patch.object(loop,'_read_only',side_effect=read),patch.object(loop,'_upstream',return_value=None),\
             patch.object(loop,'_execute_many',return_value=[(q,execution(),v)]),\
             patch.object(loop.pairs,'check',return_value={'measurement':{'cost_usd':.2,'saving_pct':10}}) as provider:
            with self.interrupt_prepared('r02-measure-auto'),self.assertRaises(OSError):
                loop._round(self.inv,conf,2,None,'fake',None,1,None)
            loop._round(self.inv,conf,2,None,'fake',None,1,None)
        self.assertEqual(provider.call_count,1)
        self.assertEqual(loop.load_state(self.inv)['spent_usd'],.2)


    def test_run_entrypoint_recovers_initialization_before_reading_configuration(self):
        inv=self.root/'pending-init'
        with self.interrupt_prepared('initialize'),self.assertRaises(OSError):
            loop.init(inv,'h',self.root,'Python','goal')
        self.assertFalse((inv/'investigation.json').exists())
        state=loop.run(inv,rounds=0)
        self.assertEqual(state['round'],0)
        self.assertTrue((inv/'investigation.json').exists())

    def test_packet_adapter_refuses_rows_not_matching_the_bound_packet(self):
        packet=self.root/'packet';self.write(packet/'discovery.json',{'findings':[]})
        with self.assertRaisesRegex(j.Conflict,'packet findings changed'):
            loop.ingest_packet_rows(self.inv,packet,[{'title':'injected'}])
        self.assertNotIn('paired-packet',loop.load_state(self.inv)['ingested'])

    def test_status_recovers_pending_graph_state_and_notes_as_one_snapshot(self):
        name='r01-investigate-A';folder=self.inv/'assignments'/name;self.usage(folder,.2)
        result=investigation('claim',action());self.write(folder/'result.json',result)
        with self.interrupt_prepared(name),self.assertRaises(OSError):
            loop._once(self.inv,name,lambda b:loop._ingest_investigation(self.inv,name,folder,'A',1,result,b))
        text=loop.status(self.inv)
        self.assertIn('agent sessions: $0.2',text)
        self.assertIn(name,text);self.assertIn('R2 question',text)


    def test_shared_pairs_outcome_survives_crash_before_local_result_publication(self):
        req=self.inv/'captures';self.write(req/'bug-1.json',{});self.write(req/'fixed-1.json',{})
        v=records.append(self.inv/'records.jsonl','variant',{'requests':str(req)})
        result={'cost_usd':.3,'saving_pct':10}
        def paid(folder,key,post,wire):
            report={'measurement':result,'replay_identity':loop.pairs.replay_identity(folder,wire,post,True)}
            self.write(folder/'pairs-report.json',report)
            return report
        atomic=j.atomic_write
        def crash(path,data):
            if path.name=='result.json' and path.parent.parent.name=='measurements':
                raise OSError('after shared paid outcome, before local save')
            return atomic(path,data)
        with patch.object(loop.pairs,'check',side_effect=paid) as provider:
            with patch.object(j,'atomic_write',side_effect=crash),self.assertRaises(OSError):
                loop.measure_variant(self.inv,v['id'],'fake',None,1)
            loop.measure_variant(self.inv,v['id'],'fake',None,1)
        self.assertEqual(provider.call_count,1)
        self.assertEqual(loop.load_state(self.inv)['spent_usd'],.3)


    def test_verified_zero_forward_measurement_deferral_preserves_attempt_and_allows_retry(self):
        req=self.inv/'captures';self.write(req/'bug-1.json',{});self.write(req/'fixed-1.json',{})
        v=records.append(self.inv/'records.jsonl','variant',{'requests':str(req)})
        def refused(folder,key,post,wire):
            self.write(folder/'pairs-report.json',{'replay_status':'deferred',
                'replay_identity':loop.pairs.replay_identity(folder,wire,post,True),
                'request_accounting':{'transport':'none','ledger':None,'offset':None}})
            raise loop.meter.BudgetDeferred('no send')
        with patch.object(loop.pairs,'check',side_effect=refused) as provider:
            self.assertIsNone(loop.measure_variant(self.inv,v['id'],'fake',None,1))
        self.assertEqual(provider.call_count,1)
        attempts=list((self.inv/'measurements').glob('*/deferred-*.json'))
        self.assertEqual(len(attempts),1)
        self.assertEqual(j.decode(attempts[0].read_bytes())['cost_usd'],0)
        with patch.object(loop.pairs,'check',return_value={'measurement':{'cost_usd':.2,'saving_pct':5}}):
            loop.measure_variant(self.inv,v['id'],'fake',None,1)
        self.assertEqual(loop.load_state(self.inv)['spent_usd'],.2)

    def test_budget_deferred_with_unknown_transport_does_not_clear_intent(self):
        req=self.inv/'captures';self.write(req/'bug-1.json',{});self.write(req/'fixed-1.json',{})
        v=records.append(self.inv/'records.jsonl','variant',{'requests':str(req)})
        def post(*args):self.fail('network is forbidden')
        def refused(folder,key,post,wire):
            self.write(folder/'pairs-report.json',{'replay_status':'deferred',
                'replay_identity':loop.pairs.replay_identity(folder,wire,post,True),
                'request_accounting':{'transport':'unknown','ledger':None,'offset':None}})
            raise loop.meter.BudgetDeferred('unknown send')
        with patch.object(loop.pairs,'check',side_effect=refused) as provider:
            for _ in range(2):
                with self.assertRaises(ProductionStop):loop.measure_variant(self.inv,v['id'],'fake',post,1)
        self.assertEqual(provider.call_count,1)
        self.assertEqual(len(list((self.inv/'measurements').glob('*/started.json'))),1)


    def test_partial_format_repair_evidence_cannot_hide_unknown_usage(self):
        q=self.question();name='r01-execute-A';folder=self.inv/'assignments'/name
        self.usage(folder,.4);self.write(folder/'format-repair/process.json',{'status':'interrupted'})
        with self.assertRaises(UnknownUsage):
            loop._record_execution(self.inv,1,'A',q,name,folder,None,RuntimeError('failed'))
        self.usage(folder/'format-repair',.2)
        loop._record_execution(self.inv,1,'A',q,name,folder,None,RuntimeError('failed'))
        self.assertEqual(loop.load_state(self.inv)['agent_cost_usd'],.6)


    def test_explore_commits_research_api_spend_with_findings_before_any_resume_admission(self):
        conf={'repo':str(self.root),'harness':'h','language':'Python','explore':{
            'sessions':1,'parallel':1,'lenses':None,'measure_tool':False}}
        name='r01-explore-s1';folder=self.inv/'assignments'/name
        def session(conf,entry,folder,*args,**kwargs):
            self.usage(folder,.4)
            self.write(folder/'result.json',{'findings':[{'title':'candidate','mechanism':'m',
                'evidence':[],'reproduced':'yes','measurement':'none','reach':'default'}]})
            (folder/'meter.jsonl').write_text(json.dumps({'cost_usd':.3})+'\n')
        with patch.object(loop.deps,'install'),patch.object(loop.vanilla,'entry_for',return_value={}),\
             patch.object(loop.vanilla,'run_session',side_effect=session):
            with self.interrupt_prepared(name),self.assertRaises(OSError):
                loop._explore(self.inv,conf,None,None,None,1,None)
        state=loop.load_state(self.inv)
        self.assertEqual(state['agent_cost_usd'],.4);self.assertEqual(state['spent_usd'],.3)
        self.assertEqual(len(loop._recs(self.inv)),2)
        # A later cumulative ledger growth applies just the delta, without duplicate findings.
        self.usage(folder,.5)
        (folder/'meter.jsonl').write_text(json.dumps({'cost_usd':.6})+'\n')
        loop._once(self.inv,name,lambda b:self.fail('findings replayed'),api_amount=.6,api_source=folder/'meter.jsonl')
        state=loop.load_state(self.inv)
        self.assertEqual(state['agent_cost_usd'],.5);self.assertEqual(state['spent_usd'],.6)
        self.assertEqual(len(loop._recs(self.inv)),2)


    def test_verification_cost_changed_between_read_and_plan_refuses(self):
        where=self.inv/'verification'/'01';self.usage(where/'review',.2)
        with patch.object(loop,'_usage',side_effect=[.2,.3]),self.assertRaisesRegex(j.Conflict,'usage changed'):
            loop._verification_cost(self.inv,'verify',where,None)
        self.assertEqual(loop.load_state(self.inv)['agent_cost_usd'],0)

    def test_research_api_cost_changed_before_planning_refuses(self):
        folder=self.inv/'assignments'/'research';self.usage(folder,.1)
        (folder/'meter.jsonl').write_text(json.dumps({'cost_usd':.3})+'\n')
        with self.assertRaisesRegex(j.Conflict,'usage changed before planning'):
            loop._once(self.inv,'research',lambda b:None,api_amount=.2,api_source=folder/'meter.jsonl')
        self.assertEqual(loop.load_state(self.inv)['spent_usd'],0)


    def test_executor_process_exit_mid_record_recovers_through_real_caller(self):
        q=self.question();name='r01-execute-A';folder=self.inv/'assignments'/name
        result=execution(failure='counterexample');self.usage(folder,.4);self.write(folder/'result.json',result)
        code = """
import json, os, sys
from pathlib import Path
from unittest.mock import patch
from hopt import loop, ingestion_journal as j
inv=Path(sys.argv[1]);folder=inv/'assignments/r01-execute-A'
q=loop._recs(inv)[0];result=json.loads((folder/'result.json').read_text())
original=j.write_all
inode=(inv/'records.jsonl').stat().st_ino
def crash(fd,data):
    if os.fstat(fd).st_ino==inode:
        original(fd,data[:37]);os._exit(91)
    return original(fd,data)
with patch.object(j,'write_all',crash):
    loop._record_execution(inv,1,'A',q,'r01-execute-A',folder,result,None)
"""
        proc=subprocess.run([sys.executable,'-c',code,str(self.inv)],capture_output=True,timeout=15)
        self.assertEqual(proc.returncode,91,proc.stderr.decode())
        with patch.object(loop,'_ingest_execution',side_effect=AssertionError('builder rerun')):
            loop._record_execution(self.inv,1,'A',q,name,folder,result,None)
        self.assertEqual(len(loop._recs(self.inv)),6)
        self.assertEqual(loop.load_state(self.inv)['agent_cost_usd'],.4)


    def test_historical_missing_cost_is_not_defaulted_to_zero_even_for_readers(self):
        inv=self.root/'unknown-history';self.write(inv/'state.json',{'ingested':[],'executed':[],'spent_usd':0})
        before=(inv/'state.json').read_bytes()
        with self.assertRaises(j.Conflict):loop.load_state(inv)
        self.assertEqual((inv/'state.json').read_bytes(),before)
        self.assertFalse((inv/'.ingestion').exists())


if __name__ == '__main__':
    unittest.main()
