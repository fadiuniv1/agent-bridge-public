"""Hermes Agent backend for the Agent Bridge.

The Bridge talks to a loopback-only Hermes gateway over ``/v1/runs`` with a
Bearer API key, translates Hermes run events into the Bridge's existing chat
event types, auto-denies approval requests, and reconciles cancellation and
restart recovery.

No secret is ever logged: only a configured/not-configured flag leaves this
module, and error text is redacted before it is raised.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Tuple

import httpx

logger = logging.getLogger("agent_bridge.hermes")

TERMINAL_STATUSES = {"completed", "failed", "cancelled", "interrupted"}
ACTIVE_STATUSES = {"queued", "running", "waiting_for_approval", "stopping"}
# Hermes runs this Bridge process is watching. A Hermes run keeps the single
# Ollama lane for its whole life, so other heavy work (paper jobs) waits.
ACTIVE_RUNS: set = set()
MAX_HISTORY_MESSAGES = 24
MAX_HISTORY_CHARS = 20000
_CONTENT_LIMIT = 6000
_PREVIEW_LIMIT = 500

_SECRET_RE = re.compile(r"(?i)(api[_-]?key|access[_-]?token|password|secret)(\s*[:=]\s*)([^\s,;]+)")


# ---------------------------------------------------------------------------
# Configuration (read at call time so tests and reloads see current values)
# ---------------------------------------------------------------------------

def base_url() -> str:
    return os.getenv("HERMES_API_URL", "http://127.0.0.1:8642").strip().rstrip("/")


def model_name() -> str:
    return os.getenv("HERMES_MODEL", "gemma4-agent").strip() or "gemma4-agent"


def api_key() -> str:
    return os.getenv("HERMES_API_KEY", "").strip()


def configured() -> bool:
    """True when a Hermes API key is available (never returns the key)."""
    return bool(api_key())


def request_timeout() -> float:
    try:
        return max(1.0, float(os.getenv("HERMES_HTTP_TIMEOUT", "30")))
    except ValueError:
        return 30.0


def run_timeout_seconds() -> float:
    try:
        return max(60.0, float(os.getenv("HERMES_RUN_TIMEOUT_SECONDS", "7200")))
    except ValueError:
        return 7200.0


def idle_timeout_seconds() -> float:
    try:
        return max(30.0, float(os.getenv("HERMES_IDLE_TIMEOUT_SECONDS", "900")))
    except ValueError:
        return 900.0


# ---------------------------------------------------------------------------
# Safe formatting helpers
# ---------------------------------------------------------------------------

def redact_secret_text(value: Any) -> str:
    return _SECRET_RE.sub(r"\1\2[redacted]", str(value or ""))


def safe_text(value: Any, limit: int = 500) -> str:
    text = redact_secret_text(value).strip()
    return text if len(text) <= limit else text[:limit] + "...[truncated]"


def session_id_for(session_id: str) -> str:
    """Stable, path-safe Hermes session id for a Bridge conversation."""
    digest = hashlib.sha256((str(session_id) or "default_session").encode("utf-8")).hexdigest()[:32]
    return f"bridge-{digest}"


# ---------------------------------------------------------------------------
# Request body
# ---------------------------------------------------------------------------

def _history_from_messages(messages: Any, prompt: str) -> List[Dict[str, str]]:
    history: List[Dict[str, str]] = []
    for item in messages or []:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "")
        content = item.get("content")
        if role not in {"user", "assistant"} or not isinstance(content, str) or not content.strip():
            continue
        history.append({"role": role, "content": content[:_CONTENT_LIMIT]})
    # The last message is usually the input itself; never send it twice.
    if history and history[-1]["role"] == "user" and history[-1]["content"].strip() == prompt.strip():
        history.pop()
    history = history[-MAX_HISTORY_MESSAGES:]
    trimmed: List[Dict[str, str]] = []
    total = 0
    for item in history:
        if total + len(item["content"]) > MAX_HISTORY_CHARS:
            break
        total += len(item["content"])
        trimmed.append(item)
    return trimmed


def build_run_body(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Build the ``POST /v1/runs`` body from a Bridge chat payload."""
    if payload.get("images"):
        raise ValueError("The Hermes backend does not accept image inputs; use Bridge Fast for vision requests.")
    prompt = payload.get("prompt")
    if prompt is not None and not isinstance(prompt, str):
        prompt = json.dumps(prompt, ensure_ascii=False)
    prompt = str(prompt or "").strip()
    messages = payload.get("messages") or []
    if not prompt:
        for item in reversed(messages):
            if isinstance(item, dict) and item.get("role") == "user" and isinstance(item.get("content"), str):
                prompt = item["content"].strip()
                break
    prompt = prompt or "Hello"
    return {
        "input": prompt,
        "session_id": session_id_for(str(payload.get("session_id") or "default_session")),
        "model": model_name(),
        "conversation_history": _history_from_messages(messages, prompt),
    }


# ---------------------------------------------------------------------------
# Event translation
# ---------------------------------------------------------------------------

def translate_event(event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Map one Hermes run event to a Bridge event description, or None.

    The returned dict has ``type`` (Bridge event type), ``message`` and
    ``data``. Terminal events carry ``status``.
    """
    name = str(event.get("event") or "")
    if name == "run.started":
        return {"type": "progress", "message": "Hermes run started.", "data": {}}
    if name == "message.delta":
        delta = str(event.get("delta") or "")
        return {"type": "token", "message": delta, "data": {}} if delta else None
    if name == "message.interim":
        if event.get("already_streamed"):
            return None
        text = str(event.get("text") or "").strip()
        return {"type": "progress", "message": safe_text(text, 1000), "data": {}} if text else None
    if name == "tool.started":
        tool = safe_text(event.get("tool") or "unknown", 80)
        return {
            "type": "tool_started",
            "message": f"Running {tool}",
            "data": {"tool": tool, "preview": safe_text(event.get("preview") or "", _PREVIEW_LIMIT)},
        }
    if name == "tool.completed":
        tool = safe_text(event.get("tool") or "unknown", 80)
        return {
            "type": "tool_result",
            "message": f"Finished {tool}",
            "data": {
                "tool": tool,
                "error": bool(event.get("error") or event.get("is_error")),
                "preview": safe_text(event.get("preview") or "", _PREVIEW_LIMIT),
                "duration_seconds": event.get("duration"),
            },
        }
    if name in {"subagent.start", "subagent.complete"}:
        label = "Subagent started" if name == "subagent.start" else "Subagent completed"
        goal = safe_text(event.get("goal") or event.get("summary") or "", 300)
        return {
            "type": "model_step",
            "message": f"{label}: {goal}" if goal else label,
            "data": {"event": name, "status": safe_text(event.get("status") or "", 80)},
        }
    if name == "approval.request":
        request_id = str(event.get("request_id") or event.get("prompt_id") or "")
        data: Dict[str, Any] = {}
        if request_id:
            data["request_id"] = safe_text(request_id, 120)
        generation = event.get("execution_generation")
        if isinstance(generation, int):
            data["execution_generation"] = generation
        return {
            "type": "approval_request",
            "message": "Approval requested; denying automatically.",
            "data": data,
        }
    if name in {"run.completed"}:
        return {"type": "completed", "message": "Hermes run completed.", "data": event, "status": "completed"}
    if name == "run.failed":
        return {"type": "failed", "message": safe_text(event.get("error") or "Hermes run failed.", 1000), "data": event, "status": "failed"}
    if name == "run.cancelled":
        return {"type": "cancelled", "message": "Hermes run cancelled.", "data": event, "status": "cancelled"}
    if name == "run.interrupted":
        reason = safe_text(event.get("reason") or event.get("error") or "", 500)
        return {"type": "interrupted", "message": ("Hermes run interrupted: " + reason) if reason else "Hermes run interrupted.", "data": event, "status": "interrupted"}
    # Unknown events are ignored on purpose: the Hermes stream evolves.
    return None


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

class HermesError(RuntimeError):
    """Base error with user-safe, redacted text."""


class HermesUnavailable(HermesError):
    pass


class HermesAuthError(HermesError):
    pass


def _error_text(response: httpx.Response) -> str:
    try:
        payload = response.json()
        detail = payload.get("error") or payload.get("detail") or payload
    except Exception:
        detail = response.text[:300]
    return safe_text(f"Hermes returned HTTP {response.status_code}: {detail}", 500)


class HermesClient:
    """Async client for the loopback Hermes run API."""

    def __init__(self, url: Optional[str] = None, key: Optional[str] = None):
        self.base_url = (url or base_url()).rstrip("/")
        self._key = key if key is not None else api_key()
        if not self._key:
            raise HermesAuthError("Hermes backend is not configured on this Bridge.")

    def headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self._key}"}

    def run_url(self, run_id: str) -> str:
        return f"{self.base_url}/v1/runs/{run_id}"

    async def health(self) -> Dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(2.0)) as client:
                response = await client.get(f"{self.base_url}/health")
                return {"reachable": response.status_code == 200, "http_status": response.status_code}
        except httpx.HTTPError as exc:
            return {"reachable": False, "detail": safe_text(exc, 200)}

    async def create_run(self, body: Dict[str, Any], idempotency_key: str) -> Dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(request_timeout())) as client:
                response = await client.post(
                    f"{self.base_url}/v1/runs", json=body,
                    headers={**self.headers(), "Idempotency-Key": idempotency_key},
                )
        except httpx.HTTPError as exc:
            raise HermesUnavailable("Hermes gateway is unreachable: " + safe_text(exc, 300)) from exc
        if response.status_code in (401, 403):
            raise HermesAuthError(_error_text(response))
        if response.status_code >= 400:
            raise HermesError(_error_text(response))
        try:
            data = response.json()
        except ValueError as exc:
            raise HermesError("Hermes returned an invalid run response.") from exc
        if not isinstance(data, dict) or not str(data.get("run_id") or ""):
            raise HermesError("Hermes did not return a run id.")
        return data

    async def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(request_timeout())) as client:
                response = await client.get(self.run_url(run_id), headers=self.headers())
        except httpx.HTTPError as exc:
            raise HermesUnavailable("Hermes gateway is unreachable: " + safe_text(exc, 300)) from exc
        if response.status_code == 404:
            return None
        if response.status_code in (401, 403):
            raise HermesAuthError(_error_text(response))
        if response.status_code >= 400:
            raise HermesError(_error_text(response))
        try:
            data = response.json()
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    async def stream_events(self, run_id: str, last_seq: Optional[int] = None) -> AsyncIterator[Tuple[Optional[int], Optional[Dict[str, Any]]]]:
        """Yield ``(seq, event)`` pairs. A keepalive comment yields ``(seq, None)``."""
        headers = self.headers()
        if last_seq is not None:
            headers["Last-Event-ID"] = str(last_seq)
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(None, connect=request_timeout())) as client:
                async with client.stream("GET", self.run_url(run_id) + "/events", headers=headers) as response:
                    if response.status_code in (401, 403):
                        raise HermesAuthError(_error_text(response))
                    if response.status_code >= 400:
                        raise HermesError(_error_text(response))
                    seq: Optional[int] = last_seq
                    async for line in response.aiter_lines():
                        line = line.strip()
                        if not line:
                            continue
                        if line.startswith(":"):
                            yield seq, None  # keepalive comment: activity, no payload
                            continue
                        if line.startswith("id:"):
                            try:
                                seq = int(line[3:].strip())
                            except ValueError:
                                pass
                            continue
                        if not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if not raw:
                            continue
                        try:
                            event = json.loads(raw)
                        except ValueError:
                            continue
                        if isinstance(event, dict) and event.get("event"):
                            yield seq, event
        except httpx.HTTPError as exc:
            raise HermesUnavailable("Hermes event stream failed: " + safe_text(exc, 300)) from exc

    async def stop(self, run_id: str) -> Dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(request_timeout())) as client:
                response = await client.post(self.run_url(run_id) + "/stop", headers=self.headers())
        except httpx.HTTPError as exc:
            raise HermesUnavailable("Hermes gateway is unreachable: " + safe_text(exc, 300)) from exc
        if response.status_code == 409:
            return {"run_id": run_id, "status": "not_active"}
        if response.status_code in (401, 403):
            raise HermesAuthError(_error_text(response))
        if response.status_code >= 400:
            raise HermesError(_error_text(response))
        try:
            return response.json()
        except ValueError:
            return {"run_id": run_id, "status": "stopping"}

    async def answer_approval(self, run_id: str, choice: str = "deny", request_id: Optional[str] = None,
                              execution_generation: Optional[int] = None) -> Dict[str, Any]:
        body: Dict[str, Any] = {"choice": choice}
        if request_id:
            body["request_id"] = request_id
        if isinstance(execution_generation, int):
            # The session-authority path fences answers to one admission generation.
            body["execution_generation"] = execution_generation
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(request_timeout())) as client:
                response = await client.post(self.run_url(run_id) + "/approval", json=body, headers=self.headers())
        except httpx.HTTPError as exc:
            raise HermesUnavailable("Hermes gateway is unreachable: " + safe_text(exc, 300)) from exc
        if response.status_code == 409:
            # The run moved on before the denial arrived; nothing to resolve.
            return {"resolved": False, "status": "approval_not_active"}
        if response.status_code in (401, 403):
            raise HermesAuthError(_error_text(response))
        if response.status_code >= 400:
            raise HermesError(_error_text(response))
        try:
            return response.json()
        except ValueError:
            return {"resolved": True}


async def stop_run(run_id: str) -> Dict[str, Any]:
    """Best-effort stop used by the Bridge cancel path."""
    if not run_id or not configured():
        return {"stopped": False}
    try:
        return await HermesClient().stop(run_id)
    except HermesError as exc:
        logger.warning("Hermes stop failed for %s: %s", run_id, safe_text(exc, 300))
        return {"stopped": False, "error": safe_text(exc, 300)}


async def get_run_status(run_id: str) -> Optional[Dict[str, Any]]:
    """Status for recovery; raises HermesError when the gateway is unreachable."""
    if not run_id or not configured():
        return None
    return await HermesClient().get_run(run_id)


# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------

def _terminal_from_status(run_id: str, status: Dict[str, Any]) -> Dict[str, Any]:
    state = str(status.get("status") or "")
    if state not in TERMINAL_STATUSES:
        state = "interrupted"
    output = status.get("output")
    text = output if isinstance(output, str) else ""
    if isinstance(output, dict):
        text = str(output.get("content") or "")
    return {
        "status": state,
        "run_id": run_id,
        "assistant_text": text,
        "error": safe_text(status.get("error") or "", 1000) or None,
        "tool_results": [],
        "usage": status.get("usage") if isinstance(status.get("usage"), dict) else {},
        "runtime": status.get("runtime") if isinstance(status.get("runtime"), dict) else {},
    }


def outcome_from_status(run_id: str, status: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Build a Bridge outcome from a pollable Hermes status (or a lost-run marker)."""
    if status is None:
        return {
            "status": "interrupted", "run_id": run_id, "assistant_text": "",
            "error": "Hermes no longer knows this run; it may have expired. Inspect the PC before retrying.",
            "tool_results": [], "usage": {}, "runtime": {},
        }
    state = str(status.get("status") or "")
    if state in TERMINAL_STATUSES:
        return _terminal_from_status(run_id, status)
    return {
        "status": "interrupted", "run_id": run_id, "assistant_text": "",
        "error": "Hermes was still running at the Bridge restart limit; reattach did not complete.",
        "tool_results": [], "usage": {}, "runtime": {},
    }


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

EmitFn = Callable[[str, str, Optional[dict], Optional[int]], None]


async def _read_stream(
    client: HermesClient, run_id: str, last_seq: Optional[int], emit: EmitFn,
    stop_requested: Callable[[], bool], state: Dict[str, Any],
) -> None:
    """Consume one SSE attachment until it ends or a terminal event arrives."""
    iterator = client.stream_events(run_id, last_seq).__aiter__()
    stop_sent = False
    stop_deadline = 0.0
    try:
        while True:
            try:
                seq, event = await asyncio.wait_for(iterator.__anext__(), timeout=idle_timeout_seconds())
            except StopAsyncIteration:
                return
            except asyncio.TimeoutError:
                raise HermesError(
                    f"Hermes sent no events for {int(idle_timeout_seconds())} seconds; the run is idle or stuck.")
            if event is None:
                continue  # keepalive
            if seq is not None:
                state["last_seq"] = seq
            translated = translate_event(event)
            if translated:
                if translated["type"] == "token":
                    emit("token", translated["message"], {"hermes_seq": seq}, seq)
                elif translated["type"] == "approval_request":
                    request_id = str(translated["data"].get("request_id") or "")
                    generation = translated["data"].get("execution_generation")
                    try:
                        resolution = await client.answer_approval(
                            run_id, "deny", request_id or None,
                            generation if isinstance(generation, int) else None)
                        note = ("Approval requested; denied automatically."
                                if resolution.get("resolved", True)
                                else "Approval requested; it was already resolved.")
                    except HermesError as exc:
                        note = "Approval requested but the automatic denial failed: " + safe_text(exc, 200)
                    emit("progress", note, {**translated["data"], "hermes_seq": seq}, seq)
                elif translated["type"] in {"tool_started", "tool_result"}:
                    data = {**translated["data"], "hermes_seq": seq}
                    emit(translated["type"], translated["message"], data, seq)
                    if translated["type"] == "tool_result":
                        state["tool_results"].append(dict(data))
                elif translated["type"] in {"progress", "model_step"}:
                    emit(translated["type"], translated["message"], {**translated["data"], "hermes_seq": seq}, seq)
                elif translated["type"] in {"completed", "failed", "cancelled", "interrupted"}:
                    status = translated["status"]
                    data = translated["data"] if isinstance(translated["data"], dict) else {}
                    output = data.get("output")
                    text = output if isinstance(output, str) else ""
                    if isinstance(output, dict):
                        text = str(output.get("content") or "")
                    state.update({
                        "terminal": status,
                        "assistant_text": text or state.get("streamed_text") or "",
                        "error": safe_text(data.get("error") or translated["message"], 1000) if status != "completed" else None,
                        "usage": data.get("usage") if isinstance(data.get("usage"), dict) else state.get("usage") or {},
                        "runtime": data.get("runtime") if isinstance(data.get("runtime"), dict) else state.get("runtime") or {},
                        "hermes_status_seen": True,
                    })
                    return
                if translated["type"] == "token":
                    state["streamed_text"] = (state.get("streamed_text") or "") + translated["message"]
            if stop_requested() and not stop_sent:
                stop_sent = True
                stop_deadline = asyncio.get_running_loop().time() + 20.0
                try:
                    await client.stop(run_id)
                    emit("progress", "Stop requested; waiting for Hermes to finish.", {"hermes_seq": seq}, seq)
                except HermesError as exc:
                    emit("progress", "Stop request failed: " + safe_text(exc, 200), {"hermes_seq": seq}, seq)
            if stop_sent and asyncio.get_running_loop().time() > stop_deadline:
                return
    finally:
        try:
            await iterator.aclose()
        except BaseException:
            pass


async def _watch_run(
    client: HermesClient, run_id: str, emit: EmitFn, stop_requested: Callable[[], bool],
    last_seq: Optional[int] = None, initial_tool_results: Optional[List[dict]] = None,
) -> Dict[str, Any]:
    state: Dict[str, Any] = {
        "last_seq": last_seq, "terminal": None, "assistant_text": "", "streamed_text": "",
        "error": None, "usage": {}, "runtime": {}, "tool_results": list(initial_tool_results or []),
    }
    reattached = False
    try:
        while True:
            try:
                await _read_stream(client, run_id, state.get("last_seq"), emit, stop_requested, state)
                stream_error: Optional[str] = None
            except (HermesError, httpx.HTTPError) as exc:
                stream_error = safe_text(exc, 500)
            if state.get("terminal"):
                break
            # The stream ended without a terminal event: poll the durable status.
            try:
                status = await client.get_run(run_id)
            except HermesError as exc:
                status = None
                stream_error = stream_error or safe_text(exc, 500)
            state_name = str((status or {}).get("status") or "")
            if status is not None and state_name in TERMINAL_STATUSES:
                outcome = _terminal_from_status(run_id, status)
                state["terminal"] = outcome["status"]
                state["assistant_text"] = outcome["assistant_text"] or state.get("streamed_text") or ""
                state["error"] = outcome["error"]
                state["usage"] = outcome["usage"]
                state["runtime"] = outcome["runtime"]
                break
            if status is not None and state_name in ACTIVE_STATUSES and not reattached:
                reattached = True
                emit("progress", "Hermes stream dropped; reattaching once.", {"hermes_seq": state.get("last_seq")}, state.get("last_seq"))
                continue
            state["terminal"] = "failed"
            state["error"] = stream_error or "Hermes event stream ended without a final status."
            if status is not None and state_name:
                state["error"] = f"Hermes run is {state_name} but its event stream ended; reattach failed."
            break
    finally:
        pass
    return {
        "status": state.get("terminal") or "failed",
        "run_id": run_id,
        "assistant_text": state.get("assistant_text") or "",
        "error": state.get("error"),
        "tool_results": state.get("tool_results") or [],
        "usage": state.get("usage") or {},
        "runtime": state.get("runtime") or {},
        "last_seq": state.get("last_seq"),
    }


async def _guarded_watch(
    client: HermesClient, run_id: str, emit: EmitFn, stop_requested: Callable[[], bool],
    last_seq: Optional[int] = None, initial_tool_results: Optional[List[dict]] = None,
) -> Dict[str, Any]:
    try:
        return await asyncio.wait_for(
            _watch_run(client, run_id, emit, stop_requested, last_seq, initial_tool_results),
            timeout=run_timeout_seconds(),
        )
    except asyncio.TimeoutError:
        with_timeout = {"stopped": False}
        try:
            with_timeout = await client.stop(run_id)
        except HermesError:
            pass
        emit("progress", "Hermes run exceeded its time limit and was stopped.", {"run_timeout_seconds": run_timeout_seconds()}, last_seq)
        return {
            "status": "failed", "run_id": run_id, "assistant_text": "",
            "error": f"Hermes run exceeded the {int(run_timeout_seconds())} second limit and was stopped.",
            "tool_results": [], "usage": {}, "runtime": {}, "last_seq": last_seq,
        }


async def run_chat_job(
    request_id: str, payload: Dict[str, Any], emit: EmitFn,
    stop_requested: Callable[[], bool], on_run_created: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Create a Hermes run for a Bridge chat job and stream it to completion."""
    body = build_run_body(payload)
    client = HermesClient()
    created = await client.create_run(body, f"chat-job-{request_id}")
    run_id = str(created["run_id"])
    if on_run_created:
        on_run_created(run_id)
    ACTIVE_RUNS.add(run_id)
    try:
        try:
            return await _guarded_watch(client, run_id, emit, stop_requested)
        except asyncio.CancelledError:
            # Only an explicit stop should end the Hermes run. On Bridge shutdown the
            # durable run must survive so startup recovery can reattach to it.
            if stop_requested():
                try:
                    asyncio.get_running_loop().create_task(client.stop(run_id))
                except RuntimeError:
                    pass
            raise
    finally:
        ACTIVE_RUNS.discard(run_id)


async def resume_chat_job(
    run_id: str, last_seq: Optional[int], emit: EmitFn,
    stop_requested: Callable[[], bool], initial_tool_results: Optional[List[dict]] = None,
) -> Dict[str, Any]:
    """Reattach to a run that was already created (restart recovery)."""
    client = HermesClient()
    ACTIVE_RUNS.add(run_id)
    try:
        return await _guarded_watch(client, run_id, emit, stop_requested, last_seq, initial_tool_results)
    finally:
        ACTIVE_RUNS.discard(run_id)
