"""Regressions for the fresh Astra cross-review, using local processes and synthetic accounting only."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from hopt import agents, measure, meter, opencode, pairs, production, verification
from tests.test_replay_recovery import captures, checked, report_for, save


class RuntimeCrossReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.stream = [
            {'type': 'step_start', 'part': {'messageID': 'm1'}},
            {'type': 'text', 'part': {'messageID': 'm1', 'text': '{"answer":"complete"}'}},
            {'type': 'step_finish', 'part': {'messageID': 'm1', 'reason': 'stop', 'cost': .01}},
            {'type': 'error', 'error': {'type': 'unknown', 'message': 'transport closed'}}]

    def test_nonzero_exit_preserves_terminal_answer_and_recovers_before_readmission(self):
        script, calls = self.root / 'fake.py', self.root / 'calls'
        script.write_text('import json,sys\nfrom pathlib import Path\nsys.stdin.read()\n'
                          f'with Path({str(calls)!r}).open("a") as f: f.write("call\\n")\n'
                          f'for row in {self.stream!r}: print(json.dumps(row),flush=True)\nsys.exit(1)\n')
        folder, policy = self.root / 'session', self.root / 'policy.json'
        save(policy, {'deadline': time.time() + 30, 'proxy_admission_usd': 1, 'sessions': []})
        schema = {'type': 'object', 'properties': {'answer': {'type': 'string'}}, 'required': ['answer']}
        args = ('opencode', 'task', schema, folder, self.root, 10)
        with patch.object(opencode, 'prepare', return_value=([sys.executable, str(script)], dict(os.environ), '')):
            self.assertEqual(agents.ask(*args, model=opencode.GO_MODEL, production=policy), {'answer': 'complete'})
            self.assertEqual(json.loads((folder / 'process.json').read_text())['returncode'], 1)
            (folder / 'result.json').unlink()  # simulate interruption before checkpoint publication
            conf = json.loads(policy.read_text()); conf['deadline'] = 0; save(policy, conf)
            with patch('hopt.production.admit', side_effect=AssertionError('no new admission')):
                self.assertEqual(agents.ask(*args, model=opencode.GO_MODEL, production=policy), {'answer': 'complete'})
        self.assertEqual(calls.read_text(), 'call\n')
        self.assertEqual(json.loads((folder / 'usage.json').read_text())['total_cost_usd'], .01)
        self.assertFalse((folder / 'attempts').exists())

    def test_truncated_final_stream_blocks_admission_and_terminal_acceptance(self):
        folder = self.root / 'session'; folder.mkdir()
        save(folder / 'session.json', {'cli': 'opencode', 'model': opencode.GO_MODEL})
        (folder / 'events.jsonl').write_text('\n'.join(map(json.dumps, self.stream[:3])) + '\n{"type":"step_start"')
        agents.record_usage(folder, 'opencode', opencode.GO_MODEL)
        usage = json.loads((folder / 'usage.json').read_text())
        self.assertIsNone(usage['total_cost_usd'])
        self.assertEqual(usage['attempt_reported_cost_usd'], .01)
        self.assertEqual(usage['malformed_events'], 1)
        policy = self.root / 'policy.json'
        save(policy, {'deadline': time.time() + 30, 'proxy_admission_usd': 1, 'sessions': [str(folder)]})
        with self.assertRaises(production.UnknownUsage):
            production.admit(policy, self.root / 'next')
        with self.assertRaisesRegex(ValueError, 'malformed'):
            opencode.result(folder)

    def test_missing_ledger_is_unknown_and_never_replayed(self):
        ledger = self.root / 'ledger.jsonl'
        save(ledger, {'request_id': 'before', 'cost_usd': .01})
        post = SimpleNamespace(ledger=ledger)
        before = measure.ledger_state(post)
        with ledger.open('a') as f: f.write(json.dumps({'request_id': 'paid', 'cost_usd': .02}) + '\n')
        ledger.unlink()
        self.assertEqual(measure.deferral_state(before)['state'], 'unknown')
        package = self.root / 'package'; captures(package / 'requests')
        out = self.root / 'verify'; out.mkdir()
        save(out / 'replay-started.json', {'accounting': before})
        with patch('hopt.pairs.check', side_effect=AssertionError('no replay')) as replay:
            result = verification._measure_and_review(out, report_for(package), 'k', post, 'h', self.root, None, None)
        replay.assert_not_called()
        self.assertEqual((result['status'], result['reason_kind']), ('rejected', 'infrastructure'))
        self.assertTrue(result['unknown_cost'])
        self.assertTrue((out / 'replay-started.json').exists())

    def test_absent_or_empty_ledger_is_not_a_refusal_proof(self):
        ledger = self.root / 'ledger.jsonl'; post = SimpleNamespace(ledger=ledger)
        self.assertEqual(measure.deferral_state(measure.ledger_state(post))['state'], 'unknown')
        ledger.touch()
        self.assertEqual(measure.deferral_state(measure.ledger_state(post))['state'], 'unknown')
        before = measure.ledger_state(post)
        with ledger.open('a') as f: f.write(json.dumps({'refused': True}) + '\n')
        self.assertEqual(measure.deferral_state(before)['state'], 'zero-forward')
        ledger.rename(self.root / 'old-ledger')
        save(ledger, {'refused': True})
        self.assertEqual(measure.deferral_state(before)['state'], 'unknown')

    def test_meter_restart_keeps_provider_identity_but_real_endpoint_change_does_not(self):
        folder = captures(self.root / 'requests'); ledger = self.root / 'ledger.jsonl'
        with meter.Meter('unused', 1, ledger) as first, meter.Meter('unused', 1, ledger) as second:
            old, new = first.measured_post(), second.measured_post()
            self.assertNotEqual(old.upstream, new.upstream)
            self.assertEqual(pairs.replay_identity(folder, post=old), pairs.replay_identity(folder, post=new))
            saved = checked(); saved['replay_identity'] = pairs.replay_identity(folder, post=old)
            save(folder / 'pairs-report.json', saved)
            self.assertEqual(pairs.saved_outcome(folder, post=new)[1]['state'], 'match')
            new.provider_endpoint = 'https://different-provider.invalid'
            self.assertEqual(pairs.saved_outcome(folder, post=new)[1]['state'], 'mismatch')

    def test_successful_generation_costs_include_calibration_and_reconcile(self):
        folder, ledger = captures(self.root / 'requests', n=1), self.root / 'cost.jsonl'
        calls = []
        def post(url, body, key, betas=()):
            raw = {'input_tokens': 1000, 'output_tokens': 1}
            reply = {'content': [], 'usage': raw}
            amount = meter.price(body['model'], measure.usage_of(reply), raw)
            with ledger.open('a') as f: f.write(json.dumps({'request_id': str(len(calls)), 'cost_usd': amount}) + '\n')
            calls.append((body['model'], amount))
            return reply
        post.ledger = ledger
        models = ['claude-haiku-4-5', 'claude-haiku-5-5']
        result = measure.measure_pair(folder, 'unused', post, models=models)
        expected = {m: round(sum(c for name, c in calls if name == m), 6) for m in models}
        self.assertEqual(result['generation_cost_usd'], expected)
        self.assertAlmostEqual(result['cost_usd'], sum(expected.values()), places=6)
        self.assertEqual(len(calls), 8)
        self.assertTrue(all(result['generations'][m]['arm_cost_usd'] < expected[m] for m in models))


if __name__ == '__main__':
    unittest.main()
