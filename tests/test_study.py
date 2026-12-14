import json
import hashlib
import os
from pathlib import Path
from unittest.mock import patch

from hopt import executor, measure, meter, production, prompts, study, three_arm
from tests.helpers import BINARIES, FakeCLITestCase, init_git_repo
from tests.test_meter import Upstream, call, list_price


def finding(title, claimed=None):
    return {"title": title, "mechanism": "m", "evidence": ["scratch/x:1"], "measurement": "", "reach": "default",
            "reproduced": "yes", "fixed": False, "measured_saving_percent": claimed, "confidence": "high"}


PATCH = "diff --git a/src/agent.ts b/src/agent.ts\n--- a/src/agent.ts\n+++ b/src/agent.ts\n@@ -1 +1 @@\n-old\n+new\n"
TEST_PATCH = ("diff --git a/test/agent.test.ts b/test/agent.test.ts\nnew file mode 100644\n--- /dev/null\n"
              "+++ b/test/agent.test.ts\n@@ -0,0 +1 @@\n+expect(1)\n")


def bind_packet(root):
    packet = root / "packet"
    manifest = three_arm.hashes(packet)
    manifest.pop("byte-hashes.json", None)
    three_arm.save(packet / "byte-hashes.json", manifest)
    stage = root / "discovery/stage.json"
    three_arm.save(stage, {**three_arm.read(stage), "packet_sha256": hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()})


# study.main freezes the version it runs (tests/test_study_version.py covers that); these tests run outside a pinned
# target and a clean HOpt checkout, so they freeze a fixed snapshot.
SNAPSHOT = {"hopt": {"commit": "c", "dirty": False, "diff_sha256": "", "tree_sha256": "t"}, "config_sha256": "x",
            "target": {"repo": "r", "commit": "c"}, "agent": {}, "replay_models": [], "ceiling": {},
            "assessment_api_usd": 5.0, "python": "3.14.0", "cli": {}, "docker": {"server": "27.0", "images": {}}}


class StudyTests(FakeCLITestCase):
    def setUp(self):
        super().setUp()
        for name, value in (("snapshot", SNAPSHOT), ("problems", []), ("hopt_state", SNAPSHOT["hopt"])):
            frozen = patch(f"hopt.study_version.{name}", return_value=value)
            frozen.start()
            self.addCleanup(frozen.stop)
        self.root = self.tmp / "study"
        self.cfg = {"root": str(self.root), "harness": "h", "repo": str(self.tmp / "base"), "language": "TypeScript",
                    "goal": "g"}

    def stage(self, name, sub, api, seconds=0, **extra):
        three_arm.save(self.root / name / "stage.json",
                       {"spent": {"sub": sub, "api": api}, "elapsed_seconds": seconds, **extra})

    def discovery(self, findings):
        repo = init_git_repo(self.tmp / "workspace" / "repos" / "base")
        three_arm.save(self.root / "discovery" / "session" / "run.json",
                       {"workspace": str(self.tmp / "workspace"), "repo": str(repo)})
        three_arm.save(self.root / "discovery" / "session-id.json", {"session_id": "sid-1", "tag": "disc"})
        three_arm.save(self.root / "packet" / "discovery.json", {"findings": findings})
        bind_packet(self.root)
        return repo

    def test_discovery_attribution_uses_bytes_not_producer_provenance(self):
        import shutil
        self.stage("discovery", 1, .1)
        original = self.root / "packet/packages/finding-1"
        three_arm.save(original / "result.json", {"evidence": "original"})
        (original / "patch.diff").write_text("patch")
        self.discovery([{**finding("one"), "package": "packages/finding-1"}])
        out = self.root / "B/production"
        package = out / "submission/work/package"
        shutil.copytree(original, package)
        item = {"source_id": "finding-1", "package": "work/package", "provenance": {"kind": "invented"}}
        exact = study.discovery_attribution(self.root, "B", out, item)
        self.assertEqual((exact["kind"], exact["discovery_ids"]), ("inherited_discovery_exact", ["finding-1"]))
        (package / "patch.diff").write_text("changed patch")
        changed = study.discovery_attribution(self.root, "B", out, item)
        self.assertEqual(changed["kind"], "discovery_continued")
        self.assertIn("unknown", changed["incremental_readiness"])
        self.assertEqual(study.discovery_attribution(self.root, "C", out, item)["kind"], "end_to_end")
        (original / "patch.diff").write_text("tampered")
        with self.assertRaisesRegex(ValueError, "packet changed"):
            study.discovery_attribution(self.root, "B", out, item)

    def attribution(self, packet_files, own_files, source_id="finding-1"):
        """Attribution of one B package (own_files) against a frozen discovery package (packet_files)."""
        self.stage("discovery", 1, .1)
        for folder, files in ((self.root / "packet/packages/finding-1", packet_files),
                              (self.root / "B/production/submission/work/package", own_files)):
            for rel, text in files.items():
                (folder / rel).parent.mkdir(parents=True, exist_ok=True)
                (folder / rel).write_text(text)
        self.discovery([{**finding("one"), "package": "packages/finding-1"}])
        return study.discovery_attribution(self.root, "B", self.root / "B/production",
                                           {"source_id": source_id, "package": "work/package"})

    def test_an_unchanged_a_package_is_exact_although_the_packet_keeps_only_evidence_files(self):
        packet = {"patch.diff": PATCH, "work/run.sh": "run", "requests/bug-1.json": "{}"}
        result = self.attribution(packet, {**packet, "notes.md": "scratch the packet does not keep"})
        self.assertEqual((result["kind"], result["discovery_ids"]), ("inherited_discovery_exact", ["finding-1"]))
        self.assertEqual(result["same_patch_as_discovery"], ["finding-1"])

    def test_a_loop_item_with_the_discovery_patch_and_new_work_files_is_inherited(self):
        result = self.attribution({"patch.diff": PATCH, "work/run.sh": "run"},
                                  {"patch.diff": PATCH, "work/run.sh": "new driver", "work/regression.sh": "t"},
                                  source_id="loop:03")
        self.assertEqual((result["kind"], result["discovery_ids"]), ("inherited_discovery_same_patch", ["finding-1"]))
        self.assertEqual(result["patch_sha256"], hashlib.sha256(PATCH.encode()).hexdigest())
        self.assertEqual(result["same_source_change_as_discovery"], ["finding-1"])

    def test_the_same_source_change_with_different_tests_is_inherited(self):
        moved = PATCH.replace("@@ -1 +1 @@", "@@ -7 +7 @@")
        result = self.attribution({"patch.diff": PATCH + TEST_PATCH.replace("expect(1)", "expect(2)")},
                                  {"patch.diff": moved + TEST_PATCH}, source_id="loop:04")
        self.assertEqual(result["kind"], "inherited_discovery_same_source_change")
        self.assertEqual((result["discovery_ids"], result["same_patch_as_discovery"]), (["finding-1"], []))

    def test_a_different_change_is_continued_by_source_id_and_otherwise_arm_produced(self):
        other = {"patch.diff": PATCH.replace("+new", "+other")}
        continued = self.attribution({"patch.diff": PATCH}, other)
        self.assertEqual((continued["kind"], continued["discovery_ids"]), ("discovery_continued", ["finding-1"]))
        self.assertEqual((continued["same_patch_as_discovery"], continued["same_source_change_as_discovery"]), ([], []))
        produced = study.discovery_attribution(self.root, "B", self.root / "B/production",
                                               {"source_id": "loop:05", "package": "work/package"})
        self.assertEqual((produced["kind"], produced["discovery_ids"]), ("arm_produced", []))

    def test_source_change_ignores_tests_and_hunk_positions(self):
        self.assertEqual(study.source_change(PATCH + TEST_PATCH), {"src/agent.ts": ["-old", "+new"]})
        for path in ("test/a.ts", "src/__tests__/a.ts", "a.test.ts", "b.spec.js", "test_x.py", "x_test.go",
                     ".hopt-repro/run.sh", "fixtures/f.json"):
            self.assertTrue(study.is_test_path(path), path)
        for path in ("src/agent.ts", "contest.py", "latest/x.py"):
            self.assertFalse(study.is_test_path(path), path)

    def test_discovery_pauses_are_not_charged_to_the_continuation(self):
        self.stage("discovery", 15.0, 1.5, seconds=10 * 3600, paused_seconds=4 * 3600, active_seconds=6 * 3600)
        self.assertEqual(study.caps(self.cfg)["seconds"], 18 * 3600)
        self.stage("discovery", 15.0, 1.5, seconds=10 * 3600)  # an old checkpoint: elapsed time
        self.assertEqual(study.caps(self.cfg)["seconds"], 14 * 3600)

    def test_stage_checkpoint_names_the_ceilings_hit_and_the_refusals(self):
        folder = self.root / "A"
        with patch("hopt.study.time.time", return_value=1000):
            policy = study.new_policy(folder / "policy.json", 300, 60)
        ledger = folder / "meter.jsonl"
        ledger.write_text("".join(json.dumps(row) + "\n" for row in (
            {"request_id": "r1", "cost_usd": 10.0}, {"refused": True, "refusal_kind": "budget"},
            {"refused": True, "refusal_kind": "budget"}, {"refused": True, "refusal_kind": "accounting"})))
        with patch("hopt.study.time.time", return_value=1030):
            study._finish(folder, policy, ledger, 300, 10)
        stage = study.read(folder / "stage.json")
        self.assertEqual(stage["ceilings_hit"], ["api", "api-refusal"])
        self.assertEqual(stage["refusals"], {"budget": 2, "accounting": 1})
        self.assertTrue(stage["cap_bound"])
        folder = self.root / "B"
        with patch("hopt.study.time.time", return_value=1000):
            policy = study.new_policy(folder / "policy.json", 300, 60)
        with patch("hopt.study.time.time", return_value=1061):
            study._finish(folder, policy, folder / "meter.jsonl", 300, 10)
        stage = study.read(folder / "stage.json")
        self.assertEqual((stage["ceilings_hit"], stage["refusals"], stage["cap_bound"]), (["deadline"], {}, True))

    def test_loop_arms_record_their_rounds(self):
        inv = self.root / "inv"
        self.assertEqual(study._rounds(inv, 8), {"run": None, "ceiling": 8, "exhausted": None})
        three_arm.save(inv / "state.json", {"round": 8, "done": False})
        self.assertEqual(study._rounds(inv, 8), {"run": 8, "ceiling": 8, "exhausted": True})
        three_arm.save(inv / "state.json", {"round": 3, "done": True})
        self.assertFalse(study._rounds(inv, 8)["exhausted"])
        init_git_repo(Path(self.cfg["repo"]))
        with patch("hopt.loop.run"), patch("hopt.three_arm.completion"):
            study.stage_c(self.cfg, "key")
        self.assertEqual(study.read(self.root / "C/stage.json")["rounds"]["ceiling"], 8)

    def test_discovery_container_tag_is_unique_per_study_root(self):
        tags = {study.discovery_tag({**self.cfg, "root": str(self.tmp / name)}) for name in ("one", "two")}
        self.assertEqual(len(tags), 2)
        self.assertTrue(all(tag.startswith("study-h-disc-") for tag in tags))

    def test_a_and_b_get_the_arm_ceiling_minus_the_discovery_and_never_below_zero(self):
        self.stage("discovery", 15.0, 1.5, seconds=6 * 3600)
        self.assertEqual(study.caps(self.cfg), {"sub": 285.0, "api": 8.5, "seconds": 18 * 3600})
        self.stage("discovery", 400.0, 12.0, seconds=25 * 3600)
        self.assertEqual(study.caps(self.cfg), {"sub": 0.0, "api": 0.0, "seconds": 0.0})

    def test_discovery_duration_is_frozen_and_waiting_does_not_spend_the_continuation_time(self):
        folder = self.root / "discovery"
        with patch("hopt.study.time.time", return_value=1000):
            policy = study.new_policy(folder / "policy.json", 300, 24 * 3600)
        with patch("hopt.study.time.time", return_value=1000 + 6 * 3600):
            study._finish(folder, policy, folder / "meter.jsonl", 300, 10)
        self.assertEqual(study.read(folder / "stage.json")["elapsed_seconds"], 6 * 3600)
        for start in (1000 + 8 * 3600, 1000 + 30 * 3600):
            with patch("hopt.study.time.time", return_value=start):
                self.assertEqual(study.caps(self.cfg)["seconds"], 18 * 3600)

    def test_missing_discovery_duration_is_not_treated_as_zero(self):
        three_arm.save(self.root / "discovery" / "stage.json", {"spent": {"sub": 1, "api": 1}})
        with self.assertRaisesRegex(ValueError, "discovery.*elapsed_seconds"):
            study.caps(self.cfg)

    def test_resuming_a_stage_keeps_its_deadline_and_timeout_is_cap_bound(self):
        folder = self.root / "A"
        with patch("hopt.study.time.time", return_value=1000):
            policy = study.new_policy(folder / "policy.json", 300, 60)
        with patch("hopt.study.time.time", return_value=1061):
            study.new_policy(policy, 300, 60)
            study._finish(folder, policy, folder / "meter.jsonl", 300, 10, "TimeoutExpired")
        self.assertEqual(study.read(policy)["deadline"], 1060)
        self.assertTrue(study.read(folder / "stage.json")["cap_bound"])

    def test_a_records_budget_refusal_even_when_spend_is_below_the_cap(self):
        self.stage("discovery", 1, 9.9999, session_id="sid-1")
        self.discovery([finding("one")])
        def agent(*args, **kwargs):
            key = (self.tmp / "workspace" / "anthropic.key").read_text().strip()
            prompt = args[1]
            url = prompt.split("The metering proxy has moved: ")[1].split(" on the host")[0]
            status, _ = call(url, key, {"model": "claude-haiku-5-5", "max_tokens": 10000,
                                       "messages": [{"role": "user", "content": "hi"}]})
            self.assertEqual(status, 403)
            return {"done": True, "items": [], "notes": "Could not complete validation"}
        with patch("hopt.containers.start"), patch("hopt.containers.stop"), patch("hopt.agents.ask", agent):
            study.stage_a(self.cfg, "fake-key")
        stage = study.read(self.root / "A" / "stage.json")
        self.assertLess(stage["spent"]["api"], stage["caps"]["api"])
        self.assertTrue(stage["cap_bound"])
        self.assertIn("meter refused", stage["stop"])

    def test_a_resumes_the_discovery_session_on_the_subscription_and_keeps_every_finding(self):
        self.stage("C", 60.0, 5.0)
        self.stage("discovery", 15.0, 1.5, seconds=6 * 3600, session_id="sid-1")
        self.discovery([finding("one"), finding("two", claimed=40)])
        item = {"source_id": "finding-1", "title": "one", "mechanism": "m", "outcome": "incomplete", "package": "",
                "scope": "", "limitations": "", "claimed_saving_pct": 30}
        self.set_script(mode="claude", result={"done": True, "items": [item], "notes": "n"}, cost=1.0)
        with patch("hopt.containers.start"), patch("hopt.containers.stop"), \
                patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-x"}):
            study.stage_a(self.cfg, "key", binaries=BINARIES)
        [call] = self.calls()
        self.assertEqual(call["argv"][call["argv"].index("--resume") + 1], "sid-1")
        self.assertFalse(call["api_key_in_env"])
        self.assertIn("claimed_saving_pct", call["prompt"])
        self.assertIn(f"python3 -m hopt.package_check PACKAGE_DIR --base {self.cfg['repo']}", call["prompt"])
        submission = three_arm.read(self.root / "A" / "production" / "submission.json")
        self.assertEqual([i["source_id"] for i in submission["items"]], ["finding-1", "finding-2"])
        self.assertEqual(submission["items"][1]["claimed_saving_pct"], 40)
        self.assertEqual(three_arm.read(self.root / "A" / "stage.json")["spent"]["sub"], 1.0)
        policy = three_arm.read(self.root / "A" / "policy.json")
        self.assertEqual(policy["proxy_admission_usd"], 285.0)
        self.assertEqual(policy["deadline"] - policy["started_at"], 18 * 3600)
        self.assertFalse(three_arm.read(self.root / "A" / "stage.json")["cap_bound"])

    def test_when_discovery_uses_all_the_time_a_keeps_findings_without_starting_work(self):
        self.stage("discovery", 15.0, 1.5, seconds=24 * 3600, session_id="sid-1")
        self.discovery([finding("one")])
        with patch("hopt.containers.start") as start, patch("hopt.containers.stop"), \
                patch("hopt.agents.ask", return_value={"done": True, "items": [], "notes": ""}) as ask:
            study.stage_a(self.cfg, "key", binaries=BINARIES)
        start.assert_not_called()
        ask.assert_not_called()
        self.assertTrue(study.read(self.root / "A" / "stage.json")["cap_bound"])
        submission = study.read(self.root / "A" / "production" / "submission.json")
        self.assertEqual(submission["items"][0]["source_id"], "finding-1")

    def test_b_gets_the_same_remaining_time_even_when_it_starts_later(self):
        init_git_repo(Path(self.cfg["repo"]))
        for seconds in (6 * 3600, 24 * 3600):
            with self.subTest(discovery_seconds=seconds):
                self.root = self.tmp / f"study-{seconds}"
                self.cfg["root"] = str(self.root)
                self.stage("discovery", 15.0, 1.5, seconds=seconds, packet_sha256="test")
                three_arm.save(self.root / "packet" / "discovery.json", {"findings": []})
                three_arm.save(self.root / "packet" / "references" / "rulebook.json", {"rules": []})
                with patch("hopt.three_arm.verify_packet"), patch("hopt.loop.run") as run, \
                        patch("hopt.three_arm.completion"), patch("hopt.study.time.time", return_value=200000):
                    study.stage_b(self.cfg, "key")
                policy = study.read(self.root / "B" / "policy.json")
                self.assertEqual(policy["deadline"], 200000 + 24 * 3600 - seconds)
                self.assertEqual(run.call_count, 1 if seconds < 24 * 3600 else 0)
                self.assertEqual(study.read(self.root / "B" / "stage.json")["cap_bound"], seconds == 24 * 3600)

    def test_with_nothing_left_a_is_its_discovery_output_and_no_agent_runs(self):
        self.stage("C", 10.0, 1.0)
        self.stage("discovery", 300.0, 0.5, session_id="sid-1")
        self.discovery([finding("one")])
        self.set_script(mode="claude", result={"done": True, "items": [], "notes": ""})
        with patch("hopt.containers.start") as start, patch("hopt.containers.stop"):
            study.stage_a(self.cfg, "key", binaries=BINARIES)
        self.assertEqual(self.calls(), [])
        start.assert_not_called()
        stage = three_arm.read(self.root / "A" / "stage.json")
        self.assertIn("whole arm ceiling", stage["stop"])
        self.assertTrue(stage["cap_bound"])

    def test_a_cannot_start_before_c_and_the_discovery(self):
        with self.assertRaises(FileNotFoundError):
            study.stage_a(self.cfg, "key", binaries=BINARIES)

    def test_all_exhausted_resources_preserve_frozen_discovery_packages_for_both_arms(self):
        init_git_repo(Path(self.cfg["repo"]))
        for arm in ("A", "B"):
            for resource in ("sub", "api", "seconds"):
                with self.subTest(arm=arm, resource=resource):
                    self.root = self.tmp / f"study-{arm}-{resource}"
                    self.cfg["root"] = str(self.root)
                    workspace = self.tmp / f"ws-{arm}-{resource}"
                    repo = init_git_repo(workspace / "repo")
                    source = repo / ".hopt-repro" / "submissions" / "f1"
                    three_arm.save(source / "requests" / "bug-1.json", {"messages": []})
                    (source / "patch.diff").write_text("frozen patch\n")
                    original = three_arm.hashes(source)
                    session = self.root / "discovery" / "session"
                    three_arm.save(session / "run.json", {"repo": str(repo), "workspace": str(workspace)})
                    three_arm.save(session / "result.json", {"findings": [dict(finding("one"), package="submissions/f1")]})
                    refs = self.root / "refs"
                    three_arm.save(refs / "rulebook.json", {"rules": []})
                    digest = three_arm.freeze_packet(session, self.root / "packet", refs)
                    three_arm.save(self.root / "discovery" / "session-id.json", {"session_id": "sid", "tag": "disc"})
                    self.stage("discovery", 300 if resource == "sub" else 1, 10 if resource == "api" else 1,
                               seconds=86400 if resource == "seconds" else 1, session_id="sid", packet_sha256=digest)
                    with patch("hopt.agents.ask") as ask, patch("hopt.loop.run") as run, \
                            patch("hopt.containers.start") as start, patch("hopt.containers.stop"), \
                            patch("hopt.three_arm.completion", wraps=three_arm.completion) as complete:
                        getattr(study, f"stage_{arm.lower()}")(self.cfg, "key")
                    ask.assert_not_called()
                    run.assert_not_called()
                    start.assert_not_called()
                    if resource == "api":
                        complete.assert_not_called()
                    output = self.root / arm / "production"
                    item = study.read(output / "submission.json")["items"][0]
                    self.assertTrue(item["package"])
                    self.assertEqual(three_arm.hashes(output / "submission" / item["package"]), original)
                    self.assertNotIn("budget_limited", three_arm.production_budget_checks(item, {}))
                    self.assertTrue(study.read(self.root / arm / "stage.json")["cap_bound"])

    def test_assessment_resumes_the_same_judgment_but_refuses_changed_evidence(self):
        for arm in ("A", "B", "C"):
            self.stage(arm, 1, 1)
            output = self.root / arm / "production"
            items = []
            if arm == "A":
                three_arm.save(output / "submission" / "work" / "pkg" / "data.json", {"frozen": True})
                (output / "submission/work/pkg/patch.diff").write_text("test patch")
                items = [{"source_id": "finding-1", "title": "one", "mechanism": "m", "package": "work/pkg",
                          "scope": "default", "limitations": "", "claimed_saving_pct": 20}]
            three_arm.freeze_output(output, {"items": items})
        checks = {"workload": {"ok": True, "bug": 12, "fixed": 12}, "patch": {"ok": True}, "required_files": dict.fromkeys(map(str, range(5)), True), "rerun": {"ok": True},
                  "tests": {"returncode": 0}, "live": {"measurement": {"saving_pct": 20}}}
        self.set_script(result={"outcome": "ready", "why": "verified", "evidence": []})
        with patch("hopt.three_arm.assess_package", return_value=checks):
            study.assess(self.cfg, "key", binaries=BINARIES)
            study.assess(self.cfg, "key", binaries=BINARIES)
            self.assertEqual(len(self.calls()), 1)
            report = (self.root / "anonymous-outputs" / "F001" / "report.json").read_bytes()
            checks["live"]["measurement"]["saving_pct"] = 10
            with self.assertRaisesRegex(ValueError, "evidence changed"):
                study.assess(self.cfg, "key", binaries=BINARIES)
            self.assertEqual((self.root / "anonymous-outputs" / "F001" / "report.json").read_bytes(), report)

    def test_selected_assessor_is_used_and_model_changes_invalidate_judgment(self):
        for arm in ("A", "B", "C"):
            self.stage(arm, 1, 1)
            output = self.root / arm / "production"
            items = []
            if arm == "A":
                three_arm.save(output / "submission/work/pkg/data.json", {"frozen": True})
                (output / "submission/work/pkg/patch.diff").write_text("test patch")
                items = [{"source_id": "finding-1", "title": "one", "mechanism": "m", "package": "work/pkg",
                          "scope": "default", "limitations": "", "claimed_saving_pct": 20}]
            three_arm.freeze_output(output, {"items": items})
        self.cfg["assessor"] = {"cli": "codex", "model": "gpt-6.1-sol", "effort": "high", "isolate": True}
        checks = {"live": {"measurement": {"saving_pct": 20}}}
        with patch("hopt.three_arm.assess_package", return_value=checks), patch("hopt.agents.ask", return_value={
                "outcome": "incomplete", "why": "test", "evidence": []}) as ask:
            study.assess(self.cfg, "key")
            self.assertEqual(ask.call_args.args[0], "codex")
            self.assertEqual(ask.call_args.kwargs["model"], "gpt-6.1-sol")
            self.assertTrue(ask.call_args.kwargs["isolate"])
            self.assertEqual(study.read(self.root / "assessment-private/assessor/F001/input.json")["agent"],
                             self.cfg["assessor"])
            self.cfg["assessor"]["model"] = "gpt-6-astra"
            with self.assertRaisesRegex(ValueError, "evidence changed"):
                study.assess(self.cfg, "key")

    def frozen_evidence_fixture(self):
        for arm in ("A", "B", "C"):
            self.stage(arm, 1, 1)
            out = self.root / arm / "production"
            items = []
            if arm == "A":
                package = out / "submission/work/pkg"
                package.mkdir(parents=True)
                (package / "patch.diff").write_text("+ endpoint = '/v1/messages'\n")
                items = [{"source_id": "finding-1", "title": "one", "mechanism": "m", "package": "work/pkg",
                          "scope": "default", "limitations": "", "claimed_saving_pct": 20,
                          "provenance": "PRIVATE ARM A"}]
            three_arm.freeze_output(out, {"items": items})

    def test_assess_rejects_changed_outer_submission_before_opening_meter(self):
        self.frozen_evidence_fixture()
        outer = self.root / "A/production/submission.json"
        result = study.read(outer)
        result["items"][0]["title"] = "not the frozen title"
        three_arm.save(outer, result)
        with patch("hopt.study.meter.Meter", side_effect=AssertionError("must not open meter")):
            with self.assertRaisesRegex(three_arm.AssessmentStateError, "manifest"):
                study.assess(self.cfg, "unused")

    def test_judge_and_audit_receive_exact_frozen_and_host_replay_bytes(self):
        self.frozen_evidence_fixture()
        def check(package, base, out, *args, **kwargs):
            three_arm.save(out / "replay/bug-1.json", {"model": "test", "text": "/v1/exact"})
            return {"live": {"measurement": {"saving_pct": 20}}}
        def judge(*args, **kwargs):
            public = args[4]
            self.assertEqual((public / "package/patch.diff").read_text(), "+ endpoint = '/v1/messages'\n")
            self.assertEqual(study.read(public / "host/replay/bug-1.json")["text"], "/v1/exact")
            self.assertNotIn("PRIVATE ARM A", (public / "report.json").read_text())
            identity = study.read(args[3] / "input.json")
            self.assertIn("evidence_manifest_sha256", identity)
            self.assertIn("submission_binding", identity)
            return {"outcome": "incomplete", "why": "test", "evidence": []}
        with patch("hopt.three_arm.assess_package", side_effect=check), patch("hopt.agents.ask", side_effect=judge):
            study.assess(self.cfg, "unused")
        for folder in ("anonymous-outputs/F001", "anonymous-grouping/F001", "anonymous-audit/A001"):
            self.assertEqual((self.root / folder / "package/patch.diff").read_text(), "+ endpoint = '/v1/messages'\n")
        self.assertEqual(study.read(self.root / "assessment-private/identity.json")["F001"]["provenance"],
                         "PRIVATE ARM A")

    def test_judge_mutation_of_published_bytes_refuses_assessment(self):
        self.frozen_evidence_fixture()
        def judge(*args, **kwargs):
            path = args[4] / "package/patch.diff"
            path.chmod(0o600)
            path.write_text("tampered")
            return {"outcome": "ready", "why": "test", "evidence": []}
        with patch("hopt.three_arm.assess_package", return_value={"live": {"measurement": {"saving_pct": 20}}}), \
                patch("hopt.agents.ask", side_effect=judge):
            with self.assertRaises(study.evidence_package.EvidenceError):
                study.assess(self.cfg, "unused")
        self.assertFalse((self.root / "assessment-private/identity.json").exists())

    def test_unknown_closeout_reconciliation_preserves_stop_time_and_ceiling_status(self):
        folder = self.root / "C"
        with patch("hopt.study.time.time", return_value=1000):
            policy = study.new_policy(folder / "policy.json", 300, 60)
        session = folder / "session"
        three_arm.save(session / "usage.json", {"total_cost_usd": None})
        conf = study.read(policy)
        conf["sessions"] = [str(session)]
        three_arm.save(policy, conf)
        with patch("hopt.study.time.time", return_value=1020):
            study._finish(folder, policy, folder / "ledger.jsonl", 300, 10)
        first = study.read(folder / "stage.json")
        self.assertEqual(first["status"], "closed-accounting-unknown")
        self.assertIsNone(first["spent"]["sub"])
        self.assertFalse(first["cap_bound"])
        three_arm.save(session / "usage.json", {"total_cost_usd": .2})
        with patch("hopt.study.time.time", return_value=9000):
            study._finish(folder, policy, folder / "ledger.jsonl", 300, 10)
        final = study.read(folder / "stage.json")
        self.assertEqual(final["elapsed_seconds"], 20)
        self.assertEqual(final["spent"]["sub"], .2)
        self.assertFalse(final["cap_bound"])
        self.assertTrue(final["accounting_known"])

    def test_unknown_discovery_cost_never_becomes_unused_allowance(self):
        self.stage("discovery", None, .1)
        with self.assertRaises(study.production.UnknownUsage):
            study.caps(self.cfg)

    def test_production_unknown_cost_does_not_override_independent_ready_evidence(self):
        checks = {"workload": {"ok": True, "bug": 12, "fixed": 12}, "patch": {"ok": True}, "required_files": dict.fromkeys(map(str, range(5)), True),
                  "rerun": {"ok": True}, "tests": {"returncode": 0},
                  "live": {"measurement": {"saving_pct": 20}}}
        checked = three_arm.production_budget_checks({"limitations": "ProductionStop: unknown agent usage"}, checks)
        self.assertEqual(three_arm.assessment_outcome(checked, {"outcome": "ready"}), "ready")
        self.assertNotIn("budget_limited", checked)

    def test_completed_a_turn_is_preserved_after_deadline_without_another_agent(self):
        self.stage("discovery", 1, .1, session_id="sid-1")
        self.discovery([finding("one")])
        folder = self.root / "A"
        with patch("hopt.study.time.time", return_value=1000):
            study.new_policy(folder / "policy.json", 299, 60)
        item = {"source_id": "finding-1", "title": "completed", "mechanism": "m", "outcome": "incomplete",
                "package": "", "scope": "default", "limitations": "saved evidence", "claimed_saving_pct": None}
        three_arm.save(folder / "production/turn01/result.json", {"done": True, "items": [item], "notes": "finished"})
        with patch("hopt.agents.ask", side_effect=AssertionError("no new agent")), \
                patch("hopt.containers.start", side_effect=AssertionError("no new container")), \
                patch("hopt.repro.snapshot_and_revert"):
            study.stage_a(self.cfg, "unused")
        saved = study.read(folder / "production/submission.json")
        self.assertEqual(saved["items"][0]["title"], "completed")
        self.assertEqual(saved["notes"], "finished")

    def test_partial_completion_keeps_other_loop_packages_once(self):
        inv = self.root / "C/inv"
        package = inv / "verification/followup/07/package"
        package.mkdir(parents=True)
        (package / "patch.diff").write_text("diff")
        three_arm.save(package.parent / "report.json", {"status": "verified", "package": str(package),
                       "finding": {"title": "other mechanism", "mechanism": "m"}, "reasons": [],
                       "measurement": {"saving_pct": 20}, "claims": {"own": 15}})
        out = self.root / "C/production"
        (out / "submission/work/agent").mkdir(parents=True)
        item = {"source_id": "agent", "title": "one", "mechanism": "m", "package": "work/agent",
                "scope": "", "limitations": ""}
        result = three_arm.freeze_output(out, {"items": [item]}, inv=inv)
        self.assertEqual([row["source_id"] for row in result["items"]], ["agent", "loop:07"])
        self.assertEqual(result["items"][1]["claimed_saving_pct"], 15)
        self.assertTrue((out / "submission/work/harvest/07/patch.diff").exists())

    def test_exhausted_schema_recovery_still_closes_existing_c_evidence(self):
        init_git_repo(Path(self.cfg["repo"]))
        def close(folder, base, packet, inv, *args, **kwargs):
            return three_arm.freeze_output(folder, {"items": []}, inv=inv)
        with patch("hopt.loop.run", side_effect=study.agents.SchemaRecoveryError("invalid output archived")), \
                patch("hopt.three_arm.completion", side_effect=close):
            study.stage_c(self.cfg, "unused")
        stage = study.read(self.root / "C/stage.json")
        self.assertIn("SchemaRecoveryError", stage["stop"])
        self.assertEqual(stage["stopped_by"], "SchemaRecoveryError")  # infrastructure, not a verdict
        self.assertFalse(stage["cap_bound"])
        self.assertTrue((self.root / "C/production/submission.json").exists())

    def test_unknown_discovery_closes_a_and_b_without_new_paid_work(self):
        workspace = self.tmp / "shared"
        workspace.mkdir()
        session = self.tmp / "session"
        three_arm.save(session / "run.json", {"workspace": str(workspace)})
        three_arm.save(session / "result.json", {"findings": [finding("retained")]})
        refs = self.tmp / "refs"
        three_arm.save(refs / "rulebook.json", {"rules": []})
        digest = three_arm.freeze_packet(session, self.root / "packet", refs)
        self.stage("discovery", None, .1, packet_sha256=digest)
        for arm, fn in (("A", study.stage_a), ("B", study.stage_b)):
            with patch("hopt.meter.Meter", side_effect=AssertionError("no paid work")), \
                    patch("hopt.agents.ask", side_effect=AssertionError("no agent")):
                fn(self.cfg, "unused")
            result = study.read(self.root / arm / "production/submission.json")
            self.assertEqual(result["items"][0]["title"], "retained")
            stage = study.read(self.root / arm / "stage.json")
            self.assertFalse(stage["continuation_admitted"])
            self.assertFalse(stage["cap_bound"])
            self.assertFalse(stage["shared_discovery_accounting_known"])
            self.assertIsNone(stage["caps"]["sub"])

    def test_stage_controller_lock_refuses_overlap_before_any_job(self):
        import fcntl
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        self.addCleanup(setattr, measure, "REPLAY_MODELS", measure.REPLAY_MODELS)
        self.root.mkdir()
        config, key = self.tmp / "config.json", self.tmp / "key"
        config.write_text(json.dumps(self.cfg))
        key.write_text("unused")
        with (self.root / "study.lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.dict(study.STAGES, {"C": lambda *a: self.fail("duplicate controller started")}):
                with self.assertRaises(BlockingIOError):
                    study.main(["C", str(config), "--key-file", str(key)])
        with patch.dict(study.STAGES, {"C": lambda *a: None}):
            study.main(["C", str(config), "--key-file", str(key)])
        measure.REPLAY_MODELS = None

    def test_continuations_can_overlap_but_study_wide_stages_and_duplicates_cannot(self):
        self.addCleanup(setattr, measure, "REPLAY_MODELS", measure.REPLAY_MODELS)
        config, key = self.tmp / "config.json", self.tmp / "key"
        config.write_text(json.dumps(self.cfg))
        key.write_text("unused")
        args = [str(config), "--key-file", str(key)]
        finished = []

        def run_a(*unused):
            if finished:
                self.fail("duplicate A started")
            finished.append("A started")
            with self.assertRaises(BlockingIOError):
                study.main(["A", *args])
            with self.assertRaises(BlockingIOError):
                study.main(["A", *args, "--finalize-only"])
            with self.assertRaises(BlockingIOError):
                study.main(["assess", *args])
            study.main(["B", *args])
            finished.append("A ended")

        with patch.dict(os.environ), patch.dict(study.STAGES, {
            "A": run_a,
            "B": lambda *unused: finished.append("B ended"),
            "assess": lambda *unused: self.fail("assessment overlapped production"),
        }):
            study.main(["A", *args])
        self.assertEqual(finished, ["A started", "B ended", "A ended"])

    def test_loop_controller_lock_refuses_duplicate_external_jobs(self):
        import fcntl
        inv = self.root / "C/inv"
        inv.mkdir(parents=True)
        with (inv / "controller.lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch("hopt.loop._run", side_effect=AssertionError("duplicate external work")):
                with self.assertRaises(BlockingIOError):
                    study.loop.run(inv, 1)
        with patch("hopt.loop._run", return_value={"done": True}) as runner:
            self.assertTrue(study.loop.run(inv, 1)["done"])
            runner.assert_called_once()

    def test_published_budget_limited_assessment_resumes_without_new_spend(self):
        self.frozen_evidence_fixture()
        flags = []
        def checks(*args, **kwargs):
            flags.append(kwargs['retry_deferred'])
            return {'budget_limited': 'cap', 'required_files': {}}
        with patch('hopt.three_arm.assess_package', side_effect=checks), \
                patch('hopt.agents.ask', side_effect=AssertionError('no judge for missing measurement')):
            study.assess(self.cfg, 'unused')
            before = (self.root / 'anonymous-outputs/F001/evidence-manifest.json').read_bytes()
            study.assess(self.cfg, 'unused')
        self.assertEqual(flags, [True, False])
        self.assertEqual((self.root / 'anonymous-outputs/F001/evidence-manifest.json').read_bytes(), before)
        self.assertEqual(study.read(self.root / 'assessment-private/identity.json')['F001']['outcome'], 'budget-unknown')

    def test_claim_accuracy_is_claimed_minus_measured(self):
        rows = [{"fid": "F001", "family": "A", "claimed_saving_pct": 55.8,
                 "checks": {"live": {"measurement": {"saving_pct": 20.8}}}},
                {"fid": "F002", "family": "B", "claimed_saving_pct": None, "checks": {}}]
        self.assertEqual([r["gap_points"] for r in study.claim_accuracy(rows)], [35.0, None])

    def test_every_stage_process_replays_on_both_generations(self):
        config = self.tmp / "config.json"
        config.write_text(json.dumps(self.cfg))
        (self.tmp / "key").write_text("k")
        with patch.dict(study.STAGES, {"C": lambda cfg, key: None}), patch.dict(os.environ, {}, clear=False):
            study.main(["C", str(config), "--key-file", str(self.tmp / "key")])
            self.assertEqual(os.environ["HOPT_REPLAY_MODELS"], "claude-haiku-4-5,claude-haiku-5-5")
        self.assertEqual(measure.REPLAY_MODELS, study.REPLAY_MODELS)
        measure.REPLAY_MODELS = None

    def test_b_refuses_a_packet_that_changed_after_the_discovery_froze_it(self):
        self.stage("C", 60.0, 5.0)
        workspace = self.tmp / "ws"
        (workspace / "probes").mkdir(parents=True)
        session = self.tmp / "session"
        three_arm.save(session / "run.json", {"workspace": str(workspace)})
        three_arm.save(session / "result.json", {"findings": [finding("one")]})
        refs = self.tmp / "refs"
        three_arm.save(refs / "rulebook.json", {"rules": []})
        digest = three_arm.freeze_packet(session, self.root / "packet", refs)
        self.stage("discovery", 15.0, 1.5, packet_sha256=digest)
        (self.root / "packet" / "discovery.json").write_text('{"findings": []}')
        with patch("hopt.loop.run", side_effect=AssertionError("must not run")):
            with self.assertRaisesRegex(ValueError, "packet changed"):
                study.stage_b(self.cfg, "key")

    def test_a_discovery_without_findings_stops_the_harness_before_a_and_b(self):
        self.stage("C", 60.0, 5.0)
        with patch("hopt.vanilla.run_session"), patch("hopt.vanilla.entry_for", return_value={"commit": "c"}):
            with self.assertRaisesRegex(RuntimeError, "cannot start"):
                study.stage_discovery(self.cfg, "key")
        self.assertFalse((self.root / "discovery" / "stage.json").exists())

    def test_the_contract_says_what_the_evaluator_actually_does(self):
        # Mismatches found in the 2026-11-14 pilot: each one made an agent that followed the contract fail the checks.
        self.assertIn("copies your package's work/ folder into /work/.hopt-repro", study.CONTRACT)
        self.assertIn("never files under .hopt-repro", study.CONTRACT)
        self.assertIn("base64", study.CONTRACT)  # the meter refuses URL media: such a workload can never be measured
        self.assertIn("from the unmodified pinned tree", study.CONTRACT)  # stacked baselines fail the host rerun
        self.assertIn("no paths outside /work", study.CONTRACT)
        self.assertNotIn("with only patch.diff applied", study.CONTRACT)
        # Pilot A/s02 wrapped each capture as {body, headers, label, ...}: neither replayable nor label-free.
        self.assertIn("exactly the request body the harness sent", study.CONTRACT)
        self.assertIn("The label only names the output files", study.CONTRACT)

    def test_c_researchers_share_the_attention_registry(self):
        init_git_repo(Path(self.cfg["repo"]))
        with patch("hopt.loop.run"), patch("hopt.three_arm.completion"):
            study.stage_c(self.cfg, "key")
        conf = three_arm.read(self.root / "C" / "inv" / "investigation.json")
        self.assertTrue(conf["explore"]["attention"])

    def test_the_completion_reserve_splits_a_loop_arms_api_cap(self):
        self.assertEqual(study.loop_split(self.cfg, 10.0), (8.5, 1.5))
        self.assertEqual(study.loop_split(self.cfg, 1.0), (0.0, 1.0))  # B: the completion turn gets what is left
        self.assertEqual(study.loop_split(self.cfg, 0.0), (0.0, 0.0))
        self.assertEqual(study.loop_split({**self.cfg, "ceiling": {"completion_reserve_api_usd": 0}}, 10.0), (10.0, 0.0))
        self.assertEqual(study.loop_split({**self.cfg, "ceiling": {"api_usd": 20, "completion_reserve_api_usd": 12}},
                                          20.0), (8.0, 12.0))
        for bad in (10, 12, -1, True, "1.5"):
            with self.subTest(reserve=bad), self.assertRaisesRegex(ValueError, "completion_reserve_api_usd"):
                study.loop_split({**self.cfg, "ceiling": {"completion_reserve_api_usd": bad}}, 10.0)

    def test_a_loop_arm_checkpoint_names_the_reserve_and_the_loop_reaching_its_cap(self):
        folder = self.root / "C"
        with patch("hopt.study.time.time", return_value=1000):
            policy = study.new_policy(folder / "policy.json", 300, 60)
        ledger = folder / "api-ledger.jsonl"
        rows = [{"request_id": "r1", "cost_usd": 2.0, "phase": "loop"}, {"request_id": "r2", "cost_usd": 1.0}]
        ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        with patch("hopt.study.time.time", return_value=1030):
            study._finish(folder, policy, ledger, 300, 10, reserve=1.5)
        stage = study.read(folder / "stage.json")
        self.assertEqual((stage["spent"]["api"], stage["caps"]["api"], stage["ceilings_hit"], stage["cap_bound"]),
                         (3.0, 10, [], False))  # spend is reported against the whole cap
        self.assertEqual(stage["api_reserve"], {"reserve_usd": 1.5, "loop_cap_usd": 8.5, "loop_spent_usd": 2.0})
        for path in (folder / "stage.json", folder / "closeout.json"):
            path.unlink()
        ledger.write_text("".join(json.dumps(row) + "\n" for row in rows + [
            {"refused": True, "refusal_kind": "budget", "phase": "loop"}, {"refused": True, "refusal_kind": "deadline"}]))
        with patch("hopt.study.time.time", return_value=1030):
            study._finish(folder, policy, ledger, 300, 10, reserve=1.5)
        stage = study.read(folder / "stage.json")
        self.assertEqual((stage["ceilings_hit"], stage["refusals"], stage["cap_bound"]),
                         (["api-loop", "api-refusal"], {"budget-loop": 1, "deadline": 1}, True))

    def test_c_loop_cannot_spend_the_completion_reserve_and_a_restart_keeps_it(self):
        init_git_repo(Path(self.cfg["repo"]))
        up = Upstream()
        self.addCleanup(up.close)
        body = {"model": "claude-haiku-5-5", "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}]}
        small = {"input_tokens": 10, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 1}
        bound, cost = meter.reservation(body), list_price(small, "claude-haiku-5-5")
        loop_usd = bound + 1.5 * cost  # room for one loop call, but not once a completion attempt spent more
        self.cfg.update(api_upstream=up.url, ceiling={"api_usd": loop_usd + 2 * bound, "completion_reserve_api_usd": 2 * bound})
        seen = []

        def loop_run(inv, rounds, key=None, post=None, budget=None):
            up.reply(small)
            status = call(post.upstream, key, body)[0]
            up.replies.clear()
            seen.append(("loop", budget, status))

        def completion(folder, repo, packet, inv, proxy, policy, **kwargs):
            up.reply(small)
            seen.append(("completion", kwargs["allowance"], call(proxy.host_url, proxy.token, body)[0]))
            if len(seen) == 2:
                raise production.OperatorStop("a person must act")  # the stage stays open and resumes

        with patch("hopt.loop.run", loop_run), patch("hopt.three_arm.completion", completion):
            with self.assertRaises(production.OperatorStop):
                study.stage_c(self.cfg, "key")
            study.stage_c(self.cfg, "key")
        self.assertEqual([(who, status) for who, _, status in seen],
                         [("loop", 200), ("completion", 200), ("loop", 403), ("completion", 200)])
        self.assertAlmostEqual(seen[0][1], loop_usd)  # the loop's budget is the cap minus the reserve
        self.assertIn(study.ONLY_TURN, seen[1][1])
        stage = study.read(self.root / "C/stage.json")
        self.assertAlmostEqual(stage["spent"]["api"], 3 * cost)
        self.assertAlmostEqual(stage["caps"]["api"], loop_usd + 2 * bound)
        self.assertAlmostEqual(stage["api_reserve"]["reserve_usd"], 2 * bound)
        self.assertAlmostEqual(stage["api_reserve"]["loop_spent_usd"], cost)
        self.assertIn("api-loop", stage["ceilings_hit"])
        self.assertEqual(stage["refusals"], {"budget-loop": 1})
        contract = three_arm.read(self.root / "C/inv/investigation.json")["production_contract"]
        self.assertIn("No loop session has an API endpoint or key", contract)
        self.assertIn("the rest is reserved for the final completion turn", contract)
        self.assertNotIn("of paid cache validation", contract)

    def test_b_whose_discovery_left_no_more_than_the_reserve_gives_it_all_to_the_completion(self):
        init_git_repo(Path(self.cfg["repo"]))
        self.stage("discovery", 15.0, 9.0, seconds=3600, packet_sha256="test")
        three_arm.save(self.root / "packet" / "discovery.json", {"findings": []})
        three_arm.save(self.root / "packet" / "references" / "rulebook.json", {"rules": []})
        with patch("hopt.three_arm.verify_packet"), patch("hopt.loop.run") as run, \
                patch("hopt.three_arm.completion") as completion:
            study.stage_b(self.cfg, "key")
        self.assertEqual(run.call_args.kwargs["budget"], 0.0)  # the loop still runs, with no paid API
        self.assertIn("and $1.00 of paid cache validation", completion.call_args.kwargs["allowance"])
        stage = study.read(self.root / "B/stage.json")
        self.assertEqual(stage["api_reserve"], {"reserve_usd": 1.0, "loop_cap_usd": 0.0, "loop_spent_usd": 0})
        self.assertEqual(stage["caps"]["api"], 1.0)
        self.assertIn("api-loop", stage["ceilings_hit"])
        contract = three_arm.read(self.root / "B/inv/investigation.json")["production_contract"]
        self.assertIn("can spend $0.00 of the arm's $1.00 paid-API cap", contract)

    def test_discovery_runs_until_the_remaining_deadline_which_a_pause_moves(self):
        self.stage("C", 60.0, 5.0)
        self.cfg["ceiling"] = {"seconds": 30 * 3600}  # longer than any fixed timeout
        policy = study.new_policy(self.root / "discovery/policy.json", 300, 30 * 3600)
        production.pause(policy, 4 * 3600)  # what a usage-limit wait records
        with patch("hopt.vanilla.run_session") as run, patch("hopt.vanilla.entry_for", return_value={"commit": "c"}):
            with self.assertRaisesRegex(RuntimeError, "cannot start"):
                study.stage_discovery(self.cfg, "key")
        self.assertAlmostEqual(run.call_args.kwargs["timeout"], 34 * 3600, delta=60)
        self.assertNotIn(study.ONLY_TURN, run.call_args.kwargs["instruction"])  # discovery may be continued
        self.assertIn(prompts.PINNED_ONLY, run.call_args.kwargs["instruction"])

    def test_a_is_told_it_has_one_turn_and_its_deadline_and_runs_until_it(self):
        self.stage("discovery", 1, 1, seconds=6 * 3600, session_id="sid-1")
        self.discovery([finding("one")])
        seen = {}

        def agent(*args, **kwargs):
            seen.update(prompt=args[1], timeout=args[5])
            return {"done": True, "items": [], "notes": ""}
        with patch("hopt.containers.start"), patch("hopt.containers.stop"), patch("hopt.agents.ask", agent):
            study.stage_a(self.cfg, "key")
        deadline = study.read(self.root / "A/policy.json")["deadline"]
        self.assertIn(study.ONLY_TURN, seen["prompt"])
        self.assertIn(f"Active deadline epoch: {deadline:.0f} (", seen["prompt"])
        self.assertRegex(seen["prompt"], r"\d\d:\d\d UTC, 17 h 5\d min from now\)")
        self.assertAlmostEqual(seen["timeout"], 18 * 3600, delta=60)
        for text in (prompts.PINNED_ONLY, prompts.NO_HOST_TRACES, "$9.00 of paid cache validation"):
            self.assertIn(text, seen["prompt"])
        self.assertNotIn("api_reserve", study.read(self.root / "A/stage.json"))

    def test_every_arm_and_every_executor_reads_the_pinned_commit_and_anonymous_package_rules(self):
        rules = executor.rules("c")
        for text in (study.CONTRACT, study.DISCOVERY, study.submitting({**self.cfg, "repo": "r"}), rules):
            self.assertIn(prompts.PINNED_ONLY, text)
            self.assertIn(prompts.NO_HOST_TRACES, text)
        self.assertIn("You have no API endpoint or key", rules)
        self.assertIn("The host runs the paid cache validation itself on the package you leave", rules)
        loop_allowance = study.loop_allowance(300, 10, 8.5)
        self.assertIn("$8.50 of the arm's $10.00 paid-API cap", loop_allowance)
        self.assertNotIn("of paid cache validation", loop_allowance)  # no loop role holds that allowance itself
