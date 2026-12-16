"""Quality, fairness and resource tests for durable chunked paper jobs."""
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
from unittest.mock import patch

import httpx

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

_runtime = tempfile.TemporaryDirectory(prefix="agent-bridge-paper-quality-", ignore_cleanup_errors=True)
os.environ.setdefault("AGENT_BRIDGE_DB_FILE", str(Path(_runtime.name) / "unused.db"))
os.environ.setdefault("AGENT_BRIDGE_LOG_FILE", str(Path(_runtime.name) / "test.log"))

import server  # noqa: E402


class CleanupTests(unittest.TestCase):
    def test_strips_repeated_heading_and_echoed_outline(self):
        raw = ("## 1. TARGET SELECTION\n## TARGET SELECTION\n"
               "Document outline: TARGET SELECTION, RECON\n"
               "Here is the shortlist with real content.\n")
        cleaned = server._clean_paper_section_text("TARGET SELECTION", raw)
        self.assertFalse(cleaned.startswith("#"))
        self.assertNotIn("Document outline", cleaned)
        self.assertIn("Here is the shortlist", cleaned)

    def test_preserves_real_subheadings_and_tables(self):
        raw = "### 1.1 Objective\n| area | owner |\n|---|---|\n| scope | team |\n"
        cleaned = server._clean_paper_section_text("TARGET SELECTION", raw)
        self.assertIn("### 1.1 Objective", cleaned)
        self.assertIn("| area | owner |", cleaned)

    def test_eta_uses_average_section_time(self):
        self.assertEqual(server._paper_eta([100.0, 140.0], 3), 360)
        self.assertIsNone(server._paper_eta([], 3))
        self.assertIsNone(server._paper_eta([100.0], 0))


class FakeStreamResponse:
    def __init__(self, text, done_reason=None, delay=0.0):
        self.status_code = 200
        self._text = text
        self._done_reason = done_reason
        self._delay = delay

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def aiter_lines(self):
        if self._delay:
            await asyncio.sleep(self._delay)
        yield json.dumps({"message": {"content": self._text}})
        chunk = {"done": True}
        if self._done_reason is not None:
            chunk["done_reason"] = self._done_reason
        yield json.dumps(chunk)


class FakeAsyncClient:
    responses = []
    calls = []
    delay = 0.0

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def aclose(self):
        return None

    def stream(self, method, url, json=None, **kwargs):
        FakeAsyncClient.calls.append(json)
        entry = FakeAsyncClient.responses.pop(0) if FakeAsyncClient.responses else ("Done.", None)
        text, reason = entry if isinstance(entry, tuple) else (entry, None)
        return FakeStreamResponse(text, reason, FakeAsyncClient.delay)


class TrackingSemaphore:
    """Semaphore that records the highest number of simultaneous holders."""

    def __init__(self):
        self._sem = asyncio.Semaphore(1)
        self.active = 0
        self.max_active = 0

    async def __aenter__(self):
        await self._sem.__aenter__()
        self.active += 1
        self.max_active = max(self.max_active, self.active)

    async def __aexit__(self, *args):
        self.active -= 1
        return await self._sem.__aexit__(*args)


class PaperQualityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(prefix="paper-quality-test-", ignore_cleanup_errors=True)
        self.addCleanup(self._temp.cleanup)
        self.db_path = Path(self._temp.name) / "test.db"
        self.artifact_dir = Path(self._temp.name) / "artifacts"
        self.meminfo = Path(self._temp.name) / "meminfo"
        self.meminfo.write_text("MemTotal:       7296000 kB\nMemAvailable:   4000000 kB\nSwapTotal:     28888000 kB\nSwapFree:      26000000 kB\n")
        patches = [
            patch.object(server, "DB_FILE", str(self.db_path)),
            patch.object(server, "PAPER_ARTIFACT_DIR", str(self.artifact_dir), create=True),
            patch.object(server, "MEMINFO_FILE", str(self.meminfo), create=True),
            patch.object(server, "PAPER_MEMORY_POLL_SECONDS", 0.05, create=True),
            patch.object(server, "PAPER_MIN_FREE_BYTES", 0, create=True),
            patch.object(server.hb, "ACTIVE_RUNS", set(), create=True),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        server.init_db()
        server.PAPER_JOB_RUNNERS.clear()
        server.PAPER_CANCEL_REQUESTS.clear()
        FakeAsyncClient.responses = []
        FakeAsyncClient.calls = []
        FakeAsyncClient.delay = 0.0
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

    async def _create(self, prompt=None, title=""):
        response = await self.client.post("/api/paper/jobs", json={
            "session_id": "s", "prompt": prompt or "Persona.\n1. FIRST\n- a\n2. SECOND\n- b\n",
            "model": "qwen3.5:4b", "title": title})
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()["job_id"]

    async def _wait(self, job_id, statuses, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._db() as conn:
                row = conn.execute("SELECT status FROM paper_jobs WHERE job_id=?", (job_id,)).fetchone()
            if row and row["status"] in statuses:
                return row["status"]
            await asyncio.sleep(0.05)
        self.fail("paper job never reached " + str(statuses))

    async def _events(self, job_id):
        response = await self.client.get(f"/api/paper/jobs/{job_id}/events?limit=200")
        return response.json()["events"]

    async def test_continues_only_when_ollama_reports_truncation(self):
        FakeAsyncClient.responses = [("A" * 310 + ".", "length"), (" and the continuation.", "stop")]
        job_id = await self._create("Persona.\n1. FIRST\n- a\n")
        self.assertEqual(await self._wait(job_id, {"completed"}), "completed")
        answer = (await self.client.get(f"/api/paper/jobs/{job_id}")).json()["response"]["answer"]
        self.assertIn("and the continuation", answer)
        self.assertEqual(len(FakeAsyncClient.calls), 2)

    async def test_does_not_continue_when_model_finished_cleanly(self):
        FakeAsyncClient.responses = [("A complete section without final punctuation", "stop")]
        job_id = await self._create("Persona.\n1. FIRST\n- a\n")
        self.assertEqual(await self._wait(job_id, {"completed"}), "completed")
        self.assertEqual(len(FakeAsyncClient.calls), 1)
        answer = (await self.client.get(f"/api/paper/jobs/{job_id}")).json()["response"]["answer"]
        self.assertIn("complete section", answer)

    async def test_persists_cleaned_answer_as_artifact(self):
        FakeAsyncClient.responses = [("## 1. FIRST\nReal content here.", "stop"),
                                     ("Second section content.", "stop")]
        job_id = await self._create(title="Bug bounty / plan")
        self.assertEqual(await self._wait(job_id, {"completed"}), "completed")
        status = (await self.client.get(f"/api/paper/jobs/{job_id}")).json()
        path = Path(status["response"]["artifact_path"])
        self.assertEqual(path.parent, self.artifact_dir)
        self.assertNotIn("/", path.name)
        self.assertTrue(path.exists())
        self.assertEqual(path.read_text(encoding="utf-8"), status["response"]["answer"])
        self.assertNotIn("## 1. FIRST", path.read_text(encoding="utf-8"))

    async def test_waits_for_agent_run_and_low_memory(self):
        FakeAsyncClient.responses = [("Real content here.", "stop")]
        server.hb.ACTIVE_RUNS.add("agent-run-1")
        server.PAPER_MIN_FREE_BYTES = 10 ** 15
        job_id = await self._create("Persona.\n1. FIRST\n- a\n")
        deadline = time.monotonic() + 15
        types = []
        while time.monotonic() < deadline:
            types = [event["event_type"] for event in await self._events(job_id)]
            if "waiting_for_agent" in types and "waiting_for_memory" in types:
                break
            await asyncio.sleep(0.05)
        self.assertIn("waiting_for_agent", types)
        self.assertIn("waiting_for_memory", types)
        server.hb.ACTIVE_RUNS.clear()
        server.PAPER_MIN_FREE_BYTES = 0
        self.assertEqual(await self._wait(job_id, {"completed"}), "completed")

    async def test_cancel_running_job_marks_cancelled(self):
        FakeAsyncClient.responses = [("Slow content first.", "stop"), ("Slow content second.", "stop")]
        FakeAsyncClient.delay = 0.5
        job_id = await self._create("Persona.\n1. FIRST\n- a\n2. SECOND\n- b\n")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            with self._db() as conn:
                row = conn.execute("SELECT status FROM paper_jobs WHERE job_id=?", (job_id,)).fetchone()
            if row and row["status"] == "running":
                break
            await asyncio.sleep(0.02)
        response = await self.client.delete(f"/api/paper/jobs/{job_id}")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["cancelled"])
        with self._db() as conn:
            row = conn.execute("SELECT status,error FROM paper_jobs WHERE job_id=?", (job_id,)).fetchone()
        self.assertEqual(row["status"], "cancelled", row["error"])
        types = [event["event_type"] for event in await self._events(job_id)]
        self.assertIn("cancelled", types)
        self.assertNotIn(job_id, server.PAPER_CANCEL_REQUESTS)

    async def test_paper_passes_share_one_ollama_lane(self):
        tracker = TrackingSemaphore()
        with patch.object(server, "OLLAMA_INFERENCE_SEMAPHORE", tracker):
            FakeAsyncClient.responses = [("First job content.", "stop"), ("Second job content.", "stop")]
            FakeAsyncClient.delay = 0.1
            first = await self._create("Persona.\n1. FIRST\n- a\n")
            second = await self._create("Persona.\n1. SECOND\n- b\n")
            self.assertEqual(await self._wait(first, {"completed"}), "completed")
            self.assertEqual(await self._wait(second, {"completed"}), "completed")
        self.assertEqual(tracker.max_active, 1)


if __name__ == "__main__":
    unittest.main()
