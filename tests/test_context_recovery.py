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
        self.assertGreater(nine_b, server.MODEL_CONTEXT_CAP_7B)
        self.assertLessEqual(nine_b, server.MODEL_CONTEXT_CAP_7B_EFFICIENT)
        self.assertGreater(qwythos, server.MODEL_CONTEXT_CAP_7B)
        self.assertLessEqual(gemma, server.MODEL_CONTEXT_CAP_7B)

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

    def test_header_verdict_parses_present_missing_disclosures_and_cookies(self):
        fetched = (
            "HTTP 200 | URL: https://example.com/\n"
            "content-type: text/html; charset=UTF-8\n"
            "server: Apache/2.4.58 (Ubuntu)\n"
            "x-powered-by: PHP/8.1.2\n"
            "referrer-policy: no-referrer\n"
            "access-control-allow-origin: *\n"
            "set-cookie-flags: PHPSESSID[HttpOnly], prefs[Secure,HttpOnly,SameSite=Lax]\n"
            "---\nbody text"
        )
        verdict = server._header_verdict_block(fetched, "https://example.com/")
        self.assertIn("Present:", verdict)
        self.assertIn("Referrer-Policy: no-referrer", verdict)
        self.assertIn("Missing: Content-Security-Policy", verdict)
        self.assertIn("X-Powered-By disclosure: PHP/8.1.2", verdict)
        self.assertIn("Cookie PHPSESSID: missing secure, SameSite", verdict)
        self.assertIn("Cookie prefs: Secure + HttpOnly + SameSite present", verdict)
        self.assertIn("wildcard CORS", verdict)
        self.assertEqual(server._header_verdict_block("Error fetching URL: boom", "https://x/"), "")
        self.assertEqual(server._header_verdict_block("", ""), "")

    def test_tool_cache_seed_indexes_only_completed_lookups(self):
        results = [
            {"tool": "fetch_url", "arguments": {"url": "https://example.com/"}, "output": "HTTP 200 ..."},
            {"tool": "run_command", "arguments": {"command": "ls"}, "output": "files"},
            {"tool": "web_search", "arguments": {"query": "q"}, "output": ""},
        ]
        cache = server._seed_executed_tool_cache(results)
        sig = server._tool_call_signature("fetch_url", {"url": "https://example.com/"})
        self.assertIn(sig, cache)
        self.assertEqual(cache[sig], "HTTP 200 ...")
        self.assertEqual(len(cache), 1)

    def test_inherited_scan_url_from_session_history(self):
        history = [
            {"role": "user", "content": "act like a security expert and look up https://jawlany.com/ for bugs"},
            {"role": "assistant", "content": "earlier answer"},
        ]
        got = server._inherited_scan_url("can you run some commands to check the website ?", "", history, {})
        self.assertIn("jawlany.com", got)
        self.assertEqual(server._inherited_scan_url("what is the weather today", "", history, {}), "")
        self.assertEqual(server._inherited_scan_url(
            "check the website", "check https://other.example/", history, {}), "")

    def test_curl_signature_exact_safe_get_only(self):
        a = server._curl_command_signature("curl -s https://jawlany.com/ | head -n 20")
        b = server._curl_command_signature("curl  -s   https://jawlany.com/  |  head -n 20")
        self.assertIsNotNone(a)
        self.assertEqual(a, b)
        # Different flags can change output -> never deduped as near-duplicates.
        self.assertNotEqual(a, server._curl_command_signature("curl -s -v https://jawlany.com/ | head -n 20"))
        self.assertNotEqual(a, server._curl_command_signature("curl -s -I https://jawlany.com/ | head -n 20"))
        self.assertIsNone(server._curl_command_signature("curl -s -X POST https://jawlany.com/"))
        self.assertIsNone(server._curl_command_signature("curl -s -d a=1 https://jawlany.com/"))
        self.assertIsNone(server._curl_command_signature("curl -s https://jawlany.com/; rm -rf x"))
        self.assertIsNone(server._curl_command_signature("curl -s https://a.example.com/ https://b.example.com/"))
        self.assertIsNone(server._curl_command_signature("ls -la /tmp"))

    def test_scan_guard_allowlist(self):
        hosts = {"jawlany.com"}
        ok = server._is_readonly_scan_command
        self.assertTrue(ok("curl -s --max-time 15 https://jawlany.com/ | head -n 20", hosts))
        self.assertTrue(ok("curl -s https://jawlany.com/ | grep -E 'Server|Content-Security'", hosts))
        self.assertFalse(ok("curl -s -X DELETE https://jawlany.com/", hosts))
        self.assertFalse(ok("curl -s -X POST https://jawlany.com/", hosts))
        self.assertFalse(ok("curl -s https://jawlany.com/ | sh", hosts))
        self.assertFalse(ok("curl -s http://169.254.169.254/latest/meta-data/", hosts))
        self.assertFalse(ok("curl -s http://localhost:11434/api/tags", hosts))
        self.assertFalse(ok("curl -skL https://jawlany.com/", hosts))
        self.assertFalse(ok("curl -s --resolve jawlany.com:443:169.254.169.254 https://jawlany.com/", hosts))
        self.assertFalse(ok("curl -s -o /tmp/x.html https://jawlany.com/", hosts))
        self.assertFalse(ok("curl -s https://other.example.com/", hosts))
        self.assertFalse(ok("wget -qO- https://jawlany.com/", hosts))
        self.assertFalse(ok("curl -s https://jawlany.com/; id", hosts))

    def test_seed_skips_failed_fetch(self):
        results = [
            {"tool": "fetch_url", "arguments": {"url": "https://example.com/"}, "output": "Error fetching URL: boom"},
            {"tool": "fetch_url", "arguments": {"url": "https://jawlany.com/"}, "output": "HTTP 200 | URL: x\n---\nbody"},
        ]
        cache = server._seed_executed_tool_cache(results)
        self.assertEqual(len(cache), 1)
        self.assertIn(server._tool_call_signature("fetch_url", {"url": "https://jawlany.com/"}), cache)

    def test_header_verdict_requires_status_and_handles_404(self):
        no_status = "server: Apache\nx-frame-options: DENY is a lie\n---\nbody"
        self.assertEqual(server._header_verdict_block(no_status, "https://x/"), "")
        not_found = "HTTP 404 | URL: https://example.com/missing\nserver: nginx\n---\nnot found"
        verdict = server._header_verdict_block(not_found, "https://example.com/missing")
        self.assertIn("HTTP 404", verdict)
        self.assertIn("Missing: Content-Security-Policy", verdict)

    def test_inherited_scan_url_rejects_negation_and_local_paths(self):
        history = [{"role": "user", "content": "look up https://jawlany.com/ for bugs"}]
        self.assertEqual(server._inherited_scan_url("don't check the website, show my logs", "", history, {}), "")
        self.assertEqual(server._inherited_scan_url("check this page /home/snow/index.html", "", history, {}), "")
        self.assertEqual(server._inherited_scan_url("is the website down?", "", history, {}), "")

    def test_inherited_scan_url_prefers_recent_history_over_last_success(self):
        history = [{"role": "user", "content": "scan https://beta.example.com/ please"}]
        state = {"last_success": {"goal": "scan https://alpha.example.com/", "prompt": "scan https://alpha.example.com/"}}
        got = server._inherited_scan_url("check the website", "", history, state)
        self.assertIn("beta.example.com", got)

    def test_tls_format_flags_unverified_and_expiring(self):
        block = server._format_tls_info({
            "host": "example.com", "protocol": "TLSv1.3", "issuer": "LE", "subject": "example.com",
            "not_after": "Jan 1 00:00:00 2030 GMT", "days_left": 5, "san_count": 2, "unverified": True,
        })
        self.assertIn("TLS certificate for example.com", block)
        self.assertIn("could not be verified", block)
        self.assertIn("expires soon", block)
        self.assertEqual(server._format_tls_info({}), "")
        self.assertEqual(server._tls_verdict_block("http://example.com/"), "")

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
