import tempfile
from pathlib import Path
import unittest

from tests.helpers import make_finding, make_result, write_agent_repo
from hopt.findings import load_schema, to_candidates
from hopt.agents import check_shape

RULES = {"RULE-001"}


class CandidateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = write_agent_repo(Path(temp.name).resolve())

    def convert(self, *findings, start=1):
        result = make_result(*findings)
        check_shape(result, load_schema())
        return to_candidates(result, self.repo, RULES, "h", "single", "session-1", start)

    def test_valid_citation_is_rung_zero(self):
        [c] = self.convert(make_finding())
        self.assertEqual((c["id"], c["rung"], c["rung_reason"]), ("h:single:1", 0, None))
        self.assertEqual(c["sessions"], ["session-1"])
        self.assertIsNone(c["debate"])
        self.assertIsNone(c["group"])

    def test_shifted_lines_are_reanchored(self):
        [c] = self.convert(make_finding(start=1, end=1))
        self.assertEqual(c["rung"], 0)
        self.assertEqual(len(c["citation_adjustments"]), 1)
        self.assertEqual(c["finding"]["evidence"][0]["start_line"], 2)

    def test_wrong_quote_is_kept_unranked(self):
        candidates = self.convert(make_finding(quote="request = cached()"))
        self.assertEqual(len(candidates), 1)
        self.assertIsNone(candidates[0]["rung"])
        self.assertIn("Quote does not match", candidates[0]["rung_reason"])

    def test_unknown_rule_is_kept_unranked(self):
        [c] = self.convert(make_finding(rule_ids=("RULE-999",)))
        self.assertIsNone(c["rung"])

    def test_path_escape_is_kept_unranked(self):
        [c] = self.convert(make_finding(path="../x.py"))
        self.assertIsNone(c["rung"])

    def test_null_byte_path_is_kept_unranked(self):
        [c] = self.convert(make_finding(path="a\x00b.py"))
        self.assertIsNone(c["rung"])

    def test_start_numbers_ids(self):
        ids = [c["id"] for c in self.convert(make_finding(), make_finding(title="b"), start=4)]
        self.assertEqual(ids, ["h:single:4", "h:single:5"])

    def test_adjustments_stay_with_their_finding(self):
        first, second = self.convert(make_finding(), make_finding(start=1, end=1))
        self.assertEqual(first["citation_adjustments"], [])
        self.assertEqual(len(second["citation_adjustments"]), 1)


if __name__ == "__main__":
    unittest.main()
