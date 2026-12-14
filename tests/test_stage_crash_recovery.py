"""Real setup/freeze/snapshot caller recovery with local faults; no model, API or Docker work."""
import json
from pathlib import Path
from unittest.mock import patch

from hopt import loop, repro, study, three_arm
from tests.helpers import FakeCLITestCase, init_git_repo
from tests.test_study import finding, bind_packet


class Crash(BaseException):
    pass


class StageCrashRecoveryTests(FakeCLITestCase):
    def setUp(self):
        super().setUp()
        self.root = self.tmp / 'study'
        self.base = init_git_repo(self.tmp / 'base')
        self.cfg = {'root': str(self.root), 'harness': 'h', 'repo': str(self.base), 'language': 'Python', 'goal': 'g',
                    'agent': {'cli': 'opencode', 'model': 'opencode-go/deepseek-v4.1-flash'}}

    def packet(self):
        session, ws, refs = self.tmp / 'session', self.tmp / 'ws', self.tmp / 'refs'
        ws.mkdir()
        three_arm.save(session / 'run.json', {'workspace': str(ws)})
        three_arm.save(session / 'result.json', {'findings': [finding('retained')]})
        three_arm.save(refs / 'rulebook.json', {'rules': []})
        digest = three_arm.freeze_packet(session, self.root / 'packet', refs)
        three_arm.save(self.root / 'discovery/stage.json',
                       {'spent': {'sub': 1, 'api': .1}, 'elapsed_seconds': 10, 'packet_sha256': digest})

    def test_c_resume_finishes_setup_before_any_loop_job(self):
        with patch('hopt.study._loop_conf', side_effect=Crash), patch('hopt.loop.run') as run:
            with self.assertRaises(Crash): study.stage_c(self.cfg, 'unused')
            run.assert_not_called()
        seen = []
        def run(inv, *args, **kwargs):
            conf = three_arm.read(inv / 'investigation.json')
            self.assertEqual(conf['agent']['model'], self.cfg['agent']['model'])
            self.assertEqual(conf['agent']['cli'], 'opencode')
            self.assertTrue(conf['agent']['production'].endswith('C/policy.json'))
            self.assertTrue(conf['hard_budget'])
            self.assertIn('PR-ready', conf['production_contract'])
            seen.append(conf)
        with patch('hopt.loop.run', side_effect=run), patch('hopt.three_arm.completion'):
            study.stage_c(self.cfg, 'unused')
        self.assertEqual(len(seen), 1)

    def test_b_resume_recovers_both_setup_windows_without_new_discovery(self):
        self.packet()
        for boundary in ('hopt.study._loop_conf', 'hopt.three_arm.ingest_packet'):
            with self.subTest(boundary=boundary):
                root = self.root / boundary.rsplit('.', 1)[-1]
                cfg = {**self.cfg, 'root': str(root)}
                import shutil
                shutil.copytree(self.root / 'packet', root / 'packet')
                three_arm.save(root / 'discovery/stage.json', three_arm.read(self.root / 'discovery/stage.json'))
                with patch(boundary, side_effect=Crash), patch('hopt.loop.run') as run:
                    with self.assertRaises(Crash): study.stage_b(cfg, 'unused')
                    run.assert_not_called()
                def run(inv, *args, **kwargs):
                    conf = three_arm.read(inv / 'investigation.json')
                    self.assertEqual(conf['agent']['model'], cfg['agent']['model'])
                    self.assertEqual(conf['continuation_packet'], str(root / 'packet'))
                    self.assertIn('paired-packet', loop.load_state(inv)['ingested'])
                    self.assertTrue(any(r['type'] == 'question' for r in loop._recs(inv)))
                with patch('hopt.loop.run', side_effect=run), patch('hopt.three_arm.completion'):
                    study.stage_b(cfg, 'unused')

    def test_discovery_packet_closeout_recovers_without_rerunning_discovery(self):
        three_arm.save(self.root / 'C/stage.json', {'spent': {'sub': 0, 'api': 0}})
        ws = self.tmp / 'ws'; ws.mkdir()
        def session(conf, entry, folder, *args, **kwargs):
            three_arm.save(folder / 'run.json', {'workspace': str(ws), 'repo': str(ws)})
            three_arm.save(folder / 'result.json', {'findings': [], 'notes': ''})
        with patch('hopt.vanilla.run_session', side_effect=session) as run, \
                patch('hopt.vanilla.entry_for', return_value={}), patch('hopt.study._finish', side_effect=Crash):
            with self.assertRaises(Crash): study.stage_discovery(self.cfg, 'unused')
            self.assertEqual(run.call_count, 1)
        before = three_arm.hashes(self.root / 'packet')
        with patch('hopt.vanilla.run_session', side_effect=AssertionError('no new discovery')), \
                patch('hopt.meter.Meter', side_effect=AssertionError('no new meter')):
            study.stage_discovery(self.cfg, 'unused')
        self.assertEqual(three_arm.hashes(self.root / 'packet'), before)
        stage = three_arm.read(self.root / 'discovery/stage.json')
        self.assertEqual(stage['finished_at'], three_arm.read(self.root / 'packet/limitations.json')['frozen_at'])

    def test_completed_a_turn_keeps_already_reverted_snapshot(self):
        repo = init_git_repo(self.tmp / 'workspace/repo')
        repro.prepare(repo)
        (repo / 'agent.py').write_text('changed source\n')
        out = self.root / 'A/production'; (out / 'submission').mkdir(parents=True)
        repro.snapshot_and_revert(repo, out / 'submission')
        before = (out / 'submission/patch.diff').read_bytes(); self.assertTrue(before)
        three_arm.save(self.root / 'discovery/stage.json', {'spent': {'sub': 1, 'api': .1}, 'elapsed_seconds': 10, 'session_id': 'sid'})
        three_arm.save(self.root / 'discovery/session/run.json', {'workspace': str(repo.parent), 'repo': str(repo)})
        three_arm.save(self.root / 'discovery/session-id.json', {'session_id': 'sid', 'tag': 'test'})
        three_arm.save(self.root / 'packet/discovery.json', {'findings': []})
        bind_packet(self.root)
        three_arm.save(out / 'turn01/result.json', {'done': True, 'items': [], 'notes': 'saved'})
        with patch('hopt.agents.ask', side_effect=AssertionError('no agent')):
            study.stage_a(self.cfg, 'unused')
        self.assertEqual((out / 'submission/patch.diff').read_bytes(), before)

    def test_snapshot_resumes_after_publication_before_reset(self):
        repo = init_git_repo(self.tmp / 'workspace')
        repro.prepare(repo); (repo / 'agent.py').write_text('changed source\n')
        out = self.tmp / 'snapshot'; out.mkdir()
        git = repro._git
        def crash(repo, *args):
            if '--hard' in args: raise Crash()
            return git(repo, *args)
        with patch('hopt.repro._git', side_effect=crash):
            with self.assertRaises(Crash): repro.snapshot_and_revert(repo, out)
        before = three_arm.hashes(out)
        repro.snapshot_and_revert(repo, out)
        self.assertEqual(three_arm.hashes(out), before)
        repro.snapshot_and_revert(repo, out)
        self.assertEqual(three_arm.hashes(out), before)
