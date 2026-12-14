import json
import time
from unittest.mock import patch

from hopt import agents, loop, opencode, production, submission
from tests.helpers import BINARIES, FakeCLITestCase

SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}}


class SubmissionTests(FakeCLITestCase):
    def run_answer(self, schema=SCHEMA, **kwargs):
        return agents.ask("opencode", "task", schema, self.tmp / "session", self.tmp, 15,
                          binaries=BINARIES, **kwargs)

    def test_adapter_keeps_raw_qualifiers_disables_tools_and_charges_both_calls(self):
        raw = {"answer": "supported only on this workload", "limitations": "Title quality untested"}
        self.set_script(results=[raw, {"answer": raw["answer"]}], cost=0.2)
        policy = self.tmp / "policy.json"
        agents.write_json(policy, {"deadline": time.time()+60, "proxy_admission_usd": 2, "sessions": []})
        self.assertEqual(self.run_answer(production=policy), {"answer": raw["answer"]})
        folder = self.tmp / "session"
        self.assertEqual(json.loads((folder/'answer.json').read_text()), raw)
        audit = json.loads((folder/'schema-adaptation.json').read_text())
        self.assertEqual(audit['extra_fields'], [{'path':'/limitations','value':raw['limitations']}])
        self.assertTrue(audit['known_fields_unchanged'])
        config = json.loads((folder/'format-repair/opencode/config/opencode/opencode.json').read_text())
        self.assertEqual(config['agents']['hopt']['permissions'], [{'action':'*','resource':'*','effect':'deny'}])
        self.assertEqual(len(self.calls()), 2)
        self.assertAlmostEqual(production.spent_usd(json.loads(policy.read_text())), 0.4)
        self.assertAlmostEqual(agents.tree_cost(folder), 0.4)
        self.assertAlmostEqual(loop._usage(folder), 0.4)
        self.run_answer(production=policy)
        self.assertEqual(len(self.calls()), 2)

    def test_nested_extensions_do_not_change_array_order_or_known_values(self):
        schema = {'type':'object','properties':{'items':{'type':'array','items':SCHEMA}}}
        raw = {'items':[{'answer':'first','x/y':{'uncertain':True}}, {'answer':'second','note':''}]}
        normalized = {'items':[{'answer':'first'},{'answer':'second'}]}
        self.set_script(results=[raw, normalized])
        self.assertEqual(self.run_answer(schema), normalized)
        audit = json.loads((self.tmp/'session/schema-adaptation.json').read_text())
        self.assertEqual([x['path'] for x in audit['extra_fields']], ['/items/0/x~1y','/items/1/note'])

    def test_missing_or_wrong_fields_never_trigger_fabrication(self):
        for value in ({'other':'x'}, {'answer':3,'extra':'x'}):
            with self.subTest(value=value):
                folder = self.tmp / str(len(list(self.tmp.iterdir())))
                self.set_script(result=value)
                with self.assertRaises(ValueError):
                    agents.ask('opencode','task',SCHEMA,folder,self.tmp,15,binaries=BINARIES)
                self.assertFalse((folder/'result.json').exists())
                self.assertFalse((folder/'format-repair').exists())
                self.assertEqual(json.loads((folder/'answer.json').read_text()),value)

    def test_adapter_cannot_rewrite_claims(self):
        self.set_script(results=[{'answer':'unverified','extra':1},{'answer':'verified'}])
        with self.assertRaisesRegex(ValueError,'changed declared content'):
            self.run_answer()
        self.assertFalse((self.tmp/'session/result.json').exists())
        self.assertEqual(len(self.calls()),2)

    def test_adapter_cannot_replace_boolean_with_equal_number(self):
        schema={'type':'object','properties':{'value':{'type':['boolean','number']}}}
        self.set_script(results=[{'value':True,'extra':1},{'value':1}])
        with self.assertRaisesRegex(ValueError,'changed declared content'):
            self.run_answer(schema)

    def test_failed_format_call_is_not_recursively_repaired(self):
        self.set_script(results=[{'answer':'a','extra':1},{'answer':'a','still_extra':2}])
        with self.assertRaises(ValueError):
            self.run_answer()
        self.assertEqual(len(self.calls()),2)
        self.assertFalse((self.tmp/'session/result.json').exists())

    def test_unknown_usage_or_expired_time_prevents_adapter_call(self):
        folder=self.tmp/'session';folder.mkdir()
        agents.write_json(folder/'usage.json',{'total_cost_usd':None})
        with patch('hopt.agents.ask') as ask:
            with self.assertRaisesRegex(ValueError,'Unknown agent cost'):
                submission.repair({'answer':'ok','extra':1},SCHEMA,folder,model=opencode.MODEL,timeout=10)
            agents.write_json(folder/'usage.json',{'total_cost_usd':0})
            with self.assertRaisesRegex(ValueError,'No time remaining'):
                submission.repair({'answer':'ok','extra':1},SCHEMA,folder,model=opencode.MODEL,timeout=0)
            ask.assert_not_called()
