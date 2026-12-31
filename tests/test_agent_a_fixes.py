"""Regression tests for Agent A verification fixes (read-only prompts, loop guard, compaction telemetry)."""
import unittest

import server


class ReadonlyInvestigationTests(unittest.TestCase):
    PROMPT = (
        "Search /home/snow/agent-bridge Python source for every function that validates or enforces "
        "privileged/root command policy. List the function names with line numbers and summarize "
        "the allowlist in a short markdown table. Do not modify any files."
    )

    def test_explicit_do_not_modify_is_readonly(self):
        self.assertTrue(server._is_readonly_investigation_prompt(self.PROMPT))
        self.assertTrue(server._is_readonly_investigation_prompt("Inspect the repo read-only."))
        self.assertFalse(server._is_readonly_investigation_prompt("Search the repo and write a report."))

    def test_readonly_search_classifies_as_review(self):
        self.assertEqual(server._classify_prompt(self.PROMPT), "review")
        self.assertEqual(server._classify_prompt("write a file"), "file_change")
        self.assertEqual(server._classify_prompt("build a website"), "website")
        self.assertEqual(server._classify_prompt("what is Tailscale?"), "review")
        self.assertEqual(server._classify_prompt("hello"), "chat")

    def test_direct_mode_still_offers_search_tool_for_readonly_prompt(self):
        names = {t["function"]["name"] for t in server._select_tools_impl(self.PROMPT, "direct")}
        self.assertIn("search_files", names)
        self.assertIn("read_file", names)


class ReadLoopGuardTests(unittest.TestCase):
    def test_read_target_signature_ignores_max_chars(self):
        a = server._read_target_signature("read_file", {"path": "/home/snow/agent-bridge/server.py", "max_chars": 10000})
        b = server._read_target_signature("read_file", {"path": "/home/snow/agent-bridge/server.py", "max_chars": 40000})
        self.assertEqual(a, b)
        self.assertNotEqual(a, server._read_target_signature("read_file", {"path": "/home/snow/agent-bridge/context_policy.py"}))
        self.assertIsNone(server._read_target_signature("calculate", {"expression": "17*23"}))


class CompactionTelemetryTests(unittest.TestCase):
    def test_compaction_telemetry_counts_only_compacted_outputs(self):
        results = [
            {"tool": "read_file", "output": "a\nb\nc"},
            {"tool": "run_command", "output": "EXIT None\n[Self-check 1/3] failed"},
            {"tool": "read_file", "output": "x\ny"},
            {"tool": "read_file", "output": "SELF_CHECK_OK\n[Verification passed] read-back matched"},
        ]
        info = server._compaction_telemetry(results)
        self.assertTrue(info["enabled"])
        self.assertEqual(info["tool_count"], 4)
        self.assertEqual(info["compacted"], 1)
        self.assertEqual(info["kept_full"], 3)

    def test_compaction_telemetry_when_disabled(self):
        old = server.TOOL_RESULT_COMPACTION_ENABLED
        try:
            server.TOOL_RESULT_COMPACTION_ENABLED = False
            info = server._compaction_telemetry([{"tool": "read_file", "output": "a\nb"}])
            self.assertFalse(info["enabled"])
            self.assertEqual(info["compacted"], 0)
            self.assertEqual(info["kept_full"], 1)
        finally:
            server.TOOL_RESULT_COMPACTION_ENABLED = old


if __name__ == "__main__":
    unittest.main()

