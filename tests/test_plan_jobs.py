import asyncio
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

import server


class PlanJobTests(unittest.IsolatedAsyncioTestCase):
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

    async def test_plan_job_completes_without_calling_the_chat_pipeline(self):
        plan_result = {
            "plan": "1. Edit app.py\n2. Run tests",
            "workspace": "/home/snow/project",
            "files": ["app.py"],
            "requires_approval": True,
            "chunking": {"mode": "none"},
        }
        with mock.patch.object(server, "agent_chat", new_callable=mock.AsyncMock) as chat_mock, \
                mock.patch.object(server, "_build_plan", new_callable=mock.AsyncMock, return_value=plan_result):
            r = await self.client.post(
                "/api/plan/jobs",
                json={"session_id": "s1", "prompt": "Add a health check and tests"},
                headers={"Idempotency-Key": "plan-key-1"},
            )
            self.assertEqual(r.status_code, 202)
            queued = r.json()
            self.assertEqual(queued["kind"], "plan")
            job = await self._await_job(queued["request_id"])

        chat_mock.assert_not_called()
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["job_kind"], "plan")
        self.assertEqual(job["prompt_class"], "plan")
        self.assertEqual(job["response"]["plan"], plan_result["plan"])
        self.assertTrue(job["response"]["requires_approval"])

    async def test_plan_job_idempotency_key_reuses_the_same_row(self):
        plan_result = {"plan": "1. Do it", "workspace": "", "files": [], "requires_approval": False}
        with mock.patch.object(server, "_build_plan", new_callable=mock.AsyncMock, return_value=plan_result):
            first = await self.client.post(
                "/api/plan/jobs",
                json={"session_id": "s1", "prompt": "Plan the work"},
                headers={"Idempotency-Key": "plan-key-2"},
            )
            second = await self.client.post(
                "/api/plan/jobs",
                json={"session_id": "s1", "prompt": "Plan the work"},
                headers={"Idempotency-Key": "plan-key-2"},
            )
            self.assertEqual(first.status_code, 202)
            self.assertEqual(second.status_code, 202)
            self.assertTrue(second.json()["reused"])
            self.assertEqual(first.json()["request_id"], second.json()["request_id"])
            await self._await_job(first.json()["request_id"])

    async def test_plan_job_failure_is_persisted(self):
        with mock.patch.object(
            server,
            "_build_plan",
            new_callable=mock.AsyncMock,
            side_effect=RuntimeError("planner unavailable"),
        ):
            r = await self.client.post(
                "/api/plan/jobs",
                json={"session_id": "s1", "prompt": "Plan the work"},
            )
            self.assertEqual(r.status_code, 202)
            job = await self._await_job(r.json()["request_id"])

        self.assertEqual(job["status"], "failed")
        self.assertIn("planner unavailable", job["error"] or "")

    async def test_plan_job_is_visible_to_the_database_without_schema_changes(self):
        plan_result = {"plan": "1. Ship", "workspace": "", "files": [], "requires_approval": False}
        with mock.patch.object(server, "_build_plan", new_callable=mock.AsyncMock, return_value=plan_result):
            r = await self.client.post(
                "/api/plan/jobs",
                json={"session_id": "s1", "prompt": "Plan the work"},
            )
            request_id = r.json()["request_id"]
            await self._await_job(request_id)

        with sqlite3.connect(server.DB_FILE) as conn:
            payload_json, status = conn.execute(
                "SELECT payload_json,status FROM chat_requests WHERE request_id=?",
                (request_id,),
            ).fetchone()
        self.assertEqual(status, "completed")
        self.assertEqual(json.loads(payload_json)["job_kind"], "plan")

    async def test_plan_endpoint_remains_synchronous(self):
        plan_result = {"plan": "1. Preview", "workspace": "", "files": [], "requires_approval": False}
        with mock.patch.object(server, "_build_plan", new_callable=mock.AsyncMock, return_value=plan_result):
            r = await self.client.post("/api/plan", json={"session_id": "s1", "prompt": "Preview it"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["plan"], "1. Preview")


if __name__ == "__main__":
    unittest.main()
