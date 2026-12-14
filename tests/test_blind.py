import json
import tempfile
from pathlib import Path
import unittest

from hopt.knowledge_view import blind_view, library_case, own_cases

CASES_MD = """# Library
| CASE-001 * | PrivateGPT | x |
| CASE-002 * | Nanobot | y |
### CASE-001. PrivateGPT: clock
body one
### CASE-002. Nanobot: marker
body two secret
## D. Rules
### RULE-001. thing
mentions CASE-002
"""


class BlindTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.knowledge = self.root / "knowledge"
        for case_id, repo in (("CASE-001", "zylon-ai/private-gpt"), ("CASE-002", "HKUDS/nanobot")):
            folder = self.knowledge / "cases" / case_id
            folder.mkdir(parents=True)
            (folder / "meta.json").write_text(json.dumps({"case_id": case_id, "repo": repo, "title": None,
                                                          "url": f"https://github.com/{repo}/pull/{case_id[-1]}0"}))
            (folder / "fix.diff").write_text("d\n")
        (self.knowledge / "cases.md").write_text(CASES_MD)
        self.rulebook = {"rules": [{"id": "RULE-001", "supporting_case_ids": ["CASE-001", "CASE-002"],
                                    "supporting_sources": [{"case_id": "CASE-001", "primary_url": "a"},
                                                           {"case_id": "CASE-002", "primary_url": "b"}]}]}

    def test_own_cases_match_repo_case_insensitively(self):
        self.assertEqual([c["case_id"] for c in own_cases(self.knowledge / "cases", "hkuds/Nanobot")], ["CASE-002"])
        self.assertEqual(own_cases(self.knowledge / "cases", None), [])

    def test_blind_view_hides_own_cases(self):
        view, book, hidden = blind_view(self.knowledge, self.rulebook, "HKUDS/nanobot", self.root / "view")
        self.assertEqual(sorted(p.name for p in (view / "cases").iterdir()), ["CASE-001"])
        text = (view / "cases.md").read_text()
        self.assertNotIn("body two secret", text)
        self.assertNotIn("| CASE-002", text)
        self.assertIn("body one", text)
        self.assertIn("### RULE-001", text)
        self.assertEqual(book["rules"][0]["supporting_case_ids"], ["CASE-001"])
        self.assertEqual([s["case_id"] for s in book["rules"][0]["supporting_sources"]], ["CASE-001"])
        self.assertEqual(self.rulebook["rules"][0]["supporting_case_ids"], ["CASE-001", "CASE-002"])
        self.assertEqual([h["case_id"] for h in hidden], ["CASE-002"])

    def test_blind_view_is_rebuilt_cleanly(self):
        blind_view(self.knowledge, self.rulebook, "HKUDS/nanobot", self.root / "view")
        view, _, _ = blind_view(self.knowledge, self.rulebook, None, self.root / "view")
        self.assertEqual(sorted(p.name for p in (view / "cases").iterdir()), ["CASE-001", "CASE-002"])

    def test_hidden_sources_are_not_reintroduced_by_cross_references(self):
        self.rulebook["rules"][0]["evidence_roles"] = {"CASE-001": "keep", "CASE-002": "omit"}
        (self.knowledge / "cases.md").write_text(CASES_MD + """
## Other references
| Transfer | See CASE-002 for an answer |
See [discussion](https://github.com/hkuds/nanobot/pull/20#comment).
Keep CASE-001.
""")
        view, book, _ = blind_view(self.knowledge, self.rulebook, "HKUDS/nanobot", self.root / "view",
                                   evaluation=True)
        text = (view / "cases.md").read_text()
        self.assertNotIn("CASE-002", text)
        self.assertNotIn("pull/20", text)
        self.assertIn("Keep CASE-001.", text)
        self.assertEqual(book["rules"][0]["evidence_roles"], {"CASE-001": "keep"})
        self.assertIn("CASE-002", self.rulebook["rules"][0]["evidence_roles"])


    def test_evaluation_view_names_no_fixes_and_drops_rules_learned_only_from_the_target(self):
        self.rulebook["rules"].append({"id": "RULE-002", "supporting_case_ids": ["CASE-002"],
                                       "supporting_sources": [{"case_id": "CASE-002", "primary_url": "b"}]})
        (self.knowledge / "cases.md").write_text(CASES_MD + "### RULE-002. only nanobot\nleaks the answer\n")
        _, normal, _ = blind_view(self.knowledge, self.rulebook, "HKUDS/nanobot", self.root / "view")
        self.assertIn("target_fixed", normal)
        self.assertEqual([r["id"] for r in normal["rules"]], ["RULE-001", "RULE-002"])
        view, book, _ = blind_view(self.knowledge, self.rulebook, "HKUDS/nanobot", self.root / "view",
                                   evaluation=True)
        self.assertNotIn("target_fixed", book)
        self.assertEqual([r["id"] for r in book["rules"]], ["RULE-001"])
        self.assertNotIn("leaks the answer", (view / "cases.md").read_text())

    def test_evaluation_drops_every_rule_the_target_case_supports_even_with_other_support(self):
        # RULE-001 rests on CASE-001 and CASE-002. Evaluating CASE-001 must not show a rule learned from it.
        view, book, _ = blind_view(self.knowledge, self.rulebook, "zylon-ai/private-gpt", self.root / "view",
                                   evaluation=True, target="CASE-001")
        self.assertEqual(book["rules"], [])
        self.assertNotIn("### RULE-001", (view / "cases.md").read_text())

    def test_library_case_maps_an_evaluation_case_to_its_library_entry(self):
        cases = self.knowledge / "cases"
        self.assertEqual(library_case("CASE-002", cases), "CASE-002")
        self.assertEqual(library_case("nanobot#20", cases), "CASE-002")
        self.assertEqual(library_case("private-gpt#10", cases), "CASE-001")
        self.assertIsNone(library_case("nanobot#99", cases))


if __name__ == "__main__":
    unittest.main()
