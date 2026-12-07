import json
import os
import sys
import unittest


sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


class TestLocalToolCallParsing(unittest.TestCase):
    def test_parses_pure_tool_call_blocks(self):
        from ouroboros.llm import LLMClient

        msg = {
            "content": """
<tool_call>
{"name": "read_file", "arguments": {"path": "README.md"}}
</tool_call>
<tool_call>
{"name": "write_file", "arguments": {"path": "notes.txt", "content": "hello"}}
</tool_call>
""",
            "tool_calls": [],
        }

        parsed = LLMClient._parse_tool_calls_from_content(
            msg,
            {"read_file", "write_file"},
        )

        self.assertEqual(len(parsed["tool_calls"]), 2)
        self.assertIsNone(parsed["content"])
        self.assertEqual(parsed["tool_calls"][0]["function"]["name"], "read_file")
        self.assertEqual(
            json.loads(parsed["tool_calls"][0]["function"]["arguments"]),
            {"path": "README.md"},
        )

    def test_rejects_mixed_prose_and_tool_calls(self):
        from ouroboros.llm import LLMClient

        msg = {
            "content": """
Sure, I will use the tool now.

<tool_call>
{"name": "read_file", "arguments": {"path": "README.md"}}
</tool_call>
""",
            "tool_calls": [],
        }

        parsed = LLMClient._parse_tool_calls_from_content(msg, {"read_file"})

        self.assertEqual(parsed, msg)

    def test_rejects_unknown_tool_names(self):
        from ouroboros.llm import LLMClient

        msg = {
            "content": """
<tool_call>
{"name": "repo_delete_everything", "arguments": {}}
</tool_call>
""",
            "tool_calls": [],
        }

        parsed = LLMClient._parse_tool_calls_from_content(msg, {"read_file"})

        self.assertEqual(parsed, msg)

    def test_rejects_non_object_arguments(self):
        from ouroboros.llm import LLMClient

        msg = {
            "content": """
<tool_call>
{"name": "read_file", "arguments": "README.md"}
</tool_call>
""",
            "tool_calls": [],
        }

        parsed = LLMClient._parse_tool_calls_from_content(msg, {"read_file"})

        self.assertEqual(parsed, msg)

    def test_parses_double_brace_qwen_format(self):
        """Qwen 3B copies Jinja2 template and outputs {{...}} instead of {...}."""
        from ouroboros.llm import LLMClient

        msg = {
            "content": '<tool_call>\n{{"name": "write_file", "arguments": {"content": "hello world", "path": "test.txt"}}}\n</tool_call>',
            "tool_calls": [],
        }

        parsed = LLMClient._parse_tool_calls_from_content(msg, {"write_file"})

        self.assertEqual(len(parsed["tool_calls"]), 1)
        self.assertIsNone(parsed["content"])
        self.assertEqual(parsed["tool_calls"][0]["function"]["name"], "write_file")
        args = json.loads(parsed["tool_calls"][0]["function"]["arguments"])
        self.assertEqual(args["content"], "hello world")
        self.assertEqual(args["path"], "test.txt")


class TestStripReasoningWrappers(unittest.TestCase):
    """Tests for LLMClient._strip_reasoning_wrappers."""

    def test_strips_think_block(self):
        from ouroboros.llm import LLMClient
        text = "<think>let me reason</think>\n<tool_call>{}</tool_call>"
        cleaned, reasoning = LLMClient._strip_reasoning_wrappers(text)
        self.assertNotIn("<think>", cleaned)
        self.assertEqual(reasoning, "let me reason")
        self.assertIn("<tool_call>", cleaned)

    def test_strips_reasoning_block(self):
        from ouroboros.llm import LLMClient
        text = "<reasoning>deep thoughts</reasoning>\n<tool_call>{}</tool_call>"
        cleaned, reasoning = LLMClient._strip_reasoning_wrappers(text)
        self.assertNotIn("<reasoning>", cleaned)
        self.assertEqual(reasoning, "deep thoughts")

    def test_no_wrapper_returns_unchanged(self):
        from ouroboros.llm import LLMClient
        text = "<tool_call>{}</tool_call>"
        cleaned, reasoning = LLMClient._strip_reasoning_wrappers(text)
        self.assertEqual(cleaned, text)
        self.assertEqual(reasoning, "")

    def test_multiple_think_blocks_concatenated(self):
        from ouroboros.llm import LLMClient
        text = "<think>first</think><think>second</think><tool_call>{}</tool_call>"
        cleaned, reasoning = LLMClient._strip_reasoning_wrappers(text)
        self.assertIn("first", reasoning)
        self.assertIn("second", reasoning)
        self.assertNotIn("<think>", cleaned)

    def test_empty_think_block(self):
        from ouroboros.llm import LLMClient
        text = "<think></think><tool_call>{}</tool_call>"
        cleaned, reasoning = LLMClient._strip_reasoning_wrappers(text)
        self.assertEqual(reasoning, "")
        self.assertIn("<tool_call>", cleaned)

    def test_case_insensitive(self):
        from ouroboros.llm import LLMClient
        text = "<THINK>reasoning</THINK><tool_call>{}</tool_call>"
        cleaned, reasoning = LLMClient._strip_reasoning_wrappers(text)
        self.assertEqual(reasoning, "reasoning")
        self.assertNotIn("<THINK>", cleaned)

    def test_think_blocks_after_the_leading_pair_are_removed_exactly(self):
        """Multiple consecutive and spaced <think> blocks before <tool_call> are all removed cleanly."""
        from ouroboros.llm import LLMClient
        text = "<think>a</think><think>b</think> <think>c</think><tool_call>{}</tool_call>"
        self.assertEqual(LLMClient._strip_reasoning_wrappers(text), ("<tool_call>{}</tool_call>", "a\n\nb\n\nc"))

    def test_prose_between_reasoning_blocks_stays_before_the_call(self):
        """The scanner keeps the text between two blocks in its place."""
        from ouroboros.llm import LLMClient
        text = "<reasoning>a</reasoning>x<reasoning>b</reasoning>\n<tool_call>{}</tool_call>"
        self.assertEqual(LLMClient._strip_reasoning_wrappers(text), ("x\n<tool_call>{}</tool_call>", "a\n\nb"))

    def test_repeated_unclosed_reasoning_openers_are_linear(self):
        import time
        from ouroboros.llm import LLMClient

        for opener in ("<think>", "<reasoning>"):
            text = opener * 25_000
            start = time.process_time()
            cleaned, reasoning = LLMClient._strip_reasoning_wrappers(text)
            elapsed = time.process_time() - start
            self.assertEqual(cleaned, text)
            self.assertEqual(reasoning, "")
            self.assertLess(elapsed, 2.0)

    def test_trailing_unclosed_openers_after_closed_block_are_linear(self):
        import time
        from ouroboros.llm import LLMClient

        tail = "<think>" * 25_000
        text = f"<think>ok</think>{tail}"
        start = time.process_time()
        cleaned, reasoning = LLMClient._strip_reasoning_wrappers(text)
        elapsed = time.process_time() - start
        self.assertEqual(cleaned, tail)
        self.assertEqual(reasoning, "ok")
        self.assertLess(elapsed, 2.0)

    def test_unicode_expanding_lowercase_before_closed_block_stays_linear(self):
        """'İ' lowercases to two code points, so offsets read from a lowercased copy would cut the wrong text;
        scanning directly on the original string stays linear and exact."""
        import time
        from ouroboros.llm import LLMClient

        block = "İ" * 20_000
        tail = "<reasoning>" * 25_000
        text = "<think>" + block + "</think><reasoning>" + block + "</reasoning>" + tail
        start = time.process_time()
        cleaned, reasoning = LLMClient._strip_reasoning_wrappers(text)
        elapsed = time.process_time() - start
        self.assertEqual(cleaned, tail)
        self.assertEqual(reasoning, block + "\n\n" + block)
        self.assertLess(elapsed, 2.0)

    def test_reasoning_tags_keep_unicode_case_folding_before_a_call(self):
        """The linear scanner (#4846) matches reasoning tags Unicode case-insensitively:
        '\\u017f' (long s) folds to 's', so <rea\\u017foning> still wraps reasoning before a tool call."""
        from ouroboros.llm import LLMClient

        call = '<tool_call>\n{"name": "get_time", "arguments": {}}\n</tool_call>'
        text = "<rea\u017foning>plan</rea\u017foning>\n" + call
        cleaned, reasoning = LLMClient._strip_reasoning_wrappers(text)
        self.assertEqual(cleaned, call)
        self.assertEqual(reasoning, "plan")
        parsed = LLMClient._parse_tool_calls_from_content({"content": text, "tool_calls": []}, {"get_time"})
        self.assertEqual(parsed["content"], "plan")
        self.assertEqual(len(parsed["tool_calls"]), 1)
        self.assertEqual(parsed["tool_calls"][0]["function"]["name"], "get_time")


class TestParseToolCallsWithThink(unittest.TestCase):
    """Tests for _parse_tool_calls_from_content with Qwen3 think blocks."""

    def test_parses_think_plus_tool_call(self):
        """Qwen3 canonical output: <think>...</think><tool_call>...</tool_call>."""
        from ouroboros.llm import LLMClient

        msg = {
            "content": (
                "<think>I need to read the file first.</think>\n"
                '<tool_call>\n{"name": "read_file", "arguments": {"path": "README.md"}}\n</tool_call>'
            ),
            "tool_calls": [],
        }
        parsed = LLMClient._parse_tool_calls_from_content(msg, {"read_file"})

        self.assertEqual(len(parsed["tool_calls"]), 1)
        self.assertEqual(parsed["tool_calls"][0]["function"]["name"], "read_file")
        # reasoning preserved in content
        self.assertEqual(parsed["content"], "I need to read the file first.")

    def test_reasoning_preserved_in_content(self):
        """content should be the think-text, not None."""
        from ouroboros.llm import LLMClient

        reasoning_text = "Let me check the path."
        msg = {
            "content": (
                f"<think>{reasoning_text}</think>"
                '<tool_call>\n{"name": "read_file", "arguments": {"path": "f.py"}}\n</tool_call>'
            ),
            "tool_calls": [],
        }
        parsed = LLMClient._parse_tool_calls_from_content(msg, {"read_file"})

        self.assertIsNotNone(parsed.get("content"))
        self.assertEqual(parsed["content"], reasoning_text)

    def test_empty_think_block_content_is_none(self):
        """Empty <think> block → content=None (falsy, same as before)."""
        from ouroboros.llm import LLMClient

        msg = {
            "content": (
                "<think></think>"
                '<tool_call>\n{"name": "read_file", "arguments": {"path": "f.py"}}\n</tool_call>'
            ),
            "tool_calls": [],
        }
        parsed = LLMClient._parse_tool_calls_from_content(msg, {"read_file"})

        self.assertEqual(len(parsed["tool_calls"]), 1)
        self.assertIsNone(parsed["content"])  # empty reasoning → None

    def test_mixed_prose_without_think_still_rejected(self):
        """Safety guard: prose without a think wrapper is NOT stripped → rejected."""
        from ouroboros.llm import LLMClient

        msg = {
            "content": (
                "Sure, I'll do that now.\n"
                '<tool_call>\n{"name": "read_file", "arguments": {"path": "f.py"}}\n</tool_call>'
            ),
            "tool_calls": [],
        }
        parsed = LLMClient._parse_tool_calls_from_content(msg, {"read_file"})

        # Must remain unchanged — safety guard in effect
        self.assertEqual(parsed, msg)

    def test_unknown_tool_inside_think_wrapper_rejected(self):
        """Unknown tool name inside a think-wrapped response is still rejected."""
        from ouroboros.llm import LLMClient

        msg = {
            "content": (
                "<think>I should delete everything.</think>\n"
                '<tool_call>\n{"name": "nuke_all", "arguments": {}}\n</tool_call>'
            ),
            "tool_calls": [],
        }
        parsed = LLMClient._parse_tool_calls_from_content(msg, {"read_file"})

        self.assertEqual(parsed, msg)

    def test_malformed_json_inside_think_wrapper_rejected(self):
        """Malformed JSON inside a think-wrapped tool_call is rejected."""
        from ouroboros.llm import LLMClient

        msg = {
            "content": (
                "<think>plan</think>\n"
                "<tool_call>\nnot valid json\n</tool_call>"
            ),
            "tool_calls": [],
        }
        parsed = LLMClient._parse_tool_calls_from_content(msg, {"read_file"})

        self.assertEqual(parsed, msg)

    def test_plain_tool_call_no_think_content_is_none(self):
        """Without think wrapper, content=None (original behaviour unchanged)."""
        from ouroboros.llm import LLMClient

        msg = {
            "content": '<tool_call>\n{"name": "read_file", "arguments": {"path": "f.py"}}\n</tool_call>',
            "tool_calls": [],
        }
        parsed = LLMClient._parse_tool_calls_from_content(msg, {"read_file"})

        self.assertEqual(len(parsed["tool_calls"]), 1)
        self.assertIsNone(parsed["content"])

    def test_literal_think_inside_tool_argument_not_stripped(self):
        """<think> and <reasoning> text that appears inside a JSON argument value MUST
        NOT be stripped — they are valid argument content, not model reasoning tags.
        This is a regression guard against the regex running over tool-call payloads.
        """
        from ouroboros.llm import LLMClient
        import json as _json

        # The argument value itself contains literal <think>...</think> text.
        arg_value = "<think>literal tag in arg</think>"
        msg = {
            "content": (
                f'<tool_call>\n{{"name": "write_file", "arguments": {{"content": "{arg_value}", "path": "out.txt"}}}}\n</tool_call>'
            ),
            "tool_calls": [],
        }
        parsed = LLMClient._parse_tool_calls_from_content(msg, {"write_file"})

        self.assertEqual(len(parsed["tool_calls"]), 1, "Tool call should be parsed")
        args = _json.loads(parsed["tool_calls"][0]["function"]["arguments"])
        self.assertEqual(
            args["content"],
            arg_value,
            "Literal <think> tag inside JSON argument must NOT be stripped",
        )

    def test_think_wrapper_then_literal_think_in_argument(self):
        """Reasoning wrapper before tool_call is stripped; literal <think> inside JSON arg is preserved."""
        from ouroboros.llm import LLMClient
        import json as _json

        arg_value = "<think>doc example</think>"
        msg = {
            "content": (
                "<think>model reasoning goes here</think>\n"
                f'<tool_call>\n{{"name": "write_file", "arguments": {{"content": "{arg_value}"}}}}\n</tool_call>'
            ),
            "tool_calls": [],
        }
        parsed = LLMClient._parse_tool_calls_from_content(msg, {"write_file"})

        self.assertEqual(len(parsed["tool_calls"]), 1)
        # Reasoning from the wrapper block is in content
        self.assertEqual(parsed["content"], "model reasoning goes here")
        # Argument value is untouched
        args = _json.loads(parsed["tool_calls"][0]["function"]["arguments"])
        self.assertEqual(args["content"], arg_value)
