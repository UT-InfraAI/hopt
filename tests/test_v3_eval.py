import json
from pathlib import Path
import tempfile
import unittest
import unittest.mock as mock

from hopt import evidence_package, v1_eval, v3_eval


def report(folder, index, title, status, own=None, kind=None):
    path = Path(folder) / f"{index:02d}" / "report.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"index": index, "finding": {"title": title, "mechanism": f"how {title}"},
                                "status": status, "reason_kind": kind, "package": str(path.parent / "execute"),
                                "measurement": {"saving_pct": 12.0} if status == "verified" else None,
                                "claims": {"own": own, "host": None, "basis_mismatch": False}}))
    return path


def replication(folder, index, source, status="verified", kind=None):
    path = Path(folder) / f"{index:02d}" / "report.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"index": index, "finding": {"title": "x", "mechanism": "x", "source_report": str(source)},
                                "status": status, "reason_kind": kind, "measurement": None,
                                "claims": {"own": None, "host": None, "basis_mismatch": False}}))


class V3Tests(unittest.TestCase):
    def setUp(self):
        self.root = r = Path(tempfile.mkdtemp())
        # four vanilla sessions at $10 each (s04 also spent $2 through its meter). A is found and replicated in
        # three sessions, B once, C claims 40% and the replay finds no saving, D does not reproduce.
        plan = {"s01": [("A", "verified", True)], "s02": [("A", "verified", True), ("B", "verified", True)],
                "s03": [("A", "verified", True), ("C", "rejected", False)], "s04": [("D", "rejected", False)]}
        for name, findings in plan.items():
            session = r / "vanilla" / name
            session.mkdir(parents=True)
            (session / "result.json").write_text("{}")
            (session / "usage.json").write_text(json.dumps({"total_cost_usd": 10.0}))
            for i, (title, status, ok) in enumerate(findings, 1):
                kind = {"C": "saving", "D": "reproduction"}.get(title)
                path = report(session / "verification", i, title, status, own=40.0, kind=kind)
                if ok:
                    replication(session / "replication", i, path)
        (r / "vanilla" / "s04" / "meter.jsonl").write_text(json.dumps({"cost_usd": 2.0}) + "\n")
        # one hopt run that cost $25: A, E, F, G replicated through the follow-up loop, H verified but contested
        inv = r / "inv"
        (inv / "assignments" / "r01-explore-s1" / "verification").mkdir(parents=True)
        inv.joinpath("state.json").write_text(json.dumps({"agent_cost_usd": 20.0, "spent_usd": 5.0}))
        for i, title in enumerate("AEFGH", 1):
            path = report(inv / "verification" / "followup", i, title, "verified")
            replication(inv / "verification" / "replication", i, path,
                        *(("rejected", "saving") if title == "H" else ()))
        self.spec = v3_eval.arms(r / "vanilla", [inv])
        (r / "arms.json").write_text(json.dumps(self.spec))
        listing, self.private = v1_eval.listing(r / "arms.json")
        self.mechanisms = {row["id"]: f"M-{row['title']}" for row in listing}
        self.audit_public, self.audit_private = v3_eval.audit(self.spec)
        self.verdicts = {aid: {"by": "codex", "verdict": "correct"} for aid in self.audit_private}

    def score(self, verdicts=None):
        return v3_eval.score(self.spec, self.private, self.mechanisms, self.audit_private, verdicts or self.verdicts)

    def test_costs_include_metered_api_spend_and_the_whole_hopt_pipeline(self):
        arms = self.score()["arms"]
        self.assertEqual(arms["vanilla"]["costs"]["s04"], 12.0)
        self.assertEqual(arms["vanilla"]["mean_cost"], 10.5)
        self.assertEqual(arms["hopt-a"]["cost"], 25.0)

    def test_vanilla_is_a_curve_and_hopt_is_compared_at_its_own_cost(self):
        result = self.score()
        curve = result["arms"]["vanilla"]["curve"]["replicated"]
        self.assertEqual(curve[1], 1.0)  # (1 + 2 + 1 + 0) / 4
        self.assertEqual(curve[4], 2.0)
        run = result["decisions"]["primary"]["runs"]["hopt-a"]
        k = 25 / 10.5  # about 2.38 sessions
        expected = curve[2] + (k - 2) * (curve[3] - curve[2])
        self.assertAlmostEqual(run["vanilla_at_cost"], round(expected, 2))
        self.assertEqual(run["replicated"], 4)  # H was contested, so it does not count
        self.assertTrue(result["decisions"]["primary"]["keep"])

    def test_a_mechanism_vanilla_found_twice_and_hopt_missed_blocks_the_keep(self):
        mechanisms = {k: ("M-Z" if v == "M-A" and self.private[k]["arm"] == "hopt-a" else v)
                      for k, v in self.mechanisms.items()}
        result = v3_eval.score(self.spec, self.private, mechanisms, self.audit_private, self.verdicts)
        self.assertEqual(result["decisions"]["primary"]["lost"], ["M-A"])
        self.assertFalse(result["decisions"]["primary"]["keep"])

    def test_a_hopt_run_costlier_than_all_vanilla_sessions_is_not_scored(self):
        (self.root / "inv" / "state.json").write_text(json.dumps({"agent_cost_usd": 60.0, "spent_usd": 0}))
        primary = self.score()["decisions"]["primary"]
        self.assertFalse(primary["cost_matched"])
        self.assertFalse(primary["keep"])

    def test_only_a_replay_contradiction_is_a_false_claim(self):
        vanilla = self.score()["arms"]["vanilla"]
        self.assertEqual(vanilla["false_claims"], 1)  # C; D's failed reproduction may be the Executor's failure
        self.assertEqual(vanilla["unconfirmed"], 1)
        self.assertEqual(vanilla["claims_to_check"], 6)
        self.assertEqual(self.score()["decisions"]["trust"]["hopt_claims_to_check"], {"hopt-a": 4})

    def test_known_answer_is_recall_only_and_never_a_new_discovery(self):
        result = v3_eval.score(self.spec, self.private, self.mechanisms, self.audit_private, self.verdicts, known="M-A")
        for arm in result["arms"].values():
            self.assertTrue(arm["known_found"])
            self.assertNotIn("M-A", arm["verified_mechanisms"])
            self.assertNotIn("M-A", arm["replicated_mechanisms"])
        self.assertEqual(result["arms"]["vanilla"]["curve"]["replicated"][4], 1)

    def test_required_human_audit_and_map_approval_are_real_gates(self):
        spec = {**self.spec, "require_human_audit": True}
        with self.assertRaisesRegex(ValueError, "approve"):
            v3_eval.score(spec, self.private, self.mechanisms, self.audit_private, self.verdicts)
        needed = v3_eval.human_audit_ids(self.audit_private, self.verdicts)
        self.assertEqual(len(needed), 5)
        self.assertFalse(v3_eval.verifier_validity(self.audit_private, self.verdicts, True)["valid"])
        verdicts = dict(self.verdicts)
        for aid in needed:
            verdicts[aid] = [verdicts[aid], {"by": "user", "verdict": "correct"}]
        self.assertTrue(v3_eval.verifier_validity(self.audit_private, verdicts, True)["valid"])

    def test_reconciliation_reads_only_costs_and_adds_whole_batches(self):
        inv = self.root / "inv"
        state = json.loads((inv / "state.json").read_text())
        (inv / "state.json").write_text(json.dumps({**state, "round": 4}))
        with mock.patch.object(v3_eval, "run_cost", return_value=50):
            decision = v3_eval.reconcile(self.root / "vanilla", [inv])
        self.assertEqual(decision["next_batch"], [5, 6, 7])
        self.assertEqual(decision["vanilla_discovery_usd"], 42)
        self.assertFalse(decision["cost_matched"])

    def test_anonymous_packet_excludes_agent_identity_and_supports_read_only_grouping(self):
        package = self.root / "package"
        (package / "work").mkdir(parents=True)
        (package / "prompt.txt").write_text("reveals source arm")
        (package / "work/run.sh").write_text("echo vanilla hopt-a-123 r01-execute-A1 /Users/u/source/file\n")
        public = self.root / "anonymous"
        public.mkdir()
        for fid in ("F001", "F002"):
            child = public / fid
            child.mkdir()
            evidence_package.publish(package, None, child)
            (child / "report.json").write_text(json.dumps({"finding": {"title": "clock", "mechanism": "prefix"}}))
            self.assertEqual((child / "package/work/run.sh").read_bytes(), (package / "work/run.sh").read_bytes())
        (public / "listing.json").write_text(json.dumps([{"id": "F001"}, {"id": "F002"}]))
        evidence_package.seal_packet(public, "listing.json")
        groups = {"groups": [{"id": "M001", "mechanism": "clock", "findings": ["F001", "F002"], "rationale": "same"}]}
        with mock.patch.object(v3_eval.agents, "ask", return_value=groups) as ask:
            mapping = v3_eval.group_packet(public, self.root / "group-agent")
        self.assertEqual(mapping, {"F001": "M001", "F002": "M001"})
        self.assertEqual(ask.call_args.kwargs["model"], "gpt-6.1-sol")
        self.assertEqual(ask.call_args.kwargs["effort"], "high")
        self.assertTrue(ask.call_args.kwargs["isolate"])
        audit = self.root / "anonymous-audit"
        evidence_package.copy_published(public / "F001", audit / "A001")
        (audit / "items.json").write_text(json.dumps([{"id": "A001"}]))
        evidence_package.seal_packet(audit, "items.json")
        verdict = {"verdicts": [{"id": "A001", "verdict": "correct", "why": "same bytes", "evidence": []}]}
        with mock.patch.object(v3_eval.agents, "ask", return_value=verdict) as ask:
            v3_eval.judge_packet(audit, self.root / "audit-agent")
        self.assertEqual(ask.call_args.kwargs["model"], "gpt-6-astra")
        self.assertEqual(ask.call_args.kwargs["effort"], "medium")
        copied = self.root / "public-package"
        v3_eval.copy_anonymous_package(package, copied)
        self.assertFalse((copied / "prompt.txt").exists())
        text = (copied / "work/run.sh").read_text()
        for label in ("vanilla", "hopt-a", "r01-execute", "/Users/"):
            self.assertNotIn(label, text)

    def test_anonymous_report_scrubs_linux_paths_and_arm_names_everywhere(self):
        log = ("cd /mnt/hopt-data/studies/x/study/B/inv && sh /users/alice/s/C/production/submission/run.sh; "
               "see study/A/production/submission/work/pkg, discovery/session/run.json, loop:07, "
               "verification/followup/07/package, work/harvest/07/patch.diff, packages/finding-2 "
               "/home/u/x /tmp/y /var/z /private/w /Users/v keeps /work/.hopt-repro/run.sh packages/core/src/a.ts")
        report = {"finding": {"title": "t", "mechanism": "from /users/alice/study/B/inv", "scope": "s",
                              "limitations": "l"}, "package": "package", "status": "prepared",
                  "checks": {"rerun": {"log": log, "captures": "/mnt/hopt-data/s/assessment-private/checks/F001"},
                             "reused_from": "/users/alice/s/assessment-private/checks/F002"}}
        text = json.dumps(v3_eval.anonymous_report(report, "F001", ["/mnt/hopt-data/studies/x", "/mnt/hopt-data/s"]))
        for revealing in ("/mnt/", "/users/", "alice", "/home/", "/Users/", "B/inv", "reused_from",
                          "C/production", "A/production", "discovery/session", "loop:07", "followup/07",
                          "harvest/07", "finding-2"):
            self.assertNotIn(revealing, text)
        # Container-side paths are evidence: generic /tmp, /var and /private paths stay.
        for kept in ("/work/.hopt-repro/run.sh", "packages/core/src/a.ts", "/tmp/y", "/var/z", "/private/w"):
            self.assertIn(kept, text)

    def test_anonymous_report_scrubs_every_parsed_string_and_drops_arm_revealing_fields(self):
        from hopt.three_arm import PRESERVED
        stdout = ("start\n/users/alice/hopt-ga-work/explore-x-inv-afa1bd82725a-s1/src/a.ts:3 error\n"
                  "\t/mnt/hopt-data/studies/x/study/B/inv/verification/followup/07/rebuild/x.ts failed\n"
                  "container hopt-o__c-inv-1e55ab6e215f-xr and pr-B-production-0a1b2c3d4e5f and study-h-disc-0a1b2c3d4e5f\n"
                  "see R135 and finding-2 and submissions/R221-goal-anchor; session e9be33c6-1111-4222-8333-444455556666\n"
                  "expected /tmp/hopt-home/.bun/install/cache/x and https://api.github.com/users/octocat\n"
                  "r12-execute-q3 ran\n")
        report = {"index": 17, "finding": {"title": "t", "mechanism": "m", "scope": "s", "limitations": PRESERVED},
                  "package": "package", "status": "prepared", "reasons": [],
                  "checks": {"reused_from": "/elsewhere/F003", "tests": {"stdout": stdout},
                             "lineage": {"stacked_on": "R135", "parent": "loop:07"}}}
        out = v3_eval.anonymous_report(report, "F007", ["/mnt/hopt-data/studies/x/study", "/mnt/hopt-data/studies/x"])
        self.assertNotIn("index", out)
        self.assertNotIn("reused_from", out["checks"])
        self.assertEqual(out["finding"]["limitations"], "")
        text = json.dumps(out)
        for revealing in ("alice", "hopt-data", "-inv-", "pr-B-production", "-disc-", "R135", "R221", "finding-2",
                          "e9be33c6", "loop:07", "followup", "r12-execute"):
            self.assertNotIn(revealing, text)
        for kept in ("/tmp/hopt-home/.bun/install/cache/x", "api.github.com/users/octocat", "goal-anchor"):
            self.assertIn(kept, text)
        self.assertEqual(report["index"], 17)  # the private report keeps its provenance

    def test_scrubbing_uses_one_placeholder_spares_api_paths_and_never_loses_a_key(self):
        scrub = v3_eval.scrubber()
        text = scrub("R12 finding-2 loop:07 r01-execute-a vanilla hopt-b loop record V1a")
        self.assertEqual(set(text.split()), {v3_eval.REF})  # loop and discovery tokens look alike
        kept = "POST https://api.anthropic.com/v1/messages model claude-v1 path /x/V1/y anthropic-beta v1"
        self.assertEqual(scrub(kept), kept)
        out = v3_eval._scrubbed({"R1": 1, "R2": 2, "[ref]": 3, "nested": {"finding-1": "a", "finding-2": "b"}}, scrub)
        self.assertEqual(out, {"[ref]": 1, "[ref] #2": 2, "[ref] #3": 3, "nested": {"[ref]": "a", "[ref] #2": "b"}})

    def test_the_audit_is_blind_and_covers_every_replicated_change(self):
        self.assertEqual(sum(row["replicated"] for row in self.audit_private.values()), 8)  # 4 vanilla + 4 hopt
        self.assertEqual(sum(not row["replicated"] for row in self.audit_private.values()), 2)  # C and D
        text = json.dumps(self.audit_public)
        self.assertNotIn("vanilla", text)
        self.assertNotIn(str(self.root), text)  # no path that names an arm
        for item in self.audit_public:
            self.assertNotIn("arm", item)

    def test_the_audit_command_copies_each_package_under_its_anonymous_id(self):
        (self.root / "inv" / "verification" / "followup" / "01" / "execute").mkdir()
        (self.root / "inv" / "verification" / "followup" / "01" / "execute" / "patch.diff").write_text("diff\n")
        v3_eval.main(["audit", str(self.root / "arms.json"), "--out", str(self.root / "audit")])
        copied = list((self.root / "audit").glob("A*/package/patch.diff"))
        self.assertEqual([p.read_text() for p in copied], ["diff\n"])

    def test_too_many_wrong_replicated_changes_void_the_result_and_the_user_overrides_codex(self):
        replicated = [a for a, row in self.audit_private.items() if row["replicated"]]
        verdicts = dict(self.verdicts)
        for aid in replicated[:2]:
            verdicts[aid] = [{"by": "codex", "verdict": "wrong"}]
        self.assertFalse(self.score(verdicts)["validity"]["valid"])  # 2 of 8 is 25%
        verdicts[replicated[0]] = [{"by": "codex", "verdict": "wrong"}, {"by": "user", "verdict": "correct"}]
        validity = self.score(verdicts)["validity"]
        self.assertEqual((validity["replicated_wrong"], validity["valid"]), (1, True))
        del verdicts[replicated[1]]
        self.assertFalse(self.score(verdicts)["validity"]["valid"])  # every item must be audited


if __name__ == "__main__":
    unittest.main()
