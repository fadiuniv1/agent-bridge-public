import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import server


class ContextRecoveryTests(unittest.TestCase):
    def test_efficient_9b_models_get_larger_context(self):
        nine_b = server._effective_num_ctx("hf.co/mradermacher/Huihui-Qwen3.5-9B-abliterated-GGUF:Q3_K_S")
        qwythos = server._effective_num_ctx("qwythos9b-abliterated:q4k")
        gemma = server._effective_num_ctx("gemma4:e4b")
        self.assertGreater(nine_b, 3072)
        self.assertLessEqual(nine_b, 8192)
        self.assertGreater(qwythos, 3072)
        self.assertLessEqual(gemma, 3072)

    def test_context_overflow_error_detection(self):
        self.assertTrue(server._is_context_overflow_error(
            '{"error":"request (3107 tokens) exceeds the available context size (3072 tokens)"}'
        ))
        self.assertTrue(server._is_context_overflow_error("maximum context length exceeded"))
        self.assertFalse(server._is_context_overflow_error("No user query found in messages"))

    def test_infra_failure_detection(self):
        self.assertTrue(server._is_infra_failure_text(
            'Ollama error: Ollama returned status 400: {"error":"request (3107 tokens) exceeds the available context size (3072 tokens)"}'
        ))
        self.assertTrue(server._is_infra_failure_text(
            'Ollama returned status 500: {"error":"While executing CallExpression ..."}'
        ))
        self.assertFalse(server._is_infra_failure_text(
            "Live response for https://jawlany.com/ returned HTTP 200 with missing CSP header."
        ))

    def test_evidence_summary_stays_inside_budget(self):
        system_prompt = "You are a security analyst. " + ("Follow the evidence rules. " * 120)
        tool_results = [
            {"tool": "web_search", "output": "RESULT ROW " * 900},
            {"tool": "fetch_url", "output": "HTTP HEADER " * 900},
        ]
        messages = server._build_evidence_summary_messages(
            "qwen3.5:4b", system_prompt, "scan https://example.com for headers", tool_results
        )
        self.assertEqual([m["role"] for m in messages], ["system", "user"])
        self.assertNotIn("tool_calls", messages[-1])
        tokens = server._estimate_messages_tokens(messages, [])
        self.assertLess(tokens, server._effective_num_ctx("qwen3.5:4b"))
        self.assertIn("web_search", messages[-1]["content"])
        self.assertIn("Do not call tools", messages[-1]["content"])

    def test_fit_ollama_messages_bounds_huge_tool_loop(self):
        huge = [
            {"role": "system", "content": "You are an agent. " * 80},
            {"role": "user", "content": "first question"},
        ]
        for _ in range(12):
            huge.append({"role": "assistant", "content": "", "tool_calls": [
                {"function": {"name": "web_search", "arguments": {"query": "x"}}}
            ]})
            huge.append({"role": "tool", "tool_name": "web_search", "content": "EVIDENCE " * 900})
        huge.append({"role": "user", "content": "final question?"})
        tools = server.TOOLS[:4]
        fitted = server._fit_ollama_messages(huge, "qwen3.5:4b", tools)
        limit = int(server._effective_num_ctx("qwen3.5:4b") * 0.82)
        self.assertLessEqual(server._estimate_messages_tokens(fitted, tools), limit)
        self.assertEqual(fitted[0]["role"], "system")
        self.assertEqual(fitted[-1]["role"], "user")
        self.assertEqual(fitted[-1]["content"], "final question?")

    def test_summary_evidence_prefers_headers_over_blocked_noise(self):
        results = [
            {"tool": "fetch_url", "output": "HTTP 200 | URL: https://example.com/\nserver: nginx\ncontent-security-policy: default-src 'self'"},
            {"tool": "run_command", "output": '{"error": "Blocked: external security scans are read-only. Do not create files."}'},
            {"tool": "run_command", "output": "EXIT 1\nSTDOUT:\n\nSTDERR:\n"},
            {"tool": "run_command", "output": "EXIT 0\nSTDOUT:\n" + ("<html>" + "x" * 500) + "</html>\nSTDERR:\n"},
        ] * 3
        chosen = server._select_summary_evidence(results, max_items=6)
        tools = [item["tool"] for item in chosen]
        self.assertIn("fetch_url", tools)
        self.assertTrue(all("Blocked" not in item["output"] for item in chosen))
        self.assertTrue(all("EXIT 1" not in item["output"] for item in chosen))
        self.assertLessEqual(len(chosen), 6)
        self.assertTrue(server._is_uninformative_tool_output(results[1]["output"]))
        self.assertFalse(server._is_uninformative_tool_output(results[0]["output"]))

    def test_session_history_skips_infra_failures_and_duplicates(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            with mock.patch.object(server, "DB_FILE", str(Path(tmp) / "test.db")):
                server.init_db()
                conn = sqlite3.connect(server.DB_FILE)
                rows = [
                    ("s1", "r1", "scan https://jawlany.com for headers", "", "real answer old", 1),
                    ("s1", "r2", "scan https://jawlany.com for headers", "", "No PC changes were made. real answer new", 0),
                    ("s1", "r3", "scan https://jawlany.com for headers", "",
                     'Ollama error: Ollama returned status 400: request (3107 tokens) exceeds the available context size', 0),
                    ("s1", "r4", "scan https://jawlany.com for headers", "",
                     'Ollama returned status 500: While executing CallExpression', 0),
                    ("s1", "r5", "another task", "", "done", 1),
                ]
                for sid, rid, intent, tools, answer, ok in rows:
                    conn.execute(
                        "INSERT INTO session_turns(session_id,request_id,user_intent,tool_summary,answer,succeeded,created_at) "
                        "VALUES(?,?,?,?,?,?,datetime('now'))",
                        (sid, rid, intent, tools, answer, ok),
                    )
                conn.commit()
                conn.close()
                history = server.get_session_history("s1")
        user_msgs = [m["content"] for m in history if m["role"] == "user"]
        assistant_msgs = [m["content"] for m in history if m["role"] == "assistant"]
        # Duplicate intent collapsed to the newest non-failure turn; infra failures dropped.
        self.assertEqual(len([u for u in user_msgs if u.startswith("scan https://jawlany.com")]), 1)
        self.assertEqual(len(user_msgs), 2)
        self.assertFalse(any("Ollama" in a for a in assistant_msgs))
        self.assertIn("real answer new", assistant_msgs[-1] if user_msgs[-1].startswith("scan") else assistant_msgs[0])


if __name__ == "__main__":
    unittest.main()
