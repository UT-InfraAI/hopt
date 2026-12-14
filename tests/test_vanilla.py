import json
import os
import subprocess
import sys
import unittest.mock

from tests.helpers import BINARIES, FakeCLITestCase, init_git_repo
from hopt import vanilla

RESULT = {"findings": [{"title": "t", "mechanism": "m", "evidence": ["a.py:1"], "reproduced": "yes", "fixed": True,
                        "measured_saving_percent": 12.5, "measurement": "live", "reach": "default",
                        "confidence": "high"}], "notes": ""}
RESEARCH_RESULT = {"findings": [{**{k: v for k, v in RESULT["findings"][0].items()
                                    if k not in ("fixed", "measured_saving_percent")},
                                 "diagnostics": "removing the clock line made the second miss visible"}], "notes": ""}


class VanillaTests(FakeCLITestCase):
    def test_copied_measurement_tool_runs_without_the_repository_on_pythonpath(self):
        tools = vanilla.prepare_measure_tool(self.tmp / "isolated") / "tools"
        script = ("from hopt import measure\n"
                  "measure._measure_on = lambda *a, **k: {'saving_pct': 20, 'cost_usd': 0}\n"
                  "assert measure.measure_pair('.', 'fake', models=('claude-haiku-4-5',))['saving_pct'] == 20\n")
        result = subprocess.run([sys.executable, "-c", script], cwd=tools,
                                env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def setUp(self):
        super().setUp()
        self.repo = init_git_repo(self.tmp / "loop-repo")
        self.loop = self.tmp / "loop"
        from hopt import loop
        loop.init(self.loop, "h", self.repo, "Python", "Reduce repeated-input cost" + vanilla.RULEBOOK_CLAUSE + ".")
        key = self.tmp / "anthropic.key"
        key.write_text("sk-test")
        copy = self.checkout = init_git_repo(self.tmp / "checkout")
        patches = [unittest.mock.patch.object(vanilla, "GENERIC_WORK", self.tmp / "work"),
                   unittest.mock.patch.object(vanilla, "OUT", self.tmp / "out"),
                   unittest.mock.patch.object(vanilla, "KEY", key),
                   unittest.mock.patch.object(vanilla, "checkout", return_value=copy),
                   unittest.mock.patch.multiple("hopt.containers", start=unittest.mock.DEFAULT,
                                                stop=unittest.mock.DEFAULT)]
        for patch in patches:
            started = patch.start()
            self.addCleanup(patch.stop)
        self.containers = started
        self.containers["start"].return_value = "vd-qwen-r1"

    def test_the_vanilla_session_gets_the_goal_but_no_transferred_evidence(self):
        self.set_script(result=RESULT)
        folder = vanilla.run(self.loop, 1, binaries=BINARIES)
        [call] = self.calls()
        self.assertIn("Reduce repeated-input cost", call["prompt"])
        for word in ("rulebook", "opencode", "nanobot", "records", "RULE-"):
            self.assertNotIn(word, call["prompt"].lower() if word.islower() else call["prompt"])
        self.assertEqual(json.loads((folder / "result.json").read_text()), RESULT)
        run = json.loads((folder / "run.json").read_text())
        self.assertEqual(run["forbidden_reads"], [])
        self.assertEqual(len(run["commit"]), 40)
        self.assertFalse((self.tmp / "work" / "discover-qwen-vd-r1" / "anthropic.key").exists())
        self.containers["stop"].assert_called_once_with("vd-qwen-r1")
        self.assertFalse((self.tmp / "work" / "discover-qwen-vd-r1" / "assets").exists())

    def test_a_finished_run_is_not_repeated(self):
        self.set_script(result=RESULT)
        vanilla.run(self.loop, 1, binaries=BINARIES)
        vanilla.run(self.loop, 1, binaries=BINARIES)
        self.assertEqual(len(self.calls()), 1)

    def research(self):
        return vanilla.run_session(
            json.loads((self.loop / "investigation.json").read_text()), vanilla.entry_for(self.repo),
            self.tmp / "research-out", self.tmp / "research-work", "research", binaries=BINARIES,
            measure_tool=True, research_only=True)

    def test_a_researcher_reaches_the_api_only_through_its_meter(self):
        from types import SimpleNamespace
        proxy = SimpleNamespace(token="hopt-meter-abc", host_url="http://127.0.0.1:5001",
                                container_url="http://host.docker.internal:5001", cap_usd=1.5)
        key, seen, original = self.tmp / "research-work" / "anthropic.key", [], vanilla.ask

        def ask(*args, **kwargs):
            seen.append(key.read_text() if key.exists() else None)
            return original(*args, **kwargs)
        self.set_script(result=RESEARCH_RESULT)
        conf = json.loads((self.loop / "investigation.json").read_text())
        with unittest.mock.patch.object(vanilla, "ask", side_effect=ask):
            vanilla.run_session(conf, vanilla.entry_for(self.repo), self.tmp / "m-out", self.tmp / "research-work",
                                "research", binaries=BINARIES, research_only=True, meter=proxy)
            vanilla.run_session(conf, vanilla.entry_for(self.repo), self.tmp / "n-out", self.tmp / "research-work",
                                "research", binaries=BINARIES, research_only=True)
        self.assertEqual(seen, ["hopt-meter-abc\n", None])  # the session token, never sk-test; no key without a meter
        metered, unmetered = (" ".join(c["prompt"].split()) for c in self.calls())
        for text in ("http://127.0.0.1:5001", "http://host.docker.internal:5001", "has spent $1.5"):
            self.assertIn(text, metered)
        self.assertNotIn("Keep the API spend under", metered)
        self.assertIn("The live Anthropic API is not available in this session.", unmetered)

    def test_a_metered_vanilla_session_keeps_its_patch_role_but_gets_only_the_token(self):
        from types import SimpleNamespace
        proxy = SimpleNamespace(token="hopt-meter-v", host_url="http://127.0.0.1:5002",
                                container_url="http://host.docker.internal:5002", cap_usd=3)
        key, seen, original = self.tmp / "v-work" / "anthropic.key", [], vanilla.ask

        def ask(*args, **kwargs):
            seen.append(key.read_text())
            return original(*args, **kwargs)
        self.set_script(result=RESULT)
        with unittest.mock.patch.object(vanilla, "ask", side_effect=ask):
            folder = vanilla.run_session(json.loads((self.loop / "investigation.json").read_text()),
                                         vanilla.entry_for(self.repo), self.tmp / "v-out", self.tmp / "v-work", "v",
                                         binaries=BINARIES, meter=proxy)
        self.assertEqual(seen, ["hopt-meter-v\n"])
        prompt = " ".join(self.calls()[0]["prompt"].split())
        self.assertIn("http://127.0.0.1:5002", prompt)
        self.assertIn("whether you fixed it", prompt)  # still the vanilla role and schema
        self.assertEqual(json.loads((folder / "result.json").read_text()), RESULT)

    def test_researcher_can_write_reproduction_artifacts_but_reports_no_fix(self):
        artifact = self.tmp / "research-work/research/capture.json"
        self.set_script(result=RESEARCH_RESULT, touch=str(artifact))
        folder = self.research()
        [call] = self.calls()
        self.assertIn("Role: Researcher", call["prompt"])
        self.assertIn("do not submit a fix or claim a saving", call["prompt"])
        self.assertIn("change a copy of the repository under", call["prompt"])  # diagnostic changes, on a copy only
        self.assertIn("in diagnostics, as evidence, never as a proposed fix", " ".join(call["prompt"].split()))
        self.assertNotIn("python3 -m hopt.measure", call["prompt"])
        permissions = call["argv"][call["argv"].index("--allowedTools") + 1].split(",")
        self.assertNotIn("Edit", permissions)
        self.assertNotIn("Write", permissions)
        self.assertIn(f"Write({artifact.parent}/**)", permissions)
        self.assertTrue((folder / "files/research/capture.json").is_file())
        self.assertEqual(json.loads((folder / "result.json").read_text()), RESEARCH_RESULT)
        run = json.loads((folder / "run.json").read_text())
        self.assertTrue(run["research_only"])
        self.assertEqual(run["source_check"]["changed"], [])

    def test_researcher_source_edits_are_rejected_even_with_a_valid_report(self):
        self.set_script(result=RESEARCH_RESULT, touch=str(self.checkout / "agent.py"))
        folder = self.research()
        self.assertFalse((folder / "result.json").exists())
        self.assertEqual(json.loads((folder / "rejected-result.json").read_text()), RESEARCH_RESULT)
        self.assertIn("Researcher modified the target", (folder / "failed.json").read_text())
        self.assertEqual(json.loads((folder / "run.json").read_text())["source_check"]["changed"], ["agent.py"])
        self.assertIn("changed", (folder / "patch.diff").read_text())  # retain the rejected evidence
        self.assertFalse((self.tmp / "research-work/anthropic.key").exists())
        self.research()
        self.assertEqual(len(self.calls()), 1)  # no silent retry of a rejected session

    def test_new_untracked_files_are_a_warning_not_a_rejection(self):
        self.set_script(result=RESEARCH_RESULT, touch=str(self.checkout / "probe-output.log"))
        folder = self.research()
        self.assertTrue((folder / "result.json").exists())
        check = json.loads((folder / "run.json").read_text())["source_check"]
        self.assertEqual((check["changed"], check["untracked"]), ([], ["probe-output.log"]))

    def test_the_research_scratch_is_mounted_in_the_container(self):
        self.set_script(result=RESEARCH_RESULT)
        self.research()
        mounts = self.containers["start"].call_args.kwargs["mounts"]
        self.assertEqual(mounts, [(self.tmp / "research-work" / "research", "/research")])
        self.assertIn("mounted at /research inside the container", " ".join(self.calls()[0]["prompt"].split()))

    def test_a_knowledge_session_never_gets_the_target_harness_records_or_findings(self):
        from hopt import records
        archive = self.tmp / "archive"
        (archive / "docs").mkdir(parents=True)
        (archive / "docs/findings.md").write_text("## Source harness\nKeep this note.\n## Target harness\nOmit this note.\n")
        patch = unittest.mock.patch.object(vanilla, "ROOT", archive)
        patch.start()
        self.addCleanup(patch.stop)
        conf = json.loads((self.loop / "investigation.json").read_text())
        rulebook = self.tmp / "rulebook.json"
        rulebook.write_text(json.dumps({"rules": []}))
        (self.loop / "investigation.json").write_text(json.dumps({**conf, "rulebook": str(rulebook)}))
        for origin, summary in (("demo__source", "reordered tools"), (None, "own earlier run"),
                                ("demo__other", "fix seen in demo/target too")):
            records.append(self.loop / "records.jsonl", "observation", {"summary": summary, "files": []}, origin=origin)
        self.set_script(result=RESEARCH_RESULT)
        folder = vanilla.run_session(json.loads((self.loop / "investigation.json").read_text()),
                                     vanilla.entry_for(self.repo), self.tmp / "k-out", self.tmp / "k-work", "k",
                                     loop_dir=self.loop, assets="both", binaries=BINARIES, research_only=True,
                                     exclude_harness="demo__target")
        assets = self.tmp / "k-work" / "assets"
        evidence = (assets / "evidence.md").read_text()
        self.assertIn("reordered tools", evidence)
        self.assertNotIn("own earlier run", evidence)  # not transferred: the target's own history
        self.assertNotIn("demo/target", evidence)
        findings = (assets / "evidence" / "findings.md").read_text()
        self.assertNotIn("Omit this note.", findings)
        self.assertIn("Keep this note.", findings)
        prompt = self.calls()[0]["prompt"]
        self.assertIn("other harnesses (demo__source)", prompt)
        self.assertTrue((folder / "result.json").exists())

    def test_researcher_cannot_submit_the_baseline_patch_claim_schema(self):
        self.set_script(result=RESULT)
        folder = self.research()
        self.assertFalse((folder / "result.json").exists())
        self.assertIn("unexpected fields", (folder / "failed.json").read_text())

    def test_vanilla_baseline_still_accepts_patches(self):
        self.set_script(result=RESULT, touch=str(self.checkout / "agent.py"))
        folder = vanilla.run(self.loop, 1, binaries=BINARIES)
        self.assertEqual(json.loads((folder / "result.json").read_text()), RESULT)
        self.assertFalse(json.loads((folder / "run.json").read_text())["research_only"])

    def test_the_plus_arm_starts_with_what_the_loop_started_with(self):
        from hopt import ROOT, records
        rulebook = self.tmp / "rulebook.json"
        rulebook.write_text(json.dumps({"rules": [{"id": "RULE-010"}]}))
        conf = json.loads((self.loop / "investigation.json").read_text())
        (self.loop / "investigation.json").write_text(json.dumps({**conf, "rulebook": str(rulebook)}))
        run_dir = self.tmp / "seed-run" / "other__harness"
        (run_dir / "repro").mkdir(parents=True)
        (run_dir / "repro" / "patch.diff").write_text("diff")
        (run_dir / "repro" / "session.json").write_text(json.dumps({"cwd": str(ROOT / "work" / "repos" / "x"),
                                                                    "out": str(run_dir / "repro")}))
        records.append(self.loop / "records.jsonl", "variant", {"summary": "seeded fix",
                                                               "patch": str(run_dir / "repro" / "patch.diff")},
                       scope={"run": str(run_dir)}, origin="other__harness")
        records.append(self.loop / "records.jsonl", "observation", {"summary": "loop's own", "files": []},
                       round=1, assignment="r01-execute-A")
        self.set_script(result=RESULT)
        vanilla.run(self.loop, 1, binaries=BINARIES, arm="G+")
        [call] = self.calls()
        assets = self.tmp / "work" / "discover-qwen-vp-r1" / "assets"
        self.assertIn(str(assets / "rulebook.json"), call["prompt"])
        self.assertIn("python3 -m hopt.measure", call["prompt"])
        self.assertIn(vanilla.RULEBOOK_CLAUSE, call["prompt"])  # the plus arm keeps the full goal
        evidence = (assets / "evidence.md").read_text()
        self.assertIn("seeded fix", evidence)
        self.assertNotIn("loop's own", evidence)  # only what the loop started with
        self.assertNotIn(str(ROOT), evidence)
        self.assertTrue((assets / "evidence" / "other__harness" / "repro" / "patch.diff").exists())
        session = (assets / "evidence" / "other__harness" / "repro" / "session.json").read_text()
        self.assertNotIn(str(ROOT), session)
        self.assertIn(str(assets / "evidence" / "other__harness" / "repro"), session)
        self.assertTrue((assets / "tools" / "hopt" / "measure.py").exists())
        self.containers["stop"].assert_called_once_with("vp-qwen-r1")

    def test_the_measure_arm_gets_only_the_measurement_command(self):
        self.set_script(result=RESULT)
        folder = vanilla.run(self.loop, 1, binaries=BINARIES, arm="Gm")
        [call] = self.calls()
        assets = self.tmp / "work" / "discover-qwen-vm-r1" / "assets"
        self.assertIn("python3 -m hopt.measure", call["prompt"])
        self.assertTrue((assets / "tools" / "hopt" / "measure.py").exists())
        for word in ("rulebook", "evidence.md", "RULE-", "other harnesses"):
            self.assertNotIn(word, call["prompt"])
        self.assertFalse((assets / "rulebook.json").exists())
        self.assertFalse((assets / "evidence.md").exists())
        self.assertNotIn(vanilla.SURFACE, call["prompt"])
        self.assertEqual(folder, self.tmp / "out" / "Gmeasure" / "r1")
        self.containers["stop"].assert_called_once_with("vm-qwen-r1")

    def test_the_surface_arm_is_the_plus_arm_told_to_drive_the_interactive_and_acp_paths(self):
        rulebook = self.tmp / "rulebook.json"
        rulebook.write_text(json.dumps({"rules": [{"id": "RULE-010"}]}))
        conf = json.loads((self.loop / "investigation.json").read_text())
        (self.loop / "investigation.json").write_text(json.dumps({**conf, "rulebook": str(rulebook)}))
        self.set_script(result=RESULT)
        folder = vanilla.run(self.loop, 1, binaries=BINARIES, arm="G+s")
        [call] = self.calls()
        assets = self.tmp / "work" / "discover-qwen-vs-r1" / "assets"
        self.assertIn(str(assets / "rulebook.json"), call["prompt"])
        self.assertIn(str(assets / "evidence.md"), call["prompt"])
        self.assertIn(vanilla.RULEBOOK_CLAUSE, call["prompt"])
        self.assertIn(vanilla.SURFACE, call["prompt"])
        self.assertEqual(folder, self.tmp / "out" / "Gplus-surface" / "r1")
        self.containers["stop"].assert_called_once_with("vs-qwen-r1")



class PromptOptionTests(unittest.TestCase):
    def setUp(self):
        from pathlib import Path
        self.ws = Path("/x/ws")
        self.args = ("Goal" + vanilla.RULEBOOK_CLAUSE + ".", "/x/repo", "c" * 40, self.ws / "anthropic.key", "ctr",
                     self.ws, self.ws / "assets")

    def test_the_neutral_instruction_is_added_when_asked(self):
        text = vanilla.prompt(*self.args[:6], None, instruction=vanilla.NEUTRAL)
        self.assertIn(vanilla.NEUTRAL, text)
        self.assertNotIn("--acp", vanilla.NEUTRAL)

    def test_rulebook_only_and_evidence_only_list_just_their_material(self):
        rulebook = vanilla.prompt(*self.args, kind="rulebook")
        self.assertIn("rulebook.json", rulebook)
        self.assertNotIn("evidence.md", rulebook)
        self.assertIn(vanilla.RULEBOOK_CLAUSE, rulebook)
        evidence = vanilla.prompt(*self.args, kind="evidence")
        self.assertIn("evidence.md", evidence)
        self.assertNotIn("rulebook.json", evidence)
        self.assertNotIn(vanilla.RULEBOOK_CLAUSE, evidence)  # no rulebook, so no clause pointing at one
        self.assertIn("python3 -m hopt.measure", evidence)
