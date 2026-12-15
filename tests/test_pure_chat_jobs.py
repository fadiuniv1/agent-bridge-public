import asyncio
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

import server


class PureChatJobTests(unittest.IsolatedAsyncioTestCase):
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
            transport=transport,
            base_url="http://127.0.0.1",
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

    async def _await_job(self, request_id):
        runner = server.CHAT_REQUEST_RUNNERS.get(request_id)
        if runner is not None:
            await asyncio.gather(runner, return_exceptions=True)
        r = await self.client.get(f"/api/chat/jobs/{request_id}")
        self.assertEqual(r.status_code, 200)
        return r.json()

    def _payload(self, **overrides):
        payload = {
            "session_id": "phone-session",
            "model": "qwen2.5-coder:1.5b",
            "system_prompt": "You are a concise assistant.",
            "messages": [
                {"role": "user", "content": "Earlier question"},
                {"role": "assistant", "content": "Earlier answer"},
                {"role": "user", "content": "Latest question"},
            ],
        }
        payload.update(overrides)
        return payload

    async def test_pure_chat_job_uses_app_messages_and_skips_agent_pipeline(self):
        captured = {}

        async def fake_stream(client, payload, token_cb=None, tool_started_cb=None):
            captured.update(payload)
            if token_cb:
                token_cb("Hello ")
                token_cb("from the bridge.")
            return {"role": "assistant", "content": "Hello from the bridge."}, {"eval_count": 3}, None

        with mock.patch.object(server, "_post_ollama_stream", side_effect=fake_stream), \
                mock.patch.object(server, "agent_chat", new_callable=mock.AsyncMock) as chat_mock, \
                mock.patch.object(server, "_build_plan", new_callable=mock.AsyncMock) as plan_mock:
            r = await self.client.post(
                "/api/chat/pure/jobs",
                json=self._payload(),
                headers={"Idempotency-Key": "pure-key-1"},
            )
            self.assertEqual(r.status_code, 202)
            queued = r.json()
            self.assertEqual(queued["kind"], "pure_chat")
            job = await self._await_job(queued["request_id"])

        chat_mock.assert_not_called()
        plan_mock.assert_not_called()
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["job_kind"], "pure_chat")
        self.assertEqual(job["response"]["assistant_text"], "Hello from the bridge.")
        self.assertEqual(captured["messages"][0], {"role": "system", "content": "You are a concise assistant."})
        self.assertEqual(captured["messages"][-1], {"role": "user", "content": "Latest question"})
        self.assertEqual([m["role"] for m in captured["messages"]], ["system", "user", "assistant", "user"])
        self.assertEqual(captured["options"]["num_ctx"], server._effective_num_ctx("qwen2.5-coder:1.5b"))
        self.assertFalse(captured.get("think", True), "pure chat must disable qwen3.5 reasoning")

        with sqlite3.connect(server.DB_FILE) as conn:
            tokens = conn.execute(
                "SELECT COUNT(*) FROM chat_request_events WHERE request_id=? AND event_type='token'",
                (queued["request_id"],),
            ).fetchone()[0]
        self.assertGreaterEqual(tokens, 1)

    async def test_pure_chat_strips_template_control_tokens(self):
        async def fake_stream(client, payload, token_cb=None, tool_started_cb=None):
            return {"role": "assistant", "content": "Hello there.<|im_end|>"}, {}, None

        with mock.patch.object(server, "_post_ollama_stream", side_effect=fake_stream):
            r = await self.client.post("/api/chat/pure/jobs", json=self._payload())
            job = await self._await_job(r.json()["request_id"])

        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["response"]["assistant_text"], "Hello there.")
        self.assertNotIn("<|im_end|>", job["response"]["message"]["content"])

    async def test_pure_chat_job_failure_is_persisted(self):
        async def failing_stream(client, payload, token_cb=None, tool_started_cb=None):
            return None, None, "Ollama stream failed: connection reset"

        with mock.patch.object(server, "_post_ollama_stream", side_effect=failing_stream):
            r = await self.client.post("/api/chat/pure/jobs", json=self._payload())
            self.assertEqual(r.status_code, 202)
            job = await self._await_job(r.json()["request_id"])

        self.assertEqual(job["status"], "failed")
        self.assertIn("connection reset", job["error"] or "")

    async def test_pure_chat_job_idempotency_key_reuses_the_same_row(self):
        async def fake_stream(client, payload, token_cb=None, tool_started_cb=None):
            return {"role": "assistant", "content": "ok"}, {}, None

        with mock.patch.object(server, "_post_ollama_stream", side_effect=fake_stream):
            first = await self.client.post(
                "/api/chat/pure/jobs",
                json=self._payload(),
                headers={"Idempotency-Key": "pure-key-2"},
            )
            second = await self.client.post(
                "/api/chat/pure/jobs",
                json=self._payload(),
                headers={"Idempotency-Key": "pure-key-2"},
            )
            self.assertEqual(first.status_code, 202)
            self.assertEqual(second.status_code, 202)
            self.assertTrue(second.json()["reused"])
            self.assertEqual(first.json()["request_id"], second.json()["request_id"])
            await self._await_job(first.json()["request_id"])

    async def test_pure_chat_condenses_an_oversized_latest_message(self):
        captured = {}

        async def fake_stream(client, payload, token_cb=None, tool_started_cb=None):
            captured.update(payload)
            return {"role": "assistant", "content": "Summarized."}, {}, None

        huge = "x" * 40000
        condensed = {"mode": "digest", "original_chars": len(huge), "parts": 5, "omitted_parts": 0}
        with mock.patch.object(server, "_post_ollama_stream", side_effect=fake_stream), \
                mock.patch.object(
                    server, "_prepare_oversized_prompt",
                    new_callable=mock.AsyncMock, return_value=("CONDENSED PROMPT", condensed),
                ) as prepare_mock:
            r = await self.client.post(
                "/api/chat/pure/jobs",
                json=self._payload(messages=[{"role": "user", "content": huge}]),
            )
            job = await self._await_job(r.json()["request_id"])

        self.assertEqual(job["status"], "completed")
        prepare_mock.assert_awaited_once()
        self.assertEqual(captured["messages"][-1]["content"], "CONDENSED PROMPT")

    async def test_pure_chat_job_hard_caps_long_history_regardless_of_num_ctx(self):
        captured = {}

        async def fake_stream(client, payload, token_cb=None, tool_started_cb=None):
            captured.update(payload)
            return {"role": "assistant", "content": "Short answer."}, {}, None

        messages = []
        for index in range(30):
            messages.append({"role": "user", "content": f"question {index} " + ("q" * 4000)})
            messages.append({"role": "assistant", "content": f"answer {index} " + ("a" * 4000)})
        messages.append({"role": "user", "content": "hey"})
        with mock.patch.object(server, "_post_ollama_stream", side_effect=fake_stream), \
                mock.patch.object(server, "_effective_num_ctx", return_value=131072):
            r = await self.client.post(
                "/api/chat/pure/jobs",
                json=self._payload(messages=messages),
            )
            job = await self._await_job(r.json()["request_id"])

        self.assertEqual(job["status"], "completed")
        sent = captured["messages"]
        history = [m for m in sent if m["role"] != "system"][:-1]
        self.assertLessEqual(len(history), server.PURE_CHAT_HISTORY_MAX_MESSAGES)
        self.assertLessEqual(sum(len(m["content"]) for m in history), server.PURE_CHAT_HISTORY_MAX_CHARS)
        self.assertTrue(all(len(m["content"]) <= server.HISTORY_USER_MESSAGE_CAP for m in history))
        self.assertTrue(all(len(m["content"]) <= server.HISTORY_ASSISTANT_MESSAGE_CAP for m in history if m["role"] == "assistant"))
        self.assertEqual(sent[-1], {"role": "user", "content": "hey"})

    async def test_pure_chat_without_messages_uses_the_fallback_prompt(self):
        captured = {}

        async def fake_stream(client, payload, token_cb=None, tool_started_cb=None):
            captured.update(payload)
            return {"role": "assistant", "content": "Hi"}, {}, None

        with mock.patch.object(server, "_post_ollama_stream", side_effect=fake_stream):
            r = await self.client.post(
                "/api/chat/pure/jobs",
                json={"session_id": "s1", "model": "qwen2.5-coder:1.5b", "prompt": "Hello there"},
            )
            await self._await_job(r.json()["request_id"])

        self.assertEqual(captured["messages"], [{"role": "user", "content": "Hello there"}])


if __name__ == "__main__":
    unittest.main()
