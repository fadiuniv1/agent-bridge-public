import unittest

import context_policy


class ContextPolicyTests(unittest.TestCase):
    def test_compaction_protects_self_check_and_verification(self):
        messages = [
            {"role": "tool", "tool_name": "read_file", "content": "line1\nline2\nline3"},
            {"role": "tool", "tool_name": "run_command",
             "content": "EXIT None\nSTDERR: denied\n\n[Self-check 1/3] do not repeat"},
            {"role": "tool", "tool_name": "write_file", "content": "ok"},
            {"role": "tool", "tool_name": "read_file",
             "content": "SELF_CHECK_OK\n\n[Verification passed] read-back matched"},
        ]
        out, count = context_policy.compact_tool_history(messages, keep_recent=2)
        self.assertEqual(count, 1)
        self.assertIn("[tool output compacted]", out[0]["content"])
        self.assertIn("[Self-check 1/3]", out[1]["content"])
        self.assertIn("[Verification passed]", out[3]["content"])

    def test_digest_chunk_size_scales_with_context(self):
        self.assertEqual(context_policy.digest_chunk_size(12288), 12000)
        self.assertEqual(context_policy.digest_chunk_size(4096), 7372)
        self.assertEqual(context_policy.digest_chunk_size(2048), 5000)

    def test_carry_forward_is_bounded_and_newest_first(self):
        notes = ["- Section 1: A", "- Section 2: B", "- Section 3: C"]
        carried = context_policy.carry_forward(notes, max_chars=120)
        self.assertIn("Section 3", carried)
        self.assertLessEqual(len(carried), 120)
        self.assertEqual(context_policy.carry_forward([]), "")


if __name__ == "__main__":
    unittest.main()
