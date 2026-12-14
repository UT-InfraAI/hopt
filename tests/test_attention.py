"""The attention registry: parallel Researchers record where they are looking (never what they concluded), so the
others can choose somewhere else. Protocol 2026-11-14-five-harness-three-arm, change log."""
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest

from hopt import attention


class AttentionTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "attention.jsonl"

    def test_claims_are_listed_with_who_is_looking_where(self):
        attention.claim(self.path, "s1", "cache marker selection", "packages/ai/src/cache-policy.ts", "CLI headless")
        attention.claim(self.path, "s2", "system prompt assembly", "", "")
        text = attention.show(self.path)
        self.assertIn("s1: cache marker selection (files: packages/ai/src/cache-policy.ts; route: CLI headless)", text)
        self.assertIn("s2: system prompt assembly", text)

    def test_an_empty_registry_says_so(self):
        self.assertIn("Nobody has recorded", attention.show(self.path))

    def test_concurrent_claims_are_all_kept_whole(self):
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda i: attention.claim(self.path, f"s{i % 3}", f"area {i}", "", ""), range(40)))
        rows = [json.loads(line) for line in self.path.read_text().splitlines()]
        self.assertEqual(sorted(r["area"] for r in rows), sorted(f"area {i}" for i in range(40)))

    def test_the_command_line_claims_and_shows(self):
        attention.main(["claim", str(self.path), "--who", "s3", "--area", "compaction requests"])
        self.assertIn("s3: compaction requests", attention.show(self.path))
