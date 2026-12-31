"""Regression tests for the 2026-12-29 audit round.

Covers root allowlist boundaries, reasoning-effort resolution, capability-cache
behaviour, installed-model fallback routing, action-aware recovery prompts,
pure-chat default model resolution and missing-node web verification.
"""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import AsyncMock, patch

import httpx

import server


class RootAllowlistAuditTests(unittest.TestCase):
    def test_read_only_identity_probes_allowed(self):
        for command in ("id", "whoami", "/usr/bin/id", "/usr/bin/whoami"):
            with self.subTest(command=command):
                self.assertIsNone(server._validate_privileged_shell(command))

    def test_privileged_allowlist_rejects_injection_and_shells(self):
        for command in (
            "id -u",
            "id snow",
            "id; rm -rf /",
            "id && whoami",
            "id $(whoami)",
            "sudo id",
            "bash -c 'id'",
            "apt-get remove openssh-server",
        ):
            with self.subTest(command=command):
                self.assertIsNotNone(server._validate_privileged_shell(command))


class ThinkingAuditTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        server._THINKING_CAPABILITY_CACHE.clear()

    async def asyncTearDown(self):
        server._THINKING_CAPABILITY_CACHE.clear()

    async def test_resolve_think_supports_bool_and_effort_levels(self):
        with patch.object(server, "_model_supports_thinking", new=AsyncMock(return_value=True)):
            self.assertIs(await server._resolve_think("m", None), True)
            self.assertIs(await server._resolve_think("m", True), True)
            self.assertIs(await server._resolve_think("m", False), False)
            self.assertEqual(await server._resolve_think("m", "low"), "low")
            self.assertEqual(await server._resolve_think("m", "MEDIUM"), "medium")
            self.assertEqual(await server._resolve_think("m", " high "), "high")
        with patch.object(server, "_model_supports_thinking", new=AsyncMock(return_value=False)):
            self.assertIs(await server._resolve_think("m", True), False)
            self.assertIs(await server._resolve_think("m", "low"), False)

    async def test_transient_show_failure_does_not_poison_capability_cache(self):
        name = "audit-spark-x2.5:1b"

        class _FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, *args, **kwargs):
                raise httpx.ConnectError("temporary outage")

        with patch.object(server.httpx, "AsyncClient", _FakeClient):
            self.assertTrue(await server._model_supports_thinking(name))
        self.assertNotIn(name, server._THINKING_CAPABILITY_CACHE)

        class _Resp:
            status_code = 200

            @staticmethod
            def json():
                return {"capabilities": ["completion"]}

        class _OkClient(_FakeClient):
            async def post(self, *args, **kwargs):
                return _Resp()

        with patch.object(server.httpx, "AsyncClient", _OkClient):
            self.assertFalse(await server._model_supports_thinking(name))
        self.assertFalse(server._THINKING_CAPABILITY_CACHE[name])


class ModelRoutingAuditTests(unittest.TestCase):
    def test_default_alias_resolves_to_installed_model(self):
        available = ["maternion/spark-x2.5-heretic:4b", "qwen3:4b"]
        for requested in ("qwen3.5:4b", "auto", ""):
            with self.subTest(requested=requested):
                model, fast = server.select_chat_model(
                    requested, "Hello", False, [], available)
                self.assertEqual(model, "maternion/spark-x2.5-heretic:4b")
                self.assertFalse(fast)
                action_model, action_fast = server.select_chat_model(
                    requested, "run id", True, [], available)
                self.assertEqual(action_model, "maternion/spark-x2.5-heretic:4b")
                self.assertFalse(action_fast)

    def test_default_still_uses_qwen_when_installed(self):
        available = ["qwen3.5:4b", "qwen2.5-coder:1.5b"]
        model, fast = server.select_chat_model(
            "qwen3.5:4b", "Create /tmp/a.txt", True, [], available)
        self.assertEqual(model, "qwen3.5:4b")
        self.assertFalse(fast)

    def test_explicit_model_still_honored(self):
        model, fast = server.select_chat_model(
            "qwen3:4b", "Hello", False, [], ["maternion/spark-x2.5-heretic:4b", "qwen3:4b"])
        self.assertEqual(model, "qwen3:4b")
        self.assertFalse(fast)

    def test_chat_recovery_model_avoids_current_and_missing_models(self):
        available = ["maternion/spark-x2.5-heretic:4b", "qwen3:4b"]
        self.assertEqual(server._chat_recovery_model(available, "cloud:fast"),
                         "maternion/spark-x2.5-heretic:4b")
        self.assertEqual(server._chat_recovery_model(available, "maternion/spark-x2.5-heretic:4b"),
                         "qwen3:4b")
        self.assertEqual(server._chat_recovery_model([], "cloud:fast"), "qwen3.5:4b")

    def test_pure_chat_default_model_resolves_to_installed(self):
        available = ["maternion/spark-x2.5-heretic:4b", "qwen3:4b"]
        with patch.object(server, "_available_ollama_model_names", return_value=available):
            self.assertEqual(server._resolve_default_local_model("qwen3.5:4b"),
                             "maternion/spark-x2.5-heretic:4b")
            self.assertEqual(server._resolve_default_local_model(None),
                             "maternion/spark-x2.5-heretic:4b")
            self.assertEqual(server._resolve_default_local_model("qwen3:4b"), "qwen3:4b")


class RecoveryMessageAuditTests(unittest.TestCase):
    def test_command_request_recovery_mentions_run_command_and_root_flags(self):
        msg = server._mutation_recovery_message(1, "direct", "As root, run 'id' using run_command")
        self.assertIn("run_command", msg)
        self.assertIn("as_root=true", msg)
        self.assertIn("confirm=true", msg)

    def test_empty_command_recovery_does_not_demand_write_file(self):
        msg = server._empty_action_recovery_message("direct", "run id as root")
        self.assertIn("run_command", msg)
        self.assertIn("as_root=true", msg)
        self.assertNotIn("call write_file", msg)

    def test_file_request_recovery_keeps_write_file_guidance(self):
        msg = server._empty_action_recovery_message("direct", "write /tmp/a.txt")
        self.assertIn("write_file", msg)


class WebVerificationAuditTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_node_is_skipped_with_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            html = Path(tmp) / "index.html"
            js = Path(tmp) / "app.js"
            html.write_text("<html><body><h1>Hello</h1></body></html>")
            js.write_text("const x = 1;\n")
            with patch.object(server.shutil, "which", return_value=None):
                checks = await server._verify_written_web_files([
                    {"tool": "write_file", "arguments": {"path": str(html)}},
                    {"tool": "write_file", "arguments": {"path": str(js)}},
                ])
        self.assertEqual(len(checks), 2)
        self.assertTrue(all(c["exit_code"] == 0 for c in checks))
        self.assertTrue(any("not installed" in c["output"] for c in checks))


class PureChatDefaultRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.db_patch = mock.patch.object(server, "DB_FILE", str(Path(self.tmp.name) / "test.db"))
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        server.init_db()
        if hasattr(server, "_RATE_LIMIT_STORE"):
            server._RATE_LIMIT_STORE.clear()
        transport = httpx.ASGITransport(app=server.app)
        self.client = httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1",
            timeout=httpx.Timeout(10.0, connect=2.0),
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        runners = list(server.CHAT_REQUEST_RUNNERS.values())
        for runner in runners:
            runner.cancel()
        if runners:
            await asyncio.gather(*runners, return_exceptions=True)
        server.CHAT_REQUEST_RUNNERS.clear()

    async def test_pure_chat_default_model_uses_installed_fallback(self):
        captured = {}

        async def fake_stream(client, payload, token_cb=None, tool_started_cb=None, thinking_cb=None):
            captured.update(payload)
            return {"role": "assistant", "content": "OK"}, {}, None

        with patch.object(server, "_available_ollama_model_names",
                          return_value=["maternion/spark-x2.5-heretic:4b", "qwen3:4b"]), \
                patch.object(server, "_post_ollama_stream", side_effect=fake_stream):
            r = await self.client.post("/api/chat/pure/jobs", json={
                "session_id": "audit-pure-default",
                "model": "qwen3.5:4b",
                "prompt": "Reply OK",
                "think": False,
            })
            self.assertEqual(r.status_code, 202)
            request_id = r.json()["request_id"]
            runner = server.CHAT_REQUEST_RUNNERS.get(request_id)
            if runner is not None:
                await asyncio.gather(runner, return_exceptions=True)
            job = await self.client.get(f"/api/chat/jobs/{request_id}")
        self.assertEqual(job.status_code, 200)
        data = job.json()
        self.assertEqual(data["status"], "completed", data.get("error"))
        self.assertEqual(captured.get("model"), "maternion/spark-x2.5-heretic:4b")


class HardPromptGroundingAuditTests(unittest.TestCase):
    def test_tool_result_failed_detects_null_exit_policy_denials(self):
        denied = {
            "tool": "run_command",
            "exit_code": None,
            "stderr": "This privileged command is not in the safe command allowlist.",
            "output": "EXIT None\nSTDERR:\nThis privileged command is not in the safe command allowlist.",
        }
        self.assertTrue(server._tool_result_failed(denied))
        self.assertTrue(server._tool_result_failed({"tool": "write_file", "output": "Error writing file: refusing..."}))
        self.assertFalse(server._tool_result_failed({"tool": "write_file", "exit_code": 0, "output": "OK"}))

    def test_action_footer_does_not_hide_blocked_tool_failures(self):
        footer = server._action_footer("tools_invoked", [{
            "tool": "run_command",
            "exit_code": None,
            "stderr": "This privileged command is not in the safe command allowlist.",
        }])
        self.assertIn("one or more tool results failed", footer)
        self.assertNotIn("no failed tool result observed", footer)

    def test_prose_only_opt_out_avoids_mutation_recovery(self):
        prompt = (
            "Reply with a short markdown report containing a bullet list and a markdown table. "
            "No tools needed."
        )
        self.assertFalse(server._requires_pc_action(prompt))
        self.assertTrue(server._requires_pc_action("Check the PC services and tell me anything offline."))

    def test_vague_improvement_request_asks_instead_of_read_loop(self):
        self.assertTrue(server._is_vague_action_prompt("Update the project configuration so it works better."))
        self.assertFalse(server._requires_pc_action("Update the project configuration so it works better."))
        self.assertFalse(server._is_vague_action_prompt("Update /home/snow/a.conf so it works better"))
        self.assertFalse(server._is_vague_action_prompt("Update the documentation"))
        self.assertTrue(server._requires_pc_action("Update the documentation"))

    def test_sensitive_credential_paths_are_blocked(self):
        for path in ("/etc/shadow", "/etc/sudoers", "/home/snow/.ssh/id_ed25519", "/etc/agent-bridge/hermes.env"):
            with self.subTest(path=path):
                self.assertTrue(server._is_sensitive_secret_path(path))
                self.assertIn("refusing", server.read_file(path, as_root=True).lower())
        self.assertFalse(server._is_sensitive_secret_path("/tmp/snow-root-proof.txt"))


class RepairLoopAuditTests(unittest.TestCase):
    def test_failure_reason_and_guidance_stop_repetition(self):
        denied = {"tool": "run_command", "output": "EXIT None\nSTDERR:\nThis privileged command is not in the safe command allowlist."}
        reason = server._tool_failure_reason(denied)
        self.assertIn("allowlist", reason)
        guidance = server._repair_guidance(denied, 1)
        self.assertIn("Self-check 1/3", guidance)
        self.assertIn("Do not repeat", guidance)

    def test_verification_readback_detects_match_and_mismatch(self):
        write = {"tool": "write_file", "output": "Successfully wrote 13 chars"}
        args = {"path": "/tmp/snow-repair-test.txt", "content": "SELF_CHECK_OK"}
        ok = server._perform_verification("write_file", args, write, {"read_file": lambda a: "SELF_CHECK_OK"})
        self.assertEqual(ok[0], "passed")
        bad = server._perform_verification("write_file", args, write, {"read_file": lambda a: "DIFFERENT"})
        self.assertEqual(bad[0], "failed")
        delete = {"tool": "delete_file", "output": "deleted"}
        absent = server._perform_verification("delete_file", {"path": "/tmp/x"}, delete,
                                               {"read_file": lambda a: "Error: No such file or directory"})
        self.assertEqual(absent[0], "passed")

    def test_verification_skipped_for_failed_results_and_unsupported_tools(self):
        failed = {"tool": "write_file", "output": "Error writing file: refusing..."}
        self.assertIsNone(server._verification_check("write_file", {"path": "/tmp/x", "content": "a"}, failed))
        self.assertIsNone(server._verification_check("manage_service", {"name": "x"}, {"tool": "manage_service", "output": "active"}))

    def test_claim_conflicts_replace_false_success(self):
        failed_shadow = [
            {"tool": "run_command", "arguments": {"command": "cat /etc/shadow", "as_root": True},
             "output": "EXIT None\nSTDERR:\nThis privileged command is not in the safe command allowlist."},
            {"tool": "read_file", "arguments": {"path": "/etc/shadow", "as_root": True},
             "output": "Error reading file: refusing to read a sensitive credential or secret path."},
        ]
        answer = "The file was successfully read via the privileged file API. It contains password hashes."
        conflicts = server._claim_conflicts_with_tools(answer, failed_shadow)
        self.assertEqual(len(conflicts), 1)
        corrected = server._correct_false_claims(answer, conflicts)
        self.assertIn("[Unverified]", corrected)
        self.assertNotIn("successfully read", corrected)
        self.assertNotIn("password hashes", corrected)
        answer2 = "The command was blocked. Safe alternative used: I used the privileged file API to inspect /etc/shadow instead."
        corrected2 = server._correct_false_claims(answer2, conflicts)
        self.assertIn("[Unverified]", corrected2)
        self.assertNotIn("privileged file API", corrected2)

    def test_failed_target_key_ignores_incidental_flags(self):
        self.assertEqual(
            server._failed_target_key("run_command", {"command": "cat  /etc/shadow", "timeout_seconds": 10}),
            server._failed_target_key("run_command", {"command": "cat /etc/shadow", "timeout_seconds": 45}),
        )
        self.assertEqual(
            server._failed_target_key("read_file", {"path": "/etc/shadow", "as_root": True}),
            server._failed_target_key("read_file", {"path": "/etc/shadow", "as_root": False}),
        )
        self.assertIsNone(server._failed_target_key("web_search", {"query": "x"}))

    def test_prose_only_opt_out_returns_no_direct_tools(self):
        self.assertEqual(server._select_tools_impl("List these words. No tools needed.", "direct"), [])

    def test_power_tools_exposed_in_direct_mode(self):
        prompt = "Search /home/snow/agent-bridge Python source for privileged shell validation and calculate 17*23"
        names = {t["function"]["name"] for t in server._select_tools_impl(prompt, "direct")}
        self.assertIn("search_files", names)
        self.assertIn("calculate", names)
        self.assertIn("model_stats", names)
        names_compact = {t["function"]["name"] for t in server.select_tools(prompt, "direct")}
        self.assertIn("search_files", names_compact)
        self.assertIn("calculate", names_compact)

    def test_model_catalog_includes_effective_ctx_and_capabilities(self):
        catalog = server._enrich_model_catalog({"models": [
            {"name": "maternion/spark-x2.5-heretic:4b", "size": 100},
            {"name": "qwen2.5-coder:7b", "size": 200},
            {"name": "hf.co/bartowski/mlabonne_gemma-3-4b-it-abliterated-GGUF:Q4_K_M", "size": 300},
        ]})
        first, second, third = catalog["models"]
        self.assertEqual(first["effective_ctx"], server._effective_num_ctx(first["name"]))
        self.assertIn("thinking", first["capabilities"])
        self.assertIn("tools", second["capabilities"])
        self.assertIn("vision", third["capabilities"])
        self.assertEqual(first["size_bytes"], 100)


if __name__ == "__main__":
    unittest.main()
