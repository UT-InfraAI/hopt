import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from hopt import agents, loop, meter, production, three_arm
from tests.helpers import BINARIES, FakeCLITestCase, init_git_repo
from tests.test_loop import selection, synthesis
from tests.test_meter import Upstream, call, USAGE
from tests.test_staging import PackageFixture


def finding():
    return {'title': 'Cache boundary', 'mechanism': 'Trailing content misses marker', 'evidence': ['scratch/probe.py:1'],
            'measurement': 'not measured', 'reach': 'default', 'reproduced': 'yes', 'fixed': False,
            'measured_saving_percent': None, 'confidence': 'high'}


class ContinuationTests(FakeCLITestCase):
    def policy(self, spent=None):
        p = self.tmp / 'policy.json'
        sessions = []
        if spent is not None:
            folder = self.tmp / 'prior'
            folder.mkdir()
            three_arm.save(folder / 'usage.json', {'total_cost_usd': spent})
            sessions = [str(folder)]
        three_arm.save(p, {'deadline': time.time()+60, 'proxy_admission_usd': 10, 'sessions': sessions})
        return p

    def test_admission_uses_all_actual_cost_and_refuses_at_ceiling(self):
        policy = self.policy(10)
        with self.assertRaises(production.ProductionStop):
            production.admit(policy, self.tmp / 'new')
        self.assertEqual(len(three_arm.read(policy)['sessions']), 1)

    def test_unknown_attempt_cost_is_not_zero(self):
        policy = self.policy()
        prior = self.tmp / 'prior'
        three_arm.save(prior / 'usage.json', {'total_cost_usd': None})
        value = three_arm.read(policy)
        value['sessions'] = [str(prior)]
        three_arm.save(policy, value)
        with self.assertRaisesRegex(production.ProductionStop, 'unknown'):
            production.admit(policy, self.tmp / 'new')

    def test_cached_success_does_not_need_new_admission_and_deadline_prevents_launch(self):
        schema = {'type': 'object', 'properties': {'answer': {'type': 'string'}}}
        self.set_script(mode='codex', result={'answer': 'ok'})
        policy = self.policy()
        args = ('codex', 'prompt', schema, self.tmp / 'session', self.tmp, 30)
        agents.ask(*args, model='gpt-6.1-sol', binaries=BINARIES, production=policy)
        p = three_arm.read(policy);p['deadline'] = 0;three_arm.save(policy, p)
        self.assertEqual(agents.ask(*args, model='gpt-6.1-sol', binaries=BINARIES, production=policy), {'answer': 'ok'})
        with self.assertRaises(production.ProductionStop):
            agents.ask('codex', 'prompt', schema, self.tmp / 'other', self.tmp, 30, production=policy)
        self.assertEqual(len(self.calls()), 1)

    def test_actual_agent_is_stopped_at_remaining_wall_deadline(self):
        import subprocess
        schema = {'type': 'object', 'properties': {'answer': {'type': 'string'}}}
        self.set_script(mode='codex', result={'answer': 'ok'}, sleep=5)
        policy = self.policy();value = three_arm.read(policy);value['deadline'] = time.time()+.2;three_arm.save(policy, value)
        start = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            agents.ask('codex', 'prompt', schema, self.tmp / 'session', self.tmp, 30,
                       model='gpt-6.1-sol', binaries=BINARIES, production=policy)
        self.assertLess(time.monotonic()-start, 2)
        self.assertEqual(three_arm.read(self.tmp / 'session/process.json')['stop_reason'], 'timeout')
        self.assertIsNone(three_arm.read(self.tmp / 'session/usage.json')['total_cost_usd'])

    def test_packet_is_complete_hashed_and_does_not_edit_original(self):
        workspace = self.tmp / 'workspace';(workspace / 'probes').mkdir(parents=True)
        (workspace / 'probes/probe.py').write_text('assert True\n')
        (workspace / 'node_modules').mkdir();(workspace / 'node_modules/large').write_text('regenerable')
        session = self.tmp / 'discovery';session.mkdir()
        three_arm.save(session / 'run.json', {'workspace': str(workspace)})
        three_arm.save(session / 'result.json', {'findings': [finding()]})
        (session / 'patch.diff').write_text('')
        refs = self.tmp / 'refs';refs.mkdir();three_arm.save(refs / 'rulebook.json', {'rules': []})
        before = three_arm.hashes(workspace)
        digest = three_arm.freeze_packet(session, self.tmp / 'packet', refs)
        three_arm.verify_packet(self.tmp / 'packet', digest)
        self.assertEqual(three_arm.hashes(workspace), before)
        self.assertEqual(three_arm.read(self.tmp / 'packet/original-result.json'), three_arm.read(session / 'result.json'))
        self.assertFalse((self.tmp / 'packet/scratch/node_modules').exists())
        frozen = three_arm.read(self.tmp / 'packet/byte-hashes.json')
        self.assertIn('scratch/probes/probe.py', frozen)
        probe = self.tmp / 'packet/scratch/probes/probe.py'
        original_mode = probe.stat().st_mode
        probe.chmod(original_mode ^ 0o100)
        with self.assertRaisesRegex(ValueError, 'packet changed'):
            three_arm.verify_packet(self.tmp / 'packet', digest)
        probe.chmod(original_mode)
        (self.tmp / 'packet/scratch/probes/probe.py').write_text('changed')
        self.assertNotEqual(three_arm.hashes(self.tmp / 'packet')['scratch/probes/probe.py'], frozen['scratch/probes/probe.py'])
        with self.assertRaisesRegex(ValueError, 'packet changed'):
            three_arm.verify_packet(self.tmp / 'packet', digest)

    def test_paired_ingestion_enters_real_selector_without_discovery(self):
        repo = init_git_repo(self.tmp / 'repo')
        packet = self.tmp / 'packet';packet.mkdir()
        three_arm.save(packet / 'discovery.json', {'findings': [finding()]})
        inv = self.tmp / 'B'
        loop.init(inv, 'h', repo, 'TypeScript', 'goal', explore=loop.EXPLORE_DEFAULTS)
        policy = self.policy()
        conf = three_arm.read(inv / 'investigation.json');conf.update(continuation_packet=str(packet), production_contract='PR contract',
            agent={'cli': 'codex', 'model': 'gpt-6.1-sol', 'effort': 'high', 'production': str(policy)})
        three_arm.save(inv / 'investigation.json', conf)
        three_arm.ingest_packet(inv, packet)
        count = len(loop._recs(inv));three_arm.ingest_packet(inv, packet)
        self.assertEqual(len(loop._recs(inv)), count)
        self.set_script(mode='codex', results=[selection('R2'), synthesis(done=True)])
        with patch('hopt.loop._explore', side_effect=AssertionError('must not rediscover')), patch('hopt.loop._execute_many', return_value=[]):
            loop.run(inv, 1, binaries=BINARIES)
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(len(three_arm.read(policy)['sessions']), 2)  # Selector and Synthesis both count
        self.assertIn('you are the Selector', self.calls()[0]['prompt'])
        self.assertIn('PR contract', self.calls()[0]['prompt'])
        self.assertIn(str(packet), loop._read_dirs(inv, loop._recs(inv)))

    def test_missing_output_never_triggers_package_preparation_or_mutation(self):
        package = self.tmp / 'package';package.mkdir();(package / 'patch.diff').write_text('')
        repo = init_git_repo(self.tmp / 'repo')
        before = three_arm.hashes(package)
        with patch('hopt.verification.rerun_package') as rerun, patch('hopt.verification.verify_finding', side_effect=AssertionError('no repair')):
            checked = three_arm.assess_package(package, repo, self.tmp / 'assessment', None, None)
        rerun.assert_not_called()
        self.assertEqual(three_arm.hashes(package), before)
        self.assertEqual(three_arm.assessment_outcome(checked, {'outcome': 'ready'}), 'incomplete')

    def test_legacy_assessment_stops_for_interrupted_replay_without_writing_results(self):
        root = self.tmp / 'legacy'
        base = init_git_repo(self.tmp / 'base')
        for family, names in (('A', ['s01', 's02', 's03']), ('B', ['s01', 's02', 's03']), ('C', ['c01'])):
            for name in names:
                folder = root / 'production' / family / name
                three_arm.save(folder / 'production-status.json', {})
                items = []
                if (family, name) == ('A', 's01'):
                    three_arm.save(folder / 'submission/package/data.json', {'frozen': True})
                    (folder / 'submission/package/patch.diff').write_text('test patch')
                    items = [{'source_id': 'finding-1', 'title': 't', 'mechanism': 'm',
                              'package': 'package', 'scope': 'default', 'limitations': ''}]
                three_arm.freeze_output(folder, {'items': items})
        marker = root / 'assessment-private/checks/F001/replay-started.json'
        three_arm.save(marker, {'started': True})
        config = self.tmp / 'legacy-config.json'
        three_arm.save(config, {'root': str(root), 'repo': str(base)})
        key = self.tmp / 'fake-key'
        key.write_text('not-a-provider-key')
        with patch('hopt.pairs.check') as replay, patch('hopt.agents.ask') as ask:
            with self.assertRaisesRegex(three_arm.AssessmentStateError, 'reconcile'):
                three_arm.assess_study(config, key)
        replay.assert_not_called()
        ask.assert_not_called()
        self.assertFalse((root / 'assessment-results.json').exists())
        self.assertFalse((root / 'anonymous-outputs/F001/report.json').exists())
        self.assertEqual(three_arm.read(marker), {'started': True})

    def test_completion_finalizes_real_snapshot_without_preexisting_output_directory(self):
        base = init_git_repo(self.tmp / 'base')
        packet = self.tmp / 'packet';packet.mkdir()
        three_arm.save(packet / 'discovery.json', {'findings': [finding()]})
        self.set_script(mode='codex', result={'done': True, 'items': [], 'notes': 'honest incomplete'})
        proxy = SimpleNamespace(token='session-only', host_url='http://127.0.0.1:1', container_url='http://host.docker.internal:1', cap_usd=3)
        folder = self.tmp / 'completion'
        with patch('hopt.containers.start', return_value='hopt-test'), patch('hopt.containers.stop'):
            result = three_arm.completion(folder, base, packet, None, proxy, binaries=BINARIES)
        self.assertTrue((folder / 'submission/patch.diff').is_file())
        self.assertTrue((folder / 'frozen-output-hashes.json').exists())
        self.assertEqual(result['items'][0]['outcome'], 'incomplete')

    def test_completed_completion_turn_is_frozen_before_expired_admission(self):
        base = init_git_repo(self.tmp / 'base')
        folder = self.tmp / 'B/production'
        repo = init_git_repo(folder / 'workspace/base')
        packet = self.tmp / 'packet'
        three_arm.save(packet / 'discovery.json', {'findings': [finding()]})
        policy = self.tmp / 'policy.json'
        three_arm.save(policy, {'started_at': 0, 'deadline': 1, 'proxy_admission_usd': 300, 'sessions': []})
        three_arm.save(folder / 'turn01/result.json', {'done': True, 'items': [], 'notes': 'completed before stop'})
        with patch('hopt.production.admit', side_effect=AssertionError('no new admission')), \
                patch('hopt.agents.ask', side_effect=AssertionError('no new agent')), \
                patch('hopt.containers.start', side_effect=AssertionError('no new container')):
            result = three_arm.completion(folder, base, packet, None, None, policy)
        self.assertEqual(result['notes'], 'completed before stop')
        self.assertTrue((folder / 'frozen-output-hashes.json').is_file())
        self.assertTrue((folder / 'turn01/result.json').is_file())

    def test_a_loop_completion_runs_until_the_moved_deadline_and_may_read_but_not_write_host_paths(self):
        base = init_git_repo(self.tmp / 'base')
        packet, inv = self.tmp / 'packet', self.tmp / 'inv'
        three_arm.save(packet / 'discovery.json', {'findings': [finding()]})
        inv.mkdir()
        policy = self.tmp / 'policy.json'
        three_arm.save(policy, {'started_at': time.time(), 'deadline': time.time() + 30 * 3600,
                                'proxy_admission_usd': 300, 'sessions': []})
        production.pause(policy, 3 * 3600)  # a usage-limit wait moves the deadline
        proxy = SimpleNamespace(token='t', host_url='http://127.0.0.1:1', container_url='http://h:1', cap_usd=1)
        seen = []

        def ask(cli, prompt, schema, folder, cwd, timeout, **kwargs):
            seen.append((prompt, timeout))
            return {'done': True, 'items': [], 'notes': ''}
        for run, (use_policy, allowance) in enumerate(((policy, 'ALLOWANCE.'), (None, None))):
            with patch('hopt.containers.start', return_value='c'), patch('hopt.containers.stop'), \
                    patch('hopt.agents.ask', ask), patch('hopt.three_arm._freeze_completion', return_value={}):
                three_arm.completion(self.tmp / f'run{run}', base, packet, inv, proxy, use_policy, allowance=allowance)
        (prompt, timeout), (_, legacy) = seen
        self.assertAlmostEqual(timeout, 33 * 3600, delta=60)
        self.assertEqual(legacy, three_arm.vanilla.TIMEOUT)  # without a policy nothing changes
        self.assertIn(f'ALLOWANCE. Active deadline epoch: {three_arm.read(policy)["deadline"]:.0f} (', prompt)
        self.assertIn('32 h 5', prompt)
        self.assertIn(f'actual packages at {inv}', prompt)
        self.assertIn('write none of their host paths or loop record ids into your package files', prompt)

    def test_budget_unknown_overrides_claimed_ready_or_refuted(self):
        for proposed in ('ready', 'refuted'):
            self.assertEqual(three_arm.assessment_outcome({'budget_limited': 'cap'}, {'outcome': proposed}), 'budget-unknown')
        with self.assertRaises(ValueError):
            three_arm.contained(self.tmp, '../escape')
        with self.assertRaisesRegex(ValueError, 'approval'):
            three_arm.descriptive_results(None, {}, {})

    def test_costs_exclude_historical_packet_agent_metadata(self):
        call_dir = self.tmp / 'actual-call'
        three_arm.save(call_dir / 'session.json', {'cli': 'codex'})
        three_arm.save(call_dir / 'usage.json', {'total_cost_usd': 2.5})
        folder = self.tmp / 'production/A/s01'
        three_arm.save(folder / 'production-policy.json', {'sessions': [str(call_dir)]})
        three_arm.save(folder / 'input/old/session.json', {'cli': 'codex'})
        three_arm.save(folder / 'input/old/usage.json', {'total_cost_usd': 1000})
        config = self.tmp / 'config.json';three_arm.save(config, {'root': str(self.tmp)})
        self.assertEqual(three_arm.production_cost(config, 'A', 's01')['proxy_usd'], 2.5)

    def test_user_gated_results_exclude_known_answer(self):
        root = self.tmp
        three_arm.save(root / 'assessment-private/identity.json', {
            'F1': {'family': 'A', 'session': 's01', 'outcome': 'ready'},
            'F2': {'family': 'A', 'session': 's01', 'outcome': 'ready'}})
        three_arm.save(root / 'assessment-private/audit-key.json', {'A1': {'fid': 'F1', 'ready': True}, 'A2': {'fid': 'F2', 'ready': True}})
        config = root / 'config.json';three_arm.save(config, {'root': str(root)})
        verdicts = {a: [{'by': 'codex-astra', 'verdict': 'correct'}, {'by': 'user', 'verdict': 'correct'}] for a in ('A1', 'A2')}
        adj = {'mechanism_map_approved_by_user': True, 'known_answer_checked_by_user': True,
               'known_answer_mechanisms': ['known'], 'audit_verdicts': verdicts}
        out = three_arm.descriptive_results(config, {'F1': 'known', 'F2': 'new'}, adj)
        self.assertEqual(out['ready_mechanisms']['A/s01'], ['new'])

    def test_expired_meter_never_forwards_and_raw_evidence_excludes_auth(self):
        up = Upstream();self.addCleanup(up.close)
        with meter.Meter('real-secret', 3, self.tmp / 'expired.jsonl', upstream=up.url, hard_cap=True, deadline=0) as m:
            self.assertEqual(call(m.host_url, m.token, {'model': 'claude-sonnet-5-5', 'max_tokens': 1})[0], 403)
            self.assertEqual(up.received, [])
        up.reply()
        with meter.Meter('real-secret', 3, self.tmp / 'live.jsonl', upstream=up.url, hard_cap=True,
                         evidence_dir=self.tmp / 'raw') as m:
            self.assertEqual(call(m.host_url, m.token, {'model': 'claude-sonnet-5-5', 'max_tokens': 100})[0], 200)
        files = list((self.tmp / 'raw').glob('*'))
        self.assertEqual(len(files), 2)
        self.assertNotIn('real-secret', ''.join(p.read_text() for p in files))
        self.assertIn(USAGE['input_tokens'], [three_arm.read(p).get('usage', {}).get('input_tokens') for p in files])


class AssessmentCheckoutTests(PackageFixture):
    def test_regression_gets_kit_files_that_the_export_moved_into_requests(self):
        package = self.make_package(self.tmp / 'kit', 'grep -q expected .hopt-repro/expected.json\n', force_add=False)
        (package / 'requests' / 'expected.json').write_text('"expected"\n')
        out = self.tmp / 'assessment' / 'F001'
        a, b, c, d = self.local_checks(out)
        with a, b, c, d, patch('hopt.pairs.check', return_value={'measurement': {'saving_pct': 80}}):
            checked = three_arm.assess_package(package, self.base, out, None, 'k', 'Python')
        self.assertEqual(checked['tests']['returncode'], 0, checked['tests'])
        clone = out / 'tests' / self.base.name / '.hopt-repro'
        self.assertTrue((clone / 'expected.json').is_file())
        self.assertFalse((clone / 'bug-1.json').exists())  # captures stay out

    def test_clones_are_pruned_once_the_checks_are_final_and_kept_while_a_replay_may_be_retried(self):
        package = self.make_package(self.tmp / 'kit', 'true\n', force_add=False)
        out = self.tmp / 'assessment' / 'F001'
        a, b, c, d = self.local_checks(out)
        with a, b, c, d, patch('hopt.pairs.check', side_effect=meter.BudgetDeferred('cap')):
            checked = three_arm.assess_package(package, self.base, out, None, 'k', 'Python')
        self.assertTrue(checked['budget_limited'])
        self.assertTrue((out / 'rerun' / self.base.name / '.git').exists())  # a deferred replay may be retried
        saved = self.tmp / 'assessment' / 'F002'
        a, b, c, d = self.local_checks(saved)
        with a, b, c, d, patch('hopt.pairs.check', return_value={'measurement': {'saving_pct': 80}}):
            checked = three_arm.assess_package(package, self.base, saved, None, 'k', 'Python')
        self.assertEqual(checked['live']['measurement']['saving_pct'], 80)
        for part in ('rerun', 'tests'):
            clone = self.tmp / 'assessment' / 'F002' / part / self.base.name
            self.assertTrue((clone / '.hopt-repro').is_dir())
            self.assertEqual({p.name for p in clone.iterdir()} - three_arm.CLONE_KEEP, set(), part)
        self.assertTrue(Path(checked['rerun']['captures']).is_dir())  # the rebuilt captures stay with the checks
        for name in ('checks.json', 'rebuilt', 'replay'):
            self.assertTrue((saved / name).exists(), name)
        # A saved, final assessment loaded again prunes leftovers (an older run's clones).
        (saved / 'tests' / self.base.name / 'node_modules').mkdir()
        with a, b, c, d:
            self.assertEqual(three_arm.assess_package(package, self.base, saved, None, 'k', 'Python'), checked)
        self.assertFalse((saved / 'tests' / self.base.name / 'node_modules').exists())

    def test_a_transient_replay_stops_the_assessment_unfinished_and_a_later_run_resumes_it(self):
        package = self.make_package(self.tmp / 'kit', 'true\n', force_add=False)
        out = self.tmp / 'assessment' / 'F001'
        a, b, c, d = self.local_checks(out)
        overload = RuntimeError("HTTP 529: b'overloaded_error'")
        with a, b, c, d, patch('hopt.pairs.check', side_effect=overload), self.assertRaises(three_arm.InfrastructureDown):
            three_arm.assess_package(package, self.base, out, None, 'k', 'Python', {}, sleep=lambda s: None)
        checks = three_arm.read(out / 'checks.json')  # a retryable checkpoint: never finalized as infrastructure
        self.assertEqual((checks['replay_attempts'], checks['infrastructure_transient']), (3, True))
        self.assertFalse((out / 'replay-started.json').exists())
        with a, b, c, d, patch('hopt.pairs.check', return_value={'measurement': {'saving_pct': 40}}) as paid:
            checked = three_arm.assess_package(package, self.base, out, None, 'k', 'Python', sleep=lambda s: None)
        self.assertEqual((paid.call_count, checked['replay_attempts']), (1, 4))
        self.assertNotIn('infrastructure', checked)
        self.assertEqual(len(list((out / 'retried-checks').iterdir())), 1)

    def test_a_stop_while_waiting_between_replay_attempts_resumes_without_a_state_error(self):
        package = self.make_package(self.tmp / 'kit', 'true\n', force_add=False)
        out = self.tmp / 'assessment' / 'F001'
        a, b, c, d = self.local_checks(out)

        def stop(seconds):
            raise KeyboardInterrupt  # SIGTERM, Ctrl-C or a reboot while the assessment waits
        with a, b, c, d, patch('hopt.pairs.check', side_effect=RuntimeError("HTTP 529: b'overloaded_error'")), \
                self.assertRaises(KeyboardInterrupt):
            three_arm.assess_package(package, self.base, out, None, 'k', 'Python', sleep=stop)
        self.assertFalse((out / 'replay-started.json').exists())  # no request was in flight
        self.assertTrue(three_arm.read(out / 'checks.json')['infrastructure_transient'])
        with a, b, c, d, patch('hopt.pairs.check', return_value={'measurement': {'saving_pct': 40}}):
            checked = three_arm.assess_package(package, self.base, out, None, 'k', 'Python', sleep=lambda s: None)
        self.assertEqual((checked['replay_attempts'], checked['live']['measurement']['saving_pct']), (2, 40))

    def test_assessment_and_completion_containers_are_unique_per_study(self):
        tags = []
        for root in ('one', 'two'):
            out = self.tmp / root / 'assessment-private/checks/F001'
            a, b, c, d = self.local_checks(out)
            with a as start, b, c, d, patch('hopt.verification.rerun_package', return_value={'ok': False}) as rerun:
                three_arm.assess_package(self.package, self.base, out, None, None, 'Python')
            tags += [rerun.call_args.args[4], start.call_args.args[0]]
            packet = self.tmp / root / 'packet'
            three_arm.save(packet / 'discovery.json', {'findings': [finding()]})
            self.set_script(mode='codex', result={'done': True, 'items': [], 'notes': ''})
            proxy = SimpleNamespace(token='t', host_url='http://127.0.0.1:1', container_url='http://h:1', cap_usd=1)
            with patch('hopt.containers.start', return_value='c') as start, patch('hopt.containers.stop'):
                three_arm.completion(self.tmp / root / 'B/production', self.base, packet, None, proxy, binaries=BINARIES)
            tags.append(start.call_args.args[0])
        self.assertEqual(len(set(tags)), 6, tags)
        self.assertTrue(tags[2].startswith('pr-B-production-'))


if __name__ == '__main__':
    unittest.main()
