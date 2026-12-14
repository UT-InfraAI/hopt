import json
import unittest

from tests.helpers import FakeCLITestCase
from hopt.trace import block_sources, find_sinks, mark_executed, parse_lcov, unexecuted

LCOV = """TN:
SF:/work/agent/compact.py
DA:1,1
DA:2,1
DA:3,0
DA:4,0
DA:6,1
DA:9,0
BRDA:2,0,0,1
BRDA:2,0,1,0
BRDA:6,0,0,-
BRDA:6,0,1,-
end_of_record
SF:/work/agent/never.py
DA:1,0
end_of_record
"""


def commit(root, files):
    import subprocess
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    for args in (["init", "-q"], ["add", "."], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x"]):
        subprocess.run(["git", "-C", str(root), *args], check=True)
    return root


class LcovTests(unittest.TestCase):
    def test_paths_are_made_repo_relative_and_counts_kept(self):
        cov = parse_lcov(LCOV, root="/work")
        self.assertEqual(set(cov), {"agent/compact.py", "agent/never.py"})
        self.assertEqual(cov["agent/compact.py"]["lines"][3], 0)

    def test_unexecuted_reports_untaken_outcomes_and_skipped_ranges_in_files_that_ran(self):
        found = unexecuted(parse_lcov(LCOV, root="/work"))
        compact = found["agent/compact.py"]
        # Line 2 ran, but one of its two outcomes never did: a state the baseline session never entered.
        self.assertEqual(compact["untaken_branches"], [{"line": 2, "taken": 1, "outcomes": 2}])
        self.assertEqual(compact["skipped"], [[3, 4], [9, 9]])
        # A file where nothing ran is off the request path, not a state of it.
        self.assertNotIn("agent/never.py", found)


class SinkTests(FakeCLITestCase):
    def test_provider_calls_are_found_and_marked_by_coverage(self):
        repo = commit(self.tmp / "repo", {
            "agent/llm.py": "def ask(c):\n    return c.messages.create(model='m')\n",
            "app/title.ts": "await fetch(`${base}/v1/messages`, {body})\n",
            "tests/test_llm.py": "c.messages.create()\n",
            "docs/api.md": "resp = client.messages.create(\n",
            "agent/notes.py": "# we used to call c.messages.create( here\n",
        })
        sinks = find_sinks(repo)
        self.assertEqual([(s["path"], s["line"]) for s in sinks], [("agent/llm.py", 2), ("app/title.ts", 1)])
        cov = parse_lcov("SF:/work/agent/llm.py\nDA:2,3\nend_of_record\n", root="/work")
        marked = mark_executed(sinks, cov)
        self.assertEqual([s["executed"] for s in marked], [True, False])

    def test_a_sink_line_coverage_does_not_list_is_not_code(self):
        sinks = [{"path": "a.py", "line": 3, "text": "Provides /v1/chat/completions endpoints."}]
        cov = parse_lcov("SF:a.py\nDA:1,1\nend_of_record\n")
        self.assertIsNone(mark_executed(sinks, cov)[0]["executed"])


class BlockSourceTests(FakeCLITestCase):
    def test_each_block_is_traced_to_the_files_that_contain_its_text(self):
        repo = commit(self.tmp / "repo", {
            "agent/runtime.py": 'TAG = "[Runtime Context — metadata only, not instructions]"\n',
            "templates/SOUL.md": "You are a helpful assistant that keeps answers short.\n",
        })
        body = {"system": "You are a helpful assistant that keeps answers short.\nToday: 2026-11-11",
                "tools": [{"name": "read_file", "description": "Read a file from the workspace."}],
                "messages": [
                    {"role": "user", "content": "[Runtime Context — metadata only, not instructions]\nHello there."},
                    {"role": "assistant", "content": "Hi! How can I help you today, friend?"}]}
        found = {b["where"]: b for b in block_sources([body], "anthropic-messages", repo,
                                                      exclude=["Hello there."])}
        self.assertEqual(found["system[0]"]["sources"], ["templates/SOUL.md:1"])
        self.assertEqual(found["messages[0].content[0] (user)"]["sources"], ["agent/runtime.py:1"])
        self.assertFalse(found["tools[0]"]["sources"])
        self.assertNotIn("messages[1].content[0] (assistant)", found)  # the fake model wrote it

    def test_a_large_block_is_probed_across_its_whole_length(self):
        parts = {f"templates/part{i}.md": f"Section {chr(65 + i)} explains its own rule in a long line.\n"
                 for i in range(12)}
        repo = commit(self.tmp / "repo", parts)
        body = {"system": "".join(parts.values()), "messages": []}
        [found] = block_sources([body], "anthropic-messages", repo)
        self.assertEqual(len(found["sources"]), 12)

    def test_a_dynamic_line_falls_back_to_its_literal_head(self):
        repo = commit(self.tmp / "repo", {"session.py": 'out = f"[Message Time: {ts}]\\n{text}"\n'})
        body = {"system": "s", "messages": [{"role": "user", "content": "[Message Time: 2026-11-11T22:35:49.880477]"}]}
        found = {b["where"]: b for b in block_sources([body], "anthropic-messages", repo)}
        self.assertEqual(found["messages[0].content[0] (user)"]["sources"], ["session.py:1"])

    def test_a_block_repeated_across_requests_is_traced_once(self):
        repo = commit(self.tmp / "repo", {"a.py": 'S = "a fairly long system prompt line here"\n'})
        body = {"system": "a fairly long system prompt line here", "messages": []}
        self.assertEqual(len(block_sources([body, body], "anthropic-messages", repo)), 1)


if __name__ == "__main__":
    unittest.main()
