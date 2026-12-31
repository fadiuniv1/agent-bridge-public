"""Durable chunked long-answer ("paper job") tests."""
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import httpx

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

_runtime = tempfile.TemporaryDirectory(prefix="agent-bridge-paper-tests-", ignore_cleanup_errors=True)
os.environ.setdefault("AGENT_BRIDGE_DB_FILE", str(Path(_runtime.name) / "unused.db"))
os.environ.setdefault("AGENT_BRIDGE_LOG_FILE", str(Path(_runtime.name) / "test.log"))

import server  # noqa: E402


class SplitTests(unittest.TestCase):
    def test_numbered_sections(self):
        prompt = """Persona line.
COVER ALL:
1. TARGET SELECTION
- shortlist
- scope traps
2. RECON AND PREP
- subdomains
3. REPORT WRITING
- template
"""
        sections = server._split_paper_sections(prompt)
        self.assertEqual([s["title"] for s in sections],
                         ["TARGET SELECTION", "RECON AND PREP", "REPORT WRITING"])
        self.assertIn("shortlist", sections[0]["instructions"])

    def test_markdown_sections(self):
        sections = server._split_paper_sections("intro\n## Alpha\ntext a\n## Beta\ntext b\n")
        self.assertEqual([s["title"] for s in sections], ["Alpha", "Beta"])

    def test_plain_paragraph_fallback(self):
        prompt = ("Paragraph one with enough words to be meaningful.\n\n"
                  "Paragraph two with enough words to be meaningful.\n\n"
                  "Paragraph three with enough words to be meaningful.")
        sections = server._split_paper_sections(prompt)
        self.assertGreaterEqual(len(sections), 1)
        self.assertTrue(all(s["title"] for s in sections))


class FakeStreamResponse:
    def __init__(self, text):
        self.status_code = 200
        self._text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def aiter_lines(self):
        yield json.dumps({"message": {"content": self._text}})


class FakeAsyncClient:
    texts = []
    calls = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def stream(self, method, url, json=None, **kwargs):
        FakeAsyncClient.calls.append(json)
        return FakeStreamResponse(FakeAsyncClient.texts.pop(0) if FakeAsyncClient.texts else "Done.")


class PaperJobTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(prefix="paper-job-test-", ignore_cleanup_errors=True)
        self.addCleanup(self._temp.cleanup)
        self.db_path = Path(self._temp.name) / "test.db"
        self._db_patch = patch.object(server, "DB_FILE", str(self.db_path))
        self._db_patch.start()
        self.addCleanup(self._db_patch.stop)
        server.init_db()
        server.PAPER_JOB_RUNNERS.clear()
        server.PAPER_CANCEL_REQUESTS.clear()
        FakeAsyncClient.texts = []
        FakeAsyncClient.calls = []
        self._stream_patch = patch("httpx.AsyncClient.stream", FakeAsyncClient.stream)
        self._stream_patch.start()
        self.addCleanup(self._stream_patch.stop)

    @contextmanager
    def _db(self):
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url="http://127.0.0.1",
            timeout=httpx.Timeout(20.0))
        self.addAsyncCleanup(self.client.aclose)

    async def _wait(self, job_id, statuses, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._db() as conn:
                row = conn.execute("SELECT status FROM paper_jobs WHERE job_id=?", (job_id,)).fetchone()
            if row and row["status"] in statuses:
                return row["status"]
            await self._tick()
        self.fail("paper job never reached " + str(statuses))

    async def _tick(self):
        await __import__("asyncio").sleep(0.05)

    async def test_create_split_and_complete(self):
        prompt = "Persona.\n1. FIRST SECTION\n- do a\n2. SECOND SECTION\n- do b\n"
        FakeAsyncClient.texts = ["First section answer is complete.", "Second section answer is complete."]
        with patch.object(server.httpx, "AsyncClient", FakeAsyncClient):
            response = await self.client.post("/api/paper/jobs", json={
                "session_id": "s", "prompt": prompt, "model": "qwen3.5:4b"})
        self.assertEqual(response.status_code, 202, response.text)
        data = response.json()
        self.assertEqual(data["sections"], 2)
        self.assertEqual(await self._wait(data["job_id"], {"completed"}), "completed")
        status = (await self.client.get(data["status_url"])).json()
        self.assertEqual(status["sections_done"], 2)
        answer = status["response"]["answer"]
        self.assertIn("FIRST SECTION", answer)
        self.assertIn("Second section answer", answer)
        events = (await self.client.get(data["events_url"])).json()["events"]
        types = [e["event_type"] for e in events]
        self.assertIn("accepted", types)
        self.assertIn("section_started", types)
        self.assertIn("section_completed", types)
        self.assertIn("completed", types)
        self.assertGreaterEqual(len(FakeAsyncClient.calls), 2)
        self.assertLess(len(FakeAsyncClient.calls[0]["messages"][1]["content"]), 2000)
        self.assertEqual(FakeAsyncClient.calls[0]["options"]["num_predict"], server.PAPER_SECTION_NUM_PREDICT)

    async def test_resume_from_last_finished_section(self):
        prompt = "Persona.\n1. FIRST\n- a\n2. SECOND\n- b\n3. THIRD\n- c\n"
        FakeAsyncClient.texts = ["Second answer is complete.", "Third answer is complete."]
        with patch.object(server.httpx, "AsyncClient", FakeAsyncClient):
            response = await self.client.post("/api/paper/jobs", json={"session_id": "s", "prompt": prompt})
        job_id = response.json()["job_id"]
        # Simulate a Bridge restart after the first chunk finished.
        with self._db() as conn:
            row = conn.execute("SELECT sections_json FROM paper_jobs WHERE job_id=?", (job_id,)).fetchone()
            sections = json.loads(row["sections_json"])
            conn.execute("UPDATE paper_jobs SET status='running',results_json=?,current_index=1 WHERE job_id=?",
                         (json.dumps([{"index": 0, "title": "FIRST", "text": "First answer", "chars": 12}]), job_id))
            conn.commit()
        await server.recover_persisted_work()
        self.assertEqual(await self._wait(job_id, {"completed"}), "completed")
        self.assertGreaterEqual(len(FakeAsyncClient.calls), 2)

    async def test_cancel_terminal_states_are_not_cancelled_again(self):
        prompt = "Persona.\n1. FIRST\n- a\n2. SECOND\n- b\n"
        FakeAsyncClient.texts = ["First answer is complete.", "Second answer is complete."]
        response = await self.client.post("/api/paper/jobs", json={"session_id": "s", "prompt": prompt})
        job_id = response.json()["job_id"]
        self.assertEqual(await self._wait(job_id, {"completed"}), "completed")
        cancelled = await self.client.delete(f"/api/paper/jobs/{job_id}")
        self.assertEqual(cancelled.status_code, 200)
        self.assertFalse(cancelled.json()["cancelled"])
        self.assertEqual(cancelled.json()["status"], "completed")
        self.assertNotIn(job_id, server.PAPER_CANCEL_REQUESTS)

    async def test_completed_paper_job_records_session_history(self):
        prompt = "Persona.\n1. ONLY\n- a\n"
        FakeAsyncClient.texts = ["Only answer is complete."]
        with patch.object(server, "PAPER_ARTIFACT_DIR", self._temp.name):
            response = await self.client.post("/api/paper/jobs", json={"session_id": "paper-hist-s", "prompt": prompt})
            job_id = response.json()["job_id"]
            self.assertEqual(await self._wait(job_id, {"completed"}), "completed")
        hist = server.get_session_history("paper-hist-s")
        self.assertGreaterEqual(len(hist), 2)
        self.assertTrue(any("Saved on the PC:" in m.get("content", "") for m in hist))

    async def test_idempotency_reuses_same_job(self):
        prompt = "Persona.\n1. ONLY\n- a\n"
        FakeAsyncClient.texts = ["Only answer is complete."]
        first = await self.client.post("/api/paper/jobs", json={"session_id": "s", "prompt": prompt},
                                       headers={"Idempotency-Key": "paper-key-1"})
        second = await self.client.post("/api/paper/jobs", json={"session_id": "s", "prompt": prompt},
                                        headers={"Idempotency-Key": "paper-key-1"})
        self.assertEqual(first.json()["job_id"], second.json()["job_id"])
        self.assertTrue(second.json()["reused"])


if __name__ == "__main__":
    unittest.main()
