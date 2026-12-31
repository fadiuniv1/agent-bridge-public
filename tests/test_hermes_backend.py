"""Hermes backend tests: translation, auth hygiene, approvals, cancel, recovery.

All HTTP is mocked; no test touches a real Hermes gateway or Ollama.
"""
import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

_runtime = tempfile.TemporaryDirectory(prefix="agent-bridge-hermes-tests-", ignore_cleanup_errors=True)
os.environ.setdefault("AGENT_BRIDGE_DB_FILE", str(Path(_runtime.name) / "unused-at-import.db"))
os.environ.setdefault("AGENT_BRIDGE_LOG_FILE", str(Path(_runtime.name) / "test.log"))

import server  # noqa: E402
import hermes_backend as hb  # noqa: E402


class HermesUnitTests(unittest.TestCase):
    def test_session_mapping_is_stable_and_safe(self):
        first = hb.session_id_for("conversation-1")
        self.assertEqual(first, hb.session_id_for("conversation-1"))
        self.assertNotEqual(first, hb.session_id_for("conversation-2"))
        self.assertTrue(first.startswith("bridge-"))
        self.assertRegex(first, r"^bridge-[0-9a-f]{32}$")

    def test_build_run_body_uses_configured_model_and_bounded_history(self):
        body = hb.build_run_body({
            "session_id": "s1",
            "prompt": "current question",
            "messages": [
                {"role": "user", "content": "old question"},
                {"role": "assistant", "content": "old answer"},
                {"role": "user", "content": "current question"},
            ],
        })
        self.assertEqual(body["input"], "current question")
        self.assertEqual(body["model"], hb.model_name())
        self.assertEqual(body["conversation_history"], [
            {"role": "user", "content": "old question"},
            {"role": "assistant", "content": "old answer"},
        ])

    def test_build_run_body_rejects_images(self):
        with self.assertRaises(ValueError):
            hb.build_run_body({"session_id": "s", "prompt": "look", "images": ["abc"]})

    def test_secret_redaction(self):
        text = hb.redact_secret_text("api_key=super-secret password: hunter2")
        self.assertNotIn("super-secret", text)
        self.assertNotIn("hunter2", text)
        self.assertIn("[redacted]", text)

    def test_translate_event_approval_has_no_command(self):
        event = hb.translate_event({
            "event": "approval.request", "request_id": "r1", "tool": "terminal",
            "command": "rm -rf /important",
        })
        self.assertEqual(event["type"], "approval_request")
        self.assertNotIn("command", json.dumps(event))

    def test_translate_event_terminal_mapping(self):
        for name, expected in {
            "run.completed": "completed", "run.failed": "failed",
            "run.cancelled": "cancelled", "run.interrupted": "interrupted",
        }.items():
            event = hb.translate_event({"event": name, "error": "x"})
            self.assertEqual(event["status"], expected)

    def test_translate_event_skips_already_streamed_interim(self):
        self.assertIsNone(hb.translate_event({"event": "message.interim", "text": "x", "already_streamed": True}))

    def test_outcome_from_status_terminal(self):
        outcome = hb.outcome_from_status("run_1", {"status": "completed", "output": "done", "usage": {"a": 1}})
        self.assertEqual(outcome["status"], "completed")
        self.assertEqual(outcome["assistant_text"], "done")
        self.assertEqual(outcome["usage"], {"a": 1})

    def test_outcome_from_status_expired_run(self):
        outcome = hb.outcome_from_status("run_1", None)
        self.assertEqual(outcome["status"], "interrupted")
        self.assertIn("no longer knows", outcome["error"])


class FakeHermesClient:
    """In-memory stand-in for HermesClient used by runner-level tests."""

    stop_events: dict = {}
    stop_calls: dict = {}
    approvals: list = []
    created_bodies: list = []
    events: list = []
    wait_on_start: bool = False

    def __init__(self, *args, **kwargs):
        self.run_id = "run_fake_1"

    async def create_run(self, body, idempotency_key):
        FakeHermesClient.created_bodies.append({"body": body, "key": idempotency_key})
        FakeHermesClient.stop_events.setdefault(self.run_id, asyncio.Event())
        return {"run_id": self.run_id, "status": "queued", "replayed": False}

    async def stream_events(self, run_id, last_seq=None):
        for seq, event in FakeHermesClient.events:
            yield seq, event
            if event.get("event") == "run.started" and FakeHermesClient.wait_on_start:
                await FakeHermesClient.stop_events[run_id].wait()
                yield 99, {"event": "run.cancelled"}

    async def get_run(self, run_id):
        return {"status": "completed", "output": "polled output"}

    async def stop(self, run_id):
        FakeHermesClient.stop_calls[run_id] = FakeHermesClient.stop_calls.get(run_id, 0) + 1
        FakeHermesClient.stop_events.setdefault(run_id, asyncio.Event()).set()
        return {"run_id": run_id, "status": "stopping"}

    async def answer_approval(self, run_id, choice="deny", request_id=None, execution_generation=None):
        FakeHermesClient.approvals.append((choice, request_id, execution_generation))
        return {"resolved": True}


class HermesTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(prefix="agent-bridge-hermes-test-", ignore_cleanup_errors=True)
        self.addCleanup(self._temp.cleanup)
        self.db_path = Path(self._temp.name) / "test.db"
        self._db_patch = patch.object(server, "DB_FILE", str(self.db_path))
        self._db_patch.start()
        self.addCleanup(self._db_patch.stop)
        server.init_db()
        FakeHermesClient.stop_events = {}
        FakeHermesClient.stop_calls = {}
        FakeHermesClient.approvals = []
        FakeHermesClient.created_bodies = []
        FakeHermesClient.events = []
        FakeHermesClient.wait_on_start = False
        server.HERMES_STOP_REQUESTS.clear()
        server.CHAT_REQUEST_RUNNERS.clear()
        server.HERMES_AGENT_CACHE["value"] = {}
        server.HERMES_AGENT_CACHE["at"] = 0.0

    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url="http://127.0.0.1",
            timeout=httpx.Timeout(20.0),
        )
        self.addAsyncCleanup(self.client.aclose)

    @contextmanager
    def _db(self):
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    async def _wait_status(self, request_id, statuses, timeout=10.0):
        deadline = time.monotonic() + timeout
        row = None
        while time.monotonic() < deadline:
            with self._db() as conn:
                row = conn.execute("SELECT * FROM chat_requests WHERE request_id=?", (request_id,)).fetchone()
            if row and row["status"] in statuses:
                return dict(row)
            await asyncio.sleep(0.05)
        self.fail(f"job {request_id} never reached {sorted(statuses)}: {dict(row) if row else None}")

    async def _events(self, request_id):
        with self._db() as conn:
            rows = conn.execute("SELECT event_type,message,data_json FROM chat_request_events WHERE request_id=? ORDER BY event_id", (request_id,)).fetchall()
        return [(row["event_type"], row["message"], json.loads(row["data_json"] or "{}")) for row in rows]


class DiscoveryAndValidationTests(HermesTestCase):
    async def test_agents_endpoint_lists_hermes_without_secret(self):
        response = await self.client.get("/api/agents")
        self.assertEqual(response.status_code, 200)
        agents = response.json()["agents"]
        self.assertEqual(agents[0]["id"], "hermes")
        self.assertEqual(agents[0]["backend"], "hermes")
        self.assertNotIn("key", json.dumps(response.json()).lower())

    async def test_health_includes_compact_hermes_block(self):
        response = await self.client.get("/api/health")
        self.assertEqual(response.status_code, 200)
        self.assertIn("hermes", response.json())
        self.assertNotIn("api_key", json.dumps(response.json()).lower())

    async def test_migration_adds_backend_columns(self):
        with self._db() as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(chat_requests)").fetchall()}
        self.assertIn("backend", columns)
        self.assertIn("hermes_run_id", columns)

    async def test_invalid_backend_rejected(self):
        response = await self.client.post("/api/chat/jobs", json={"session_id": "s", "prompt": "hi", "backend": "bogus"})
        self.assertEqual(response.status_code, 400)

    async def test_plan_and_pure_chat_reject_hermes(self):
        with patch.object(server.hb, "configured", return_value=True):
            for kind in ("plan", "pure_chat"):
                response = await self.client.post("/api/chat/jobs", json={"session_id": "s", "prompt": "hi", "job_kind": kind, "backend": "hermes"})
                self.assertEqual(response.status_code, 400, response.text)

    async def test_hermes_images_rejected(self):
        with patch.object(server.hb, "configured", return_value=True):
            response = await self.client.post("/api/chat/jobs", json={"session_id": "s", "prompt": "look", "backend": "hermes", "images": ["abc"]})
            self.assertEqual(response.status_code, 400)

    async def test_hermes_unconfigured_returns_503(self):
        with patch.object(server.hb, "configured", return_value=False):
            response = await self.client.post("/api/chat/jobs", json={"session_id": "s", "prompt": "hi", "backend": "hermes"})
            self.assertEqual(response.status_code, 503)

    async def test_synchronous_chat_rejects_hermes_backend(self):
        response = await self.client.post("/api/chat", json={"session_id": "s", "prompt": "hi", "backend": "hermes"})
        self.assertEqual(response.status_code, 400)

    async def test_default_backend_still_runs_ollama_path(self):
        response_payload = {"session_id": "s", "message": {"role": "assistant", "content": "ok"}, "software_tasks": []}
        with patch.object(server, "agent_chat", new=AsyncMock(return_value=response_payload)) as model:
            response = await self.client.post("/api/chat/jobs", json={"session_id": "s", "prompt": "hello"})
            self.assertEqual(response.status_code, 202)
            request_id = response.json()["request_id"]
            row = await self._wait_status(request_id, {"completed"})
            self.assertEqual(row["backend"], "ollama")
            self.assertEqual(model.await_count, 1)


class HermesRunnerTests(HermesTestCase):
    async def test_terminals_and_approvals_translate_into_bridge_events(self):
        FakeHermesClient.events = [
            (0, {"event": "run.started"}),
            (1, {"event": "tool.started", "tool": "read_file", "preview": "reading config"}),
            (2, {"event": "approval.request", "prompt_id": "req-7", "execution_generation": 42, "command": "rm -rf x"}),
            (3, {"event": "message.delta", "delta": "hello "}),
            (4, {"event": "message.delta", "delta": "world"}),
            (5, {"event": "tool.completed", "tool": "read_file", "error": False, "preview": "ok"}),
            (6, {"event": "run.completed", "output": "final answer", "usage": {"input_tokens": 10}}),
        ]
        with patch.object(server.hb, "configured", return_value=True), \
                patch.object(server.hb, "HermesClient", FakeHermesClient):
            response = await self.client.post("/api/chat/jobs", json={"session_id": "s", "prompt": "do it", "backend": "hermes"})
            self.assertEqual(response.status_code, 202, response.text)
            request_id = response.json()["request_id"]
            row = await self._wait_status(request_id, {"completed"})
        self.assertEqual(row["backend"], "hermes")
        self.assertEqual(row["hermes_run_id"], "run_fake_1")
        result = json.loads(row["response_json"])
        self.assertEqual(result["assistant_text"], "final answer")
        self.assertEqual(result["model_used"], f"hermes:{hb.model_name()}")
        self.assertEqual(result["model_route"], "hermes")
        self.assertEqual(result["execution_status"], "tools_invoked")
        self.assertEqual(result["hermes"]["usage"], {"input_tokens": 10})
        self.assertEqual(FakeHermesClient.approvals, [("deny", "req-7", 42)])
        self.assertEqual(FakeHermesClient.created_bodies[0]["key"], f"chat-job-{request_id}")
        self.assertEqual(FakeHermesClient.created_bodies[0]["body"]["model"], hb.model_name())
        events = await self._events(request_id)
        types = [event[0] for event in events]
        self.assertIn("tool_started", types)
        self.assertIn("tool_result", types)
        self.assertTrue(any(event[0] == "progress" and "Approval requested" in event[1] for event in events))
        self.assertIn("token", types)
        self.assertIn("completed", types)
        self.assertNotIn("rm -rf", json.dumps(events))
        self.assertNotIn("Bearer", json.dumps(events))

    async def test_shutdown_cancellation_keeps_job_running_for_recovery(self):
        FakeHermesClient.events = [(0, {"event": "run.started"})]
        FakeHermesClient.wait_on_start = True
        with patch.object(server.hb, "configured", return_value=True), \
                patch.object(server.hb, "HermesClient", FakeHermesClient):
            response = await self.client.post("/api/chat/jobs", json={"session_id": "s", "prompt": "long", "backend": "hermes"})
            request_id = response.json()["request_id"]
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with self._db() as conn:
                    row = conn.execute("SELECT hermes_run_id FROM chat_requests WHERE request_id=?", (request_id,)).fetchone()
                if row and row["hermes_run_id"]:
                    break
                await asyncio.sleep(0.05)
            runner = server.CHAT_REQUEST_RUNNERS[request_id]
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)
        with self._db() as conn:
            row = conn.execute("SELECT status FROM chat_requests WHERE request_id=?", (request_id,)).fetchone()
            event_types = [item[0] for item in conn.execute("SELECT event_type FROM chat_request_events WHERE request_id=?", (request_id,))]
        self.assertEqual(row["status"], "running")
        self.assertIn("recovering", event_types)

    async def test_cancel_calls_hermes_stop_and_reconciles_cancelled(self):
        FakeHermesClient.events = [(0, {"event": "run.started"})]
        FakeHermesClient.wait_on_start = True
        with patch.object(server.hb, "configured", return_value=True), \
                patch.object(server.hb, "HermesClient", FakeHermesClient), \
                patch.object(server, "HERMES_STOP_GRACE_SECONDS", 5.0):
            response = await self.client.post("/api/chat/jobs", json={"session_id": "s", "prompt": "long task", "backend": "hermes"})
            request_id = response.json()["request_id"]
            deadline = time.monotonic() + 5
            run_id = ""
            while time.monotonic() < deadline and not run_id:
                with self._db() as conn:
                    row = conn.execute("SELECT hermes_run_id FROM chat_requests WHERE request_id=?", (request_id,)).fetchone()
                run_id = row["hermes_run_id"] if row else ""
                await asyncio.sleep(0.05)
            self.assertTrue(run_id)
            cancel = await self.client.delete(f"/api/chat/jobs/{request_id}")
            self.assertEqual(cancel.status_code, 200)
            row = await self._wait_status(request_id, {"cancelled", "interrupted"})
        self.assertEqual(row["status"], "cancelled")
        self.assertTrue(cancel.json()["cancelled"])
        self.assertGreaterEqual(FakeHermesClient.stop_calls.get("run_fake_1", 0), 1)

    async def test_hermes_stream_drop_without_terminal_fails_explicitly(self):
        class DroppingClient(FakeHermesClient):
            async def stream_events(self, run_id, last_seq=None):
                yield 0, {"event": "run.started"}

            async def get_run(self, run_id):
                return {"status": "failed", "error": "agent crashed"}

        with patch.object(server.hb, "configured", return_value=True), \
                patch.object(server.hb, "HermesClient", DroppingClient):
            response = await self.client.post("/api/chat/jobs", json={"session_id": "s", "prompt": "x", "backend": "hermes"})
            request_id = response.json()["request_id"]
            row = await self._wait_status(request_id, {"failed"})
        result = json.loads(row["response_json"])
        self.assertEqual(result["execution_status"], "failed")
        self.assertIn("agent crashed", result["error"])


class HermesRecoveryTests(HermesTestCase):
    def _insert_running(self, request_id="req-hermes", run_id="run_recover"):
        now = server.datetime.now(server.timezone.utc).isoformat()
        payload = json.dumps({"session_id": "s", "prompt": "x", "backend": "hermes", "job_kind": "chat"})
        with self._db() as conn:
            conn.execute(
                "INSERT INTO chat_requests(request_id,idempotency_key,session_id,payload_hash,payload_json,status,backend,hermes_run_id,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (request_id, "key-" + request_id, "s", "hash", payload, "running", "hermes", run_id, now, now),
            )
            conn.commit()
        return request_id

    async def test_recovery_finalizes_terminal_run(self):
        request_id = self._insert_running()
        with patch.object(server.hb, "configured", return_value=True), \
                patch.object(server.hb, "get_run_status", new=AsyncMock(return_value={"status": "completed", "output": "done"})):
            await server.recover_persisted_work()
        with self._db() as conn:
            row = conn.execute("SELECT status,response_json FROM chat_requests WHERE request_id=?", (request_id,)).fetchone()
        self.assertEqual(row["status"], "completed")
        self.assertEqual(json.loads(row["response_json"])["assistant_text"], "done")

    async def test_recovery_marks_interrupted_when_gateway_unreachable(self):
        request_id = self._insert_running()
        with patch.object(server.hb, "configured", return_value=True), \
                patch.object(server.hb, "get_run_status", new=AsyncMock(side_effect=server.hb.HermesUnavailable("down"))):
            await server.recover_persisted_work()
        with self._db() as conn:
            row = conn.execute("SELECT status,error FROM chat_requests WHERE request_id=?", (request_id,)).fetchone()
        self.assertEqual(row["status"], "interrupted")
        self.assertIn("unreachable", row["error"])

    async def test_recovery_reattaches_running_run_and_survives_startup_sweep(self):
        request_id = self._insert_running()
        outcome = {"status": "completed", "run_id": "run_recover", "assistant_text": "resumed", "error": None,
                   "tool_results": [], "usage": {}, "runtime": {}}
        with patch.object(server.hb, "configured", return_value=True), \
                patch.object(server.hb, "get_run_status", new=AsyncMock(return_value={"status": "running"})), \
                patch.object(server.hb, "resume_chat_job", new=AsyncMock(return_value=outcome)):
            await server.recover_persisted_work()
            self.assertIn(request_id, server.CHAT_REQUEST_RUNNERS)
            server.recover_records_after_restart()
            await asyncio.sleep(0.1)
        with self._db() as conn:
            row = conn.execute("SELECT status,response_json FROM chat_requests WHERE request_id=?", (request_id,)).fetchone()
        self.assertEqual(row["status"], "completed")
        self.assertEqual(json.loads(row["response_json"])["assistant_text"], "resumed")


if __name__ == "__main__":
    unittest.main()
