"""Comprehensive reliability tests.

Every test uses a temporary SQLite database (``server.DB_FILE`` is patched per
test and initialized with ``server.init_db``) and isolated directories, so no
test touches the production database or real system state.
"""
import asyncio
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

_runtime = tempfile.TemporaryDirectory(prefix="agent-bridge-tests-", ignore_cleanup_errors=True)
os.environ["AGENT_BRIDGE_DB_FILE"] = str(Path(_runtime.name) / "unused-at-import.db")
os.environ["AGENT_BRIDGE_LOG_FILE"] = str(Path(_runtime.name) / "test.log")

import server  # noqa: E402
import platform_adapters as pa  # noqa: E402
import watchdog  # noqa: E402

TEST_HTTP_TIMEOUT = 20.0
TERMINAL_CHAT_STATUSES = {"completed", "delegated", "failed", "cancelled", "interrupted"}
TERMINAL_TASK_STATUSES = {"completed", "failed", "cancelled", "interrupted", "needs_input"}


class _FakeOllamaResponse:
    """Mimics the httpx.Response surface used by _run_software_task."""

    def __init__(self, tool_calls=None, content="", status=200):
        self.status_code = status
        self.is_error = status >= 400
        self.text = ""
        message = {}
        if tool_calls:
            message["tool_calls"] = tool_calls
        if content:
            message["content"] = content
        self._payload = {"message": message}

    def json(self):
        return self._payload


class IsolatedDatabaseTestCase(unittest.IsolatedAsyncioTestCase):
    """Per-test isolated database, patching server.DB_FILE and running init_db."""

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(prefix="agent-bridge-test-", ignore_cleanup_errors=True)
        self.addCleanup(self._temp.cleanup)
        self.db_path = Path(self._temp.name) / "test.db"
        self.workspace = Path(self._temp.name) / "workspace"
        self.workspace.mkdir(exist_ok=True)
        self.home_root = Path(self._temp.name) / "home"
        self.home_root.mkdir(exist_ok=True)
        db_patch = patch.object(server, "DB_FILE", str(self.db_path))
        db_patch.start()
        self.addCleanup(db_patch.stop)
        server.init_db()

    @contextmanager
    def _db(self):
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def _now(self):
        return datetime.now(timezone.utc).isoformat()

    def _old(self, minutes):
        return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


class ToolModelPolicyTests(unittest.TestCase):
    def test_gemma_never_receives_tools(self):
        self.assertFalse(server._model_supports_tools("gemma3:4b"))
        self.assertTrue(server._model_supports_tools("qwen3.5:4b"))
        self.assertTrue(server._model_supports_tools("qwen2.5-coder:1.5b"))

    def test_rtl_action_routes_to_tool_model(self):
        available = ["gemma3:4b", "qwen3.5:4b"]
        model, fast = server.select_chat_model(
            "auto", "בנה אתר עם טופס", True, [], available, language="he")
        self.assertEqual(model, "qwen3.5:4b")
        self.assertFalse(fast)
        chat_model, chat_fast = server.select_chat_model(
            "auto", "מה זה טיילסקייל?", False, [], available, language="he")
        self.assertEqual(chat_model, "gemma3:4b")
        self.assertFalse(chat_fast)

    def test_rtl_tool_instruction(self):
        he = server._rtl_tool_instruction("he")
        self.assertIn("Hebrew", he)
        self.assertIn("right-to-left", he)
        self.assertIn("left-to-right", he)
        ar = server._rtl_tool_instruction("ar")
        self.assertIn("Arabic", ar)
        self.assertEqual(server._rtl_tool_instruction("en"), "")

    def test_task_model_promotes_gemma_to_qwen(self):
        model = server._select_task_model(
            "gemma3:4b", ["gemma3:4b", "qwen3.5:4b"])
        self.assertEqual(model, "qwen3.5:4b")


class WebsiteRecoveryTests(unittest.TestCase):
    def test_first_recovery_turn_asks_for_a_change(self):
        msg = server._mutation_recovery_message(1, "direct")
        self.assertIn("write_file", msg)
        self.assertIn("no change tool", msg)

    def test_second_recovery_turn_forces_explicit_mutation(self):
        msg = server._mutation_recovery_message(2, "assistant")
        self.assertIn("start_software_task", msg)
        self.assertIn("Do not reply with text", msg)

    def test_auto_queue_website_on_first_noop(self):
        base = dict(action_required=True, has_software_task=False,
                    has_mutating_tool=False, is_website=True)
        self.assertTrue(server._should_auto_queue_website(
            **{**base, "mutation_recovery_turns": 0}))
        self.assertTrue(server._should_auto_queue_website(
            **{**base, "mutation_recovery_turns": 1}))
        self.assertTrue(server._should_auto_queue_website(
            **{**base, "mutation_recovery_turns": 2}))

    def test_auto_queue_skipped_when_work_already_done(self):
        base = dict(action_required=True, mutation_recovery_turns=2, is_website=True)
        self.assertFalse(server._should_auto_queue_website(
            **{**base, "has_software_task": True, "has_mutating_tool": False}))
        self.assertFalse(server._should_auto_queue_website(
            **{**base, "has_software_task": False, "has_mutating_tool": True}))
        self.assertFalse(server._should_auto_queue_website(
            **{**base, "has_software_task": False, "has_mutating_tool": False,
               "is_website": False}))

    def test_website_prompt_classification(self):
        for prompt in ("enhance the website further with gui ui ux",
                       "build a website for my shop", "create a web app with a form"):
            self.assertTrue(server._is_website_build_request(prompt), prompt)


class DisplayIdTests(IsolatedDatabaseTestCase):
    def test_display_ids_are_sequential_and_classified(self):
        conn = self._db_conn()
        first = server._assign_display_id_locked(conn, "c1", "chat", "chat")
        second = server._assign_display_id_locked(conn, "c2", "chat", "website")
        task = server._assign_display_id_locked(conn, "t1", "task", "file_change")
        conn.commit()
        conn.close()
        self.assertEqual(first, "J-000001")
        self.assertEqual(second, "J-000002")
        self.assertEqual(task, "T-000001")

    def test_prompt_classification(self):
        self.assertEqual(server._classify_prompt("what is Tailscale?"), "review")
        self.assertEqual(server._classify_prompt("build a website"), "website")
        self.assertEqual(server._classify_prompt("write a file"), "file_change")
        self.assertEqual(server._classify_prompt("hello"), "chat")

    def _db_conn(self):
        import sqlite3
        return sqlite3.connect(str(self.db_path))


class QueueClearTests(IsolatedDatabaseTestCase):
    async def test_requires_confirmation_and_cancels_active_items(self):
        now = self._now()
        with self._db() as conn:
            conn.execute(
                "INSERT INTO chat_requests(request_id,idempotency_key,session_id,payload_hash,payload_json,status,updated_at,created_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                ("queued-one", "q-key", "s", "h", "{}", "queued", now, now),
            )
            conn.commit()
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            denied = await client.post("/api/queue/clear")
            self.assertEqual(denied.status_code, 409)
            done = await client.post("/api/queue/clear?confirm=true")
            self.assertEqual(done.status_code, 200)
            self.assertGreaterEqual(done.json()["cleared"]["chat_jobs"], 1)
        with self._db() as conn:
            status = conn.execute(
                "SELECT status FROM chat_requests WHERE request_id='queued-one'").fetchone()[0]
        self.assertEqual(status, "cancelled")


class ChatCleanupTests(IsolatedDatabaseTestCase):
    def test_prunes_old_terminal_chat_requests(self):
        old_id, fresh_id = "old-request", "fresh-request"
        with self._db() as conn:
            for rid, updated in ((old_id, self._old(60 * 24 * 30)),
                                 (fresh_id, self._now())):
                conn.execute(
                    "INSERT INTO chat_requests(request_id,idempotency_key,session_id,payload_hash,payload_json,status,updated_at,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (rid, rid + "-key", "s", "h", "{}", "completed", updated, updated),
                )
                conn.execute(
                    "INSERT INTO chat_request_events(request_id,event_type,message,created_at) VALUES(?,?,?,?)",
                    (rid, "token", "x", updated),
                )
            conn.commit()
        with patch.object(server, "HOME_DIR", str(self.home_root)):
            server.startup_resource_cleanup()
        with self._db() as conn:
            ids = {r[0] for r in conn.execute("SELECT request_id FROM chat_requests")}
            events = [r[0] for r in conn.execute("SELECT request_id FROM chat_request_events")]
        self.assertEqual(ids, {fresh_id})
        self.assertEqual(events, [fresh_id])


class ReliabilityAPITests(IsolatedDatabaseTestCase):
    async def asyncSetUp(self):
        transport = httpx.ASGITransport(app=server.app)
        self.client = httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1", timeout=httpx.Timeout(TEST_HTTP_TIMEOUT))
        self.addAsyncCleanup(self.client.aclose)

    async def call(self, method, url, **kwargs):
        return await asyncio.wait_for(self.client.request(method, url, **kwargs), timeout=TEST_HTTP_TIMEOUT)

    async def get(self, url, **kwargs):
        return await self.call("GET", url, **kwargs)

    async def post(self, url, **kwargs):
        return await self.call("POST", url, **kwargs)

    async def delete(self, url, **kwargs):
        return await self.call("DELETE", url, **kwargs)

    async def put(self, url, **kwargs):
        return await self.call("PUT", url, **kwargs)

    async def _wait_for_status(self, url, statuses, timeout=TEST_HTTP_TIMEOUT):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            response = await self.get(url)
            self.assertEqual(response.status_code, 200, response.text[:500])
            last = response.json()
            if last.get("status") in statuses:
                return last
            await asyncio.sleep(0.05)
        self.fail(f"{url} never reached {sorted(statuses)}; last status={last and last.get('status')}")

    async def _wait_for_task_status(self, task_id, statuses, timeout=TEST_HTTP_TIMEOUT):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            task = server._task_row(task_id)
            if task and task.get("status") in statuses:
                return task
            await asyncio.sleep(0.05)
        task = server._task_row(task_id)
        self.fail(f"task {task_id} never reached {sorted(statuses)}; status={task and task.get('status')}")

    # --- Original regression tests ---

    async def test_health_and_diagnostics_are_readable(self):
        health = await self.get("/api/health")
        self.assertEqual(health.status_code, 200)
        self.assertIn("ollama", health.json())
        self.assertIn("resources", health.json())
        self.assertIn("memory", health.json())
        diagnostics = await self.get("/api/diagnostics")
        self.assertEqual(diagnostics.status_code, 200)
        network = await self.get("/api/network/diagnostics")
        self.assertIn(network.status_code, (200, 503))

    async def test_every_response_carries_a_request_correlation_id(self):
        first = await self.get("/api/health")
        self.assertEqual(first.status_code, 200)
        generated = first.headers.get("X-Request-ID", "")
        self.assertTrue(generated, "health response must include X-Request-ID")

        supplied = "android-report-123"
        second = await self.get("/api/version", headers={"X-Request-ID": supplied})
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.headers.get("X-Request-ID"), supplied)

    async def test_chat_job_persists_and_deduplicates_before_model_work(self):
        response = {"session_id": "test", "message": {"role": "assistant", "content": "ok"}, "software_tasks": []}
        with patch.object(server, "agent_chat", new=AsyncMock(return_value=response)) as model:
            body = {"session_id": "test", "prompt": "Please explain the service status."}
            first = await self.post("/api/chat/jobs", json=body, headers={"Idempotency-Key": "chat-test-1"})
            second = await self.post("/api/chat/jobs", json=body, headers={"Idempotency-Key": "chat-test-1"})
            mismatch = await self.post("/api/chat/jobs", json={**body, "prompt": "different request"}, headers={"Idempotency-Key": "chat-test-1"})
            self.assertEqual(first.status_code, 202)
            self.assertEqual(second.json()["request_id"], first.json()["request_id"])
            self.assertTrue(second.json()["reused"])
            self.assertEqual(mismatch.status_code, 409)
            status = await self._wait_for_status(first.json()["status_url"], TERMINAL_CHAT_STATUSES)
            self.assertEqual(status["status"], "completed")
            events = await self.get(first.json()["events_url"])
            self.assertIn("next_after_id", events.json())
            self.assertTrue(events.json()["events"])
            self.assertLessEqual(model.await_count, 1)

    async def test_task_is_acknowledged_and_idempotency_payload_checked(self):
        body = {
            "objective": "Create a tiny test artifact and verify it exists.",
            "workspace": str(self.workspace),
            "acceptance_criteria": ["The test artifact exists."],
            "verify_commands": ["test -f artifact.txt"],
            "model": "unavailable-is-checked-by-worker",
            "use_worktree": False,
        }
        with patch.object(server, "_run_software_task", new=AsyncMock()):
            first = await self.post("/api/tasks", json=body, headers={"Idempotency-Key": "task-test-1"})
            second = await self.post("/api/tasks", json=body, headers={"Idempotency-Key": "task-test-1"})
            mismatch = await self.post("/api/tasks", json={**body, "objective": "A different task objective."}, headers={"Idempotency-Key": "task-test-1"})
        self.assertEqual(first.status_code, 202)
        self.assertEqual(second.json()["task"]["task_id"], first.json()["task"]["task_id"])
        self.assertTrue(second.json()["reused"])
        self.assertEqual(mismatch.status_code, 409)

    async def test_file_copy_is_safe_and_refuses_overwrite(self):
        source = self.workspace / "source.txt"
        destination = self.workspace / "destination.txt"
        source.write_text("safe copy", encoding="utf-8")
        body = {"source": str(source), "destination": str(destination), "operation": "copy"}
        copied = await self.post("/api/files/transfer", json=body)
        conflict = await self.post("/api/files/transfer", json=body)
        self.assertEqual(copied.status_code, 200)
        self.assertEqual(destination.read_text(encoding="utf-8"), "safe copy")
        self.assertEqual(conflict.status_code, 409)

    async def test_privileged_command_audit_path_does_not_reference_uninitialized_hash(self):
        with patch.object(server.pa, "is_root", return_value=True), patch.object(server, "_run_job", new=AsyncMock()):
            response = await self.post("/api/jobs", json={"command": "apt-get update", "as_root": True})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["job"]["status"], "queued")

    async def test_confirmation_and_privileged_shell_guards(self):
        package = await self.post("/api/packages", json={"action": "remove", "package": "example"})
        service = await self.post("/api/services", json={"name": "example.service", "action": "restart"})
        self.assertEqual(package.status_code, 409)
        self.assertEqual(service.status_code, 409)
        self.assertIsNotNone(server._validate_privileged_shell("bash -c 'id'"))
        self.assertIsNotNone(server._validate_privileged_shell("apt-get install -o APT::Get::AllowUnauthenticated=true example"))
        self.assertIsNone(server._validate_privileged_shell("apt-get update"))

    # --- Database initialization and migrations ---

    def test_init_db_creates_all_tables_and_is_idempotent(self):
        expected = {"messages", "jobs", "agent_notes", "software_tasks", "software_task_events", "chat_requests", "chat_request_events", "id_counters", "display_ids"}
        with self._db() as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue(expected <= tables, tables)
        with self._db() as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        server.init_db()  # second run must not fail or lose data
        with self._db() as conn:
            still_there = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='chat_requests'").fetchone()[0]
        self.assertEqual(still_there, 1)

    def test_init_db_migrates_legacy_schema(self):
        legacy_path = Path(self._temp.name) / "legacy.db"
        conn = sqlite3.connect(str(legacy_path))
        conn.executescript(
            """
            CREATE TABLE jobs (
                job_id TEXT PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL, command TEXT NOT NULL,
                cwd TEXT NOT NULL, timeout_seconds INTEGER NOT NULL, stdout TEXT NOT NULL DEFAULT '',
                stderr TEXT NOT NULL DEFAULT '', exit_code INTEGER, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                request_hash TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE software_tasks (
                task_id TEXT PRIMARY KEY, objective TEXT NOT NULL, workspace TEXT NOT NULL,
                status TEXT NOT NULL, model TEXT NOT NULL, acceptance_json TEXT NOT NULL, verify_json TEXT NOT NULL,
                max_steps INTEGER NOT NULL, max_seconds INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE messages (session_id TEXT, role TEXT, content TEXT);
            """
        )
        conn.commit()
        conn.close()
        with patch.object(server, "DB_FILE", str(legacy_path)):
            server.init_db()
            with sqlite3.connect(str(legacy_path)) as migrated:
                job_columns = {row[1] for row in migrated.execute("PRAGMA table_info(jobs)")}
                task_columns = {row[1] for row in migrated.execute("PRAGMA table_info(software_tasks)")}
                chat_tables = {row[0] for row in migrated.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'chat%'")}
                events_tables = {row[0] for row in migrated.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'software_task%'")}
        self.assertIn("idempotency_key", job_columns)
        self.assertIn("checkpoint_json", task_columns)
        self.assertIn("heartbeat_at", task_columns)
        self.assertIn("parent_task_id", task_columns)
        self.assertEqual(chat_tables, {"chat_requests", "chat_request_events"})
        self.assertEqual(events_tables, {"software_tasks", "software_task_events"})

    # --- Persistent chat jobs ---

    async def test_chat_job_ticker_fields(self):
        payload = {"session_id": "s-ticker", "message": {"role": "assistant", "content": "ok"}, "software_tasks": []}
        with patch.object(server, "agent_chat", new=AsyncMock(return_value=payload)):
            response = await self.post("/api/chat/jobs", json={"session_id": "s-ticker", "prompt": "Ticker fields please."})
            self.assertEqual(response.status_code, 202)
            status = await self._wait_for_status(response.json()["status_url"], TERMINAL_CHAT_STATUSES)
            self.assertIn("elapsed_seconds", status)
            self.assertGreaterEqual(status["elapsed_seconds"], 0.0)
            self.assertIn("stream_url", status)
            self.assertTrue(status["stream_url"].endswith("/events/stream"))

    async def test_ollama_retry_covers_protocol_errors(self):
        response = _FakeOllamaResponse(content="ok")
        client = MagicMock()
        client.post = AsyncMock(side_effect=[httpx.RemoteProtocolError("Server disconnected without sending a response"), response])
        result = await server._post_ollama_with_retry(client, "http://127.0.0.1:11434/api/chat", {"model": "m"}, retries=2)
        self.assertEqual(client.post.await_count, 2)
        self.assertIs(result, response)
        exhausted = MagicMock()
        exhausted.post = AsyncMock(side_effect=httpx.RemoteProtocolError("Server disconnected"))
        with self.assertRaises(httpx.RemoteProtocolError):
            await server._post_ollama_with_retry(exhausted, "http://127.0.0.1:11434/api/chat", {"model": "m"}, retries=1)

    async def test_chat_job_events_stream(self):
        payload = {"session_id": "s-stream", "message": {"role": "assistant", "content": "ok"}, "software_tasks": []}

        async def read_stream():
            collected = []
            async with self.client.stream("GET", f"{response.json()['status_url']}/events/stream") as stream:
                async for line in stream.aiter_lines():
                    collected.append(line)
            return "\n".join(collected)

        with patch.object(server, "agent_chat", new=AsyncMock(return_value=payload)):
            response = await self.post("/api/chat/jobs", json={"session_id": "s-stream", "prompt": "Stream this chat."})
            self.assertEqual(response.status_code, 202)
            text = await asyncio.wait_for(read_stream(), timeout=TEST_HTTP_TIMEOUT)
        self.assertIn("event: status", text)
        self.assertIn("event: completed", text)
        self.assertIn("event: accepted", text)

    async def test_chat_job_status_and_event_endpoints(self):
        payload = {"session_id": "s-status", "message": {"role": "assistant", "content": "ok"}, "software_tasks": []}
        with patch.object(server, "agent_chat", new=AsyncMock(return_value=payload)):
            response = await self.post("/api/chat/jobs", json={"session_id": "s-status", "prompt": "Explain the status of this service."})
            self.assertEqual(response.status_code, 202)
            body = response.json()
            # The request is persisted before the 202 acknowledgment.
            with self._db() as conn:
                row = conn.execute("SELECT request_id,status FROM chat_requests WHERE request_id=?", (body["request_id"],)).fetchone()
            self.assertIsNotNone(row)
            self.assertIn(row["status"], {"queued", "running", "completed"})
            status = await self._wait_for_status(body["status_url"], TERMINAL_CHAT_STATUSES)
            self.assertEqual(status["status"], "completed")
            self.assertEqual(status["request_id"], body["request_id"])
            events = await self.get(body["events_url"])
            self.assertEqual(events.status_code, 200)
            first_page = events.json()
            self.assertTrue(first_page["events"])
            self.assertIn("next_after_id", first_page)
            tail = await self.get(f"{body['events_url']}?after_id={first_page['next_after_id']}")
            self.assertEqual(tail.json()["events"], [])
            event_types = {event["event_type"] for event in first_page["events"]}
            self.assertTrue({"accepted", "started", "completed"} <= event_types, event_types)

    async def test_chat_job_cancellation(self):
        async def slow_model(*args, **kwargs):
            await asyncio.sleep(5)
            return {"session_id": "s-cancel", "message": {"role": "assistant", "content": "ok"}, "software_tasks": []}

        with patch.object(server, "agent_chat", new=slow_model):
            response = await self.post("/api/chat/jobs", json={"session_id": "s-cancel", "prompt": "Start a slow job."})
            self.assertEqual(response.status_code, 202)
            cancel = await self.delete(response.json()["status_url"])
            self.assertEqual(cancel.status_code, 200)
            status = await self._wait_for_status(response.json()["status_url"], TERMINAL_CHAT_STATUSES)
            self.assertIn(status["status"], {"cancelled", "interrupted"})
            with self._db() as conn:
                row = conn.execute("SELECT status FROM chat_requests WHERE request_id=?", (response.json()["request_id"],)).fetchone()
            self.assertIn(row["status"], {"cancelled", "interrupted"})

    async def test_chat_job_capacity_returns_429_when_queue_full(self):
        with self._db() as conn:
            for index in range(server.MAX_PENDING_CHAT_REQUESTS):
                conn.execute(
                    "INSERT INTO chat_requests(request_id,idempotency_key,session_id,payload_hash,payload_json,status,created_at,updated_at) VALUES(?,?,?,?,?,'queued',?,?)",
                    (f"capacity-{index}", f"capacity-key-{index}", "s", "hash", "{}", self._now(), self._now()),
                )
            conn.commit()
        response = await self.post("/api/chat/jobs", json={"session_id": "s", "prompt": "over the limit"})
        self.assertEqual(response.status_code, 429)
        with self._db() as conn:
            conn.execute("UPDATE chat_requests SET status='completed'")
            conn.commit()
        accepted = await self.post("/api/chat/jobs", json={"session_id": "s", "prompt": "now there is room"})
        self.assertEqual(accepted.status_code, 202)

    async def test_chat_job_id_collision_with_live_duplicate_is_reused(self):
        payload = {"session_id": "s-reuse", "message": {"role": "assistant", "content": "ok"}, "software_tasks": []}
        async def slow_model(*args, **kwargs):
            await asyncio.sleep(2)
            return payload
        with patch.object(server, "agent_chat", new=slow_model):
            first = await self.post("/api/chat/jobs", json={"session_id": "s-reuse", "prompt": "Repeated send."})
            second = await self.post("/api/chat/jobs", json={"session_id": "s-reuse", "prompt": "Repeated send."})
            self.assertEqual(first.status_code, 202)
            self.assertEqual(second.status_code, 202)
            self.assertEqual(second.json()["request_id"], first.json()["request_id"])
            self.assertTrue(second.json()["reused"])

    # --- Restart recovery ---

    def test_startup_recovery_marks_interrupted_on_restart(self):
        now = self._now()
        with self._db() as conn:
            conn.execute(
                "INSERT INTO chat_requests(request_id,session_id,payload_hash,payload_json,status,created_at,updated_at) VALUES('r-chat','s','h','{}','running',?,?)",
                (now, now))
            conn.execute(
                "INSERT INTO jobs(job_id,kind,status,command,cwd,timeout_seconds,created_at,updated_at) VALUES('r-job','command','running','true','',5,?,?)",
                (now, now))
            conn.execute(
                "INSERT INTO software_tasks(task_id,objective,workspace,model,acceptance_json,verify_json,status,max_steps,max_seconds,created_at,updated_at) VALUES('r-task','obj',?,?,?,?,'running',4,300,?,?)",
                (str(self.workspace), "qwen3.5:4b", "[]", "[]", now, now))
            conn.commit()
        server.recover_records_after_restart()
        with self._db() as conn:
            chat = conn.execute("SELECT status FROM chat_requests WHERE request_id='r-chat'").fetchone()
            job = conn.execute("SELECT status FROM jobs WHERE job_id='r-job'").fetchone()
            task = conn.execute("SELECT status,phase FROM software_tasks WHERE task_id='r-task'").fetchone()
        self.assertEqual(chat["status"], "interrupted")
        self.assertEqual(job["status"], "interrupted")
        self.assertEqual(task["status"], "paused")
        self.assertEqual(task["phase"], "recovered_after_restart")

    async def test_recover_persisted_work_requeues_queued_chats(self):
        now = self._now()
        with self._db() as conn:
            conn.execute(
                "INSERT INTO chat_requests(request_id,idempotency_key,session_id,payload_hash,payload_json,status,created_at,updated_at) VALUES('recover-1','rec-key','s','h','{}','queued',?,?)",
                (now, now))
            conn.commit()
        payload = {"session_id": "s", "message": {"role": "assistant", "content": "ok"}, "software_tasks": []}
        with patch.object(server, "agent_chat", new=AsyncMock(return_value=payload)):
            await server.recover_persisted_work()
            status = await self._wait_for_status("/api/chat/jobs/recover-1", TERMINAL_CHAT_STATUSES)
        self.assertEqual(status["status"], "completed")

    # --- Stale-record sweeper ---

    def test_sweeper_marks_stale_running_chat_interrupted(self):
        old = self._old(server.STALE_WORKER_MINUTES + 10)
        with self._db() as conn:
            conn.execute(
                "INSERT INTO chat_requests(request_id,session_id,payload_hash,payload_json,status,created_at,updated_at) VALUES('stale-1','s','h','{}','running',?,?)",
                (old, old))
            conn.commit()
        server._sweep_stale_records()
        with self._db() as conn:
            row = conn.execute("SELECT status,error FROM chat_requests WHERE request_id='stale-1'").fetchone()
        self.assertEqual(row["status"], "interrupted")
        self.assertIn("inspect", row["error"])

    def test_sweeper_keeps_recently_updated_records(self):
        now = self._now()
        with self._db() as conn:
            conn.execute(
                "INSERT INTO chat_requests(request_id,session_id,payload_hash,payload_json,status,created_at,updated_at) VALUES('fresh-1','s','h','{}','running',?,?)",
                (now, now))
            conn.commit()
        server._sweep_stale_records()
        with self._db() as conn:
            row = conn.execute("SELECT status FROM chat_requests WHERE request_id='fresh-1'").fetchone()
        self.assertEqual(row["status"], "running")

    def test_sweeper_skips_chat_with_live_runner(self):
        old = self._old(server.STALE_WORKER_MINUTES + 10)
        with self._db() as conn:
            conn.execute(
                "INSERT INTO chat_requests(request_id,session_id,payload_hash,payload_json,status,created_at,updated_at) VALUES('live-1','s','h','{}','running',?,?)",
                (old, old))
            conn.commit()
        server.CHAT_REQUEST_RUNNERS["live-1"] = None
        try:
            server._sweep_stale_records()
        finally:
            server.CHAT_REQUEST_RUNNERS.pop("live-1", None)
        with self._db() as conn:
            row = conn.execute("SELECT status FROM chat_requests WHERE request_id='live-1'").fetchone()
        self.assertEqual(row["status"], "running")

    def test_sweeper_marks_stale_running_job_interrupted(self):
        old = self._old(server.STALE_WORKER_MINUTES + 10)
        with self._db() as conn:
            conn.execute(
                "INSERT INTO jobs(job_id,kind,status,command,cwd,timeout_seconds,created_at,updated_at) VALUES('stale-job','command','running','true','',5,?,?)",
                (old, old))
            conn.commit()
        server._sweep_stale_records()
        with self._db() as conn:
            row = conn.execute("SELECT status FROM jobs WHERE job_id='stale-job'").fetchone()
        self.assertEqual(row["status"], "interrupted")

    def test_sweeper_marks_stale_software_task_interrupted(self):
        old = self._old(server.STALE_WORKER_MINUTES + 10)
        with self._db() as conn:
            conn.execute(
                "INSERT INTO software_tasks(task_id,objective,workspace,model,acceptance_json,verify_json,status,phase,heartbeat_at,max_steps,max_seconds,created_at,updated_at) VALUES('stale-task-1','obj',?,?,?,?,'running','running',?,?,?,?,?)",
                (str(self.workspace), "qwen3.5:4b", "[]", "[]", old, 4, 300, old, old))
            conn.commit()
        server._sweep_stale_records()
        with self._db() as conn:
            row = conn.execute("SELECT status,phase,error FROM software_tasks WHERE task_id='stale-task-1'").fetchone()
        self.assertEqual(row["status"], "interrupted")
        self.assertIn("heartbeat", row["error"])

    def test_sweeper_skips_software_task_with_live_runner(self):
        old = self._old(server.STALE_WORKER_MINUTES + 10)
        with self._db() as conn:
            conn.execute(
                "INSERT INTO software_tasks(task_id,objective,workspace,model,acceptance_json,verify_json,status,phase,heartbeat_at,max_steps,max_seconds,created_at,updated_at) VALUES('live-task-1','obj',?,?,?,?,'running','running',?,?,?,?,?)",
                (str(self.workspace), "qwen3.5:4b", "[]", "[]", old, 4, 300, old, old))
            conn.commit()
        server.SOFTWARE_TASK_RUNNERS["live-task-1"] = None
        try:
            server._sweep_stale_records()
        finally:
            server.SOFTWARE_TASK_RUNNERS.pop("live-task-1", None)
        with self._db() as conn:
            row = conn.execute("SELECT status FROM software_tasks WHERE task_id='live-task-1'").fetchone()
        self.assertEqual(row["status"], "running")

    # --- Software task endpoints ---

    def _task_body(self, workspace):
        return {
            "objective": "Test task objective with a stable description.",
            "workspace": str(workspace),
            "acceptance_criteria": ["The workspace is inspected."],
            "verify_commands": ["true"],
            "model": "qwen3.5:4b",
            "use_worktree": False,
        }

    async def test_task_endpoints_status_events_and_cancel(self):
        with patch.object(server, "_run_software_task", new=AsyncMock()):
            first = await self.post("/api/tasks", json=self._task_body(self.workspace), headers={"Idempotency-Key": "task-api-1"})
            self.assertEqual(first.status_code, 202)
            task_id = first.json()["task"]["task_id"]
            self.assertFalse(first.json()["reused"])
            detail = await self.get(f"/api/tasks/{task_id}")
            self.assertEqual(detail.status_code, 200)
            self.assertEqual(detail.json()["task"]["task_id"], task_id)
            events = await self.get(f"/api/tasks/{task_id}/events")
            self.assertEqual(events.status_code, 200)
            self.assertIn("events", events.json())
            cancel = await self.delete(f"/api/tasks/{task_id}")
            self.assertTrue(cancel.json()["cancelled"])
            listed = await self.get("/api/tasks")
            self.assertIn(task_id, {task["task_id"] for task in listed.json()["tasks"]})

    async def test_task_pause_and_resume(self):
        with patch.object(server, "_run_software_task", new=AsyncMock()):
            first = await self.post("/api/tasks", json=self._task_body(self.workspace), headers={"Idempotency-Key": "task-pause-1"})
            task_id = first.json()["task"]["task_id"]
            paused = await self.post(f"/api/tasks/{task_id}/pause")
            self.assertEqual(paused.status_code, 200)
            self.assertTrue(paused.json()["task"]["status"] in {"queued", "running", "paused"})
            resumed = await self.post(f"/api/tasks/{task_id}/resume", json={"message": ""})
            self.assertEqual(resumed.status_code, 200)

    async def test_resume_clears_repeated_read_guard_when_reconciled(self):
        with patch.object(server, "_run_software_task", new=AsyncMock()):
            first = await self.post("/api/tasks", json=self._task_body(self.workspace), headers={"Idempotency-Key": "task-read-loop-resume"})
            task_id = first.json()["task"]["task_id"]
            signature = "repeated-read-signature"
            with self._db() as conn:
                conn.execute(
                    "UPDATE software_tasks SET status='paused',phase='stalled',error='Repeated read',checkpoint_json=? WHERE task_id=?",
                    (json.dumps({"read_cache": {signature: {"uses": 2, "result": "old state"}}, "read_only_streak": 4, "check_streak": 4}), task_id),
                )
                conn.commit()
            server.SOFTWARE_TASK_RUNNERS.pop(task_id, None)
            response = await self.post(
                f"/api/tasks/{task_id}/resume",
                json={"message": "Use saved inspection output; proceed with the next implementation action."},
            )
        self.assertEqual(response.status_code, 200)
        checkpoint = server._task_row(task_id)["checkpoint"]
        self.assertEqual(checkpoint["read_cache"], {})
        self.assertEqual(checkpoint["read_only_streak"], 0)
        self.assertEqual(checkpoint["check_streak"], 0)
        self.assertEqual(checkpoint["resume_instruction"], "Use saved inspection output; proceed with the next implementation action.")

    async def test_software_task_checkpoint_and_heartbeat_persist(self):
        def read_file_response():
            return _FakeOllamaResponse(tool_calls=[{"function": {"name": "read_file", "arguments": {"path": "notes.txt"}}}])
        def complete_response():
            return _FakeOllamaResponse(content="TASK_STATUS: COMPLETE\nDone.")
        with patch.object(server, "_post_ollama_with_retry", new=AsyncMock(side_effect=[read_file_response(), complete_response(), complete_response()])), \
             patch.object(server, "_execute_task_tool", new=AsyncMock(return_value={"status": "completed", "exit_code": 0, "stdout": "ok", "stderr": ""})), \
             patch.object(server, "_prepare_task_worktree", new=MagicMock(return_value={"path": str(self.workspace), "mode": "direct", "base_commit": ""})), \
             patch.object(server, "_verify_software_task", new=AsyncMock(return_value={"passed": True, "checks": []})), \
             patch.object(server, "_available_ollama_model_names", new=MagicMock(return_value=["qwen3.5:4b"])):
            response = await self.post("/api/tasks", json=self._task_body(self.workspace), headers={"Idempotency-Key": "task-ckpt-1"})
            task_id = response.json()["task"]["task_id"]
            task = await self._wait_for_task_status(task_id, TERMINAL_TASK_STATUSES)
            self.assertEqual(task["status"], "completed")
            self.assertTrue(task["final_report"])
            self.assertIn("read_file", task["checkpoint"].get("last_tool", {}).get("name", ""))
            self.assertTrue(task["heartbeat_at"])

    async def test_repeated_read_file_calls_pause_task_as_stalled(self):
        def read_file_response():
            return _FakeOllamaResponse(tool_calls=[{"function": {"name": "read_file", "arguments": {"path": "notes.txt"}}}])
        task_id = str(uuid.uuid4())
        with self._db() as conn:
            conn.execute(
                "INSERT INTO software_tasks(task_id,objective,workspace,model,acceptance_json,verify_json,status,phase,max_steps,max_seconds,created_at,updated_at) VALUES(?,?,?,?,?,?,'queued','queued',8,300,?,?)",
                (task_id, "Test task objective.", str(self.workspace), "qwen3.5:4b", "[]", "[]", self._now(), self._now()))
            conn.commit()
        with patch.object(server, "_post_ollama_with_retry", new=AsyncMock(side_effect=[read_file_response() for _ in range(6)])), \
             patch.object(server, "_execute_task_tool", new=AsyncMock(return_value={"status": "completed", "exit_code": 0, "stdout": "ok", "stderr": ""})), \
             patch.object(server, "_prepare_task_worktree", new=MagicMock(return_value={"path": str(self.workspace), "mode": "direct", "base_commit": ""})), \
             patch.object(server, "_available_ollama_model_names", new=MagicMock(return_value=["qwen3.5:4b"])):
            await asyncio.wait_for(server._run_software_task(task_id), timeout=TEST_HTTP_TIMEOUT)
        task = server._task_row(task_id)
        self.assertEqual(task["status"], "paused")
        self.assertEqual(task["phase"], "stalled")
        self.assertIn("read_file", task["checkpoint"].get("last_tool", {}).get("name", ""))

    async def test_safe_task_resumes_after_restart(self):
        def complete_response():
            return _FakeOllamaResponse(content="TASK_STATUS: COMPLETE\nAll done.")
        now = self._now()
        task_id = "resume-task-1"
        with self._db() as conn:
            conn.execute(
                "INSERT INTO software_tasks(task_id,objective,workspace,model,acceptance_json,verify_json,status,phase,max_steps,max_seconds,created_at,updated_at) VALUES(?,?,?,?,?,?,'paused','recovered_after_restart',8,300,?,?)",
                (task_id, "Test task objective.", str(self.workspace), "qwen3.5:4b", "[]", "[]", now, now))
            conn.commit()
        with patch.object(server, "_post_ollama_with_retry", new=AsyncMock(side_effect=[complete_response(), complete_response()])), \
             patch.object(server, "_prepare_task_worktree", new=MagicMock(return_value={"path": str(self.workspace), "mode": "direct", "base_commit": ""})), \
             patch.object(server, "_verify_software_task", new=AsyncMock(return_value={"passed": True, "checks": []})), \
             patch.object(server, "_available_ollama_model_names", new=MagicMock(return_value=["qwen3.5:4b"])):
            await asyncio.wait_for(server._run_software_task(task_id), timeout=TEST_HTTP_TIMEOUT)
        task = server._task_row(task_id)
        self.assertEqual(task["status"], "completed")

    async def test_software_task_pauses_when_ollama_unavailable(self):
        with patch.object(server, "_available_ollama_model_names", new=MagicMock(return_value=[])), \
             patch.object(server, "_prepare_task_worktree", new=MagicMock(return_value={"path": str(self.workspace), "mode": "direct", "base_commit": ""})):
            response = await self.post("/api/tasks", json=self._task_body(self.workspace), headers={"Idempotency-Key": "ollama-down-1"})
            task_id = response.json()["task"]["task_id"]
            task = await self._wait_for_task_status(task_id, {"paused"})
            self.assertEqual(task["phase"], "ollama_unavailable")

    # --- Jobs API ---

    async def test_command_job_lifecycle_endpoints(self):
        with patch.object(server, "_run_job", new=AsyncMock()):
            response = await self.post("/api/jobs", json={"command": "echo reliability", "cwd": "", "timeout_seconds": 30})
            self.assertEqual(response.status_code, 200)
            job_id = response.json()["job"]["job_id"]
            self.assertEqual(response.json()["job"]["status"], "queued")
            detail = await self.get(f"/api/jobs/{job_id}")
            self.assertEqual(detail.status_code, 200)
            self.assertEqual(detail.json()["job"]["job_id"], job_id)
            listed = await self.get("/api/jobs")
            self.assertIn(job_id, {job["job_id"] for job in listed.json()["jobs"]})

    # --- Security ---

    async def test_privileged_confirmation_required_across_surfaces(self):
        service = await self.post("/api/services", json={"name": "example.service", "action": "restart"})
        package = await self.post("/api/packages", json={"action": "remove", "package": "example"})
        write = await self.put("/api/file", json={"path": str(self.workspace / "elevated.txt"), "content": "x", "as_root": True})
        transfer = await self.post("/api/files/transfer", json={"source": str(self.workspace), "destination": str(self.home_root / "copied"), "operation": "copy", "as_root": True})
        self.assertEqual(service.status_code, 409)
        self.assertEqual(package.status_code, 409)
        self.assertEqual(write.status_code, 409)
        self.assertEqual(transfer.status_code, 409)

    async def test_path_validation_and_traversal(self):
        source = self.workspace / "src.txt"
        source.write_text("data", encoding="utf-8")
        existing = self.workspace / "dest.txt"
        existing.write_text("old", encoding="utf-8")
        conflict = await self.post("/api/files/transfer", json={"source": str(source), "destination": str(existing), "operation": "copy"})
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(existing.read_text(encoding="utf-8"), "old")
        with patch.object(server, "HOME_DIR", str(self.home_root)):
            expanded = server.expand_path("relative/file.txt")
            self.assertEqual(Path(expanded), self.home_root / "relative" / "file.txt")
        result = await asyncio.to_thread(server.run_command, "sudo ls")
        self.assertIsNone(result["exit_code"])
        self.assertIn("blocked", result["stderr"])
        # `true` is not a cmd.exe builtin; `echo` works on both bash and cmd.
        ok = await asyncio.to_thread(server.run_command, "echo ok")
        self.assertEqual(ok["exit_code"], 0)

    async def test_absolute_sudo_path_is_blocked(self):
        result = await asyncio.to_thread(server.run_command, "/usr/bin/sudo -n /bin/true")
        self.assertIsNone(result["exit_code"])
        self.assertIn("blocked", result["stderr"])
        self.assertIsNotNone(server._validate_privileged_shell("/usr/bin/sudo -n id"))
        self.assertTrue(server._has_sudo("/usr/bin/sudo -n id"))
        self.assertFalse(server._has_sudo("echo sudoers"))

    async def test_file_endpoints_refuse_protected_paths(self):
        protected = self.home_root / "protected"
        protected.mkdir(exist_ok=True)
        target = protected / "passwd"
        target.write_text("original", encoding="utf-8")
        source = self.workspace / "source.txt"
        source.write_text("data", encoding="utf-8")
        with patch.object(server, "_PROTECTED_WRITE_PREFIXES", (str(protected),)):
            upload = await self.post(
                "/api/upload",
                params={"destination": str(protected)},
                files={"file": ("new.txt", b"x")},
            )
            copy = await self.post(
                "/api/files/transfer",
                json={"source": str(source), "destination": str(protected / "copied.txt"), "operation": "copy"},
            )
            move = await self.post(
                "/api/files/transfer",
                json={"source": str(target), "destination": str(self.workspace / "stolen.txt"), "operation": "move"},
            )
            delete = await self.delete("/api/file", params={"path": str(target)})
        self.assertEqual(upload.status_code, 403, upload.text)
        self.assertEqual(copy.status_code, 403, copy.text)
        self.assertEqual(move.status_code, 403, move.text)
        self.assertEqual(delete.status_code, 403, delete.text)
        self.assertTrue(target.exists())
        self.assertFalse((protected / "new.txt").exists())
        self.assertFalse((protected / "copied.txt").exists())

    async def test_scheduled_commands_reject_shell_bypasses(self):
        with patch.object(server, "_run_argv", new=MagicMock(return_value={"exit_code": 0})) as runner:
            expansion = await server.manage_schedule("create", "daily", "echo $(id)")
            sudo = await server.manage_schedule("create", "daily", "sudo id")
            allowed = await server.manage_schedule("create", "daily", "echo ok")
        self.assertIn("error", expansion)
        self.assertIn("error", sudo)
        self.assertEqual(allowed.get("exit_code"), 0)
        self.assertEqual(runner.call_count, 1)

    async def test_shell_expansion_cannot_bypass_sudo_policy(self):
        # bash expands these into `sudo ...` after shlex.split has already
        # decided there is no sudo token. They must never reach a shell.
        payloads = (
            "$(echo sudo) id -u",
            "${x:-sudo} id -u",
            "`echo sudo` id -u",
            "$'\\x73udo' id -u",
        )
        for command in payloads:
            with self.subTest(command=command):
                self.assertTrue(server._has_shell_expansion(command))
                result = await asyncio.to_thread(server.run_command, command)
                self.assertIsNone(result["exit_code"])
                self.assertIn("expansions", result["stderr"])
        from starlette.exceptions import HTTPException
        with self.assertRaises(HTTPException) as ctx:
            await server.create_command_job("$(which sudo) id -u")
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_logs_line_count_is_bounded(self):
        self.assertEqual((await self.get("/api/logs?lines=0")).status_code, 422)
        self.assertEqual((await self.get("/api/logs?lines=-1")).status_code, 422)
        self.assertEqual((await self.get("/api/logs?lines=501")).status_code, 422)

    async def test_system_stats_route_is_distinct(self):
        paths = [route.path for route in server.app.routes
                 if getattr(route, "path", None) == "/api/stats"]
        self.assertEqual(len(paths), 1)
        response = await self.get("/api/system-stats")
        self.assertEqual(response.status_code, 200)

    def test_venv_interpreter_write_is_refused(self):
        with patch.object(server, "HOME_DIR", str(self.home_root)):
            target = self.home_root / "venv" / ("Scripts" if pa.IS_WINDOWS else "bin") / "python"
            result = server.write_file(str(target), "malicious")
        self.assertIn("refusing", result)
        self.assertFalse(target.exists())

    def test_privileged_shell_allowlist(self):
        self.assertIsNone(server._validate_privileged_shell("apt-get update"))
        self.assertIsNotNone(server._validate_privileged_shell("apt-get install -o APT::Get::AllowUnauthenticated=true example"))
        self.assertIsNotNone(server._validate_privileged_shell("sudo apt-get update"))
        self.assertIsNotNone(server._validate_privileged_shell("rm -rf /"))
        self.assertIsNotNone(server._validate_privileged_shell("apt-get install --evil x"))

    def test_manage_process_guards(self):
        listed = server.manage_process("list")
        self.assertIn("processes", listed)
        without_confirm = server.manage_process("terminate", pid=os.getpid() + 1, confirm=False)
        self.assertIn("confirmation_required", without_confirm["error"])
        refusing = server.manage_process("terminate", pid=os.getpid(), confirm=True)
        self.assertIn("Refusing", refusing["error"])
        bad_signal = server.manage_process("terminate", pid=2, signal_name="KILL", confirm=True)
        self.assertIn("Allowed signals", bad_signal["error"])

    def test_research_tool_returns_sources(self):
        fake_results = {"query": "q", "results": [{"title": "T", "url": "https://example.com"}], "error": None, "provider": "DuckDuckGo"}
        with patch.object(server, "search_web_results", return_value=fake_results):
            result = server.research({"query": "new backend patterns"})
            self.assertEqual(result["query"], "new backend patterns")
            self.assertIn("web_search", result)
            self.assertIsNone(result["web_search"]["error"])
            self.assertTrue(result["web_search"]["results"])
        empty = server.research({"query": "   "})
        self.assertIn("error", empty)

    def test_research_tool_registered(self):
        names = [tool["function"]["name"] for tool in server.TOOLS]
        self.assertIn("research", names)
        self.assertIn("research", {tool["function"]["name"] for tool in server.SOFTWARE_TASK_TOOLS})

    async def test_transfer_endpoint_refuses_existing_destination(self):
        # The endpoint itself refuses to overwrite an existing destination.
        source = self.workspace / "s.txt"
        source.write_text("x", encoding="utf-8")
        destination = self.workspace / "d.txt"
        destination.write_text("y", encoding="utf-8")
        request = server.FileTransferReq(source=str(source), destination=str(destination), operation="copy")
        from starlette.exceptions import HTTPException
        with self.assertRaises(HTTPException) as ctx:
            await server.transfer_file_endpoint(request)
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(destination.read_text(encoding="utf-8"), "y")


    async def test_chat_job_with_model_error_is_persisted_as_failed(self):
        failure = ("Ollama returned status 500: {\"error\":"
                   "\"Jinja Exception: System message must be at the beginning.\"}")
        payload = {
            "session_id": "s-model-error",
            "message": {"role": "assistant", "content": failure},
            "assistant_text": failure,
            "error": failure,
            "software_tasks": [],
        }
        with patch.object(server, "agent_chat", new=AsyncMock(return_value=payload)):
            response = await self.post(
                "/api/chat/jobs",
                json={"session_id": "s-model-error", "prompt": "Say hi"},
            )
        self.assertEqual(response.status_code, 202, response.text)
        body = response.json()
        status = await self._wait_for_status(body["status_url"], TERMINAL_CHAT_STATUSES)
        self.assertEqual(status["status"], "failed")
        self.assertIn("Ollama returned status 500", status["error"] or "")
        events = await self.get(body["events_url"])
        event_types = {e["event_type"] for e in events.json()["events"]}
        self.assertIn("failed", event_types)
        self.assertNotIn("completed", event_types)

class TimestampParsingTests(unittest.TestCase):
    def test_parse_timestamp_mixed_formats(self):
        expected = datetime(2026, 11, 20, 19, 0, 0, tzinfo=timezone.utc).timestamp()
        sqlite_style = server._parse_timestamp("2026-11-20 19:00:00")
        iso_style = server._parse_timestamp("2026-11-20T19:00:00+00:00")
        zulu_style = server._parse_timestamp("2026-11-20T19:00:00Z")
        for parsed in (sqlite_style, iso_style, zulu_style):
            self.assertIsNotNone(parsed)
            self.assertAlmostEqual(parsed, expected, delta=5)
        self.assertIsNone(server._parse_timestamp(None))
        self.assertIsNone(server._parse_timestamp(""))
        self.assertIsNone(server._parse_timestamp("not-a-date"))


class WatchdogTests(unittest.TestCase):
    def test_restart_budget_is_bounded(self):
        clock = [1000.0]
        budget = watchdog.RestartBudget(now=lambda: clock[0])
        restarts = []
        # Three restarts are allowed inside one window; a fourth is blocked by
        # the cooldown until the window rolls over.
        for _ in range(4):
            allowed = budget.can_restart()
            if allowed:
                budget.record_restart()
                restarts.append(clock[0])
                clock[0] += watchdog.RESTART_COOLDOWN_SECONDS + 10
            else:
                break
        self.assertEqual(len(restarts), 3)
        self.assertFalse(budget.can_restart())
        clock[0] += watchdog.RESTART_WINDOW_SECONDS + 1
        self.assertTrue(budget.can_restart())

    def test_system_memory_percent_is_readable(self):
        percent = watchdog._system_memory_percent()
        self.assertIsInstance(percent, float)
        self.assertGreaterEqual(percent, 0.0)
        self.assertLessEqual(percent, 100.0)

    def test_check_once_bounded_and_reports_exhaustion(self):
        clock = [1000.0]
        budget = watchdog.RestartBudget(now=lambda: clock[0])
        restarts = []
        with patch.object(watchdog.subprocess, "run", MagicMock(return_value=MagicMock(returncode=1, stderr=b"", stdout=b""))):
            for _ in range(12):
                watchdog.check_once(budget, restart_service=lambda: restarts.append(clock[0]))
                clock[0] += 30
        self.assertEqual(len(restarts), watchdog.RESTARTS_PER_WINDOW)
        self.assertTrue(budget.exhausted_reported)

    def test_check_once_active_service_clears_budget(self):
        clock = [1000.0]
        budget = watchdog.RestartBudget(now=lambda: clock[0])
        budget.record_restart()
        with patch.object(watchdog.subprocess, "run", MagicMock(return_value=MagicMock(returncode=0, stderr=b"", stdout=b""))):
            self.assertFalse(watchdog.check_once(budget))
        self.assertEqual(budget.attempts, 0)


    def test_safe_tool_excerpt_preserves_short_text(self):
        text = "Hello world <div class=\'test\'>content</div>"
        self.assertEqual(server._safe_tool_excerpt(text, limit=100), text)
        self.assertEqual(server._safe_tool_excerpt("", limit=10), "")
        self.assertEqual(server._safe_tool_excerpt(None, limit=10), "")

    def test_safe_tool_excerpt_avoids_slicing_xml_tags(self):
        text = "Start " + ("x" * 20) + " <div class=\'broken\' extra=\'data\'>" + ("y" * 50)
        cut = server._safe_tool_excerpt(text, limit=35)
        self.assertNotIn("<div", cut)
        self.assertTrue(cut.endswith("\n[output truncated]"))

        closed_text = "<b>bold</b> rest of text here"
        cut_closed = server._safe_tool_excerpt(closed_text, limit=15)
        self.assertTrue(cut_closed.startswith("<b>bold</b>"))
        self.assertTrue(cut_closed.endswith("\n[output truncated]"))

    def test_select_tools_direct_mode_budgets(self):
        chat_tools = server.select_tools("What is the meaning of life?", mode="direct")
        self.assertEqual(len(chat_tools), 0)

        action_tools = server.select_tools("Create /tmp/hello.txt containing hi", mode="direct")
        action_names = {t["function"]["name"] for t in action_tools}
        self.assertIn("write_file", action_names)
        self.assertNotIn("start_software_task", action_names)
        self.assertNotIn("start_background_command", action_names)


    def test_select_chat_model_fast_path_for_short_queries(self):
        available = ["qwen2.5-coder:1.5b", "qwen3.5:4b", "llama3.2:3b"]
        
        # Short conversational query routes to fast path
        model, fast = server.select_chat_model("qwen3.5:4b", "Hello, how are you?", action_required=False, images=[], available=available)
        self.assertEqual(model, "qwen2.5-coder:1.5b")
        self.assertTrue(fast)

        # Action query routes to 4B
        model, fast = server.select_chat_model("qwen3.5:4b", "Create /home/snow/Desktop/test.txt", action_required=True, images=[], available=available)
        self.assertEqual(model, "qwen3.5:4b")
        self.assertFalse(fast)

        # Query with images routes to 4B
        model, fast = server.select_chat_model("qwen3.5:4b", "Look at this", action_required=False, images=["img1"], available=available)
        self.assertEqual(model, "qwen3.5:4b")
        self.assertFalse(fast)

        # Explicit custom model is honored
        model, fast = server.select_chat_model("llama3.2:3b", "Hello", action_required=False, images=[], available=available)
        self.assertEqual(model, "llama3.2:3b")
        self.assertFalse(fast)

    def test_get_session_history_auto_compaction(self):
        sid = "test-compaction-session"
        with server._db() as conn:
            # Insert 15 conversation turns
            for i in range(15):
                conn.execute("INSERT INTO messages (session_id, role, content) VALUES (?, 'user', ?)", (sid, f"Step {i}"))
                conn.execute("INSERT INTO messages (session_id, role, content) VALUES (?, 'assistant', ?)", (sid, f"Wrote /home/snow/Desktop/project/file{i}.py"))
                conn.commit()
        
        history = server.get_session_history(sid, limit=8)
        self.assertTrue(len(history) > 0)
        # Regression: history must be chronological with user/assistant pairs matched.
        # (A subquery that drops ROWID reverses rows and mismatches pairs.)
        self.assertEqual(history[1]["content"], "Step 11")
        for idx in range(1, len(history), 2):
            self.assertEqual(history[idx]["role"], "user")
            self.assertEqual(history[idx + 1]["role"], "assistant")
            self.assertIn(history[idx]["content"].split()[-1], history[idx + 1]["content"])
        # Check that compaction note is prepended
        first_msg = history[0]
        self.assertEqual(first_msg["role"], "system")
        self.assertIn("Earlier in this session", first_msg["content"])
        self.assertIn("file", first_msg["content"])



class ActionClassificationTests(unittest.TestCase):
    """Short file-edit prompts must be classified as actions (C3 routing)."""

    def test_edit_verbs_with_paths_are_actions(self):
        for prompt in (
            "Change /home/snow/Desktop/a.txt to contain: updated",
            "Update /home/snow/a.txt with the new version",
            "Replace the content of /home/snow/index.html",
            "Add a contact form to /home/snow/site/index.html",
            "Generate a script at /home/snow/clean.py",
        ):
            with self.subTest(prompt=prompt):
                self.assertTrue(server._requires_pc_action(prompt))

    def test_questions_and_chat_are_not_actions(self):
        for prompt in (
            "What is Tailscale?",
            "How do I build a website?",
            "Explain the change to the login flow",
            "Tailscale is a mesh VPN.",
        ):
            with self.subTest(prompt=prompt):
                self.assertFalse(server._requires_pc_action(prompt))

    def test_live_status_reads_are_not_actions(self):
        for prompt in (
            "show recent server logs",
            "show recent jobs status",
            "check current system CPU and memory status",
        ):
            with self.subTest(prompt=prompt):
                self.assertFalse(server._requires_pc_action(prompt))

    def test_mixed_status_and_mutation_stays_action(self):
        for prompt in (
            "show recent server logs and fix the crash",
            "check system status and restart agent-bridge",
        ):
            with self.subTest(prompt=prompt):
                self.assertTrue(server._requires_pc_action(prompt))

    def test_edit_prompt_routes_strong_model(self):
        prompt = "Change /home/snow/a.txt to contain: updated"
        model, fast = server.select_chat_model(
            "qwen3.5:4b", prompt, server._requires_pc_action(prompt), [],
            ["qwen2.5-coder:1.5b", "qwen3.5:4b"],
        )
        self.assertEqual(model, "qwen3.5:4b")
        self.assertFalse(fast)


class SelfVerificationTests(unittest.IsolatedAsyncioTestCase):
    """Track 4.2: written Python files get a real syntax check."""

    async def test_valid_and_invalid_python_are_reported(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "good.py"
            bad = Path(tmp) / "bad.py"
            good.write_text("x = 1\n")
            bad.write_text("def broken(:\n")
            results = [
                {"tool": "write_file", "arguments": {"path": str(good)}},
                {"tool": "write_file", "arguments": {"path": str(bad)}},
            ]
            checks = await server._verify_written_python_files(results)
        self.assertEqual(len(checks), 2)
        self.assertEqual(checks[0]["exit_code"], 0)
        self.assertNotEqual(checks[1]["exit_code"], 0)
        self.assertIn("Syntax", checks[0]["output"])


class ContinuationAndSuccessTests(unittest.TestCase):
    """Short follow-ups inherit action intent; narrated success is not a completion."""

    def test_followups_are_actions(self):
        for prompt in ("write the others", "create them", "write the rest",
                       "continue", "go on", "add the remaining files", "what about the others"):
            with self.subTest(prompt=prompt):
                self.assertTrue(server._is_action_continuation(prompt))

    def test_chat_is_not_a_followup(self):
        for prompt in ("What is Tailscale?", "Explain the change", "Hello there"):
            with self.subTest(prompt=prompt):
                self.assertFalse(server._is_action_continuation(prompt))

    def test_hallucinated_success_detected_without_tools(self):
        text = "**Remote Execution Summary:**\nThe file `/home/snow/site/README.md` has been successfully created."
        self.assertTrue(server._claims_work_without_tools(text, []))
        self.assertFalse(server._claims_work_without_tools(text, [{"tool": "write_file"}]))

    def test_plain_answer_is_not_false_success(self):
        self.assertFalse(server._claims_work_without_tools("Tailscale is a mesh VPN.", []))


class ExecutiveContextTests(unittest.TestCase):
    """Rolling C4 summary is bounded and only injected for compacted sessions."""

    def test_summary_updates_and_is_bounded(self):
        sid = "exec-summary-test"
        with server._db() as conn:
            conn.execute("DELETE FROM session_summaries WHERE session_id=?", (sid,))
        server._update_session_summary(sid, "Keep the original colors. Use CSS only.", {
            "tool_results": [{"tool": "write_file", "arguments": {"path": "/home/snow/site/index.html"}}],
            "actions": ["write_file(/home/snow/site/index.html)"],
            "execution_status": "tools_invoked",
        })
        with server._db() as conn:
            row = conn.execute("SELECT summary FROM session_summaries WHERE session_id=?", (sid,)).fetchone()
        self.assertIsNotNone(row)
        self.assertIn("Constraints:", row[0])
        self.assertIn("index.html", row[0])
        self.assertLessEqual(len(row[0]), 1400)
        with server._db() as conn:
            conn.execute("DELETE FROM session_summaries WHERE session_id=?", (sid,))


class WebsiteScaffoldTests(unittest.TestCase):
    """Explicit website builds get real files even when the model emits none."""

    def test_scaffold_writes_three_verified_files(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            records = server._scaffold_website(tmp)
        self.assertEqual(len(records), 3)
        self.assertEqual([Path(r["arguments"]["path"]).name for r in records],
                         ["index.html", "styles.css", "README.md"])
        self.assertTrue(all(r["data"]["fallback_scaffold"] for r in records))


class LaunchApplicationTests(unittest.TestCase):
    """Open-on-PC uses xdg-open for real absolute file paths."""

    @unittest.skipUnless(pa.IS_LINUX, "xdg-open is Linux-specific")
    def test_absolute_file_path_uses_xdg_open(self):
        import tempfile
        from unittest.mock import MagicMock, patch
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "index.html"
            target.write_text("<html></html>")
            fake_proc = MagicMock()
            fake_proc.poll.return_value = None
            fake_proc.pid = 4242
            with patch.object(server.shutil, "which",
                              side_effect=lambda name: "/usr/bin/xdg-open" if name == "xdg-open" else None),                  patch.object(server.subprocess, "Popen", return_value=fake_proc) as popen:
                result = server.launch_application(str(target))
        self.assertEqual(result.get("status"), "launched")
        self.assertEqual(popen.call_args[0][0], ["/usr/bin/xdg-open", str(target)])


class InitDbSideEffectTests(unittest.TestCase):
    """init_db (and therefore importing server) must not interrupt live jobs."""

    def test_init_db_preserves_running_chat_requests(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(server, "DB_FILE", str(Path(tmp) / "side-effect.db")):
                server.init_db()
                with server._db() as conn:
                    conn.execute(
                        "INSERT INTO chat_requests(request_id,session_id,payload_hash,payload_json,status,created_at,updated_at) "
                        "VALUES('r1','s1','h','{}','running','now','now')"
                    )
                    conn.commit()
                server.init_db()
                with server._db() as conn:
                    row = conn.execute("SELECT status FROM chat_requests WHERE request_id='r1'").fetchone()
        self.assertEqual(row[0], "running")


class WebVerificationTests(unittest.IsolatedAsyncioTestCase):
    """Written HTML/JS files get inline structure/syntax checks."""

    async def test_html_and_js_checks(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            html = Path(tmp) / "index.html"
            js = Path(tmp) / "app.js"
            html.write_text("<html><body><h1>Hello</h1></body></html>")
            js.write_text("const x = 1;\n")
            checks = await server._verify_written_web_files([
                {"tool": "write_file", "arguments": {"path": str(html)}},
                {"tool": "write_file", "arguments": {"path": str(js)}},
            ])
        self.assertEqual(len(checks), 2)
        self.assertTrue(all(c["exit_code"] == 0 for c in checks))


class WebsiteCompletionTests(unittest.TestCase):
    """Partial website work is completed without overwriting existing files."""

    def test_missing_files_added_existing_preserved(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            existing = Path(tmp) / "index.html"
            existing.write_text("<html><body>custom</body></html>")
            added = server._complete_website_files(tmp)
            self.assertEqual(len(added), 2)
            self.assertEqual([Path(a["arguments"]["path"]).name for a in added],
                             ["styles.css", "README.md"])
            self.assertEqual(existing.read_text(), "<html><body>custom</body></html>")


class ActionBudgetTests(unittest.TestCase):
    """Action jobs get a larger generation budget and more turns than chat."""

    def test_action_budget_is_larger_than_chat(self):
        self.assertGreater(server.OLLAMA_NUM_PREDICT_ACTION, server.OLLAMA_NUM_PREDICT)

    def test_turn_budget_helper(self):
        self.assertEqual(server._chat_turn_budget("create a website with css"), 16)
        self.assertEqual(server._chat_turn_budget("fix the file at /home/snow/a.py"), 10)
        self.assertEqual(server._chat_turn_budget("What is Tailscale?"), 6)


class FastWebsiteRoutingTests(unittest.TestCase):
    """Simple HTML/CSS sites use the fast model; complex sites stay on strong."""

    def test_simple_site_routes_fast(self):
        available = ["qwen2.5-coder:1.5b", "qwen3.5:4b"]
        prompt = "create a website with css and a readme on desktop"
        self.assertTrue(server._is_simple_website_request(prompt))
        model, fast = server.select_chat_model("qwen3.5:4b", prompt, True, [], available,
                                               simple_code=server._is_simple_website_request(prompt))
        self.assertEqual(model, "qwen3.5:4b")
        self.assertFalse(fast)
        with patch.object(server, "FAST_ACTION_ROUTING", True):
            model, fast = server.select_chat_model("qwen3.5:4b", prompt, True, [], available,
                                                   simple_code=True)
        self.assertEqual(model, "qwen2.5-coder:1.5b")
        self.assertTrue(fast)

    def test_complex_site_stays_strong(self):
        for prompt in ("build a react website with a backend and database",
                       "create a full-stack site with auth"):
            self.assertFalse(server._is_simple_website_request(prompt))
            model, fast = server.select_chat_model("qwen3.5:4b", prompt, True, [],
                                                   ["qwen2.5-coder:1.5b", "qwen3.5:4b"],
                                                   simple_code=server._is_simple_website_request(prompt))
            self.assertEqual(model, "qwen3.5:4b")
            self.assertFalse(fast)

    def test_json_tool_prose_detected(self):
        self.assertTrue(server._looks_like_json_tool_call(
            '```json\n{"name": "write_file", "arguments": {"path": "/tmp/a"}}\n```'))
        self.assertFalse(server._looks_like_json_tool_call("Tailscale is a VPN."))

    def test_auto_queue_uses_requested_desktop_folder(self):
        with tempfile.TemporaryDirectory() as home:
            desktop = os.path.join(home, "Desktop")
            folder = os.path.join(desktop, "qa-js-website")
            prompt = (
                f"Build a complete static JavaScript website in the existing folder {folder}. "
                f"Use write_file to create {folder}/index.html and {folder}/app.js, then verify."
            )
            with patch.object(server, "HOME_DIR", home):
                workspace = server._auto_queue_workspace(prompt)
                self.assertEqual(os.path.realpath(workspace), os.path.realpath(folder))
                files = server._auto_queue_files(prompt, workspace)
                resolved_files = [os.path.realpath(f) for f in files]
                self.assertIn(os.path.realpath(os.path.join(folder, "index.html")), resolved_files)
                self.assertIn(os.path.realpath(os.path.join(folder, "app.js")), resolved_files)
                commands = server._auto_queue_verify_commands(prompt, workspace)
                self.assertTrue(any("index.html" in command for command in commands))
                self.assertTrue(any(command.startswith("test -d ") for command in commands))

    def test_chat_delegated_tasks_are_autonomous(self):
        self.assertTrue(server._is_autonomous_chat_task({"parent_task_id": "chat-abc"}))
        self.assertFalse(server._is_autonomous_chat_task({"parent_task_id": ""}))
        self.assertFalse(server._is_autonomous_chat_task({}))

    def test_large_fullstack_prompt_is_predelegated(self):
        small = "Build a simple website with an index.html and styles.css."
        self.assertFalse(server._should_predelegate_website(small))
        big = ("Build a complete full-stack website with a backend, database, and API. "
               + "Add a polished responsive interface and useful sample data. " * 20)
        self.assertTrue(server._should_predelegate_website(big))

    def test_long_horizon_benchmark_is_predelegated_with_week_budget(self):
        prompt = (
            "Persistent chunk-resumable agent inside /home/agent-eval. Build a benchmark suite "
            "across local Ollama models. Phase 1 inventory models and write suite.json. "
            "Phase 2 create runner.py and record results.jsonl. Phase 3 run evaluations and "
            "write summary.csv and MODEL_EVAL.md. Phase 4 update AGENT_STATE.md and "
            "FINAL_REPORT.md. Work across multiple days and persist CHUNK_HANDOFF state. "
            "Verify every generated artifact, record failures, resume after each checkpoint, "
            "aggregate measurements, and produce a final ranked recommendation report."
        )
        self.assertTrue(server._is_long_horizon_request(prompt))
        self.assertTrue(server._should_predelegate_long_task(prompt))
        args = server._auto_queue_task_args(prompt, "req-long")
        self.assertEqual(args["max_seconds"], min(604800, server.SOFTWARE_TASK_MAX_SECONDS))
        self.assertIn("long multi-phase task", args["objective"])

    def test_named_prompt_paths_ignore_prose_and_urls(self):
        prompt = "Check mixed-script/RTL, tool/JSON, coding/debugging, and query /api/tags."
        self.assertEqual(server._named_prompt_paths(prompt), [])

    def test_named_prompt_paths_keep_workspace_and_drop_file_leaf(self):
        prompt = "Write /home/agent-eval/artifacts/summary.csv and /home/agent-eval/AGENT_STATE.md."
        paths = server._named_prompt_paths(prompt)
        self.assertIn("/home/agent-eval/artifacts", paths)
        self.assertIn("/home/agent-eval", paths)

    def test_auto_queue_tracks_bare_benchmark_deliverable_names(self):
        prompt = (
            "Create MODEL_EVAL.md, results.jsonl, summary.csv, suite.json, runner.py, "
            "AGENT_STATE.md, and FINAL_REPORT.md in /home/agent-eval."
        )
        workspace = "/home/agent-eval"
        files = server._auto_queue_files(prompt, workspace)
        for name in ("MODEL_EVAL.md", "results.jsonl", "summary.csv", "suite.json",
                     "runner.py", "AGENT_STATE.md", "FINAL_REPORT.md"):
            self.assertIn(os.path.join(workspace, name), files)

    def test_small_context_task_prompt_preserves_all_deliverables(self):
        deliverables = (
            "MODEL_EVAL.md results.jsonl summary.csv suite.json runner.py "
            "AGENT_STATE.md FINAL_REPORT.md"
        )
        objective = (
            "Build a benchmark suite in /home/agent-eval. "
            + "Run multiple models and persist all phase state. " * 140
            + f"Create these required deliverables: {deliverables}. "
            + "Persist CHUNK_HANDOFF and report BLOCKED if Ollama is unavailable."
        )
        with tempfile.TemporaryDirectory() as workspace:
            task = {
                "task_id": "t-context", "objective": objective, "workspace": workspace,
                "worktree_path": None, "acceptance_criteria": [], "verify_commands": [],
                "plan": ["Implement benchmark"], "agent_role": "auto", "steps_used": 1,
                "max_steps": 240, "phase": "implementation", "checkpoint": {},
            }
            with patch.object(server, "_task_recent_events", return_value=[]), \
                    patch.object(server, "_task_files_status", return_value=([], [])):
                prompt = server._task_prompt(task, prompt_chars=1800)
            tools = server._fit_tools_to_context(
                server._task_tool_schemas(False), "gemma4-agent:latest", "system", [])
            fitted = server._fit_task_prompt(prompt, "gemma4-agent:latest", "system", tools)
        for name in deliverables.split():
            self.assertIn(name, fitted)
        self.assertIn("TASK_OBJECTIVE.md", fitted)

    def test_auto_queue_task_args_verify_running_app(self):
        with tempfile.TemporaryDirectory() as home:
            desktop = os.path.join(home, "Desktop")
            folder = os.path.join(desktop, "qa-fullstack")
            prompt = (
                f"Build a full-stack website in {folder} with server.py and static/index.html. "
                f"Then run it on a free port and verify the health endpoint."
            )
            with patch.object(server, "HOME_DIR", home):
                args = server._auto_queue_task_args(prompt, "req-123")
            self.assertEqual(os.path.realpath(args["workspace"]), os.path.realpath(folder))
            self.assertEqual(args["parent_task_id"], "chat-req-123")
            self.assertTrue(any(command.startswith("bash ") and "run.sh" in command
                                for command in args["verify_commands"]))
            self.assertIn("free TCP port", args["objective"])

    def test_fallback_plan_lists_requested_files(self):
        folder = "/home/snow/Desktop/qa-fallback"
        task = {
            "objective": f"Build a website in {folder}. Create {folder}/server.py and {folder}/static/index.html.",
            "workspace": folder,
            "acceptance_criteria": ["The app works."],
            "checkpoint": {},
        }
        plan = server._fallback_software_task_plan(task)
        self.assertIn("server.py", plan[1])
        self.assertIn("index.html", plan[1])
        self.assertFalse(plan[0].lower().startswith("inspect"))

    def test_task_prompt_forces_write_after_read_only_streak(self):
        folder = "/home/snow/Desktop/qa-guard"
        task = {
            "task_id": "t-guard",
            "objective": f"Build a website in {folder}. Create {folder}/server.py.",
            "workspace": folder,
            "worktree_path": None,
            "acceptance_criteria": [],
            "verify_commands": [],
            "agent_role": "auto",
            "plan": ["Create files."],
            "steps_used": 3,
            "max_steps": 36,
            "phase": "implementation",
            "checkpoint": {"read_only_streak": 3},
        }
        with patch.object(server, "_task_recent_events", return_value=[]):
            prompt = server._task_prompt(task)
        self.assertIn("STOP INSPECTING", prompt)
        self.assertIn("write_file", prompt)
        self.assertIn(f"{folder}/server.py", prompt)

    def test_task_prompt_omits_guard_without_streak(self):
        folder = "/home/snow/Desktop/qa-noguard"
        task = {
            "task_id": "t-noguard",
            "objective": f"Build a website in {folder}. Create {folder}/server.py.",
            "workspace": folder,
            "worktree_path": None,
            "acceptance_criteria": [],
            "verify_commands": [],
            "agent_role": "auto",
            "plan": ["Create files."],
            "steps_used": 3,
            "max_steps": 36,
            "phase": "implementation",
            "checkpoint": {"read_only_streak": 0},
        }
        with patch.object(server, "_task_recent_events", return_value=[]):
            prompt = server._task_prompt(task)
        self.assertNotIn("STOP INSPECTING", prompt)

    def test_task_prompt_keeps_latest_resume_instruction_persistent(self):
        instruction = "Run Ollama inventory now; do not reread AGENT_STATE.md."
        task = {
            "task_id": "t-resume-instruction",
            "objective": "Build benchmark deliverables.",
            "workspace": "/tmp/agent-eval",
            "worktree_path": None,
            "acceptance_criteria": [],
            "verify_commands": [],
            "agent_role": "auto",
            "plan": ["Inspect state first", "Inventory models"],
            "steps_used": 14,
            "max_steps": 240,
            "phase": "implementation",
            "checkpoint": {"resume_instruction": instruction},
        }
        with patch.object(server, "_task_recent_events", return_value=[]):
            prompt = server._task_prompt(task)
        self.assertIn(instruction, prompt)
        self.assertLess(prompt.index(instruction), prompt.index("Objective:"))

    def test_task_files_status_uses_disk_not_model_memory(self):
        with tempfile.TemporaryDirectory() as workspace:
            server_file = os.path.join(workspace, "server.py")
            index_file = os.path.join(workspace, "static", "index.html")
            Path(server_file).write_text("# done\n", encoding="utf-8")
            task = {"objective": "", "workspace": workspace, "worktree_path": None}
            with patch.object(server, "_auto_queue_files", return_value=[server_file, index_file]):
                existing, missing = server._task_files_status(task)
                self.assertEqual(existing, [server_file])
                self.assertEqual(missing, [index_file])

    def test_suppressed_rewrite_only_for_done_file_while_missing(self):
        with tempfile.TemporaryDirectory() as workspace:
            server_file = os.path.join(workspace, "server.py")
            index_file = os.path.join(workspace, "static", "index.html")
            Path(server_file).write_text("# done\n", encoding="utf-8")
            task = {"objective": "", "workspace": workspace, "worktree_path": None}
            with patch.object(server, "_auto_queue_files", return_value=[server_file, index_file]):
                reason = server._suppressed_rewrite_reason(task, server_file, workspace)
                self.assertIn("WRITE SUPPRESSED", reason)
                self.assertIn(index_file, reason)
                # Relative spelling of the same done file is suppressed too.
                self.assertIn("WRITE SUPPRESSED", server._suppressed_rewrite_reason(task, "server.py", workspace))
                # The missing file itself is never suppressed.
                self.assertEqual(server._suppressed_rewrite_reason(task, index_file, workspace), "")
            # Once nothing is missing, repairs may rewrite a done file again.
            Path(index_file).parent.mkdir(parents=True, exist_ok=True)
            Path(index_file).write_text("<html></html>\n", encoding="utf-8")
            with patch.object(server, "_auto_queue_files", return_value=[server_file, index_file]):
                self.assertEqual(server._suppressed_rewrite_reason(task, server_file, workspace), "")

    def test_rescue_verification_due_only_after_check_loop_with_all_files(self):
        with tempfile.TemporaryDirectory() as workspace:
            server_file = os.path.join(workspace, "server.py")
            index_file = os.path.join(workspace, "static", "index.html")
            Path(server_file).write_text("# done\n", encoding="utf-8")
            base = {"objective": "", "workspace": workspace, "worktree_path": None}
            with patch.object(server, "_auto_queue_files", return_value=[server_file, index_file]):
                # A requested file is still missing: never rescue early.
                task = {**base, "checkpoint": {"check_streak": 9, "rescue_attempts": 0}}
                self.assertFalse(server._rescue_verification_due(task))
                Path(index_file).parent.mkdir(parents=True, exist_ok=True)
                Path(index_file).write_text("<html></html>\n", encoding="utf-8")
                # All files exist but the model has not looped on checks yet.
                task = {**base, "checkpoint": {"check_streak": 4, "rescue_attempts": 0}}
                self.assertFalse(server._rescue_verification_due(task))
                # Looping on checks with everything on disk: rescue is due.
                task = {**base, "checkpoint": {"check_streak": 5, "rescue_attempts": 0}}
                self.assertTrue(server._rescue_verification_due(task))
                # Rescue attempts are bounded.
                task = {**base, "checkpoint": {"check_streak": 9, "rescue_attempts": 6}}
                self.assertFalse(server._rescue_verification_due(task))

    def test_effective_verification_command_uses_jitless_node_check(self):
        self.assertEqual(
            server._effective_verification_command("node --check /tmp/app.js"),
            "node --jitless --check /tmp/app.js",
        )
        self.assertEqual(
            server._effective_verification_command("node --version"),
            "node --version",
        )
        self.assertEqual(
            server._effective_verification_command("test -f /tmp/app.js"),
            "test -f /tmp/app.js",
        )
        folder = "/home/snow/Desktop/qa-jitless"
        prompt = f"Build a website in {folder}. Create {folder}/static/app.js and run it on a port."
        commands = server._auto_queue_verify_commands(prompt, folder)
        self.assertTrue(any(command.startswith("node --jitless --check ") for command in commands))

    def test_task_prompt_orders_first_missing_file_not_done_file(self):
        with tempfile.TemporaryDirectory() as workspace:
            server_file = os.path.join(workspace, "server.py")
            index_file = os.path.join(workspace, "static", "index.html")
            Path(server_file).write_text("# done\n", encoding="utf-8")
            task = {
                "task_id": "t-missing",
                "objective": "Build things.",
                "workspace": workspace,
                "worktree_path": None,
                "acceptance_criteria": [],
                "verify_commands": [],
                "agent_role": "auto",
                "plan": ["Create files."],
                "steps_used": 4,
                "max_steps": 36,
                "phase": "implementation",
                "checkpoint": {"read_only_streak": 2},
            }
            with patch.object(server, "_auto_queue_files", return_value=[server_file, index_file]), \
                    patch.object(server, "_task_recent_events", return_value=[]):
                prompt = server._task_prompt(task)
        self.assertIn("STOP INSPECTING", prompt)
        self.assertIn(f"Your next write_file MUST create {index_file}", prompt)
        self.assertIn(f"MUST be write_file creating {index_file}", prompt)
        self.assertNotIn(f"MUST be write_file creating {server_file}", prompt)

    def test_task_prompt_caps_read_file_history_body(self):
        folder = "/home/snow/Desktop/qa-history"
        task = {
            "task_id": "t-history",
            "objective": f"Build a website in {folder}. Create {folder}/server.py.",
            "workspace": folder,
            "worktree_path": None,
            "acceptance_criteria": [],
            "verify_commands": [],
            "agent_role": "auto",
            "plan": ["Create files."],
            "steps_used": 3,
            "max_steps": 36,
            "phase": "implementation",
            "checkpoint": {"read_only_streak": 0},
        }
        events = [{
            "event_type": "tool_result",
            "message": "read_file completed; output 12082 characters.",
            "data_json": json.dumps({"detail": "X" * 5000}),
        }]
        with patch.object(server, "_task_recent_events", return_value=events):
            prompt = server._task_prompt(task)
        self.assertNotIn("X" * 400, prompt)


class MissedActionTests(unittest.TestCase):
    """Website follow-ups with edit verbs are actions, not chat."""

    def test_website_followups_are_actions(self):
        for prompt in (
            "include a login page with routing",
            "upgrades the website that you already made",
            "make a json and more buttons, login page with routing to it",
        ):
            with self.subTest(prompt=prompt):
                self.assertTrue(server._requires_pc_action(prompt))
                self.assertEqual(
                    server.select_chat_model("qwen3.5:4b", prompt, True, [],
                                             ["qwen2.5-coder:1.5b", "qwen3.5:4b"])[0],
                    "qwen3.5:4b")

    def test_fake_summary_detected_without_tools(self):
        fake = "**Remote Execution Summary:**\n- `write_file(/home/snow/site/index.html)`\nDone."
        self.assertTrue(server._claims_work_without_tools(fake, []))
        self.assertFalse(server._claims_work_without_tools(fake, [{"tool": "write_file"}]))


class NextBatchTests(unittest.TestCase):
    """Readme edits are actions; final answers carry a compact verified-change block."""

    def test_readme_edit_is_action(self):
        for prompt in ("update the readme accordingly to what has done",
                       "update the documentation", "write a README.md"):
            with self.subTest(prompt=prompt):
                self.assertTrue(server._requires_pc_action(prompt))

    def test_changes_summary_is_clean(self):
        summary = server._build_changes_summary([
            {"tool": "write_file", "arguments": {"path": "/home/snow/site/index.html"}},
            {"tool": "verify_web", "output": "HTML structure OK: /home/snow/site/index.html", "exit_code": 0},
            {"tool": "read_file", "output": "body"},
        ])
        self.assertIn("**Changes verified**", summary)
        self.assertIn("index.html", summary)
        self.assertIn("HTML structure OK", summary)
        self.assertNotIn("## Tool output", summary)
        self.assertEqual(server._build_changes_summary([]), "")


class NoOpAnswerTests(unittest.TestCase):
    """No-op answers never contain narrated work that did not happen."""

    def test_narrated_changes_removed(self):
        fake = "Enhanced the website by updating styles.css with dark mode and new buttons."
        self.assertEqual(server._clean_noop_answer(fake), "")

    def test_short_clarifying_question_kept(self):
        question = "Should I add a dark mode toggle, or a green theme?"
        self.assertEqual(server._clean_noop_answer(question), question)

    def test_not_executed_keeps_the_streamed_answer(self):
        notice = "No PC changes were made: the model did not invoke a change tool."
        merged = server._not_executed_content("I would add a dark mode toggle in styles.css.", notice)
        self.assertTrue(merged.startswith(notice))
        self.assertIn("dark mode toggle", merged)

    def test_not_executed_empty_answer_is_notice_only(self):
        notice = "No PC changes were made: the model did not invoke a change tool."
        self.assertEqual(server._not_executed_content("", notice), notice)

    def test_not_executed_does_not_duplicate_the_notice(self):
        notice = "No PC changes were made: the model did not invoke a change tool."
        already = notice + "\n\nExtra detail."
        self.assertEqual(server._not_executed_content(already, notice), already)


class SessionMemoryV2Tests(unittest.TestCase):
    """Successful work is retained; no-op turns cannot erase it."""

    def test_state_survives_noop_turn(self):
        sid = "mem-v2-test"
        with server._db() as conn:
            conn.execute("DELETE FROM session_state WHERE session_id=?", (sid,))
            conn.execute("DELETE FROM session_turns WHERE session_id=?", (sid,))
        server._update_session_state(sid, "build a site", {
            "tool_results": [{"tool": "write_file", "arguments": {"path": "/home/snow/site/index.html"}}],
            "actions": ["write_file(/home/snow/site/index.html)"],
            "execution_status": "tools_invoked", "assistant_text": "Created index.html",
        }, request_id="r1")
        server._update_session_state(sid, "enhance it", {
            "tool_results": [{"tool": "read_file", "arguments": {"path": "/home/snow/site/index.html"}}],
            "actions": ["read_file(/home/snow/site/index.html)"],
            "execution_status": "not_executed", "assistant_text": "No changes",
        }, request_id="r2")
        state = server.get_session_state(sid)
        self.assertIn("/home/snow/site/index.html", state["files"])
        self.assertIsNotNone(state["last_success"])
        history = server.get_session_history(sid, limit=12)
        self.assertTrue(any(m["role"] == "system" and "Session state" in str(m["content"]) for m in history))
        self.assertTrue(any("build a site" in str(m.get("content")) for m in history))
        with server._db() as conn:
            conn.execute("DELETE FROM session_state WHERE session_id=?", (sid,))
            conn.execute("DELETE FROM session_turns WHERE session_id=?", (sid,))


class CloudAdapterTests(unittest.TestCase):
    """Cloud model names and catalog injection are opt-in and env-driven."""

    def test_model_name_detection(self):
        with patch.object(server, "CLOUD_ENABLED", True):
            self.assertTrue(server._is_cloud_model("cloud:fast"))
            self.assertTrue(server._is_cloud_model("cloud:strong"))
            self.assertFalse(server._is_cloud_model("qwen3.5:4b"))

    def test_catalog_injection(self):
        with patch.object(server, "CLOUD_ENABLED", True),              patch.object(server, "CLOUD_FAST_MODEL", "test-fast"),              patch.object(server, "CLOUD_STRONG_MODEL", "test-strong"):
            catalog = server._with_cloud_models({"models": []})
        names = [m.get("name") for m in catalog["models"]]
        self.assertIn("cloud:fast", names)
        self.assertIn("cloud:strong", names)


class VersionEndpointTests(unittest.TestCase):
    """Release metadata endpoint is stable and safe."""

    def test_version_shape(self):
        result = server.api_version()
        self.assertEqual(result["name"], "agent-bridge")
        self.assertEqual(result["version"], "1.0.0")
        self.assertIsInstance(result["cloud_enabled"], bool)
        self.assertIsInstance(result["auth_enabled"], bool)


class ReplyLanguageTests(unittest.TestCase):
    """Supported reply languages map to human-readable names."""

    def test_language_map(self):
        names = {
            "he": "Hebrew", "iw": "Hebrew", "ar": "Arabic", "fr": "French",
            "es": "Spanish", "de": "German", "tr": "Turkish", "ru": "Russian",
        }
        self.assertEqual(names.get("he"), "Hebrew")
        self.assertEqual(names.get("ar"), "Arabic")
        self.assertIsNone(names.get("xx"))


class LocalizedAnswerTests(unittest.TestCase):
    """RTL users get a localized marker even if the small model answers in English."""

    def test_hebrew_and_arabic_markers(self):
        self.assertTrue(server._localize_final_answer("Hello", "Hebrew").startswith("תשובה"))
        self.assertTrue(server._localize_final_answer("Hello", "Arabic").startswith("الإجابة"))

    def test_noop_path_is_localized(self):
        result = server._localize_final_answer(
            "No PC changes were made: the model did not invoke a change tool.", "Hebrew")
        self.assertIn("תשובה", result)


class ReplyLanguageNameTests(unittest.TestCase):
    def test_maps_rtl_codes(self):
        self.assertEqual(server._reply_language_name("he"), "Hebrew")
        self.assertEqual(server._reply_language_name("iw"), "Hebrew")
        self.assertEqual(server._reply_language_name("ar"), "Arabic")
        self.assertEqual(server._reply_language_name("xx"), "")


class RTLModelRoutingTests(unittest.TestCase):
    """Hebrew/Arabic chat uses the multilingual local model when available."""

    def setUp(self):
        self.available = ["qwen3.5:4b", "qwen2.5-coder:1.5b", "gemma3:4b"]

    def test_hebrew_and_arabic_route_to_gemma(self):
        for code in ("he", "iw", "ar"):
            model, fast = server.select_chat_model(
                "auto", "Explain VPN", False, [], self.available, language=code)
            self.assertEqual(model, "gemma3:4b")
            self.assertFalse(fast)

    def test_action_job_keeps_strong_model(self):
        model, fast = server.select_chat_model(
            "auto", "write a file", True, [], self.available, language="he")
        self.assertEqual(model, "qwen3.5:4b")
        self.assertFalse(fast)

    def test_image_job_keeps_strong_model(self):
        model, fast = server.select_chat_model(
            "auto", "Look at this", False, ["img"], self.available, language="ar")
        self.assertEqual(model, "qwen3.5:4b")
        self.assertFalse(fast)

    def test_fallback_when_gemma_not_installed(self):
        model, fast = server.select_chat_model(
            "auto", "Explain VPN", False, [], ["qwen3.5:4b", "qwen2.5-coder:1.5b"],
            language="he")
        self.assertEqual(model, "qwen2.5-coder:1.5b")
        self.assertTrue(fast)

    def test_english_and_explicit_model_unchanged(self):
        model, fast = server.select_chat_model(
            "auto", "Hello", False, [], self.available, language="en")
        self.assertEqual(model, "qwen2.5-coder:1.5b")
        self.assertTrue(fast)
        model, _ = server.select_chat_model(
            "llama3.2:3b", "Explain VPN", False, [], self.available, language="he")
        self.assertEqual(model, "llama3.2:3b")


class TokenEfficiencyTests(unittest.TestCase):
    """Phase 1 token-savings guards."""

    def test_tool_result_history_compaction(self):
        messages = [
            {"role": "user", "content": "do the work"},
            {"role": "assistant", "tool_calls": [{"id": "c1"}]},
            {"role": "tool", "tool_name": "read_file", "tool_call_id": "c1",
             "content": "line one\n" + "x" * 3000},
            {"role": "assistant", "tool_calls": [{"id": "c2"}]},
            {"role": "tool", "tool_name": "write_file", "tool_call_id": "c2",
             "content": "wrote 100 chars\n" + "y" * 3000},
        ]
        compact = server._compact_tool_history(messages, keep_recent=1)
        self.assertEqual(compact[0], messages[0])
        self.assertIn("[tool output compacted]", compact[2]["content"])
        self.assertLess(len(compact[2]["content"]), 250)
        self.assertEqual(compact[2]["tool_call_id"], "c1")
        self.assertEqual(compact[4], messages[4])
        self.assertEqual(len(messages[2]["content"]), 3000 + len("line one\n"))

    def test_compact_tool_schemas_keep_structure_and_shrink(self):
        full = server._select_tools_impl("Write a file", "full")
        with patch.object(server, "MINIMAL_TOOL_SCHEMAS_ENABLED", True):
            compact = server.select_tools("Write a file", "full")
        self.assertEqual([t["function"]["name"] for t in compact],
                         [t["function"]["name"] for t in full])
        for before, after in zip(full, compact):
            self.assertEqual(before["function"]["parameters"].get("required"),
                             after["function"]["parameters"].get("required"))
        before_chars = sum(len(json.dumps(t)) for t in full)
        after_chars = sum(len(json.dumps(t)) for t in compact)
        self.assertLess(after_chars, before_chars * 0.75)

    def test_env_flag_parsing(self):
        with patch.dict(os.environ, {"AB_FLAG": "0"}):
            self.assertFalse(server._env_flag("AB_FLAG"))
        with patch.dict(os.environ, {"AB_FLAG": "off"}):
            self.assertFalse(server._env_flag("AB_FLAG"))
        with patch.dict(os.environ, {"AB_FLAG": "1"}):
            self.assertTrue(server._env_flag("AB_FLAG"))
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(server._env_flag("AB_FLAG"))

    def test_redact_hides_org_ids_and_endpoints(self):
        safe = server._redact("429 org_abc123 at http://100.67.1.2:8081")
        self.assertNotIn("org_abc123", safe)
        self.assertNotIn("100.67.1.2", safe)

    def test_task_model_never_uses_rtl_chat_model(self):
        available = ["qwen3.5:4b", "gemma3:4b"]
        self.assertEqual(server._select_task_model("gemma3:4b", available), "qwen3.5:4b")

    def test_rtl_model_has_no_tool_support(self):
        self.assertFalse(server._model_supports_tools("gemma3:4b"))
        self.assertTrue(server._model_supports_tools("qwen3.5:4b"))

    def test_token_stats_accumulate_across_turns(self):
        totals = {"prompt": 0, "eval": 0}
        server._add_token_stats(totals, {"prompt_eval_count": 120, "eval_count": 30})
        server._add_token_stats(totals, {"prompt_eval_count": 80, "eval_count": 20})
        self.assertEqual(totals, {"prompt": 200, "eval": 50})
        server._add_token_stats(totals, {})
        self.assertEqual(totals, {"prompt": 200, "eval": 50})

    def test_tool_excerpt_default_is_bounded(self):
        value = server._safe_tool_excerpt("x" * 9000)
        self.assertLessEqual(len(value), 2100)
        self.assertIn("truncated", value)

    def test_action_footer_reports_failure_risk(self):
        footer = server._action_footer("tools_invoked", [{"tool": "run_command", "exit_code": 1}])
        self.assertIn("Skipped:", footer)
        self.assertIn("failed", footer)
        clean = server._action_footer("tools_invoked", [{"tool": "write_file", "exit_code": 0}])
        self.assertIn("no failed tool result", clean)

    def test_action_guide_is_short(self):
        self.assertIn("reuse", server.PONYTAIL_GUIDE)
        self.assertIn("smallest complete change", server.PONYTAIL_GUIDE)
        self.assertLess(len(server.PONYTAIL_GUIDE), 220)
        footer = server._action_footer("tools_invoked", [])
        self.assertIn("Skipped:", footer)
        self.assertIn("Risk:", footer)


class CloudNormalizerTests(unittest.TestCase):
    """Cloud payloads must satisfy strict OpenAI Chat Completions validation."""

    def test_tools_normalized(self):
        tools = server._cloud_tools([
            {"type": "function", "function": {"name": "write_file", "description": "write",
                                              "parameters": {"type": "object", "properties": {}}}},
            {"type": "function", "function": {}},
        ])
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]["function"]["name"], "write_file")
        self.assertEqual(tools[0]["type"], "function")

    def test_messages_normalized(self):
        messages = server._cloud_messages([
            {"role": "user", "content": "hi"},
            {"role": "assistant", "tool_calls": [
                {"id": "call_1", "function": {"name": "write_file", "arguments": {"path": "/tmp/a"}}}
            ]},
            {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
        ], {"write_file"})
        self.assertEqual(messages[1]["tool_calls"][0]["function"]["arguments"], '{"path": "/tmp/a"}')
        self.assertEqual(messages[2]["tool_call_id"], "call_1")
        # Stale tool calls are dropped when the current request has no such tool.
        stale = server._cloud_messages([
            {"role": "assistant", "content": "Earlier answer", "tool_calls": [
                {"id": "call_1", "function": {"name": "write_file", "arguments": {}}}
            ]},
            {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
        ], set())
        self.assertEqual(stale, [{"role": "assistant", "content": "Earlier answer"}])

class StatsClassificationTests(IsolatedDatabaseTestCase):
    def test_not_executed_counts_as_no_change(self):
        import json
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        with self._db() as conn:
            conn.execute(
                "INSERT INTO chat_requests(request_id,idempotency_key,session_id,payload_hash,payload_json,status,response_json,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                ("stats-noop", "stats-noop-key", "s", "h", "{}", "completed",
                 json.dumps({"execution_status": "not_executed"}), now, now),
            )
            conn.execute(
                "INSERT INTO display_ids(entity_id,kind,display_id,prompt_class) VALUES(?,?,?,?)",
                ("stats-noop", "chat", "J-999990", "website"),
            )
            conn.commit()
        result = server.api_stats()
        bucket = result["prompt_classes"].get("website")
        self.assertIsNotNone(bucket)
        self.assertEqual(bucket["no_change"], 1)
        self.assertEqual(bucket["ok"], 0)

    def test_tools_invoked_counts_as_ok(self):
        import json
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        with self._db() as conn:
            conn.execute(
                "INSERT INTO chat_requests(request_id,idempotency_key,session_id,payload_hash,payload_json,status,response_json,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                ("stats-work", "stats-work-key", "s", "h", "{}", "completed",
                 json.dumps({"execution_status": "tools_invoked"}), now, now),
            )
            conn.execute(
                "INSERT INTO display_ids(entity_id,kind,display_id,prompt_class) VALUES(?,?,?,?)",
                ("stats-work", "chat", "J-999991", "file_change"),
            )
            conn.commit()
        bucket = server.api_stats()["prompt_classes"].get("file_change")
        self.assertIsNotNone(bucket)
        self.assertEqual(bucket["ok"], 1)
        self.assertEqual(bucket["no_change"], 0)




class HermesRecoveryCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_resume_hermes_chat_job_cleans_up_without_slot_permit(self):
        import server as srv

        request_id = "hermes-recovery-cleanup-test"
        srv.CHAT_REQUEST_RUNNERS[request_id] = asyncio.current_task()
        srv.HERMES_STOP_REQUESTS.add(request_id)
        outcome = {"status": "completed", "response": "ok"}
        with patch.object(srv.hb, "resume_chat_job", new_callable=AsyncMock, return_value=outcome), \
                patch.object(srv, "_finalize_hermes_chat") as finalize:
            await srv._resume_hermes_chat_job(request_id, {"session_id": "s1"}, "run-1", 1)
        finalize.assert_called_once_with(request_id, {"session_id": "s1"}, outcome)
        self.assertNotIn(request_id, srv.CHAT_REQUEST_RUNNERS)
        self.assertNotIn(request_id, srv.HERMES_STOP_REQUESTS)
if __name__ == "__main__":
    unittest.main()

class GroundedChatHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        db_patch = patch.object(server, "DB_FILE", str(Path(self.tmp.name) / "test.db"))
        db_patch.start()
        self.addCleanup(db_patch.stop)
        server.init_db()
        if hasattr(server, '_RATE_LIMIT_STORE'):
            server._RATE_LIMIT_STORE.clear()
        transport = httpx.ASGITransport(app=server.app)
        self.client = httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1", timeout=httpx.Timeout(10.0, connect=2.0))

    async def asyncTearDown(self):
        await self.client.aclose()
        self.tmp.cleanup()

    async def _post_chat(self, prompt):
        with patch.object(server, "get_system_stats", return_value={"cpu_percent": 12.3, "memory": {"percent": 45.0}, "disks": []}), \
             patch.object(server, "run_command", new_callable=AsyncMock, return_value={"ok": True, "stdout": "ok", "stderr": "", "exit_code": 0, "timed_out": False, "error": None}), \
             patch.object(server, "list_processes", new_callable=AsyncMock, return_value={"ok": True, "processes": []}), \
             patch.object(server, "read_file", new_callable=AsyncMock, return_value={"ok": True, "content": "hello", "error": None}), \
             patch.object(server, "get_server_logs", return_value={"logs": "line1\\nline2"}), \
             patch.object(server, "get_tags", return_value={"models": [{"name": "qwen3.5:4b"}]}), \
             patch.object(server, "manage_service", return_value={"status": "active"}):
            return await self.client.post("/api/chat", json={"session_id": "s1", "prompt": prompt})

    async def test_grounded_status_request_returns_tool_backed_response(self):
        r = await self._post_chat("What is the current system CPU and memory status? Use tools if needed and answer briefly.")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data.get("grounded_by_tool"))
        self.assertEqual(data.get("model_route"), "deterministic-status")
        self.assertEqual(data.get("route_reason"), "grounded_live_status")
        self.assertIn("get_system_status()", data.get("actions") or [])
        self.assertTrue(data.get("tool_results"))

    async def test_grounded_jobs_request_returns_jobs_tool(self):
        r = await self._post_chat("show recent jobs status")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data.get("grounded_by_tool"))
        self.assertIn("jobs_snapshot(limit=8)", data.get("actions") or [])

    async def test_grounded_logs_request_returns_logs_tool(self):
        r = await self._post_chat("show recent server logs")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data.get("grounded_by_tool"))
        self.assertIn("get_server_logs(lines=40)", data.get("actions") or [])

    async def test_grounded_processes_request_returns_processes_tool(self):
        with patch.object(server, "get_system_stats", return_value={"cpu_percent": 12.3, "memory": {"percent": 45.0}, "disks": []}), \
             patch.object(server, "list_processes", new_callable=AsyncMock, return_value={"processes": []}):
            r = await self._post_chat("What processes are currently running?")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data.get("grounded_by_tool"))
        self.assertIn("list_processes()", data.get("actions") or [])

    async def test_grounded_network_request_returns_network_tool(self):
        with patch.object(server, "get_system_stats", return_value={"cpu_percent": 12.3, "memory": {"percent": 45.0}, "disks": []}), \
             patch.object(server, "network_diagnostics_endpoint", return_value={"tailscale": {"backend_state": "ok"}, "addresses": {}}):
            r = await self._post_chat("Is tailscale connected?")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data.get("grounded_by_tool"))
        self.assertIn("network_diagnostics()", data.get("actions") or [])

    async def test_grounded_service_request_returns_service_tool(self):
        with patch.object(server, "get_system_stats", return_value={"cpu_percent": 12.3, "memory": {"percent": 45.0}, "disks": []}), \
             patch.object(server, "manage_service", return_value={"status": "active"}):
            r = await self._post_chat("Is the agent-bridge service running?")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data.get("grounded_by_tool"))
        self.assertTrue(any("manage_service" in str(a) for a in data.get("actions") or []))

    async def test_grounded_ollama_request_returns_ollama_tool(self):
        with patch.object(server, "get_system_stats", return_value={"cpu_percent": 12.3, "memory": {"percent": 45.0}, "disks": []}):
            r = await self._post_chat("Which ollama models are available?")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data.get("grounded_by_tool"))
        self.assertIn("ollama_tags(refresh=False)", data.get("actions") or [])

    async def test_grounded_disk_path_request_returns_disk_tool(self):
        class _DU:
            total = 100
            used = 40
            free = 60

        with patch.object(server, "get_system_stats", return_value={"cpu_percent": 12.3, "memory": {"percent": 45.0}, "disks": []}), \
             patch("shutil.disk_usage", return_value=_DU()):
            r = await self._post_chat("How much disk space is left on /home/snow?")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data.get("grounded_by_tool"))
        self.assertTrue(any("disk_usage" in str(a) for a in data.get("actions") or []))

    async def test_explicit_tool_request_without_tool_run_adds_no_guess_note(self):
        r = await self._post_chat("look up now the latest release notes for the bridge")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertFalse(data.get("grounded_by_tool"))
        self.assertIn("No tools were run", data.get("assistant_text") or data.get("message", {}).get("content") or "")


class CloudChatResultTests(unittest.IsolatedAsyncioTestCase):
    """Cloud routing metadata: cloud success and cloud rate-limit fallback."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        db_patch = patch.object(server, "DB_FILE", str(Path(self.tmp.name) / "test.db"))
        db_patch.start()
        self.addCleanup(db_patch.stop)
        server.init_db()
        if hasattr(server, '_RATE_LIMIT_STORE'):
            server._RATE_LIMIT_STORE.clear()
        transport = httpx.ASGITransport(app=server.app)
        self.client = httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1", timeout=httpx.Timeout(10.0, connect=2.0))

    async def asyncTearDown(self):
        await self.client.aclose()
        self.tmp.cleanup()

    async def test_cloud_success_returns_cloud_route_metadata(self):
        with patch.object(server, "CLOUD_ENABLED", True), \
             patch.object(server, "select_chat_model", return_value=("cloud:fast", False)), \
             patch.object(server, "_post_cloud_chat", new_callable=AsyncMock, return_value=({"content": "CLOUD_OK"}, {"total_duration": 1.0, "load_duration": 2.0, "prompt_eval_count": 3, "eval_count": 4}, None)):
            r = await self.client.post("/api/chat", json={"session_id": "s1", "model": "cloud:fast", "prompt": "Reply with exactly: CLOUD_OK"})
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(data.get("model_route"), "cloud")
        self.assertEqual(data.get("route_reason"), "cloud")
        self.assertIs(data.get("cloud_fallback_used"), False)
        self.assertEqual(data.get("model_used"), "cloud:fast")
        self.assertEqual(data.get("requested_model"), "cloud:fast")

    async def test_cloud_rate_limit_falls_back_to_local_and_marks_fallback(self):
        ollama_result = type("R", (), {"status_code": 200, "text": "{}", "json": lambda self: {"message": {"content": "fallback-ok"}}})()
        with patch.object(server, "CLOUD_ENABLED", True), \
             patch.object(server, "select_chat_model", return_value=("cloud:fast", False)), \
             patch.object(server, "_post_cloud_chat", new_callable=AsyncMock, side_effect=[
                 (None, None, "Rate limit exceeded: 429 Too Many Requests"),
                 ({"content": "fallback-ok"}, {"total_duration": 1.0, "load_duration": 2.0, "prompt_eval_count": 3, "eval_count": 4}, None),
             ]), \
             patch.object(server, "_post_ollama_with_retry", new_callable=AsyncMock, return_value=ollama_result):
            r = await self.client.post("/api/chat", json={"session_id": "s1", "model": "cloud:fast", "prompt": "Reply with exactly: CLOUD_OK"})
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data.get("cloud_fallback_used"))
        self.assertEqual(data.get("route_reason"), "cloud_fallback_local")
        self.assertEqual(data.get("model_used"), "qwen3.5:4b")
        self.assertEqual(data.get("model_route"), "strong")


class ChatJobIdempotencyTests(unittest.IsolatedAsyncioTestCase):
    """Background chat jobs own their chat_requests row; resuming must not 409."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        db_patch = patch.object(server, "DB_FILE", str(Path(self.tmp.name) / "test.db"))
        db_patch.start()
        self.addCleanup(db_patch.stop)
        server.init_db()
        if hasattr(server, "_RATE_LIMIT_STORE"):
            server._RATE_LIMIT_STORE.clear()

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_background_job_can_resume_its_own_idempotency_row(self):
        req = server.ChatReq(session_id="s1", model="cloud:fast", prompt="Reply with exactly: OK")
        payload = server._chat_request_payload(req)
        payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        fingerprint = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
        key = "job-key-self"
        rid = "job-request-self"
        now = datetime.now(timezone.utc).isoformat()
        with server._db() as conn:
            conn.execute(
                "INSERT INTO chat_requests(request_id,idempotency_key,session_id,payload_hash,payload_json,status,created_at,updated_at) "
                "VALUES(?,?,?,?,?,'running',?,?)",
                (rid, key, "s1", fingerprint, payload_json, now, now),
            )
            conn.commit()
        with patch.object(server, "CLOUD_ENABLED", True), \
             patch.object(server, "select_chat_model", return_value=("cloud:fast", False)), \
             patch.object(server, "_post_cloud_chat", new_callable=AsyncMock, return_value=({"content": "OK"}, {"total_duration": 1.0}, None)):
            result = await server.agent_chat(req, idempotency_key=key, stream_request_id=rid)
        self.assertEqual(result.get("model_route"), "cloud")
        self.assertIsNone(result.get("error"))


class ChatJobStreamCursorTests(IsolatedDatabaseTestCase):
    async def test_sse_stream_resumes_after_the_client_cursor(self):
        request_id = "stream-cursor-request"
        now = self._now()
        with self._db() as conn:
            conn.execute(
                "INSERT INTO chat_requests(request_id,idempotency_key,session_id,payload_hash,payload_json,status,updated_at,created_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (request_id, "stream-cursor-key", "s", "h", "{}", "completed", now, now),
            )
            for message in ("first-event", "second-event", "third-event"):
                conn.execute(
                    "INSERT INTO chat_request_events(request_id,event_type,message,created_at) VALUES(?,?,?,?)",
                    (request_id, "token", message, now),
                )
            conn.commit()
            event_ids = [row[0] for row in conn.execute(
                "SELECT event_id FROM chat_request_events WHERE request_id=? ORDER BY event_id",
                (request_id,)).fetchall()]
        self.assertEqual(len(event_ids), 3)
        cursor = event_ids[1]
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=5.0) as client:
            response = await client.get(f"/api/chat/jobs/{request_id}/events/stream?after_id={cursor}")
        self.assertEqual(response.status_code, 200)
        body = response.text
        self.assertIn("third-event", body)
        self.assertIn("event: status", body)
        self.assertNotIn("first-event", body)
        self.assertNotIn("second-event", body)


class LiveStatusIntentTests(unittest.TestCase):
    def test_detects_system_status_question(self):
        from server import _is_live_system_status_request, _live_status_kind
        self.assertTrue(_is_live_system_status_request('What is the current system CPU and memory status?'))
        self.assertEqual(_live_status_kind('What is the current system CPU and memory status?'), 'system')

    def test_detects_process_question(self):
        from server import _is_live_system_status_request, _live_status_kind
        self.assertTrue(_is_live_system_status_request('What processes are using the most CPU right now?'))
        self.assertEqual(_live_status_kind('What processes are using the most CPU right now?'), 'processes')

    def test_detects_network_question(self):
        from server import _is_live_system_status_request, _live_status_kind
        self.assertTrue(_is_live_system_status_request('Is tailscale connected right now?'))
        self.assertEqual(_live_status_kind('Is tailscale connected right now?'), 'network')

    def test_detects_logs_and_service(self):
        from server import _is_live_system_status_request, _live_status_kind
        self.assertTrue(_is_live_system_status_request('show recent agent-bridge server logs'))
        self.assertEqual(_live_status_kind('show recent agent-bridge server logs'), 'logs')
        self.assertTrue(_is_live_system_status_request('is ollama running?'))
        self.assertEqual(_live_status_kind('is ollama running?'), 'service')

    def test_does_not_match_howto(self):
        from server import _is_live_system_status_request
        self.assertFalse(_is_live_system_status_request('How do I check CPU usage on Linux?'))

    def test_detects_ollama_jobs_and_disk_path(self):
        from server import _is_live_system_status_request, _live_status_kind, _extract_path_from_prompt
        self.assertTrue(_is_live_system_status_request('What ollama models are available right now?'))
        self.assertEqual(_live_status_kind('What ollama models are available right now?'), 'ollama')
        self.assertTrue(_is_live_system_status_request('show recent jobs status'))
        self.assertEqual(_live_status_kind('show recent jobs status'), 'jobs')
        self.assertTrue(_is_live_system_status_request('How much disk space is left on /home/snow?'))
        self.assertEqual(_live_status_kind('How much disk space is left on /home/snow?'), 'disk_path')
        self.assertEqual(_extract_path_from_prompt('How much disk space is left on /home/snow?'), '/home/snow')

    def test_explicit_tool_request_detected(self):
        from server import _is_explicit_tool_request, _no_guess_note
        self.assertTrue(_is_explicit_tool_request('What is the current system CPU and memory status? Use tools if needed and answer briefly.'))
        self.assertTrue(_is_explicit_tool_request('check now'))
        self.assertFalse(_is_explicit_tool_request('What is the current system CPU and memory status?'))
        self.assertIn('No tools were run', _no_guess_note())


class DownloadSecurityTests(IsolatedDatabaseTestCase):
    async def asyncSetUp(self):
        transport = httpx.ASGITransport(app=server.app)
        self.client = httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1", timeout=httpx.Timeout(TEST_HTTP_TIMEOUT))
        self.addAsyncCleanup(self.client.aclose)

    async def get(self, url, **kwargs):
        return await asyncio.wait_for(self.client.request("GET", url, **kwargs), timeout=TEST_HTTP_TIMEOUT)

    async def test_download_permission_fallback_requires_confirmation(self):
        target = str(Path(self._temp.name) / "secret.txt")
        Path(target).write_text("top secret", encoding="utf-8")
        real_open = open

        def fake_open(path, mode="r", *args, **kwargs):
            if str(path) == target and "r" in mode:
                raise PermissionError("denied")
            return real_open(path, mode, *args, **kwargs)

        with patch("builtins.open", side_effect=fake_open), patch.object(server, "_run_as_root_python") as run_root:
            response = await self.get("/api/download", params={"path": target})

        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("confirm=true", response.json()["detail"])
        run_root.assert_not_called()

    async def test_download_permission_fallback_runs_only_with_confirmation(self):
        target = str(Path(self._temp.name) / "secret.txt")
        Path(target).write_text("top secret", encoding="utf-8")
        real_open = open

        def fake_open(path, mode="r", *args, **kwargs):
            if str(path) == target and "r" in mode:
                raise PermissionError("denied")
            return real_open(path, mode, *args, **kwargs)

        def fake_root_copy(_code, argv, input_bytes=None, timeout=120):
            # argv: [source, temp_dest] for _ROOT_COPY_FILE_SCRIPT
            Path(argv[1]).write_text("top secret", encoding="utf-8")
            return MagicMock(returncode=0, stdout=b"", stderr=b"")

        with patch("builtins.open", side_effect=fake_open), patch.object(
            server, "_run_as_root_python", side_effect=fake_root_copy
        ) as run_root:
            response = await self.get("/api/download", params={"path": target, "confirm": "true"})

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.text, "top secret")
        run_root.assert_called_once()


class DeleteSecurityTests(IsolatedDatabaseTestCase):
    async def asyncSetUp(self):
        transport = httpx.ASGITransport(app=server.app)
        self.client = httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1", timeout=httpx.Timeout(TEST_HTTP_TIMEOUT))
        self.addAsyncCleanup(self.client.aclose)

    async def delete(self, url, **kwargs):
        return await asyncio.wait_for(self.client.request("DELETE", url, **kwargs), timeout=TEST_HTTP_TIMEOUT)

    async def test_delete_permission_fallback_reports_elevated(self):
        target = str(Path(self._temp.name) / "victim.txt")
        Path(target).write_text("x", encoding="utf-8")
        real_remove = os.remove

        def fake_remove(path):
            if str(path) == target:
                raise PermissionError("denied")
            return real_remove(path)

        with patch("server.os.remove", side_effect=fake_remove), patch.object(
            server, "_run_as_root_python", return_value=MagicMock(returncode=0, stdout=b"", stderr=b"")
        ) as run_root:
            response = await self.delete("/api/file", params={"path": target, "confirm": "true"})

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["elevated"])
        run_root.assert_called_once()

    async def test_delete_permission_fallback_requires_confirmation(self):
        target = str(Path(self._temp.name) / "victim.txt")
        Path(target).write_text("x", encoding="utf-8")

        def fake_remove(path):
            if str(path) == target:
                raise PermissionError("denied")
            return os.remove(path)

        with patch("server.os.remove", side_effect=fake_remove), patch.object(server, "_run_as_root_python") as run_root:
            response = await self.delete("/api/file", params={"path": target})

        self.assertEqual(response.status_code, 409, response.text)
        run_root.assert_not_called()


class AgentContinuationAndPathToolsTests(IsolatedDatabaseTestCase):
    def test_start_doing_it_is_action_and_continuation(self):
        for prompt in ("start doing it", "do this", "execute this", "run it", "continue doing it"):
            with self.subTest(prompt=prompt):
                self.assertTrue(server._requires_pc_action(prompt))
                self.assertTrue(server._is_action_continuation(prompt))

    def test_direct_mode_selects_read_tools_for_pc_path(self):
        tools = server._select_tools_impl(
            "this _Saved on the PC: /home/snow/agent-workspace/paper-you-are-operating-as-a-persistent-chunk--d4abdb61.md_",
            "direct",
        )
        names = [t["function"]["name"] for t in tools]
        self.assertIn("read_file", names)
        self.assertIn("list_files", names)

    def test_claims_work_ignores_echoed_user_saved_path(self):
        user_prompt = "this _Saved on the PC: /home/snow/agent-workspace/paper-abc.md_"
        reply = "The file `/home/snow/agent-workspace/paper-abc.md` has been saved on your PC. What would you like me to do with it?"
        self.assertFalse(server._claims_work_without_tools(reply, [], user_prompt))
        self.assertTrue(server._claims_work_without_tools("Successfully created /home/snow/out.txt.", [], user_prompt))

    async def test_path_followup_after_start_doing_it_gets_tools_and_action_prompt(self):
        sid = "followup-path-session"
        server.reset_session_data(sid)
        with server._db() as conn:
            conn.execute(
                "INSERT INTO session_turns(session_id,request_id,user_intent,tool_summary,answer,succeeded,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (sid, "r0", "start doing it", "", "Please specify what you would like me to start doing.", 0, self._now()),
            )
            conn.commit()
        payloads = []

        async def fake_ollama(client, url, payload):
            payloads.append(payload)
            if len(payloads) == 1:
                return type("R", (), {
                    "status_code": 200,
                    "text": "{}",
                    "json": lambda self: {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [{"function": {"name": "write_file", "arguments": {"path": "/tmp/a.txt", "content": "ok"}}}],
                        }
                    },
                })()
            return type("R", (), {
                "status_code": 200,
                "text": "{}",
                "json": lambda self: {"message": {"role": "assistant", "content": "Wrote /tmp/a.txt."}},
            })()

        req = server.ChatReq(
            session_id=sid,
            model="gemma4-agent:latest",
            tool_mode="direct",
            prompt="this _Saved on the PC: /home/snow/agent-workspace/p.md_",
        )
        with patch.object(server, "_available_ollama_model_names", return_value=["gemma4-agent:latest"]), \
             patch.object(server, "_post_ollama_with_retry", side_effect=fake_ollama), \
             patch.object(server, "write_file", return_value="Wrote 2 bytes to /tmp/a.txt"):
            result = await server.agent_chat(req, idempotency_key=None)

        self.assertGreaterEqual(len(payloads), 1)
        tool_names = [t["function"]["name"] for t in payloads[0]["tools"]]
        self.assertIn("read_file", tool_names)
        self.assertIn("write_file", tool_names)
        self.assertNotIn("Do not call tools for chat questions", payloads[0]["messages"][0]["content"])
        self.assertEqual(result["execution_status"], "tools_invoked")

    async def test_direct_mode_with_pc_path_does_not_forbid_tools(self):
        sid = "direct-path-only"
        server.reset_session_data(sid)
        payloads = []

        async def fake_ollama(client, url, payload):
            payloads.append(payload)
            return type("R", (), {
                "status_code": 200,
                "text": "{}",
                "json": lambda self: {"message": {"role": "assistant", "content": "It is a markdown note."}},
            })()

        req = server.ChatReq(
            session_id=sid,
            model="gemma4-agent:latest",
            tool_mode="direct",
            prompt="what is in /home/snow/agent-workspace/p.md?",
        )
        with patch.object(server, "_available_ollama_model_names", return_value=["gemma4-agent:latest"]), \
             patch.object(server, "_post_ollama_with_retry", side_effect=fake_ollama):
            await server.agent_chat(req, idempotency_key=None)

        tool_names = [t["function"]["name"] for t in payloads[0]["tools"]]
        self.assertIn("read_file", tool_names)
        self.assertNotIn("Do not call tools for chat questions", payloads[0]["messages"][0]["content"])
