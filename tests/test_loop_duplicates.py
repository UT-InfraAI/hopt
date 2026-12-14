"""D5: the loop does not verify or replicate the same non-test source change twice, and does not ask to remove a loss
that is only the cache-write premium. Real VERIFY host logic with the fakes of test_loop_verification."""

import json
import unittest
import unittest.mock

from hopt import loop, patch_identity, records, study, three_arm, verification
from tests.test_loop_verification import LoopVerifyHarness
from tests.test_verification import SUPPORTED

PATCH = "diff --git a/src/agent.py b/src/agent.py\n--- a/src/agent.py\n+++ b/src/agent.py\n@@ -1 +1 @@\n-old\n+new\n"
TEST_ONLY = ("diff --git a/tests/test_agent.py b/tests/test_agent.py\n--- a/tests/test_agent.py\n"
             "+++ b/tests/test_agent.py\n@@ -1 +1 @@\n-old\n+new\n")


class DuplicateHarness(LoopVerifyHarness):
    def again(self, summary="The same fix, packaged again", **body):
        """Open one more question and run the loop over it."""
        q = records.append(self.inv / "records.jsonl", "question", {
            "summary": summary, "action": "variant", "rationale": "another workload", **body})
        self.choice = q["id"]
        state = loop.load_state(self.inv)
        state["done"] = False
        loop.save_state(self.inv, state)
        loop.run(self.inv, state["round"] + 1, key="k", post=self.post, budget=10)
        return q

    def raw(self):
        return [r for r in self.recs() if r["type"] == "variant" and "-execute-" in (r["assignment"] or "")]

    def skips(self):
        return [r for r in self.recs() if r["body"].get("reason_kind") == "duplicate"]

    def pending(self):
        conf = json.loads((self.inv / "investigation.json").read_text())
        loop._verify_pending(self.inv, conf, "k", self.post, 10, None, None)


class VerificationDuplicateTests(DuplicateHarness):
    def test_the_same_change_again_is_not_rebuilt_replayed_or_reviewed_and_is_recorded_once(self):
        self.run_loop()
        first = self.raw()[0]
        reruns, posts, reviews = len(self.reruns), len(self.posts), self.asked.count(verification.REVIEW_SCHEMA)
        self.again()
        second = self.raw()[1]
        self.assertEqual(self.asked.count(loop.EXECUTE_SCHEMA), 2)  # the Executor did run; VERIFY did not
        self.assertEqual((len(self.reruns), len(self.posts), self.asked.count(verification.REVIEW_SCHEMA)),
                         (reruns, posts, reviews))
        self.assertFalse((self.inv / "verification" / "followup" / f"{int(second['id'][1:]):02d}").exists())
        [skip] = self.skips()
        sha = patch_identity.file_source_change_sha256(first["body"]["patch"])
        self.assertEqual(skip["body"], {
            "summary": f"VERIFY skipped: same source change as {first['id']} (verified): {second['body']['summary']}",
            "status": "skipped", "reason_kind": "duplicate", "duplicate_of": first["id"], "source_change_sha256": sha})
        self.assertEqual((skip["type"], skip["links"], skip["assignment"]), ("observation", {"about": [second["id"]]},
                                                                             "followup"))
        self.assertFalse([r for r in self.recs() if r["type"] == "question"
                          and second["id"] in (r["links"].get("about") or []) + [r["body"].get("target")]])
        self.assertEqual(len([r for r in self.recs() if r["body"].get("verified")]), 1)  # not a verdict
        with unittest.mock.patch.object(patch_identity, "file_source_change_sha256",
                                        side_effect=AssertionError("hashed again")):
            self.pending()  # every start and round: no new record, no hashing
            self.pending()
        self.assertEqual(len(self.skips()), 1)
        self.assertEqual(loop._verify_variant(self.inv, json.loads((self.inv / "investigation.json").read_text()),
                                              second, "k", self.post, 10, None, None)["duplicate_of"], first["id"])

    def test_a_package_rejection_does_not_block_its_retest(self):
        self.requests = 3  # the workload gate rejects the package, not the change
        self.run_loop()
        [rebuild] = [r for r in self.recs() if r["type"] == "question" and r["body"].get("reuse_patch")]
        self.requests = 12
        self.choice = rebuild["id"]
        state = loop.load_state(self.inv)
        state["done"] = False
        loop.save_state(self.inv, state)
        loop.run(self.inv, 3, key="k", post=self.post, budget=10)
        retest = self.raw()[1]
        self.assertEqual(retest["body"]["retest_of"], self.raw()[0]["id"])
        self.assertFalse(self.skips())
        report = json.loads((self.inv / "verification" / "followup" / f"{int(retest['id'][1:]):02d}"
                             / "report.json").read_text())
        self.assertEqual(report["status"], "verified")

    def test_a_review_that_needs_evidence_does_not_block_its_retest(self):
        self.review = {**SUPPORTED, "verdict": "needs evidence", "why": "one entry point",
                       "next_experiment": {"kind": "scenario", "goal": "Drive the same workload over ACP"}}
        self.run_loop()
        [asked] = [r for r in self.recs() if r["type"] == "question" and r["body"].get("reuse_patch")]
        self.review = SUPPORTED
        self.choice = asked["id"]
        state = loop.load_state(self.inv)
        state["done"] = False
        loop.save_state(self.inv, state)
        loop.run(self.inv, 3, key="k", post=self.post, budget=10)
        self.assertFalse(self.skips())
        self.assertEqual(len([r for r in self.recs() if r["body"].get("verified")]), 1)

    def test_a_rejected_change_does_not_block_a_later_test_of_it(self):
        """Review finding, pilot arm C: R20 was rejected for its claim and workload, R44 (the same source change on a
        realistic workload) was verified. A rejection must never cost the arm that second chance."""
        self.loss = True  # the replay finds no saving on this workload
        self.run_loop()
        self.assertEqual(self.report()["reason_kind"], "saving")
        self.loss = False  # the same change, measured again
        self.again()
        self.assertFalse(self.skips())
        self.assertEqual(len([r for r in self.recs() if r["body"].get("verified")]), 1)

    def test_a_different_change_is_verified_and_the_harvest_keeps_every_change(self):
        self.run_loop()
        self.again()  # a duplicate, skipped
        self.distinct = True
        self.again(summary="Another mechanism")
        first, second, third = self.raw()
        self.assertEqual([s["links"]["about"] for s in self.skips()], [[second["id"]]])
        self.assertTrue((self.inv / "verification" / "followup" / f"{int(third['id'][1:]):02d}"
                         / "report.json").exists())
        folder = self.tmp / "production"
        output = {"items": []}
        three_arm._harvest(folder, output, self.inv)
        self.assertEqual(sorted(i["source_id"] for i in output["items"]),
                         sorted(f"loop:{int(v['id'][1:]):02d}" for v in (first, third)))


class ReplicationDuplicateTests(DuplicateHarness):
    replicate = True

    def test_a_verified_change_already_replicated_through_another_variant_is_not_replicated_again(self):
        self.run_loop()
        verified = next(r for r in self.recs() if r["body"].get("verified"))
        executions = self.asked.count(loop.EXECUTE_SCHEMA)
        # A second verified variant of the same change (verified before D5, or by exploration).
        twin = records.append(self.inv / "records.jsonl", "variant", {**verified["body"], "summary": "Verified: twin"},
                              links={"parent": verified["links"]["parent"]})
        self.pending()
        self.pending()
        self.assertEqual(self.asked.count(loop.EXECUTE_SCHEMA), executions)  # no replicator ran
        [skip] = self.skips()
        self.assertEqual(skip["links"]["about"], [twin["id"]])
        self.assertEqual({k: skip["body"][k] for k in ("status", "replication", "reason_kind", "duplicate_of")},
                         {"status": "skipped", "replication": "skipped", "reason_kind": "duplicate",
                          "duplicate_of": verified["id"]})
        self.assertTrue(skip["body"]["summary"].startswith(f"REPLICATION skipped: same source change as "
                                                           f"{verified['id']} (replicated): "))
        self.assertFalse((self.inv / "verification" / "replication" / f"{int(twin['id'][1:]):02d}").exists())

    def test_an_inconclusive_replication_is_not_final_and_does_not_block(self):
        self.replication = "no adverse"
        self.run_loop()
        verified = next(r for r in self.recs() if r["body"].get("verified"))
        twin = records.append(self.inv / "records.jsonl", "variant", {**verified["body"], "summary": "Verified: twin"})
        self.pending()
        self.assertFalse(self.skips())
        self.assertTrue((self.inv / "verification" / "replication" / f"{int(twin['id'][1:]):02d}").exists())

    def test_a_write_premium_loss_spawns_no_repair_question(self):
        self.replication = "conditional"
        with unittest.mock.patch.object(verification, "loss_kinds", return_value={"cold": "write_premium"}):
            self.run_loop()
        obs = next(r for r in self.recs() if "replication" in r["body"])
        self.assertEqual((obs["body"]["replication"], obs["body"]["losing_conditions"]), ("conditional", ["cold"]))
        self.assertEqual((obs["body"]["loss_kind"], obs["body"]["loss_kinds"]), ("write_premium", {"cold": "write_premium"}))
        self.assertFalse([r for r in self.recs() if r["body"].get("summary", "").startswith("Remove the loss")])

    def test_a_repair_question_names_only_the_losses_other_than_the_premium(self):
        self.replication = "conditional"
        kinds = {"cold": "other", "attach-pdf": "write_premium"}
        with unittest.mock.patch.object(verification, "loss_kinds", return_value=kinds):
            self.run_loop()
        obs = next(r for r in self.recs() if "replication" in r["body"])
        self.assertEqual(obs["body"]["loss_kind"], "other")
        [repair] = [r for r in self.recs() if r["body"].get("summary", "").startswith("Remove the loss")]
        self.assertTrue(repair["body"]["summary"].startswith("Remove the loss under cold for: "))


def rows(input, write, read, output=16, write_1h=0):
    return {"input": input, "write": write, "read": read, "output": output, **({"write_1h": write_1h} if write_1h else {})}


def condition(bug, fixed):
    w = {arm: verification.measure.weighted(r) for arm, r in (("bug", bug), ("fixed", fixed))}
    return {"bug": bug, "fixed": fixed, "saving_pct": round(100 * (w["bug"] - w["fixed"]) / w["bug"], 1)}


class LossKindTests(unittest.TestCase):
    def test_pilot_attachment_losses_are_the_write_premium_and_a_read_lost_to_input_is_not(self):
        measurement = {"by_condition": {  # pilot B: R13 (attach-new-pdf, cold-attach-pdf), R136, R168 retry-identical
            "attach-new-pdf": condition(rows(7166, 34, 9012), rows(4, 7196, 9011)),
            "cold-attach-pdf": condition(rows(7166, 3921, 4311, 437), rows(4, 11083, 4310, 838)),
            "reattach-same": condition(rows(50644, 1343, 95216), rows(4, 50684, 96515)),
            "retry-identical": condition(rows(2, 0, 10792), rows(111, 0, 10683)),
            "warm": condition(rows(12, 7545, 33682), rows(12, 143, 41081))}}
        self.assertEqual(verification.losing_conditions(measurement),
                         ["attach-new-pdf", "cold-attach-pdf", "reattach-same", "retry-identical"])
        self.assertEqual(verification.loss_kinds(measurement), {
            "attach-new-pdf": "write_premium", "cold-attach-pdf": "write_premium", "reattach-same": "write_premium",
            "retry-identical": "other"})

    def test_more_written_than_the_input_saved_a_one_hour_ttl_change_or_noise_is_not_the_premium(self):
        measurement = {"by_condition": {
            "rewrites": condition(rows(1000, 100, 5000), rows(4, 3000, 5000)),
            "ttl": condition(rows(4, 1000, 5000), rows(4, 1000, 5000, write_1h=1000)),
            "tiny": condition(rows(10, 0, 0), rows(4, 20, 0)),
            "premium-1h": condition(rows(5000, 0, 100), rows(4, 4996, 100, write_1h=4996))}}
        self.assertEqual(verification.loss_kinds(measurement), {
            "rewrites": "other", "ttl": "other", "tiny": "other", "premium-1h": "write_premium"})
        self.assertEqual(verification.loss_kinds(None), {})


class ChangeKeyTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.tmp)

    def patch(self, name, text):
        path = self.tmp / name
        path.write_text(text)
        return str(path)

    def variant(self, rid, patch, **body):
        return {"id": rid, "type": "variant", "body": {"patch": patch, **body}, "links": {}}

    def test_a_test_only_patch_has_no_key_and_a_stack_base_is_part_of_the_key(self):
        a, b, tests = self.patch("a.diff", PATCH), self.patch("b.diff", PATCH + TEST_ONLY), self.patch("t.diff", TEST_ONLY)
        other = self.patch("o.diff", PATCH.replace("+new", "+newer"))
        recs = [self.variant("R1", a), self.variant("R2", other), self.variant("R3", other)]
        sha = study.source_change_sha256(PATCH)
        self.assertEqual(loop._change_key(recs, self.variant("R9", b)), (sha, None))  # test files do not count
        self.assertIsNone(loop._change_key(recs, self.variant("R9", tests)))
        self.assertIsNone(loop._change_key(recs, self.variant("R9", str(self.tmp / "missing.diff"))))
        on_r1 = loop._change_key(recs, self.variant("R9", a, stacked_on="R1"))
        self.assertEqual(on_r1, (sha, sha))
        self.assertNotEqual(on_r1, loop._change_key(recs, self.variant("R9", a, stacked_on="R2")))
        self.assertEqual(loop._change_key(recs, self.variant("R9", a, stacked_on="R2")),
                         loop._change_key(recs, self.variant("R8", a, stacked_on="R3")))
        self.assertIsNone(loop._change_key(recs, self.variant("R9", a, stacked_on="R404")))

    def test_only_a_verified_change_is_closed(self):
        verdict = loop.verify_verdict
        self.assertEqual(verdict({"status": "verified", "reason_kind": None}), "verified")
        for report in ({"status": "rejected", "reason_kind": "saving"},
                       {"status": "rejected", "reason_kind": "replay",
                        "reasons": [verification.PATCHED_REFUSAL + " on m: 400"]},
                       {"status": "rejected", "reason_kind": "review", "review": {"verdict": "not supported"}},
                       {"status": "rejected", "reason_kind": "replay", "reasons": ["RuntimeError: boom"]},
                       {"status": "rejected", "reason_kind": "review", "review": {"verdict": "needs evidence"}},
                       *({"status": "rejected", "reason_kind": k} for k in (
                           "unmeasurable", "infrastructure", "reproduction", "patch", "rerun", "conditions",
                           "isolation", "workload")),
                       {"status": "prepared", "reason_kind": "budget-deferred"},
                       {"status": "measured", "reason_kind": None}, {"status": "observed", "reason_kind": "unfixed"}):
            self.assertIsNone(verdict(report), report)

    def test_study_re_exports_the_shared_definition(self):
        for name in ("source_change", "source_change_sha256", "is_test_path", "TEST_DIRS", "HUNK", "MARKERS"):
            self.assertIs(getattr(study, name), getattr(patch_identity, name))


if __name__ == "__main__":
    unittest.main()
