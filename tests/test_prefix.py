import unittest

from hopt.prefix import blocks, check_sequence, first_break


def anthropic(system, *messages, tools=()):
    return {"tools": list(tools), "system": system, "messages": list(messages)}


def user(text, marker=False):
    block = {"type": "text", "text": text}
    if marker:
        block["cache_control"] = {"type": "ephemeral"}
    return {"role": "user", "content": [block]}


def assistant(text):
    return {"role": "assistant", "content": [{"type": "text", "text": text}]}


class PrefixTests(unittest.TestCase):
    def test_blocks_follow_provider_order_and_ignore_cache_markers(self):
        body = anthropic([{"type": "text", "text": "sys", "cache_control": {"type": "ephemeral"}}],
                         user("hi", marker=True), tools=[{"name": "read", "input_schema": {}}])
        out = blocks(body, "anthropic-messages")
        self.assertEqual([b["where"] for b in out], ["tools[0]", "system[0]", "messages[0].content[0] (user)"])
        self.assertEqual([b["marker"] for b in out], [False, True, True])
        self.assertNotIn("cache_control", out[1]["text"])

    def test_appending_a_turn_is_not_a_break(self):
        one = anthropic("sys", user("a"))
        two = anthropic("sys", user("a"), assistant("b"), user("c"))
        self.assertIsNone(first_break(blocks(one, "anthropic-messages"), blocks(two, "anthropic-messages")))

    def test_an_earlier_message_replayed_differently_is_a_break_with_both_excerpts(self):
        one = anthropic("sys", user("Summary: we fixed the bug.\nWhat next?"))
        two = anthropic("sys", user("What next?"), assistant("ok"), user("go"))
        found = first_break(blocks(one, "anthropic-messages"), blocks(two, "anthropic-messages"))
        self.assertEqual(found["where"], "messages[0].content[0] (user)")
        self.assertEqual(found["index"], 1)
        self.assertIn("Summary", found["before"])
        self.assertNotIn("Summary", found["after"])

    def test_openai_chat_bodies_are_compared_by_message(self):
        one = {"messages": [{"role": "system", "content": "s 10:01"}, {"role": "user", "content": "a"}]}
        two = {"messages": [{"role": "system", "content": "s 10:02"}, {"role": "user", "content": "a"},
                            {"role": "assistant", "content": "b"}]}
        found = first_break(blocks(one, "openai-chat"), blocks(two, "openai-chat"))
        self.assertEqual(found["where"], "messages[0] (system)")

    def test_sequence_reports_breaks_and_unreachable_markers(self):
        seq = [anthropic("sys", user("a", marker=True)),
               anthropic("sys", user("a"), assistant("b"), *[user(f"t{i}") for i in range(24)],
                         user("end", marker=True))]
        report = check_sequence(seq, "anthropic-messages")
        self.assertEqual(report["breaks"], [])
        [miss] = report["lookback_misses"]
        self.assertEqual((miss["pair"], miss["distance"]), ([1, 2], 26))

    def test_a_parallel_tool_run_counts_as_one_lookback_position(self):
        # Anthropic counts consecutive tool_use blocks, and consecutive tool_result blocks, as one position each;
        # a live replay of a 12-call step on Qwen Code read the previous entry (R68, 2026-11-13).
        calls = [{"type": "tool_use", "id": f"c{i}", "name": "read", "input": {}} for i in range(12)]
        results = [{"type": "tool_result", "tool_use_id": f"c{i}", "content": "x"} for i in range(11)]
        last = {"type": "tool_result", "tool_use_id": "c11", "content": "x", "cache_control": {"type": "ephemeral"}}
        step = [{"role": "assistant", "content": [{"type": "text", "text": "t"}, *calls]},
                {"role": "user", "content": [*results, last]}]
        seq = [anthropic("sys", user("a", marker=True)), anthropic("sys", user("a"), *step)]
        self.assertEqual(check_sequence(seq, "anthropic-messages")["lookback_misses"], [])
        # The same number of plain text blocks is 25 positions and still misses.
        texts = [{"role": "assistant", "content": [{"type": "text", "text": f"t{i}"} for i in range(24)]},
                 user("end", marker=True)]
        [miss] = check_sequence([seq[0], anthropic("sys", user("a"), *texts)], "anthropic-messages")["lookback_misses"]
        self.assertEqual(miss["distance"], 25)

    def test_sequence_flags_a_broken_prefix_between_requests(self):
        seq = [anthropic("sys 10:01", user("a")), anthropic("sys 10:02", user("a"), assistant("b"))]
        [found] = check_sequence(seq, "anthropic-messages")["breaks"]
        self.assertEqual((found["pair"], found["where"]), ([1, 2], "system[0]"))

    def test_a_break_lists_every_aligned_difference_so_a_later_one_is_not_hidden(self):
        seq = [anthropic("sys", user("[T 1] a"), assistant("b"), user("ctx v1")),
               anthropic("sys", user("[T 2] a"), assistant("b"), user("ctx v2"), assistant("c"))]
        [found] = check_sequence(seq, "anthropic-messages")["breaks"]
        self.assertEqual([d["where"] for d in found["differences"]],
                         ["messages[0].content[0] (user)", "messages[2].content[0] (user)"])

    def test_a_one_shot_helper_write_is_never_read(self):
        helper = anthropic([{"type": "text", "text": "summarize", "cache_control": {"type": "ephemeral"}}], user("log"))
        main = anthropic("sys", user("a"))
        report = check_sequence([helper, main], "anthropic-messages")
        self.assertEqual(report["unread_writes"], [{"request": 1, "marker_at": "system[0]"}])

    def test_responses_bodies_are_compared_by_input_item(self):
        def body(key, *texts):
            return {"prompt_cache_key": key, "instructions": "You are codex.", "tools": [{"name": "shell"}],
                    "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": t}]}
                              for t in texts]}
        out = blocks(body("k", "a"), "openai-responses")
        self.assertEqual([b["where"] for b in out],
                         ["prompt_cache_key", "tools[0]", "instructions", "input[0].content[0] (user)"])
        self.assertIsNone(first_break(out, blocks(body("k", "a", "b"), "openai-responses")))
        found = first_break(out, blocks(body("other", "a", "b"), "openai-responses"))
        self.assertEqual(found["where"], "prompt_cache_key")

    def test_responses_input_may_be_a_plain_string_and_items_without_content(self):
        one = {"instructions": "x", "input": [{"type": "function_call", "name": "shell", "arguments": "{}"}]}
        self.assertEqual([b["where"] for b in blocks(one, "openai-responses")],
                         ["instructions", "input[0] (function_call)"])
        self.assertEqual([b["where"] for b in blocks({"input": "hi"}, "openai-responses")], ["input"])


if __name__ == "__main__":
    unittest.main()
