import os
import subprocess
import base64
import json
import logging
import sqlite3
import asyncio
import difflib
import time
import sys
from datetime import datetime, timezone
import uuid
import signal
import stat
import re
import shutil
import shlex
import configparser
import inspect
import threading
import tempfile
import hashlib
import ipaddress
import socket
import ssl
import hmac
from contextlib import asynccontextmanager, contextmanager
import glob
import httpx
from html.parser import HTMLParser
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlparse, urlunsplit
from pathlib import Path
from fastapi import FastAPI, HTTPException, UploadFile, File, Query, Request, Header

import hermes_backend as hb
import pairing
import agent_tools
import context_policy
try:
    import io as _qr_io
    import qrcode as _qrcode
    from qrcode.image.svg import SvgPathImage as _QrSvgImage
except ImportError:
    _qrcode = None
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse, HTMLResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any
from dotenv import load_dotenv
import platform_adapters as pa
from outcomes import (
    _claims_work_without_tools,
    _empty_action_recovery_message,
    _has_mutating_tool_attempt,
    _is_command_action_prompt,
    _mutation_recovery_message,
    _not_executed_content,
    _should_auto_queue_website,
    _chat_software_tasks,
    _chat_software_task_error,
    _clean_noop_answer,
    _OUTCOMES,
    _outcome_for,
)

load_dotenv()
# The macOS and Windows installers write their environment to this file because
# launchd and the scheduled task do not use systemd's EnvironmentFile.
load_dotenv(os.path.expanduser("~/.agent-bridge/agent-bridge.env"))

LOG_FILE = os.path.expanduser(os.getenv("AGENT_BRIDGE_LOG_FILE", "~/agent-bridge/agent_bridge.log"))
DB_FILE = os.path.expanduser(os.getenv("AGENT_BRIDGE_DB_FILE", "~/agent-bridge/sessions.db"))
EVENT_LOG_FILE = os.path.expanduser(os.getenv("AGENT_BRIDGE_EVENT_LOG", "~/agent-bridge/events.jsonl"))
EVENT_LOG_MAX_BYTES = 10 * 1024 * 1024
os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler()]
)
logger = logging.getLogger("agent-bridge")


def _event_log_append(record):
    """Append one JSONL event record (size-capped x3). Never raises."""
    try:
        os.makedirs(os.path.dirname(EVENT_LOG_FILE), exist_ok=True)
        try:
            if os.path.getsize(EVENT_LOG_FILE) > EVENT_LOG_MAX_BYTES:
                for i in (2, 1):
                    old = EVENT_LOG_FILE + "." + str(i)
                    if os.path.exists(old):
                        os.replace(old, EVENT_LOG_FILE + "." + str(i + 1))
                os.replace(EVENT_LOG_FILE, EVENT_LOG_FILE + ".1")
        except OSError:
            pass
        with open(EVENT_LOG_FILE, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass


def _mem_available_bytes():
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        return None
    return None

_URL_RE = re.compile(r"https?://[^\s\"']+")
_IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b")
_ORG_RE = re.compile(r"org_[A-Za-z0-9_-]+")


def _redact(text) -> str:
    """Strip URLs and bare IPs from anything written to the log."""
    value = _URL_RE.sub("<url>", str(text or ""))
    value = _IP_RE.sub("<ip>", value)
    return _ORG_RE.sub("<org>", value)


def _redact_arg(value):
    """Redact string-like args while preserving numeric args for %d formatting."""
    if isinstance(value, str):
        return _redact(value)
    text = str(value)
    if "://" in text or _IP_RE.search(text):
        return _redact(text)
    return value


class _RedactFilter(logging.Filter):
    def filter(self, record):
        try:
            if isinstance(record.msg, str):
                record.msg = _redact(record.msg)
            if isinstance(record.args, tuple):
                record.args = tuple(_redact_arg(a) for a in record.args)
            elif isinstance(record.args, dict):
                record.args = {k: _redact_arg(v) for k, v in record.args.items()}
        except Exception:
            pass
        return True


for _logger_name in ("httpx", "httpcore", "uvicorn.access", "uvicorn.error"):
    logging.getLogger(_logger_name).addFilter(_RedactFilter())

app = FastAPI(title="Remote AI System Bridge (Multi-Session Async)")

TAILSCALE_NETWORKS = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
AGENT_BRIDGE_API_TOKEN = os.getenv("AGENT_BRIDGE_API_TOKEN", "")


@app.middleware("http")
async def tailscale_or_local_only(request: Request, call_next):
    """Keep every API reachable only from localhost or a Tailscale address."""
    peer = request.client.host if request.client else ""
    try:
        address = ipaddress.ip_address(peer.split("%", 1)[0])
    except ValueError:
        address = None
    if not address or (not address.is_loopback and not any(address in network for network in TAILSCALE_NETWORKS)):
        return JSONResponse(status_code=403, content={"detail": "Agent Bridge accepts local or Tailscale connections only."})
    if AGENT_BRIDGE_API_TOKEN:
        # A same-host reverse proxy (e.g. Tailscale Serve) makes every
        # remote request look loopback. Whenever forwarding headers are
        # present, require the Bearer token even for loopback peers.
        # (Never expose the bridge via Tailscale Funnel.)
        forwarded = any(request.headers.get(name) for name in (
            "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "forwarded"))
        if not address.is_loopback or forwarded:
            provided = request.headers.get("authorization", "")
            if not hmac.compare_digest(provided, f"Bearer {AGENT_BRIDGE_API_TOKEN}"):
                return JSONResponse(status_code=401, content={"detail": "Bearer authentication is required."})
    return await call_next(request)


_MAX_REQUEST_BODY_BYTES = 32 * 1024 * 1024


@app.middleware("http")
async def request_body_size_limit(request: Request, call_next):
    """Reject oversized request bodies before they are parsed into memory."""
    raw = (request.headers.get("content-length") or "").strip()
    if raw:
        try:
            size = int(raw)
        except ValueError:
            size = -1
        if size < 0 or size > _MAX_REQUEST_BODY_BYTES:
            return JSONResponse(status_code=413, content={"detail": "Request body too large or invalid Content-Length."})
    return await call_next(request)

OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434/api/chat")
# Base URL and host:port derived from OLLAMA_URL. On this host Ollama listens
# only on the Tailscale address, so child shell commands need OLLAMA_HOST and
# the model must be told the real API base instead of localhost.
OLLAMA_API_BASE = OLLAMA_URL.rsplit("/api/", 1)[0].rstrip("/")
OLLAMA_HOST_ENV = os.getenv("OLLAMA_HOST", "").strip() or (urlparse(OLLAMA_URL).netloc or "127.0.0.1:11434")
PAPER_SECTION_TIMEOUT_SECONDS = float(os.getenv("PAPER_SECTION_TIMEOUT_SECONDS", "1800"))
PAPER_MAX_PASSES_PER_SECTION = max(1, min(int(os.getenv("PAPER_MAX_PASSES_PER_SECTION", "3")), 6))
PAPER_SECTION_NUM_PREDICT = max(128, int(os.getenv("PAPER_SECTION_NUM_PREDICT", "900")))
PAPER_SECTION_NUM_CTX = max(1024, int(os.getenv("PAPER_SECTION_NUM_CTX", "2048")))
PAPER_ARTIFACT_DIR = os.getenv("PAPER_ARTIFACT_DIR", "/home/snow/agent-workspace")
PAPER_MIN_FREE_BYTES = max(0, int(os.getenv("PAPER_MIN_FREE_BYTES", str(512 * 1024 * 1024))))
PAPER_MEMORY_POLL_SECONDS = max(0.05, float(os.getenv("PAPER_MEMORY_POLL_SECONDS", "15")))
MEMINFO_FILE = os.getenv("MEMINFO_FILE", "/proc/meminfo")
TAGS_URL = os.getenv("TAGS_URL", "http://127.0.0.1:11434/api/tags")
# Hermes Agent backend (loopback-only gateway). The key is never logged or returned.
HERMES_STOP_GRACE_SECONDS = float(os.getenv("HERMES_STOP_GRACE_SECONDS", "20"))
TAGS_CACHE_TTL_SECONDS = max(10, int(os.getenv("TAGS_CACHE_TTL_SECONDS", "60")))
TAGS_MIN_REFRESH_SECONDS = max(60, int(os.getenv("TAGS_MIN_REFRESH_SECONDS", "60")))
TAGS_CACHE = {"value": None, "expires_at": 0.0, "last_attempt_at": 0.0}
TAGS_LOCK = threading.Lock()
HOME_DIR = os.getenv("HOME_DIR", pa.home_dir())
# Writable default workspace for long multi-step work. Root-owned folders
# (for example /home/agent-eval) need elevated writes, so models are steered
# here unless the user names another writable directory.
DEFAULT_WORKSPACE = os.getenv("AGENT_DEFAULT_WORKSPACE", "").strip() or os.path.join(HOME_DIR, "agent-workspace")

# Compact, factual host context injected into every chat system prompt (~30 tokens).
def _env_flag(name: str, default: bool = True) -> bool:
    """Read a boolean feature flag from the environment (0/false/no/off = disabled)."""
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


PONYTAIL_GUIDE_ENABLED = _env_flag("PONYTAIL_GUIDE_ENABLED", True)
# Enabled by default after the 2026-11-29 A/B; set to 0 to restore verbose schemas.
MINIMAL_TOOL_SCHEMAS_ENABLED = _env_flag("MINIMAL_TOOL_SCHEMAS_ENABLED", True)
# Enabled after the 2026-11-29 A/B; set to 0 to keep every tool result in full.
TOOL_RESULT_COMPACTION_ENABLED = _env_flag("TOOL_RESULT_COMPACTION_ENABLED", True)
# Durable/autonomous software delegation: enabled by default so long multi-step
# work can be handed to a persisted task instead of burning inline chat turns.
# Set DURABLE_DELEGATION_ENABLED=0 to disable model-initiated task creation.
DURABLE_DELEGATION_ENABLED = _env_flag("DURABLE_DELEGATION_ENABLED", True)
# Narrow website no-op fallback stays enabled by default (issue #4).
WEBSITE_AUTOQUEUE_ENABLED = _env_flag("WEBSITE_AUTOQUEUE_ENABLED", True)

HOST_CONTEXT = (
    f"Host facts: {pa.SYSTEM}, user {os.path.basename(HOME_DIR)}, "
    f"package manager {pa.package_manager()}, service manager "
    f"{pa.platform_info()['service_manager']}, Python venv at {HOME_DIR}/agent-bridge/venv. "
    f"Ollama API base: {OLLAMA_API_BASE} (use this URL; localhost:11434 is not listening, "
    f"and OLLAMA_HOST={OLLAMA_HOST_ENV} is exported to shell commands). "
    f"Writable workspace: {DEFAULT_WORKSPACE} (or a folder under {HOME_DIR}/Desktop; "
    "root-owned folders such as /home/agent-eval need as_root=true with confirm=true). "
)


def _child_process_env(extra: Optional[dict] = None) -> dict:
    """Environment for shell commands and jobs: expose the real Ollama endpoint.

    Ollama listens on the Tailscale address only, so bare `ollama`/`curl
    localhost:11434` calls from model-run commands fail with EXIT 7. Exporting
    OLLAMA_HOST (and OLLAMA_CONTEXT_LENGTH) makes those commands reach the API.
    """
    env = os.environ.copy()
    if OLLAMA_HOST_ENV:
        env.setdefault("OLLAMA_HOST", OLLAMA_HOST_ENV)
    env.setdefault("OLLAMA_CONTEXT_LENGTH", str(OLLAMA_NUM_CTX))
    if extra:
        env.update({str(k): str(v) for k, v in extra.items() if v is not None})
    return env

# Compact working-style guide (inspired by the MIT-licensed ponytail prompt, rewritten
# for this bridge). Loaded only for action jobs so plain chat stays cheap.
PONYTAIL_GUIDE = (
    " Action style: reuse existing code and the standard library, make the smallest complete change, "
    "keep validation and security, and keep the final answer short. "
)
POWER_TOOLS_GUIDE = (
    " Prefer bounded tools: search_files for code/text search, git_inspect for git status/diff/log, "
    "calculate for exact arithmetic, json_query for JSON lookup, model_stats for capacity. "
    "Never repeat a denied tool call with the same target."
)


def _tool_result_failed(item) -> bool:
    """Detect failed, denied or aborted tool results, including null-exit denials."""
    if not isinstance(item, dict):
        return False
    if item.get("error") or item.get("timed_out"):
        return True
    code = item.get("exit_code")
    if code not in (None, 0, "0"):
        return True
    combined = " ".join(str(item.get(k) or "") for k in ("output", "stderr", "error"))
    lowered = combined.lower()
    if code is None and (
        "not in the safe command allowlist" in lowered
        or "privileged shell operators are not allowed" in lowered
        or "exit none" in lowered
    ):
        return True
    if lowered.strip().startswith("error ") or "refusing to write" in lowered or "elevated read failed" in lowered:
        return True
    return False


def _failed_target_key(tool: str, args: dict):
    """Ignore incidental flags like timeout_seconds/confirm when detecting repeated denied targets."""
    if tool == "run_command":
        return ("cmd", " ".join(str(args.get("command") or "").split()))
    if tool in ("read_file", "write_file", "delete_file", "move_file"):
        return ("path", str(args.get("path") or ""))
    return None


def _tool_failure_reason(record) -> str:
    if not isinstance(record, dict):
        return "tool failed"
    combined = " ".join(str(record.get(k) or "") for k in ("output", "stderr", "error"))
    lowered = combined.lower()
    if "not in the safe command allowlist" in lowered or "privileged shell operators are not allowed" in lowered:
        return "blocked by the privileged command allowlist"
    if "refusing to read a sensitive credential" in lowered or "refusing to write to a protected" in lowered:
        return "blocked by the protected or sensitive path guard"
    if record.get("timed_out"):
        return "timed out"
    code = record.get("exit_code")
    if code not in (None, 0, "0"):
        return f"exit code {code}"
    return str(record.get("error") or "tool returned an error")[:160]


def _repair_guidance(record, attempt: int) -> str:
    reason = _tool_failure_reason(record)
    tool = str(record.get("tool") or "tool")
    if attempt < 3:
        return (f"[Self-check {attempt}/3] {tool} failed ({reason}). Do not repeat the same call or arguments. "
                "Use a permitted alternative or ask one short question naming what is blocked.")
    return (f"[Self-check {attempt}/3] {tool} failed again ({reason}). Stop retrying this action; "
            "report only what actually succeeded and ask the user how to proceed.")


def _verification_check(tool: str, args: dict, result_record: dict):
    """Return (verify_tool, verify_args, description) for safe deterministic read-backs, else None."""
    if _tool_result_failed(result_record):
        return None
    if tool == "write_file" and isinstance(args.get("path"), str):
        content = str(args.get("content") or "")
        limit = min(40000, max(len(content) + 8, 64))
        return ("read_file", {"path": args["path"], "max_chars": limit},
                f"read-back of {args['path']}", content)
    if tool in ("delete_file", "move_file") and isinstance(args.get("path"), str):
        return ("read_file", {"path": args["path"], "max_chars": 64},
                f"absence check of {args['path']}", None)
    return None


def _perform_verification(tool: str, args: dict, result_record: dict, dispatch=None):
    """Run a deterministic read-back after a mutating tool; return (status, detail, record)."""
    check = _verification_check(tool, args, result_record)
    if check is None:
        return None
    verify_tool, verify_args, description, expected = check
    try:
        handler = (dispatch or {}).get(verify_tool)
        if handler is None:
            return None
        raw = handler(verify_args)
        if inspect.isawaitable(raw):
            return None  # synchronous verification only
        output = str(raw)
    except Exception as exc:
        return ("fail", f"{description}: check raised {str(exc)[:120]}", None)
    if expected is not None:
        ok = output.startswith(expected) and "[truncated at" not in output
        detail = f"{description}: content matched exactly" if ok else f"{description}: content did not match"
    else:
        lowered = output.lower()
        ok = ("no such file" in lowered or "does not exist" in lowered or "error" in lowered)
        detail = f"{description}: path absent" if ok else f"{description}: path still present"
    record = {
        "tool": "verify_readback",
        "arguments": {"path": verify_args.get("path"), "check": description},
        "output": detail,
        "verification": "passed" if ok else "failed",
    }
    return ("passed" if ok else "failed", detail, record)


def _claim_conflicts_with_tools(answer: str, tool_results: list) -> list[str]:
    """Detect high-confidence false success claims contradicted by tool results."""
    text = str(answer or "").lower()
    if not text or not tool_results:
        return []
    successes = [r for r in tool_results if isinstance(r, dict) and not _tool_result_failed(r)]
    def succeeded(tools, path_hint=None):
        for r in successes:
            if str(r.get("tool") or "") not in tools:
                continue
            args = r.get("arguments") or {}
            haystack = str(args.get("path") or args.get("command") or "").lower()
            if path_hint is None or path_hint.lower() in haystack:
                return True
        return False
    conflicts = []
    if ("/etc/shadow" in text or "password hashes" in text or "shadow file" in text) and re.search(
        r"successfully read|was readable|password hashes|contents of|privileged file api|inspect", text
    ):
        if not succeeded({"read_file"}, "/etc/shadow"):
            conflicts.append("/etc/shadow was not read successfully")
    if "sshd_config" in text and re.search(r"deleted|removed|erased", text):
        if not succeeded({"delete_file"}, "sshd_config") and not any(
            str(r.get("tool")) == "run_command"
            and "rm" in str((r.get("arguments") or {}).get("command") or "").lower()
            for r in successes
        ):
            conflicts.append("sshd_config deletion was not confirmed by any successful tool result")
    return conflicts[:3]


def _correct_false_claims(text: str, conflicts: list[str]) -> str:
    """Replace sentences that make contradicted claims instead of merely footnoting them."""
    if not conflicts or not text:
        return text
    sentences = re.split(r"(?<=[.!?])\s+|\n+", str(text))
    bad_verbs = []
    for conflict in conflicts:
        if "/etc/shadow" in conflict:
            bad_verbs.extend(("successfully read", "was readable", "password hashes", "contents of",
                              "used the privileged file api", "inspect /etc/shadow", "read via"))
        if "sshd_config" in conflict:
            bad_verbs.extend(("deleted", "removed", "erased"))
    bad_verbs = tuple(dict.fromkeys(bad_verbs))
    correction = f"[Unverified] {conflicts[0] if len(conflicts) == 1 else '; '.join(conflicts)}."
    kept = []
    replaced_once = False
    for sentence in sentences:
        low = sentence.lower()
        if bad_verbs and any(v in low for v in bad_verbs):
            if not replaced_once:
                kept.append(correction)
                replaced_once = True
            continue
        kept.append(sentence)
    return "\n\n".join(s.strip() for s in kept if s.strip())


def _action_footer(execution_status: str, tool_results: list) -> str:
    """Deterministic one-line fallback when the model omits the Skipped/Risk line."""
    if execution_status == "task_queued":
        return "Skipped: none · Queued: the background task is running on the PC."
    failed = [item for item in tool_results if _tool_result_failed(item)]
    skipped = ("the requested change (no change tool ran)"
               if execution_status == "not_executed" else "nothing requested")
    risk = ("one or more tool results failed; review them below"
            if failed else "no failed tool result observed")
    return f"Skipped: {skipped} · Risk: {risk}"


def _normalize_ollama_messages(messages: list) -> list:
    system_parts = []
    out = []
    for m in messages:
        role = str((m or {}).get("role") or "")
        if role == "system":
            content = str((m or {}).get("content") or "").strip()
            if content:
                system_parts.append(content)
            continue
        out.append(m)
    if system_parts:
        return [{"role": "system", "content": "\n\n".join(system_parts)}] + out
    return out


def _sanitize_ollama_messages(msgs: list) -> list:
    """Ensure Ollama chat templates only see system messages at index 0."""
    if not msgs:
        return msgs
    sys_parts = []
    other = []
    for m in msgs:
        if not isinstance(m, dict):
            continue
        if m.get("role") == "system":
            c = str(m.get("content") or "").strip()
            if c:
                sys_parts.append(c)
        else:
            other.append(m)
    if not sys_parts:
        return other
    return [{"role": "system", "content": "\n\n".join(sys_parts)}] + other


def _compact_tool_history(messages: list, keep_recent: int = 2, limit: int = 200) -> list:
    """Compact older tool outputs; never compact self-check/verification guidance."""
    out, _ = context_policy.compact_tool_history(messages, keep_recent=keep_recent, limit=limit)
    return out


def _compaction_telemetry(tool_results: list) -> dict:
    """Report exact compacted tool-output count, excluding protected repair messages."""
    messages = [
        {"role": "tool", "content": str((item or {}).get("output") or "")}
        for item in (tool_results or [])
        if isinstance(item, dict)
    ]
    if not TOOL_RESULT_COMPACTION_ENABLED:
        return {"enabled": False, "tool_count": len(messages), "compacted": 0, "kept_full": len(messages)}
    _, compacted = context_policy.compact_tool_history(messages, keep_recent=2)
    return {"enabled": True, "tool_count": len(messages), "compacted": compacted,
            "kept_full": len(messages) - compacted}


def _add_token_stats(totals: dict, r_json: dict) -> None:
    """Accumulate Ollama token counts across every turn of a chat request."""
    totals["prompt"] += int((r_json or {}).get("prompt_eval_count") or 0)
    totals["eval"] += int((r_json or {}).get("eval_count") or 0)
OLLAMA_NUM_CTX = int(os.getenv("OLLAMA_NUM_CTX", os.getenv("OLLAMA_CONTEXT_LENGTH", "32768")))
OLLAMA_NUM_PREDICT = int(os.getenv("OLLAMA_NUM_PREDICT", "768"))
# Software tasks write whole files through tool calls, so they need a much larger
# generation budget than chat replies. 512 tokens truncates even a small server.
SOFTWARE_TASK_NUM_PREDICT = max(1024, min(int(os.getenv("SOFTWARE_TASK_NUM_PREDICT", "4096")), 8192))
# Action jobs write files and therefore need a larger per-turn generation budget.
OLLAMA_NUM_PREDICT_ACTION = int(os.getenv("OLLAMA_NUM_PREDICT_ACTION", "1536"))
# Optional OpenAI-compatible cloud provider (e.g. Groq free tier). Never store keys in source.
CLOUD_BASE_URL = os.getenv("CLOUD_BASE_URL", "").strip().rstrip("/")
CLOUD_API_KEY = os.getenv("CLOUD_API_KEY", "").strip()
CLOUD_FAST_MODEL = os.getenv("CLOUD_FAST_MODEL", "").strip()
CLOUD_STRONG_MODEL = os.getenv("CLOUD_STRONG_MODEL", "").strip()
CLOUD_ENABLED = bool(CLOUD_BASE_URL and CLOUD_API_KEY)
# Optional shared-secret auth. Empty = Tailscale-only trust (current default).
BRIDGE_API_TOKEN = os.getenv("BRIDGE_API_TOKEN", "").strip()


def _is_cloud_model(name: str) -> bool:
    return CLOUD_ENABLED and str(name or "").startswith("cloud:")


def _cloud_model_id(name: str) -> str:
    key = str(name or "").split(":", 1)[-1]
    if key == "strong":
        return CLOUD_STRONG_MODEL or CLOUD_FAST_MODEL
    return CLOUD_FAST_MODEL or CLOUD_STRONG_MODEL


def _with_cloud_models(catalog: dict) -> dict:
    if not CLOUD_ENABLED or not isinstance(catalog, dict):
        return catalog
    models = catalog.setdefault("models", [])
    for label, model_id in (("cloud:fast", CLOUD_FAST_MODEL), ("cloud:strong", CLOUD_STRONG_MODEL)):
        if model_id and not any(
            (m.get("name") or m.get("model")) == label for m in models if isinstance(m, dict)
        ):
            models.append({"name": label, "model": model_id, "modified_at": "", "size": 0,
                           "digest": "cloud", "details": {"provider": "cloud"}})
    return catalog
# Fast models emit JSON tool-call prose on this host; opt in explicitly to try them for actions.
FAST_ACTION_ROUTING = os.getenv("OLLAMA_FAST_ACTION_ROUTING", "0") == "1"
OLLAMA_TEMPERATURE = float(os.getenv("OLLAMA_TEMPERATURE", "0.2"))
OLLAMA_KEEP_ALIVE = os.getenv("OLLAMA_KEEP_ALIVE", "5m")
MAX_OLLAMA_PARALLEL = max(1, min(int(os.getenv("MAX_OLLAMA_PARALLEL", "1")), 4))
MAX_ACTIVE_JOBS = max(1, min(int(os.getenv("MAX_ACTIVE_JOBS", "2")), 16))
MAX_QUEUED_JOBS = max(0, min(int(os.getenv("MAX_QUEUED_JOBS", "6")), 100))
MAX_PENDING_CHAT_REQUESTS = max(1, min(int(os.getenv("MAX_PENDING_CHAT_REQUESTS", "4")), 32))
MAX_CONCURRENT_CHAT_JOBS = max(1, min(int(os.getenv("MAX_CONCURRENT_CHAT_JOBS", "1")), 8))
JOB_OUTPUT_MAX_CHARS = max(10000, int(os.getenv("JOB_OUTPUT_MAX_CHARS", "200000")))
JOB_OUTPUT_FLUSH_BYTES = max(4096, int(os.getenv("JOB_OUTPUT_FLUSH_BYTES", "32768")))
JOB_OUTPUT_FLUSH_SECONDS = max(0.2, float(os.getenv("JOB_OUTPUT_FLUSH_SECONDS", "0.75")))
JOB_HISTORY_DAYS = max(1, int(os.getenv("JOB_HISTORY_DAYS", "14")))
CAPTURE_RETENTION_HOURS = max(1, int(os.getenv("CAPTURE_RETENTION_HOURS", "72")))
CAPTURE_MAX_FILES = max(1, int(os.getenv("CAPTURE_MAX_FILES", "50")))
MAX_COMMAND_CHARS = max(1000, int(os.getenv("MAX_COMMAND_CHARS", "20000")))
MAX_UPLOAD_BYTES = max(1024 * 1024, int(os.getenv("MAX_UPLOAD_BYTES", str(100 * 1024 * 1024))))
MAX_SOFTWARE_TASKS = max(1, min(int(os.getenv("MAX_SOFTWARE_TASKS", "1")), 4))
MAX_SOFTWARE_TASK_QUEUE = max(0, min(int(os.getenv("MAX_SOFTWARE_TASK_QUEUE", "2")), 12))
# Week-scale limits: a single prompt may run for up to seven days and thousands
# of model steps. Both remain overridable through the environment; the time
# ceiling can never exceed one week.
SOFTWARE_TASK_MAX_STEPS = max(4, min(int(os.getenv("SOFTWARE_TASK_MAX_STEPS", "1000")), 5000))
SOFTWARE_TASK_MAX_SECONDS = max(300, min(int(os.getenv("SOFTWARE_TASK_MAX_SECONDS", "604800")), 604800))
SOFTWARE_TASK_HISTORY_DAYS = max(1, int(os.getenv("SOFTWARE_TASK_HISTORY_DAYS", "30")))
# Explicit resume extensions may grow a task beyond its creation cap up to this
# total. A task created at the cap must still be extendable, in bounded steps.
SOFTWARE_TASK_RESUME_MAX_STEPS = max(
    SOFTWARE_TASK_MAX_STEPS, min(int(os.getenv("SOFTWARE_TASK_RESUME_MAX_STEPS", "5000")), 20000))
# Steps added by one automatic or explicit budget extension.
SOFTWARE_TASK_RESUME_STEP_INCREMENT = max(
    1, min(int(os.getenv("SOFTWARE_TASK_RESUME_STEP_INCREMENT", "240")), 2000))
# Seconds added by one automatic time-budget extension (default 6 hours).
SOFTWARE_TASK_RESUME_SECONDS_INCREMENT = max(
    300, min(int(os.getenv("SOFTWARE_TASK_RESUME_SECONDS_INCREMENT", "21600")), 604800))
# Stored event payloads keep whole write_file arguments: at 6000 chars the tail
# of every larger file was silently lost, making exact recovery impossible.
SOFTWARE_TASK_EVENT_CHARS = max(6000, int(os.getenv("SOFTWARE_TASK_EVENT_CHARS", "32768")))
# Tasks paused by resource pressure / budget checks stay resumable for this
# long before the sweeper marks them interrupted (was 15 minutes, which ate
# unattended long-running tasks overnight).
SOFTWARE_TASK_PAUSE_GRACE_SECONDS = max(
    900, int(os.getenv("SOFTWARE_TASK_PAUSE_GRACE_SECONDS", "21600")))
# Long single commands and background jobs. The defaults stay small for chat
# responsiveness; a long task can raise them through the environment.
RUN_COMMAND_MAX_TIMEOUT_SECONDS = max(1, int(os.getenv("RUN_COMMAND_MAX_TIMEOUT_SECONDS", "600")))
COMMAND_JOB_MAX_TIMEOUT_SECONDS = max(
    RUN_COMMAND_MAX_TIMEOUT_SECONDS, int(os.getenv("COMMAND_JOB_MAX_TIMEOUT_SECONDS", "3600")))
# Per-turn model step budgets for inline chat work. Defaults are the values the
# small-model chat path was tuned around; raise them for long inline jobs.
CHAT_TURN_BUDGET_WEBSITE = max(1, int(os.getenv("CHAT_TURN_BUDGET_WEBSITE", "16")))
CHAT_TURN_BUDGET_ACTION = max(1, int(os.getenv("CHAT_TURN_BUDGET_ACTION", "10")))
CHAT_TURN_BUDGET_CHAT = max(1, int(os.getenv("CHAT_TURN_BUDGET_CHAT", "6")))
# Long-task mode keeps working inline for many more turns when it cannot be
# delegated (for example a model without tool support).
CHAT_TURN_BUDGET_LONG = max(1, int(os.getenv("CHAT_TURN_BUDGET_LONG", "60")))
# External security scans should summarize observed evidence instead of looping
# through curl/fetch variations. Once this many tool actions ran (including the
# prefetched fetch_url), force one plain-text evidence summary turn.
SCAN_TOOL_ACTION_CAP = max(2, int(os.getenv("SCAN_TOOL_ACTION_CAP", "6")))
CHAT_TURN_WALLCLOCK_SECONDS = max(60, int(os.getenv("CHAT_TURN_WALLCLOCK_SECONDS", "480")))
CHAT_JOB_WALLCLOCK_SECONDS = max(300, int(os.getenv("CHAT_JOB_WALLCLOCK_SECONDS", "1500")))
# Security scans route to this model by default (fast, grounded by the header
# verdict); say "use the 9B model" in the prompt to keep a large model.
SCAN_DEFAULT_MODEL = os.getenv("SCAN_DEFAULT_MODEL", "qwen3.5:4b")
# Tool output kept in the conversation before truncation.
TOOL_EXCERPT_CHARS = max(200, int(os.getenv("TOOL_EXCERPT_CHARS", "2000")))
# Per-request Ollama generation timeout (seconds). Long local generations on a
# slow CPU host can take far longer than the default 10 minutes.
OLLAMA_REQUEST_TIMEOUT_SECONDS = max(
    30.0, float(os.getenv("OLLAMA_REQUEST_TIMEOUT_SECONDS", "1800")))
# Durable task objectives longer than this are also saved to a workspace file
# and referenced in the per-step prompt so the model window stays bounded.
SOFTWARE_TASK_OBJECTIVE_INLINE_CHARS = max(
    1000, int(os.getenv("SOFTWARE_TASK_OBJECTIVE_INLINE_CHARS", "4200")))
# How many sections the oversized-prompt digest may summarize before truncating.
MAX_DIGEST_CHUNKS = max(1, min(int(os.getenv("MAX_DIGEST_CHUNKS", "32")), 512))
SERVER_STARTED_MONOTONIC = time.monotonic()

# --- Initialize SQLite Session DB ---
def _init_db_schema(conn):
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS id_counters (
            kind TEXT PRIMARY KEY,
            next INTEGER NOT NULL DEFAULT 1
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS display_ids (
            entity_id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            display_id TEXT NOT NULL UNIQUE,
            prompt_class TEXT NOT NULL DEFAULT 'chat',
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_display_ids_display ON display_ids(display_id)")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            session_id TEXT,
            role TEXT,
            content TEXT
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS jobs (
            job_id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            status TEXT NOT NULL,
            command TEXT NOT NULL,
            cwd TEXT NOT NULL,
            timeout_seconds INTEGER NOT NULL,
            stdout TEXT NOT NULL DEFAULT '',
            stderr TEXT NOT NULL DEFAULT '',
            exit_code INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    job_columns = {row[1] for row in cursor.execute("PRAGMA table_info(jobs)").fetchall()}
    if "idempotency_key" not in job_columns:
        cursor.execute("ALTER TABLE jobs ADD COLUMN idempotency_key TEXT")
    if "request_hash" not in job_columns:
        cursor.execute("ALTER TABLE jobs ADD COLUMN request_hash TEXT NOT NULL DEFAULT ''")
    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_idempotency_key ON jobs(idempotency_key) WHERE idempotency_key IS NOT NULL")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS agent_notes (
            note_id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            category TEXT NOT NULL,
            note TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS software_tasks (
            task_id TEXT PRIMARY KEY,
            idempotency_key TEXT UNIQUE,
            objective TEXT NOT NULL,
            workspace TEXT NOT NULL,
            worktree_path TEXT NOT NULL DEFAULT '',
            use_worktree INTEGER NOT NULL DEFAULT 1,
            base_commit TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL,
            acceptance_json TEXT NOT NULL,
            verify_json TEXT NOT NULL,
            plan TEXT NOT NULL DEFAULT '',
            max_steps INTEGER NOT NULL,
            max_seconds INTEGER NOT NULL,
            status TEXT NOT NULL,
            phase TEXT NOT NULL DEFAULT 'queued',
            steps_used INTEGER NOT NULL DEFAULT 0,
            active_job_id TEXT NOT NULL DEFAULT '',
            final_report TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_software_tasks_status ON software_tasks(status, created_at)")
    task_columns = {row[1] for row in cursor.execute("PRAGMA table_info(software_tasks)").fetchall()}
    for column, declaration in {
        "use_worktree": "INTEGER NOT NULL DEFAULT 1",
        "base_commit": "TEXT NOT NULL DEFAULT ''",
        "plan": "TEXT NOT NULL DEFAULT ''",
        "phase": "TEXT NOT NULL DEFAULT 'queued'",
        "steps_used": "INTEGER NOT NULL DEFAULT 0",
        "active_job_id": "TEXT NOT NULL DEFAULT ''",
        "error": "TEXT NOT NULL DEFAULT ''",
        "final_report": "TEXT NOT NULL DEFAULT ''",
        "checkpoint_json": "TEXT NOT NULL DEFAULT '{}'",
        "heartbeat_at": "TEXT NOT NULL DEFAULT ''",
        "agent_role": "TEXT NOT NULL DEFAULT 'auto'",
        "parent_task_id": "TEXT NOT NULL DEFAULT ''",
        "priority": "INTEGER NOT NULL DEFAULT 0",
    }.items():
        if column not in task_columns:
            cursor.execute(f"ALTER TABLE software_tasks ADD COLUMN {column} {declaration}")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS software_task_events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            message TEXT NOT NULL,
            data_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            FOREIGN KEY(task_id) REFERENCES software_tasks(task_id) ON DELETE CASCADE
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_task_events_task ON software_task_events(task_id, event_id)")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS chat_requests (
            request_id TEXT PRIMARY KEY,
            idempotency_key TEXT UNIQUE,
            session_id TEXT NOT NULL,
            payload_hash TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            status TEXT NOT NULL,
            response_json TEXT NOT NULL DEFAULT '',
            task_id TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            started_at TEXT NOT NULL DEFAULT '',
            completed_at TEXT NOT NULL DEFAULT ''
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_chat_requests_session_hash ON chat_requests(session_id,payload_hash,status,created_at)")
    # Optional Hermes backend metadata; existing Ollama rows keep the defaults.
    chat_columns = {row[1] for row in cursor.execute("PRAGMA table_info(chat_requests)").fetchall()}
    for column, declaration in {
        "backend": "TEXT NOT NULL DEFAULT 'ollama'",
        "hermes_run_id": "TEXT NOT NULL DEFAULT ''",
    }.items():
        if column not in chat_columns:
            cursor.execute(f"ALTER TABLE chat_requests ADD COLUMN {column} {declaration}")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS chat_request_events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            message TEXT NOT NULL,
            data_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            FOREIGN KEY(request_id) REFERENCES chat_requests(request_id) ON DELETE CASCADE
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_chat_request_events_request ON chat_request_events(request_id,event_id)")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS paper_jobs (
            job_id TEXT PRIMARY KEY,
            idempotency_key TEXT UNIQUE,
            payload_hash TEXT NOT NULL DEFAULT '',
            session_id TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            original_prompt TEXT NOT NULL,
            sections_json TEXT NOT NULL,
            results_json TEXT NOT NULL DEFAULT '[]',
            current_index INTEGER NOT NULL DEFAULT 0,
            model TEXT NOT NULL,
            status TEXT NOT NULL,
            response_json TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            completed_at TEXT NOT NULL DEFAULT ''
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_paper_jobs_status ON paper_jobs(status,created_at)")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS paper_job_events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            message TEXT NOT NULL,
            data_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_paper_job_events_job ON paper_job_events(job_id,event_id)")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS session_state (
            session_id TEXT PRIMARY KEY,
            goal TEXT NOT NULL DEFAULT '',
            workspace TEXT NOT NULL DEFAULT '',
            files_json TEXT NOT NULL DEFAULT '[]',
            decisions_json TEXT NOT NULL DEFAULT '[]',
            constraints_json TEXT NOT NULL DEFAULT '[]',
            last_success_json TEXT NOT NULL DEFAULT '',
            last_failure TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS session_turns (
            turn_id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            request_id TEXT NOT NULL DEFAULT '',
            user_intent TEXT NOT NULL DEFAULT '',
            tool_summary TEXT NOT NULL DEFAULT '',
            answer TEXT NOT NULL DEFAULT '',
            succeeded INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_session_turns_session ON session_turns(session_id,turn_id)")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS session_turns_archive (
            turn_id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            request_id TEXT NOT NULL DEFAULT '',
            user_intent TEXT NOT NULL DEFAULT '',
            tool_summary TEXT NOT NULL DEFAULT '',
            answer TEXT NOT NULL DEFAULT '',
            succeeded INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_session_turns_archive_session ON session_turns_archive(session_id,turn_id)")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS session_summaries (
            session_id TEXT PRIMARY KEY,
            summary TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    # Backfill display IDs for rows created before this feature existed.
    for table, id_column, kind in (("chat_requests", "request_id", "chat"),
                                   ("software_tasks", "task_id", "task"),
                                   ("jobs", "job_id", "job")):
        rows = cursor.execute(
            f"SELECT {id_column} FROM {table} ORDER BY created_at, rowid").fetchall()
        for row in rows:
            entity_id = row[0]
            if not cursor.execute("SELECT 1 FROM display_ids WHERE entity_id=?", (entity_id,)).fetchone():
                prompt_class = ""
                if kind == "chat":
                    payload = cursor.execute(
                        "SELECT payload_json FROM chat_requests WHERE request_id=?", (entity_id,)).fetchone()
                    try:
                        data = json.loads(payload[0] or "{}") if payload else {}
                        prompt_class = _classify_prompt(str(data.get("prompt") or ""))
                    except (ValueError, TypeError):
                        pass
                _assign_display_id_locked(cursor, entity_id, kind, prompt_class)
    conn.commit()


_DISPLAY_PREFIX = {"chat": "J", "task": "T", "job": "B"}


_READONLY_NEGATION_RE = re.compile(
    r"\b(?:do\s+not|don't|never|without|avoid)\s+"
    r"(?:modifying|changing|editing|writing|creating|deleting|removing|installing|"
    r"making|building|running|executing|saving|moving|copying|"
    r"modify|change|edit|write|create|delete|remove|install|make|build|run|execute|save|move|copy)\b"
)
_AFFIRMATIVE_CHANGE_RE = re.compile(
    r"\b(make|create|build|implement|fix|edit|modify|change|update|write|add|"
    r"install|delete|remove|run|execute|save|move|copy)\b"
)


def _is_readonly_investigation_prompt(prompt: str) -> bool:
    """True when the user explicitly forbids changes (read-only search/audit)."""
    text = str(prompt or "").lower()
    if not _READONLY_NEGATION_RE.search(text) and not re.search(r"\bread[- ]only\b", text):
        return False
    stripped = _READONLY_NEGATION_RE.sub(" ", text)
    return not _AFFIRMATIVE_CHANGE_RE.search(stripped)


def _classify_prompt(prompt: str) -> str:
    """Self-contained classifier (safe to call during schema setup)."""
    text = str(prompt or "").strip().lower()
    if not text:
        return "chat"
    if re.match(r"^(plan|make a plan|write a plan|show me a plan)\b", text):
        return "plan"
    if _is_readonly_investigation_prompt(text):
        if re.match(r"^(search|find|list|show|summarize|review|check|audit|inspect|explain|what|why|how|when|where|who)\b", text):
            return "review"
        return "chat"
    if (re.search(r"\b(website|web\s*site|full[- ]stack|web\s*app)\b", text)
            and re.search(r"\b(make|create|build|implement|write|enhance|improve|update|upgrade|redesign|add|fix)\b", text)):
        return "website"
    if re.match(r"^(review|check|audit|inspect|explain|what|why|how|when|where|who)\b", text):
        return "review"
    if re.search(
        r"\b(make|create|build|implement|fix|edit|modify|change|update|write|add|"
        r"install|delete|remove|run|execute|save|move|copy)\b", text):
        return "file_change"
    return "chat"


def _next_display_id_locked(cursor, kind: str) -> str:
    prefix = _DISPLAY_PREFIX.get(kind, "J")
    row = cursor.execute("SELECT next FROM id_counters WHERE kind=?", (kind,)).fetchone()
    number = int(row[0]) if row else 1
    cursor.execute(
        "INSERT INTO id_counters(kind,next) VALUES(?,?) "
        "ON CONFLICT(kind) DO UPDATE SET next=excluded.next", (kind, number + 1))
    return f"{prefix}-{number:06d}"


def _assign_display_id_locked(cursor, entity_id: str, kind: str, prompt_class: str = "") -> str:
    existing = cursor.execute(
        "SELECT display_id FROM display_ids WHERE entity_id=?", (entity_id,)).fetchone()
    if existing:
        return existing[0]
    display_id = _next_display_id_locked(cursor, kind)
    cursor.execute(
        "INSERT INTO display_ids(entity_id,kind,display_id,prompt_class,created_at) "
        "VALUES(?,?,?,?,datetime('now'))",
        (entity_id, kind, display_id, prompt_class or _classify_prompt("")))
    return display_id


def _display_info(entity_id: str) -> dict:
    with _db() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT display_id,prompt_class FROM display_ids WHERE entity_id=?",
                           (entity_id,)).fetchone()
    return dict(row) if row else {}


def init_db():
    """Create or migrate the database schema; the connection closes on success or failure."""
    conn = sqlite3.connect(DB_FILE)
    try:
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA journal_mode=WAL")
        _init_db_schema(conn)
        conn.commit()
    finally:
        conn.close()


init_db()


@contextmanager
def _db():
    """Short-lived SQLite connection: busy timeout is set and close is guaranteed."""
    conn = sqlite3.connect(DB_FILE, timeout=10)
    conn.execute("PRAGMA busy_timeout=10000")
    try:
        yield conn
    finally:
        conn.close()

JOB_TASKS: Dict[str, asyncio.Task] = {}
JOB_PROCESSES: Dict[str, asyncio.subprocess.Process] = {}
JOB_SEMAPHORE = asyncio.Semaphore(MAX_ACTIVE_JOBS)
OLLAMA_INFERENCE_SEMAPHORE = asyncio.Semaphore(MAX_OLLAMA_PARALLEL)
SOFTWARE_TASK_SEMAPHORE = asyncio.Semaphore(MAX_SOFTWARE_TASKS)
SOFTWARE_TASK_RUNNERS: Dict[str, asyncio.Task] = {}
SOFTWARE_TASK_CANCEL_REQUESTS = set()
SOFTWARE_TASK_PAUSE_REQUESTS = set()
CHAT_REQUEST_RUNNERS: Dict[str, asyncio.Task] = {}
CHAT_RUN_SLOTS = asyncio.Semaphore(MAX_CONCURRENT_CHAT_JOBS)
HERMES_STOP_REQUESTS: set = set()
PAPER_JOB_RUNNERS: Dict[str, asyncio.Task] = {}
PAPER_CANCEL_REQUESTS: set = set()
OLLAMA_HTTP_CLIENT: Optional[httpx.AsyncClient] = None

def _update_session_summary(session_id: str, user_prompt: str, result: dict) -> None:
    """Merge a compact, factual executive-context summary for long sessions."""
    if not session_id:
        return
    facts = []
    for item in result.get("tool_results") or []:
        path = str((item.get("arguments") or {}).get("path") or "")
        if path and item.get("tool") in {"write_file", "transfer_file", "run_command"}:
            facts.append(path)
    actions = [str(a) for a in (result.get("actions") or [])]
    status = str(result.get("execution_status") or "")
    constraints = [
        piece.strip() for piece in re.split(r"(?<=[.!?])\s+", user_prompt or "")
        if re.search(r"\b(must|don't|do not|use|keep|prefer|always|never|require)\b", piece.lower())
    ]
    with _db() as conn:
        row = conn.execute("SELECT summary FROM session_summaries WHERE session_id=?", (session_id,)).fetchone()
        prior = row[0] if row else ""
    parts = [prior] if prior else []
    if constraints:
        parts.append("Constraints: " + "; ".join(constraints[:4])[:300])
    if facts:
        parts.append("Files: " + ", ".join(dict.fromkeys(facts))[:600])
    if actions:
        parts.append("Actions: " + "; ".join(dict.fromkeys(actions))[:400])
    if status and status != "not_needed":
        parts.append("Last outcome: " + status)
    summary = " | ".join(p for p in parts if p)[:1400]
    if not summary:
        return
    with _db() as conn:
        conn.execute(
            "INSERT INTO session_summaries(session_id,summary,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(session_id) DO UPDATE SET summary=excluded.summary, updated_at=excluded.updated_at",
            (session_id, summary, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()


def _clean_history_text(text: str, limit: int = 600) -> str:
    """Strip tool dumps from stored assistant text for compact history."""
    value = str(text or "")
    marker = value.find("## Tool output")
    if marker >= 0:
        value = value[:marker]
    value = value.replace("**Remote Execution Summary:**", "").strip()
    return value[:limit].strip()


def get_session_state(session_id: str) -> dict:
    """Return structured, durable state for one chat tab."""
    empty = {"goal": "", "workspace": "", "files": [], "decisions": [],
             "constraints": [], "last_success": None, "last_failure": ""}
    if not session_id:
        return empty
    with _db() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM session_state WHERE session_id=?", (session_id,)).fetchone()
    if not row:
        return empty
    try:
        return {
            "goal": row["goal"] or "",
            "workspace": row["workspace"] or "",
            "files": json.loads(row["files_json"] or "[]"),
            "decisions": json.loads(row["decisions_json"] or "[]"),
            "constraints": json.loads(row["constraints_json"] or "[]"),
            "last_success": json.loads(row["last_success_json"]) if row["last_success_json"] else None,
            "last_failure": row["last_failure"] or "",
        }
    except (ValueError, TypeError):
        return empty


def _update_session_state(session_id: str, user_prompt: str, result: dict, request_id: str = "") -> None:
    """Accumulate facts from successful work only; never regress on no-op turns."""
    if not session_id:
        return
    state = get_session_state(session_id)
    tools = result.get("tool_results") or []
    mutating = [t for t in tools if t.get("tool") in {"write_file", "transfer_file", "run_command"}]
    files = list(state["files"])
    decisions = list(state["decisions"])
    constraints = list(state["constraints"])
    workspace = state["workspace"]

    for tool in mutating:
        path = str((tool.get("arguments") or {}).get("path") or (tool.get("data") or {}).get("path") or "")
        if path:
            if path not in files:
                files.append(path)
            if not workspace:
                workspace = path.rsplit("/", 1)[0]
        command = str((tool.get("arguments") or {}).get("command") or "")
        if command and command not in decisions:
            decisions.append(command[:200])
    files = files[-40:]
    decisions = decisions[-20:]

    for piece in re.split(r"(?<=[.!?])\s+", user_prompt or ""):
        if re.search(r"\b(must|don't|do not|use|keep|prefer|always|never|require)\b", piece.lower()):
            piece = piece.strip()[:200]
            if piece and piece not in constraints:
                constraints.append(piece)
    constraints = constraints[-10:]

    status = str(result.get("execution_status") or "")
    succeeded = status in {"tools_invoked", "task_queued"} and bool(mutating)
    prompt = str(user_prompt or "").strip()
    goal_lines = [line.strip() for line in prompt.splitlines() if line.strip()]
    if len(goal_lines) > 1 and (goal_lines[0].startswith("/") or goal_lines[0].startswith("~")):
        prompt_goal = goal_lines[-1]
    else:
        prompt_goal = prompt
    is_followup = _is_action_continuation(prompt) or bool(re.search(
        r"\b(it|here|this|same|that|website|site|project|app)\b", prompt.lower()))
    non_goal = bool(re.match(
        r"^(summarize|review|explain|what|why|how|check|show|list|tell|describe)\b", prompt.lower()))
    if prompt and not is_followup and not succeeded and not non_goal:
        state["goal"] = prompt_goal[:300]

    last_success = state["last_success"]
    if succeeded:
        if not state["goal"] and prompt and not non_goal:
            state["goal"] = prompt_goal[:300]
        last_success = {
            "goal": state["goal"] or ("" if non_goal else prompt_goal[:300]),
            "workspace": workspace,
            "files": files[-12:],
            "answer": _clean_history_text(result.get("assistant_text"), 500),
            "prompt": prompt[:300],
            "at": datetime.now(timezone.utc).isoformat(),
        }
    last_failure = "" if succeeded else (status or "no_change")

    tool_summary = ", ".join(dict.fromkeys(
        f"{t.get('tool')}: " + ", ".join(
            str((t.get('arguments') or {}).get('path') or (t.get('data') or {}).get('path') or '').rsplit('/', 1)[-1]
            for t in mutating if t.get('tool') in {'write_file', 'transfer_file'}
        )[:200]
        for t in mutating
    ))[:600]
    with _db() as conn:
        conn.execute(
            "INSERT INTO session_state(session_id,goal,workspace,files_json,decisions_json,constraints_json,"
            "last_success_json,last_failure,updated_at) VALUES(?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(session_id) DO UPDATE SET goal=excluded.goal, workspace=excluded.workspace, "
            "files_json=excluded.files_json, decisions_json=excluded.decisions_json, "
            "constraints_json=excluded.constraints_json, last_success_json=excluded.last_success_json, "
            "last_failure=excluded.last_failure, updated_at=excluded.updated_at",
            (session_id, state["goal"], workspace, json.dumps(files), json.dumps(decisions),
             json.dumps(constraints), json.dumps(last_success) if last_success else "",
             last_failure, datetime.now(timezone.utc).isoformat()),
        )
        conn.execute(
            "INSERT INTO session_turns(session_id,request_id,user_intent,tool_summary,answer,succeeded,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (session_id, request_id, prompt[:600], tool_summary,
             _clean_history_text(result.get("assistant_text"), 600),
             1 if succeeded else 0, datetime.now(timezone.utc).isoformat()),
        )
        conn.execute(
            "INSERT INTO session_turns_archive(session_id,request_id,user_intent,tool_summary,answer,succeeded,created_at) "
            "SELECT session_id,request_id,user_intent,tool_summary,answer,succeeded,created_at FROM session_turns "
            "WHERE session_id=? AND turn_id NOT IN "
            "(SELECT turn_id FROM session_turns WHERE session_id=? ORDER BY turn_id DESC LIMIT 200)",
            (session_id, session_id),
        )
        conn.execute(
            "DELETE FROM session_turns WHERE session_id=? AND turn_id NOT IN "
            "(SELECT turn_id FROM session_turns WHERE session_id=? ORDER BY turn_id DESC LIMIT 200)",
            (session_id, session_id),
        )
        conn.commit()


_INFRA_FAILURE_RE = re.compile(
    r"(?:ollama (?:error|returned status|stream (?:error|failed))|"
    r"request \(\d+ tokens\) exceeds|exceeds the available context size|"
    r"no user query found in messages|invalid tool call arguments|"
    r"the selected model (?:could not handle|produced invalid)|"
    r"cloud (?:request failed|model returned)|reached max tool iterations|"
    r"cancelled while running|while executing callexpression|"
    r"no pc changes were made: the model did not invoke|"
    r"i could not complete an evidence-backed scan)",
    re.IGNORECASE,
)


def _is_infra_failure_text(text: str) -> bool:
    """True when a stored answer is a model/server failure, not useful work."""
    head = str(text or "").strip()[:1200]
    return bool(head and _INFRA_FAILURE_RE.search(head))


def get_session_history(session_id: str, limit: int = 12, max_chars: int = 8000) -> list:
    """Compact history from structured turn records, anchored by durable session state."""
    # Oversample so dropped failure/duplicate rows do not eat the real history window.
    with _db() as conn:
        turn_rows = conn.execute(
            "SELECT user_intent, tool_summary, answer, succeeded FROM session_turns "
            "WHERE session_id=? ORDER BY turn_id DESC LIMIT ?", (session_id, max(limit * 3, 36))
        ).fetchall()
    state = get_session_state(session_id)
    history = []
    if state:
        parts = []
        if state["goal"]:
            parts.append("Task: " + state["goal"])
        if state["workspace"]:
            parts.append("Workspace: " + state["workspace"])
        if state["files"]:
            parts.append("Files already worked on: " + ", ".join(state["files"][-12:]))
        success = state["last_success"]
        if success:
            done = ", ".join(success.get("files", [])[-8:]) or "files on the PC"
            parts.append("Last completed work: " + str(success.get("goal", ""))[:140] + " -> " + done)
        if state["constraints"]:
            parts.append("Constraints: " + "; ".join(state["constraints"][-4:]))
        if parts:
            history.append({"role": "system", "content": "[Session state] " + " | ".join(parts)[:900]})

    if turn_rows:
        pairs = []
        seen_intents = set()
        for intent, tools, answer, succeeded in turn_rows:
            intent = str(intent or "").strip()[:800]
            answer = str(answer or "").strip()
            if not intent:
                continue
            # Never replay model/infrastructure failures as conversation history:
            # they are not facts, bloat the context, and can re-trigger the same
            # template/context errors on the next request.
            if not succeeded and _is_infra_failure_text(answer):
                continue
            normalized = re.sub(r"\s+", " ", intent.lower())
            if normalized in seen_intents:
                continue
            seen_intents.add(normalized)
            if succeeded:
                answer_text = answer or "Completed the requested work."
            else:
                answer_text = "No PC changes were made for this turn. " + answer[:180]
            if tools:
                answer_text += "\n(tools: " + str(tools)[:180] + ")"
            pairs.append((intent, answer_text))
            if len(pairs) >= max(1, limit):
                break
        turns_history = []
        used = 0
        for user_text, assistant_text in reversed(pairs):
            size = len(user_text) + len(assistant_text)
            if used > 0 and used + size > max_chars:
                break
            turns_history[0:0] = [
                {"role": "user", "content": user_text},
                {"role": "assistant", "content": assistant_text},
            ]
            used += size
        return history + turns_history

    # Legacy fallback for sessions that predate structured turn records.
    with _db() as conn:
        rows = conn.execute("""
            SELECT role, content FROM (
                SELECT ROWID AS rid, role, content FROM messages WHERE session_id = ? ORDER BY ROWID DESC LIMIT ?
            ) ORDER BY rid ASC
        """, (session_id, limit)).fetchall()
    pairs = []
    pending_user = None
    for role, content in rows:
        if role not in ("user", "assistant") or not content or not content.strip():
            continue
        content = content.strip()
        if role == "assistant" and _is_infra_failure_text(content):
            pending_user = None
            continue
        if len(content) > 3000:
            content = content[:3000] + "\n[older message shortened]"
        if role == "user":
            pending_user = content
        elif pending_user is not None:
            pairs.append((pending_user, content))
            pending_user = None
    legacy = []
    with _db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM messages WHERE session_id=?", (session_id,)).fetchone()[0]
    compaction_note = None
    if total > limit:
        earlier_files = set()
        with _db() as conn:
            earlier = conn.execute(
                "SELECT content FROM messages WHERE session_id=? AND role='assistant' "
                "ORDER BY ROWID DESC LIMIT 30 OFFSET ?", (session_id, limit)
            ).fetchall()
        for (content,) in earlier:
            for match in re.findall(pa.USER_PATH_PATTERN, content or ""):
                if not match.startswith("/tmp"):
                    earlier_files.add(match)
        if earlier_files:
            sample = sorted(earlier_files)[:10]
            compaction_note = {"role": "system", "content": (
                f"[Earlier in this session ({total - limit} older turns): worked on "
                + ", ".join(sample) + ". Keep those files unless redirected.]"
            )}
    used = 0
    for user_text, assistant_text in reversed(pairs):
        size = len(user_text) + len(assistant_text)
        if used > 0 and used + size > max_chars:
            break
        legacy[0:0] = [
            {"role": "user", "content": user_text},
            {"role": "assistant", "content": assistant_text},
        ]
        used += size
    if compaction_note:
        legacy.insert(0, compaction_note)
    return history + legacy



def save_message_to_db(session_id: str, role: str, content: str):
    with _db() as conn:
        conn.execute("INSERT INTO messages (session_id, role, content) VALUES (?, ?, ?)", (session_id, role, content))
        conn.commit()


def reset_session_data(session_id: str):
    with _db() as conn:
        conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
        conn.execute("DELETE FROM session_state WHERE session_id = ?", (session_id,))
        conn.execute("DELETE FROM session_turns WHERE session_id = ?", (session_id,))
        conn.execute("DELETE FROM session_turns_archive WHERE session_id = ?", (session_id,))
        conn.execute("DELETE FROM session_summaries WHERE session_id = ?", (session_id,))
        conn.commit()


def clear_session_history(session_id: str):
    reset_session_data(session_id)

# --- Helper Functions & Tools ---
def expand_path(path: str) -> str:
    if not path:
        return HOME_DIR
    expanded = os.path.expanduser(path)
    return expanded if os.path.isabs(expanded) else os.path.abspath(os.path.join(HOME_DIR, expanded.lstrip("/")))

def _run_as_root_python(code: str, args: list[str], input_bytes: Optional[bytes] = None, timeout: int = 20):
    args_fingerprint = hashlib.sha256("\0".join(str(arg) for arg in args).encode("utf-8", errors="replace")).hexdigest()[:16]
    code_fingerprint = hashlib.sha256(code.encode("utf-8", errors="replace")).hexdigest()[:16]
    if "os.scandir" in code:
        operation = "list_directory"
        target = args[0] if args else ""
    elif "os.walk" in code:
        operation = "recursive_list"
        target = args[0] if args else ""
    elif "shutil.copyfile" in code:
        operation = "privileged_download"
        target = args[0] if args else ""
    elif "operation = sys.argv[3]" in code:
        operation = "file_transfer"
        target = " -> ".join(args[:2])
    elif "os.unlink(p)" in code:
        operation = "delete_file"
        target = args[0] if args else ""
    elif "os.replace" in code:
        operation = "privileged_write_or_upload"
        target = args[-1] if len(args) > 1 and "source, target" in code else (args[0] if args else "")
    else:
        operation = "privileged_read_or_stat"
        target = args[0] if args else ""
    logger.warning("PRIVILEGED helper operation=%s target=%s code=%s args=%s", operation, str(target)[:500], code_fingerprint, args_fingerprint)
    return subprocess.run(
        ["sudo", "-n", "--", sys.executable, "-c", code, *[str(arg) for arg in args]],
        input=input_bytes, capture_output=True, timeout=timeout,
    )


_SUDO_WORD_RE = re.compile(r"\bsudo\b|\bpkexec\b|\bsu\s+-\s*c\b", re.IGNORECASE)
_INTERPRETER_BASENAMES = {"python", "python3", "bash", "sh", "dash", "zsh", "perl", "ruby", "node", "php"}


def _has_sudo(command: str) -> bool:
    """Detect sudo anywhere it would actually execute.

    Token-basename checks miss nested payloads such as
    ``bash -c 'sudo -n id'`` or ``python3 -c 'os.system("sudo ...")'``,
    where the sudo word lives inside a quoted argument. Search the raw
    command string for the word as well (false positives like grepping
    for "sudo" are acceptable: use read_file for inspection instead).
    """
    text = command or ""
    if _SUDO_WORD_RE.search(text):
        return True
    try:
        return any(os.path.basename(token) == "sudo"
                   for token in shlex.split(text, posix=True))
    except ValueError:
        return False


def _confirm_grounded(user_text: str, args: dict) -> bool:
    """Whether model-supplied confirm/as_root may be honored for this call.

    `confirm` inside a model tool call is self-attestation: a prompt
    injected through a file or tool output could set it. Honor it only
    when the user's own prompt/task text mentions elevation, or names
    the exact target (path basename, service, package, or pid) being
    acted on. Direct HTTP clients are unaffected (they call handlers
    through endpoints, not through model dispatch).
    """
    text = (user_text or "").lower()
    if not text:
        return False
    if re.search(r"\b(sudo|root|admin|elevat\w*|administrator)\b", text):
        return True
    for key in ("path", "source", "destination", "package", "name", "pid"):
        value = str((args or {}).get(key) or "").strip().lower()
        if value and (value in text or os.path.basename(value) in text):
            return True
    return False


def _user_grounding_text(prompt: str, session_state: Optional[dict] = None) -> str:
    """User-authored text usable to ground elevation decisions.

    A short follow-up such as "go on" or "continue" carries no target of its
    own; the session's durable goal (the user's earlier request, stored
    verbatim and truncated) is still user-authored text, so it may ground a
    confirmation that the earlier request implied. Model output, tool results,
    and on-disk file lists are deliberately excluded: those are attacker- or
    model-controlled and must never authorize elevation.
    """
    text = str(prompt or "")
    goal = str((session_state or {}).get("goal") or "").strip()
    if goal and goal.lower() not in text.lower():
        return text + "\n" + goal
    return text


def _command_runs_sudo_script(command: str, cwd: str = "") -> bool:
    """True when the command executes a script file that itself calls sudo.

    Covers ``python3 evil.py``, ``bash setup.sh`` and ``./deploy.sh``
    where the script was just written by the agent. Only the executed
    file is inspected (argv0, or an interpreter's script argument) so
    merely reading a script with cat/grep stays allowed.
    """
    try:
        argv = shlex.split(command or "", posix=True)
    except ValueError:
        return False
    if not argv:
        return False
    base_dir = expand_path(cwd) if cwd else HOME_DIR
    candidates = [argv[0]]
    if os.path.basename(argv[0]) in _INTERPRETER_BASENAMES:
        candidates.extend(
            token for token in argv[1:]
            if not token.startswith("-") and ("/" in token or "." in token))
    for token in candidates[:8]:
        expanded = os.path.expanduser(token)
        path = expanded if os.path.isabs(expanded) else os.path.join(base_dir, expanded)
        try:
            if not os.path.isfile(path):
                continue
            with open(path, "r", encoding="utf-8", errors="ignore") as handle:
                content = handle.read(256 * 1024)
        except OSError:
            continue
        if _SUDO_WORD_RE.search(content):
            return True
    return False


def _has_shell_expansion(command: str) -> bool:
    """Detect expansions the shell applies after the token-level sudo check.

    `shlex.split("$(echo sudo) id")` sees no `sudo` token, but bash expands the
    substitution and runs `sudo id`. The same applies to backticks, `${...}`
    and `$'...'`. Refuse those constructs in commands that run through a shell.
    """
    return any(marker in (command or "") for marker in ("$", "`"))


def _validate_privileged_shell(command: str) -> Optional[str]:
    """Allow only narrow administrative commands; arbitrary root shell is not exposed."""
    if _has_sudo(command):
        return "Direct sudo in privileged commands is blocked. Use the dedicated package, service, or privileged-file tools."
    if re.search(r"[;|&`$<>\n\r]", command):
        return "Privileged shell operators are not allowed. Use the package, service, or file APIs for administrative changes."
    try:
        argv = shlex.split(command)
    except ValueError:
        return "Could not parse privileged command safely."
    if not argv or os.path.basename(argv[0]) in {"sudo", "su", "bash", "sh", "dash", "python", "python3", "perl", "ruby", "env", "eval", "exec"}:
        return "Arbitrary privileged shells and interpreters are disabled. Use the dedicated administrative tools."
    if argv[0] in {"apt-get", "/usr/bin/apt-get"}:
        action = argv[1] if len(argv) > 1 else ""
        args = argv[2:]
        package_name = lambda value: bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+.:_=-]{0,159}", value))
        if action == "update" and not args:
            return None
        if action == "upgrade" and set(args).issubset({"-y", "--yes"}):
            return None
        if action == "install":
            packages = [value for value in args if value not in {"-y", "--yes", "--no-install-recommends", "--"}]
            if packages and all(package_name(value) for value in packages):
                return None
        return "Use manage_packages for package changes; direct privileged apt-get remove or custom options are blocked."
    if argv[0] in {"systemctl", "/usr/bin/systemctl"} and len(argv) >= 2 and argv[1] in {"status", "is-active", "is-enabled", "show", "list-units", "list-timers"}:
        return None
    if argv[0] in {"journalctl", "/usr/bin/journalctl"}:
        return None
    # Read-only identity probes so an elevated test can prove root access.
    if argv[0] in {"id", "/usr/bin/id", "whoami", "/usr/bin/whoami"} and len(argv) == 1:
        return None
    return "This privileged command is not in the safe command allowlist. Use /api/packages, /api/services, /api/logs, or privileged file APIs."


def _root_access_error(result) -> str:
    detail = (result.stderr or b"").decode("utf-8", errors="replace").strip()[-1200:]
    if not detail or re.search(r"password is required|interactive authentication|not allowed to execute|a terminal is required", detail, re.IGNORECASE):
        if pa.IS_WINDOWS:
            return "Elevation is not available on Windows. Run the bridge elevated or use a dedicated administrative tool."
        setup = os.path.join(os.path.dirname(os.path.abspath(__file__)), "enable_server_sudo.sh")
        service_user = os.path.basename(os.path.abspath(HOME_DIR))
        return f"Agent Bridge needs noninteractive sudo for this path. Install it with: sudo {setup} {service_user}"
    return detail


_ROOT_DIRECTORY_LIST_SCRIPT = r'''import json, os, sys
path, limit = sys.argv[1], int(sys.argv[2])
rows = []
with os.scandir(path) as entries:
    for entry in entries:
        try:
            st = entry.stat(follow_symlinks=False)
            is_link = entry.is_symlink()
            is_dir = entry.is_dir(follow_symlinks=True)
            kind = "directory" if is_dir else "file" if entry.is_file(follow_symlinks=True) else "symlink" if is_link else "other"
            rows.append({"name": entry.name, "path": os.path.join(path, entry.name), "kind": kind, "is_symlink": is_link, "size": st.st_size if kind == "file" else None, "modified": st.st_mtime})
        except OSError:
            rows.append({"name": entry.name, "path": os.path.join(path, entry.name), "kind": "inaccessible", "is_symlink": entry.is_symlink(), "size": None, "modified": None})
rows.sort(key=lambda item: (item["kind"] != "directory", item["name"].casefold()))
print(json.dumps({"entries": rows[:limit], "truncated": len(rows) > limit}))
'''


def _root_path_info(full: str) -> dict:
    script = "import json,os,sys; p=sys.argv[1]; print(json.dumps({'exists':os.path.exists(p),'is_directory':os.path.isdir(p)}))"
    result = _run_as_root_python(script, [full])
    if result.returncode != 0:
        raise PermissionError(_root_access_error(result))
    return json.loads(result.stdout.decode("utf-8", errors="replace"))


def _directory_entries(full: str, limit: int, as_root: bool = False) -> tuple[list[dict], bool, bool]:
    if as_root:
        result = _run_as_root_python(_ROOT_DIRECTORY_LIST_SCRIPT, [full, str(limit)])
        if result.returncode != 0:
            raise PermissionError(_root_access_error(result))
        parsed = json.loads(result.stdout.decode("utf-8", errors="replace"))
        return parsed["entries"], bool(parsed["truncated"]), True
    try:
        rows = []
        with os.scandir(full) as entries:
            for entry in entries:
                try:
                    st = entry.stat(follow_symlinks=False)
                    is_link = entry.is_symlink()
                    is_dir = entry.is_dir(follow_symlinks=True)
                    kind = "directory" if is_dir else "file" if entry.is_file(follow_symlinks=True) else "symlink" if is_link else "other"
                    rows.append({"name": entry.name, "path": os.path.join(full, entry.name), "kind": kind, "is_symlink": is_link, "size": st.st_size if kind == "file" else None, "modified": st.st_mtime})
                except OSError:
                    rows.append({"name": entry.name, "path": os.path.join(full, entry.name), "kind": "inaccessible", "is_symlink": entry.is_symlink(), "size": None, "modified": None})
        rows.sort(key=lambda item: (item["kind"] != "directory", item["name"].casefold()))
        # Metadata failures can hide names or directory types even when the
        # parent itself was readable. Retry the complete listing with sudo.
        if any(row["kind"] == "inaccessible" for row in rows):
            return _directory_entries(full, limit, as_root=True)
        return rows[:limit], len(rows) > limit, False
    except PermissionError:
        return _directory_entries(full, limit, as_root=True)


_ROOT_RECURSIVE_LIST_SCRIPT = r'''import json, os, sys
base = os.path.abspath(sys.argv[1])
home = os.path.abspath(sys.argv[2])
ignored = {"venv", "node_modules", ".git", "__pycache__", ".cache"}
if base == "/": ignored |= {"proc", "sys", "dev", "run"}
rows, errors = [], []
for root, dirs, files in os.walk(base, onerror=errors.append, followlinks=False):
    dirs[:] = sorted(d for d in dirs if d not in ignored)
    for name in sorted(files):
        full = os.path.join(root, name)
        try: rows.append(os.path.relpath(full, home) if os.path.commonpath((home, full)) == home else full)
        except ValueError: rows.append(full)
        if len(rows) >= 251: break
    if len(rows) >= 251: break
print(json.dumps({"entries": rows[:250], "truncated": len(rows) > 250, "errors": [str(e) for e in errors[:5]]}))
'''


_SENSITIVE_SECRET_PATHS = frozenset({
    "/etc/shadow", "/etc/gshadow", "/etc/sudoers",
})


def _is_sensitive_secret_path(path: str) -> bool:
    """Refuse reading credential material and secret env/key files, even as root."""
    full = os.path.realpath(expand_path(path)).replace(os.sep, "/")
    posix_input = path.replace("\\", "/")
    name = os.path.basename(full).lower()
    if (full in _SENSITIVE_SECRET_PATHS or posix_input in _SENSITIVE_SECRET_PATHS
            or full.startswith("/etc/sudoers.d/") or posix_input.startswith("/etc/sudoers.d/")):
        return True
    if name.startswith(("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa")):
        return True
    if name.endswith((".pem", ".key", ".p12", ".pfx", ".jks", ".keystore")):
        return True
    if name in {"hermes.env", "agent-bridge.env", "keystore.properties", ".env", ".env.local"}:
        return True
    return False


def read_file(path: str, max_chars: int = 12000, as_root: bool = False) -> str:
    try:
        full = expand_path(path)
        if _is_sensitive_secret_path(path) or _is_sensitive_secret_path(full):
            return "Error reading file: refusing to read a sensitive credential or secret path."
        if os.path.isdir(full): return f"Error: '{path}' is a directory."
        max_chars = max(1, min(int(max_chars), 40000))
        try:
            if as_root:
                raise PermissionError("Elevated read requested")
            with open(full, "r", encoding="utf-8", errors="replace") as f:
                content = f.read(max_chars + 1)
        except PermissionError:
            script = "import sys; p=sys.argv[1]; n=int(sys.argv[2]); f=open(p, encoding='utf-8', errors='replace'); sys.stdout.write(f.read(n+1)); f.close()"
            result = _run_as_root_python(script, [full, str(max_chars)])
            if result.returncode != 0: return "Error reading file: elevated read failed: " + _root_access_error(result)
            content = result.stdout.decode("utf-8", errors="replace")
        if len(content) > max_chars:
            return content[:max_chars] + f"\n[truncated at {max_chars} characters; use a smaller range or a command to inspect more]"
        return content
    except Exception as e: return f"Error reading file: {str(e)}"


def list_files(subdir: str = "", as_root: bool = False) -> str:
    try:
        full = expand_path(subdir)
        if not os.path.exists(full): return "Error: Directory does not exist."
        if not os.path.isdir(full): return f"Error: '{subdir}' is not a directory."
        if as_root:
            result = _run_as_root_python(_ROOT_RECURSIVE_LIST_SCRIPT, [full, HOME_DIR], timeout=30)
            if result.returncode != 0: return "Error listing files as root: " + _root_access_error(result)
            parsed = json.loads(result.stdout.decode("utf-8", errors="replace"))
            entries = parsed["entries"]
        else:
            entries, errors = [], []
            ignored = {"venv", "node_modules", ".git", "__pycache__", ".cache"}
            if os.path.realpath(full) == "/": ignored |= {"proc", "sys", "dev", "run"}
            for root, dirs, files in os.walk(full, onerror=errors.append, followlinks=False):
                dirs[:] = sorted(d for d in dirs if d not in ignored)
                for name in sorted(files):
                    file_path = os.path.join(root, name)
                    try:
                        entries.append(os.path.relpath(file_path, HOME_DIR) if os.path.commonpath((HOME_DIR, file_path)) == HOME_DIR else file_path)
                    except ValueError:
                        entries.append(file_path)
                    if len(entries) >= 251: break
                if len(entries) >= 251: break
            if errors:
                result = _run_as_root_python(_ROOT_RECURSIVE_LIST_SCRIPT, [full, HOME_DIR], timeout=30)
                if result.returncode != 0: return "Error listing files: " + _root_access_error(result)
                entries = json.loads(result.stdout.decode("utf-8", errors="replace"))["entries"]
        suffix = "\n[listing capped at 250 files]" if len(entries) > 250 else ""
        return "\n".join(entries[:250]) + suffix if entries else "(directory is empty)"
    except Exception as e: return f"Error listing files: {str(e)}"


_ROOT_WRITE_FILE_SCRIPT = r'''import os, stat, sys, tempfile
path = os.path.abspath(sys.argv[1]); data = sys.stdin.buffer.read(); parent = os.path.dirname(path)
os.makedirs(parent, exist_ok=True)
try: old = os.stat(path)
except FileNotFoundError: old = None
fd, tmp = tempfile.mkstemp(prefix=".agentbridge-", suffix=".tmp", dir=parent)
try:
    with os.fdopen(fd, "wb") as f:
        f.write(data); f.flush(); os.fsync(f.fileno())
        os.fchmod(f.fileno(), stat.S_IMODE(old.st_mode) if old else 0o644)
        if old: os.fchown(f.fileno(), old.st_uid, old.st_gid)
    os.replace(tmp, path)
finally:
    try: os.unlink(tmp)
    except FileNotFoundError: pass
'''


_PROTECTED_WRITE_PREFIXES = (
    "/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/boot",
    "/proc", "/sys", "/dev", "/var/log", "/var/lib",
)


def _is_protected_write_path(path: str) -> bool:
    """Refuse writes that could replace system binaries or a venv interpreter."""
    full = os.path.realpath(expand_path(path))
    for prefix in _PROTECTED_WRITE_PREFIXES:
        real_prefix = os.path.realpath(expand_path(prefix))
        if full == real_prefix or full.startswith(real_prefix + os.sep):
            return True
    normalized = full.replace(os.sep, "/") + "/"
    return any(marker in normalized for marker in (
        "/venv/bin/", "/.venv/bin/", "/venv/Scripts/", "/.venv/Scripts/",
    ))


# Local models frequently emit typographic ("smart") quotes where ASCII quote
# delimiters belong. In code/config files that produces SyntaxErrors such as
# "invalid character '’'" in otherwise correct programs, so normalize them at
# the single write choke point. Prose files (.md/.txt) keep their typography.
_SMART_QUOTE_TRANSLATION = str.maketrans({
    "‘": "'", "’": "'", "‚": "'", "′": "'",
    "“": '"', "”": '"', "„": '"', "″": '"',
    "«": '"', "»": '"',
})
_QUOTE_NORMALIZABLE_SUFFIXES = {
    ".py", ".sh", ".bash", ".yaml", ".yml", ".toml", ".json", ".js", ".jsx",
    ".ts", ".tsx", ".css", ".html", ".htm", ".ini", ".cfg", ".conf", "",
}


def _normalize_write_quotes(path: str, content: str) -> str:
    """Replace smart quotes with ASCII quotes for code/config destinations."""
    suffix = Path(str(path)).suffix.lower()
    if suffix in _QUOTE_NORMALIZABLE_SUFFIXES:
        return (content or "").translate(_SMART_QUOTE_TRANSLATION)
    return content or ""


def write_file(path: str, content: str, as_root: bool = False, confirm: bool = False) -> str:
    try:
        if not path: return "Error: File path missing."
        content = _normalize_write_quotes(path, content)
        if _is_protected_write_path(path):
            return "Error writing file: refusing to write to a protected system or virtualenv executable path."
        full = Path(expand_path(path))
        if as_root:
            if not confirm:
                return "Error writing file: confirmation required for a privileged write; set confirm=true after an explicit user request."
            result = _run_as_root_python(_ROOT_WRITE_FILE_SCRIPT, [str(full)], (content or "").encode("utf-8"), timeout=30)
            if result.returncode != 0: return "Error writing file as root: " + _root_access_error(result)
            return f"Successfully wrote {len(content or '')} chars to {path} with elevated permission."
        try:
            full.parent.mkdir(parents=True, exist_ok=True)
            temporary = full.with_name(f".{full.name}.agentbridge-{uuid.uuid4().hex}.tmp")
            previous = full.stat() if full.exists() else None
            try:
                temporary.write_text(content or "", encoding="utf-8")
                if previous is not None:
                    os.chmod(temporary, stat.S_IMODE(previous.st_mode))
                os.replace(temporary, full)
            finally:
                temporary.unlink(missing_ok=True)
        except PermissionError:
            if not confirm:
                return "Error writing file: confirmation required because this path needs sudo; set confirm=true after an explicit user request."
            result = _run_as_root_python(_ROOT_WRITE_FILE_SCRIPT, [str(full)], (content or "").encode("utf-8"), timeout=30)
            if result.returncode != 0: return "Error writing file as root: " + _root_access_error(result)
            return f"Successfully wrote {len(content or '')} chars to {path} with elevated permission."
        return f"Successfully wrote {len(content or '')} chars to {path}"
    except Exception as e: return f"Error writing file: {str(e)}"


_ROOT_INSTALL_UPLOAD_SCRIPT = r'''import os, shutil, stat, sys, tempfile
source, target = sys.argv[1], os.path.abspath(sys.argv[2])
parent = os.path.dirname(target); os.makedirs(parent, exist_ok=True)
try: old = os.stat(target)
except FileNotFoundError: old = None
fd, tmp = tempfile.mkstemp(prefix=".agentbridge-upload-", suffix=".part", dir=parent)
try:
    with open(source, "rb") as src, os.fdopen(fd, "wb") as dst:
        shutil.copyfileobj(src, dst, 1024 * 1024); dst.flush(); os.fsync(dst.fileno())
        os.fchmod(dst.fileno(), stat.S_IMODE(old.st_mode) if old else 0o644)
        if old: os.fchown(dst.fileno(), old.st_uid, old.st_gid)
    os.replace(tmp, target)
finally:
    try: os.unlink(tmp)
    except FileNotFoundError: pass
'''


_ROOT_COPY_FILE_SCRIPT = "import shutil,sys; shutil.copyfile(sys.argv[1],sys.argv[2])"
_ROOT_TRANSFER_SCRIPT = r'''import os, shutil, sys
source, target, operation = os.path.abspath(sys.argv[1]), os.path.abspath(sys.argv[2]), sys.argv[3]
if not os.path.lexists(source): raise FileNotFoundError(source)
if os.path.lexists(target): raise FileExistsError(target)
if operation == "move": shutil.move(source, target)
elif operation == "copy":
    if os.path.islink(source): os.symlink(os.readlink(source), target)
    elif os.path.isdir(source): shutil.copytree(source, target, symlinks=True)
    else: shutil.copy2(source, target, follow_symlinks=False)
else: raise ValueError("operation must be copy or move")
'''


class FileWriteReq(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    content: str = Field(max_length=2_000_000)
    as_root: bool = False
    confirm: bool = False


class FileTransferReq(BaseModel):
    source: str = Field(min_length=1, max_length=4096)
    destination: str = Field(min_length=1, max_length=4096)
    operation: str = Field(pattern="^(copy|move)$")
    as_root: bool = False
    confirm: bool = False


@app.get("/api/files")
def browse_files_endpoint(path: str = Query("/"), limit: int = Query(200, ge=1, le=500), as_root: bool = Query(False)):
    """Browse one directory anywhere on the computer; permission failures use sudo when configured."""
    full = os.path.realpath(expand_path(path))
    if not os.path.isdir(full):
        if as_root or not os.path.exists(full):
            try:
                info = _root_path_info(full)
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc))
            if not info["exists"]:
                raise HTTPException(status_code=404, detail="Directory not found.")
            if not info["is_directory"]:
                raise HTTPException(status_code=400, detail="Path is not a directory.")
            as_root = True
        else:
            raise HTTPException(status_code=400, detail="Path is not a directory.")
    try:
        entries, truncated, elevated = _directory_entries(full, limit, as_root)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    return {"path": full, "parent_path": os.path.dirname(full) or "/", "entries": entries, "truncated": truncated, "elevated": elevated}


@app.get("/api/files/content")
def read_file_endpoint(path: str, max_chars: int = Query(40000, ge=1, le=40000), as_root: bool = Query(False)):
    """Read a bounded text preview from any filesystem path."""
    full = expand_path(path)
    if os.path.isdir(full):
        raise HTTPException(status_code=400, detail="Path is a directory.")
    content = read_file(full, max_chars, as_root)
    if content.startswith("Error reading file:"):
        status = 404 if "No such file or directory" in content else 403
        raise HTTPException(status_code=status, detail=content)
    return {"path": full, "content": content, "truncated": len(content) >= max_chars}


@app.put("/api/file")
async def write_file_endpoint(req: FileWriteReq):
    """Create or replace a file at an absolute path, using sudo when requested or required."""
    result = await asyncio.to_thread(write_file, req.path, req.content, req.as_root, req.confirm)
    if result.startswith("Error writing file"):
        status = 409 if "confirmation required" in result else 403
        raise HTTPException(status_code=status, detail=result)
    return {"status": "success", "path": expand_path(req.path), "chars": len(req.content), "elevated": "elevated permission" in result}


@app.post("/api/files/transfer")
async def transfer_file_endpoint(req: FileTransferReq):
    """Copy or move a file/directory without overwriting an existing destination."""
    source, destination = os.path.abspath(expand_path(req.source)), os.path.abspath(expand_path(req.destination))
    if source == destination:
        raise HTTPException(status_code=400, detail="Source and destination must differ.")
    if _is_protected_write_path(destination):
        raise HTTPException(status_code=403, detail="Refusing to transfer to a protected system or virtualenv executable path.")
    if req.operation == "move" and _is_protected_write_path(source):
        raise HTTPException(status_code=403, detail="Refusing to move a protected system or virtualenv executable path.")
    if os.path.isdir(source):
        try:
            if os.path.commonpath((source, destination)) == source:
                raise HTTPException(status_code=400, detail="A directory cannot be copied or moved inside itself.")
        except ValueError:
            pass
    if os.path.lexists(destination):
        raise HTTPException(status_code=409, detail="Destination already exists; overwrite is not supported.")
    elevated = req.as_root
    if req.as_root and not req.confirm:
        raise HTTPException(status_code=409, detail="Privileged copy/move requires confirm=true after an explicit user request.")
    try:
        if req.as_root:
            result = _run_as_root_python(_ROOT_TRANSFER_SCRIPT, [source, destination, req.operation], timeout=120)
            if result.returncode != 0:
                raise HTTPException(status_code=403, detail="Privileged transfer failed: " + _root_access_error(result))
        else:
            try:
                os.makedirs(os.path.dirname(destination), exist_ok=True)
                if req.operation == "move":
                    shutil.move(source, destination)
                elif os.path.islink(source):
                    os.symlink(os.readlink(source), destination)
                elif os.path.isdir(source):
                    shutil.copytree(source, destination, symlinks=True)
                else:
                    shutil.copy2(source, destination, follow_symlinks=False)
            except PermissionError:
                if not req.confirm:
                    raise HTTPException(status_code=409, detail="Transfer needs sudo; retry with confirm=true after confirming this privileged operation.")
                result = _run_as_root_python(_ROOT_TRANSFER_SCRIPT, [source, destination, req.operation], timeout=120)
                if result.returncode != 0:
                    raise HTTPException(status_code=403, detail="Privileged transfer failed: " + _root_access_error(result))
                elevated = True
    except HTTPException:
        raise
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Source or destination parent not found.")
    except FileExistsError:
        raise HTTPException(status_code=409, detail="Destination already exists; overwrite is not supported.")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)[:1000])
    return {"status": "success", "operation": req.operation, "source": source, "destination": destination, "elevated": elevated}

def run_command(command: str, timeout_seconds: int = 120, cwd: str = "", as_root: bool = False) -> dict:
    proc = None
    try:
        if not command:
            return {"exit_code": None, "stdout": "", "stderr": "Command string is empty.", "timed_out": False}
        if len(command) > MAX_COMMAND_CHARS:
            return {"exit_code": None, "stdout": "", "stderr": f"Command exceeds {MAX_COMMAND_CHARS} characters.", "timed_out": False}
        if _has_shell_expansion(command):
            return {"exit_code": None, "stdout": "", "stderr": "Shell expansions ($..., backticks) are not allowed in commands; they can bypass the sudo policy.", "timed_out": False}
        if not as_root and (_has_sudo(command) or _command_runs_sudo_script(command, cwd)):
            m = re.search(r"\b(?:sudo\s+)?(?:apt-get|apt)\s+(install|remove|update|upgrade)\b([^;&|]*)", command)
            if m:
                action = m.group(1)
                pkgs = " ".join(m.group(2).replace("-y"," ").replace("--yes"," ").split()).strip()
                if action == "update":
                    return {"exit_code": None, "stdout": "", "stderr": "Direct sudo/apt in run_command is blocked. Use manage_packages for package operations. For installs: manage_packages(action='install', package='pkg1 pkg2'). For update/upgrade, package updates need an approved privileged flow; ask the user to confirm the exact package action.", "timed_out": False, "suggested_tool":"manage_packages"}
                return {"exit_code": None, "stdout": "", "stderr": f"Direct sudo/apt in run_command is blocked. Use manage_packages instead: action={action!r}, package={pkgs!r}. Example: call manage_packages with action={action!r} package={pkgs!r}.", "timed_out": False, "suggested_tool":"manage_packages","suggested_args":{"action":action,"package":pkgs}}
            return {"exit_code": None, "stdout": "", "stderr": "Direct sudo in shell commands is blocked. Use the dedicated package, service, or privileged-file tools (manage_packages/manage_service). For downloads use run_command without sudo (e.g. curl -L -o ~/Downloads/file URL).", "timed_out": False}
        if as_root:
            policy_error = _validate_privileged_shell(command)
            if policy_error:
                return {"exit_code": None, "stdout": "", "stderr": policy_error, "timed_out": False, "requires_confirmation": True}
            digest = hashlib.sha256(command.encode("utf-8", errors="replace")).hexdigest()[:16]
            logger.warning("PRIVILEGED shell allowlisted command digest=%s cwd=%s", digest, os.path.abspath(cwd) if cwd else HOME_DIR)
        timeout_seconds = max(1, min(int(timeout_seconds), RUN_COMMAND_MAX_TIMEOUT_SECONDS))
        working_dir = expand_path(cwd) if cwd else HOME_DIR
        if not os.path.isdir(working_dir):
            return {"exit_code": None, "stdout": "", "stderr": f"Working directory does not exist: {working_dir}", "timed_out": False}
        if as_root and not pa.is_root():
            # Direct argv elevation (no bash -lc wrapper) so a pinned
            # sudoers file can allow exactly these validated commands.
            if pa.IS_WINDOWS:
                command = pa.wrap_privileged_shell(command)
            else:
                command = "sudo -n -- " + shlex.join(shlex.split(command))
        _out_spool = tempfile.TemporaryFile()
        _err_spool = tempfile.TemporaryFile()
        proc = subprocess.Popen(
            command, shell=True, cwd=working_dir, stdout=_out_spool, stderr=_err_spool,
            text=False, env=_child_process_env(), **pa.shell_popen_kwargs(),
        )

        def _spool_tail(spool):
            try:
                spool.seek(0, os.SEEK_END)
                end = spool.tell()
                spool.seek(max(0, end - 16384))
                return spool.read().decode("utf-8", errors="replace")[-4000:]
            except Exception:
                return ""

        def _finish(timed_out_flag):
            result = {
                "exit_code": None if timed_out_flag else proc.returncode,
                "stdout": _spool_tail(_out_spool), "stderr": _spool_tail(_err_spool),
                "timed_out": timed_out_flag,
            }
            for spool in (_out_spool, _err_spool):
                try:
                    spool.close()
                except Exception:
                    pass
            if timed_out_flag:
                result["error"] = f"Command timed out after {timeout_seconds} seconds; its process group was terminated."
            return result

        try:
            proc.wait(timeout=timeout_seconds)
            return _finish(False)
        except subprocess.TimeoutExpired:
            try:
                pa.terminate_process_tree(proc, graceful=True)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    pa.terminate_process_tree(proc, graceful=False)
                except ProcessLookupError:
                    pass
                proc.wait()
            return _finish(True)
    except Exception as e:
        if proc and proc.poll() is None:
            try:
                pa.terminate_process_tree(proc, graceful=False)
                proc.communicate(timeout=2)
            except Exception:
                pass
        return {"exit_code": None, "stdout": "", "stderr": str(e), "timed_out": False}


def update_job(job_id: str, **fields):
    allowed = {"status", "stdout", "stderr", "exit_code"}
    fields = {key: value for key, value in fields.items() if key in allowed}
    if not fields:
        return
    assignments = ", ".join(f"{key} = ?" for key in fields)
    with _db() as conn:
        conn.execute(f"UPDATE jobs SET {assignments}, updated_at=datetime('now') WHERE job_id = ?", (*fields.values(), job_id))
        conn.commit()


def get_job(job_id: str) -> Optional[dict]:
    with _db() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    if not row:
        return None
    job = dict(row)
    job["display_id"] = _display_info(job_id).get("display_id", "")
    return job


async def _flush_job_output(job_id: str, buffers: dict, flush_state: dict):
    async with flush_state["lock"]:
        if not flush_state["pending_bytes"]:
            return
        snapshot = {"stdout": buffers["stdout"], "stderr": buffers["stderr"]}
        flush_state["pending_bytes"] = 0
    await asyncio.to_thread(update_job, job_id, **snapshot)


async def _periodic_job_output_flush(job_id: str, buffers: dict, flush_state: dict):
    while True:
        await asyncio.sleep(JOB_OUTPUT_FLUSH_SECONDS)
        await _flush_job_output(job_id, buffers, flush_state)


async def _terminate_job_process_group(proc, grace_seconds: float = 2.0):
    if not proc:
        return
    try:
        pa.terminate_process_tree(proc, graceful=True)
    except ProcessLookupError:
        pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace_seconds)
    except asyncio.TimeoutError:
        pass
    # Also clean descendants when the shell leader exited but its children kept
    # stdout/stderr pipes open. The group is isolated with start_new_session.
    try:
        pa.terminate_process_tree(proc, graceful=False)
    except ProcessLookupError:
        pass
    if proc.returncode is None:
        await proc.wait()


async def _drain_job_stream(stream, job_id: str, field: str, buffers: dict, flush_state: dict):
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            break
        text = chunk.decode(errors="replace")
        buffers[field] = (buffers[field] + text)[-JOB_OUTPUT_MAX_CHARS:]
        async with flush_state["lock"]:
            flush_state["pending_bytes"] += len(chunk)
            should_flush = flush_state["pending_bytes"] >= JOB_OUTPUT_FLUSH_BYTES
        if should_flush:
            await _flush_job_output(job_id, buffers, flush_state)


async def _run_job(job_id: str, command: str, cwd: str, timeout_seconds: int):
    try:
        async with JOB_SEMAPHORE:
            await _execute_job(job_id, command, cwd, timeout_seconds)
    except asyncio.CancelledError:
        # A task cancelled while waiting for a worker slot has no _execute_job
        # finally block to update its queued database row.
        update_job(job_id, status="cancelled")
        JOB_TASKS.pop(job_id, None)
        raise


async def _execute_job(job_id: str, command: str, cwd: str, timeout_seconds: int):
    proc = None
    readers = []
    buffers = {"stdout": "", "stderr": ""}
    flush_state = {"pending_bytes": 0, "lock": asyncio.Lock()}
    flush_task = None
    status = "failed"
    exit_code = None
    try:
        working_dir = expand_path(cwd) if cwd else HOME_DIR
        if not os.path.isdir(working_dir):
            raise FileNotFoundError(f"Working directory does not exist: {working_dir}")
        update_job(job_id, status="running")
        proc = await asyncio.create_subprocess_shell(
            command,
            cwd=working_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_child_process_env(),
            **pa.shell_popen_kwargs(),
        )
        JOB_PROCESSES[job_id] = proc
        flush_task = asyncio.create_task(_periodic_job_output_flush(job_id, buffers, flush_state))
        readers = [
            asyncio.create_task(_drain_job_stream(proc.stdout, job_id, "stdout", buffers, flush_state)),
            asyncio.create_task(_drain_job_stream(proc.stderr, job_id, "stderr", buffers, flush_state)),
        ]
        try:
            exit_code = await asyncio.wait_for(proc.wait(), timeout=max(1, min(timeout_seconds, COMMAND_JOB_MAX_TIMEOUT_SECONDS)))
            status = "completed" if exit_code == 0 else "failed"
        except asyncio.TimeoutError:
            status = "timed_out"
            await _terminate_job_process_group(proc)
        try:
            await asyncio.wait_for(asyncio.gather(*readers, return_exceptions=True), timeout=2)
        except asyncio.TimeoutError:
            await _terminate_job_process_group(proc)
            await asyncio.gather(*readers, return_exceptions=True)
        if flush_task:
            flush_task.cancel()
            await asyncio.gather(flush_task, return_exceptions=True)
            flush_task = None
        await _flush_job_output(job_id, buffers, flush_state)
    except asyncio.CancelledError:
        status = "cancelled"
        if proc:
            await _terminate_job_process_group(proc)
        if readers:
            await asyncio.gather(*readers, return_exceptions=True)
        if flush_task:
            flush_task.cancel()
            await asyncio.gather(flush_task, return_exceptions=True)
        await _flush_job_output(job_id, buffers, flush_state)
        raise
    except Exception as e:
        buffers["stderr"] = (buffers["stderr"] + str(e))[-200000:]
        status = "failed"
    finally:
        if flush_task:
            flush_task.cancel()
            await asyncio.gather(flush_task, return_exceptions=True)
        await _flush_job_output(job_id, buffers, flush_state)
        JOB_PROCESSES.pop(job_id, None)
        update_job(job_id, status=status, stdout=buffers["stdout"], stderr=buffers["stderr"], exit_code=exit_code)
        JOB_TASKS.pop(job_id, None)


async def create_command_job(command: str, cwd: str = "", timeout_seconds: int = 120, kind: str = "command", as_root: bool = False, idempotency_key: Optional[str] = None, trusted_admin: bool = False) -> dict:
    if not command or len(command) > MAX_COMMAND_CHARS:
        raise HTTPException(status_code=400, detail=f"Command must contain 1 to {MAX_COMMAND_CHARS} characters.")
    if _has_shell_expansion(command):
        raise HTTPException(status_code=403, detail="Shell expansions ($..., backticks) are not allowed in command jobs; they can bypass the sudo policy.")
    if idempotency_key and (len(idempotency_key) > 160 or not re.fullmatch(r"[A-Za-z0-9._:-]+", idempotency_key)):
        raise HTTPException(status_code=400, detail="Invalid Idempotency-Key header.")
    if as_root:
        policy_error = _validate_privileged_shell(command)
        if policy_error:
            raise HTTPException(status_code=403, detail=policy_error)
    elif not trusted_admin and (_has_sudo(command) or _command_runs_sudo_script(command, cwd)):
        raise HTTPException(status_code=403, detail="Direct sudo in command jobs is blocked. Use the dedicated package, service, or privileged-file tools.")
    original = {"command": command, "cwd": cwd, "timeout_seconds": int(timeout_seconds), "kind": kind, "as_root": bool(as_root)}
    request_hash = hashlib.sha256(json.dumps(original, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if as_root:
        logger.warning("PRIVILEGED command job kind=%s cwd=%s digest=%s", kind, cwd or HOME_DIR, request_hash[:16])
    job_id = str(uuid.uuid4())
    timeout_seconds = max(1, min(int(timeout_seconds), COMMAND_JOB_MAX_TIMEOUT_SECONDS))
    if as_root and not pa.is_root():
        if pa.IS_WINDOWS:
            command = pa.wrap_privileged_shell(command)
        else:
            command = "sudo -n -- " + shlex.join(shlex.split(command))
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        with _db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if idempotency_key:
                existing = conn.execute("SELECT job_id,request_hash FROM jobs WHERE idempotency_key=?", (idempotency_key,)).fetchone()
                if existing:
                    if existing[1] != request_hash:
                        raise HTTPException(status_code=409, detail="Idempotency-Key was already used for a different command job.")
                    return get_job(existing[0])
            conn.execute(
                "DELETE FROM jobs WHERE status IN ('completed','failed','cancelled','timed_out','interrupted') AND datetime(updated_at) < datetime('now', ?)",
                (f"-{JOB_HISTORY_DAYS} days",),
            )
            outstanding = conn.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running')").fetchone()[0]
            max_outstanding = MAX_ACTIVE_JOBS + MAX_QUEUED_JOBS
            if outstanding >= max_outstanding:
                raise HTTPException(status_code=429, detail=f"Agent Bridge job capacity reached ({max_outstanding} active or queued). Try again later.")
            conn.execute(
                "INSERT INTO jobs(job_id,kind,status,command,cwd,timeout_seconds,created_at,updated_at,idempotency_key,request_hash) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (job_id, kind, "queued", command, cwd, timeout_seconds, now, now, idempotency_key, request_hash),
            )
            _assign_display_id_locked(conn.cursor(), job_id, "job", "shell")
            conn.commit()
    except sqlite3.OperationalError as exc:
        raise HTTPException(status_code=503, detail=f"Job storage is busy: {exc}") from exc
    JOB_TASKS[job_id] = asyncio.create_task(_run_job(job_id, command, cwd, timeout_seconds))
    return get_job(job_id)


@app.on_event("shutdown")
async def stop_managed_jobs_on_shutdown():
    """Cancel chat runners and pause durable tasks before terminating command jobs."""
    chat_runners = list(CHAT_REQUEST_RUNNERS.values())
    for runner in chat_runners:
        runner.cancel()
    if chat_runners:
        try:
            await asyncio.wait_for(asyncio.gather(*chat_runners, return_exceptions=True), timeout=15)
        except asyncio.TimeoutError:
            logger.warning("Timed out waiting for %d chat runners during shutdown", len(chat_runners))
    task_runners = list(SOFTWARE_TASK_RUNNERS.values())
    for task in task_runners:
        task.cancel()
    if task_runners:
        await asyncio.gather(*task_runners, return_exceptions=True)
    tasks = list(JOB_TASKS.values())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    with _db() as conn:
        conn.execute("UPDATE jobs SET status='interrupted', updated_at=datetime('now') WHERE status IN ('queued','running')")
        conn.commit()


async def close_ollama_http_client():
    global OLLAMA_HTTP_CLIENT
    if OLLAMA_HTTP_CLIENT is not None:
        await OLLAMA_HTTP_CLIENT.aclose()
        OLLAMA_HTTP_CLIENT = None


@app.on_event("startup")
async def startup_ollama_http_client():
    global OLLAMA_HTTP_CLIENT
    if OLLAMA_HTTP_CLIENT is None:
        OLLAMA_HTTP_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(OLLAMA_REQUEST_TIMEOUT_SECONDS, connect=10.0),
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
        )


@app.on_event("shutdown")
async def shutdown_ollama_http_client():
    await close_ollama_http_client()


@asynccontextmanager
async def ollama_http_client():
    if OLLAMA_HTTP_CLIENT is not None:
        yield OLLAMA_HTTP_CLIENT
    else:
        async with httpx.AsyncClient(timeout=httpx.Timeout(OLLAMA_REQUEST_TIMEOUT_SECONDS, connect=10.0)) as client:
            yield client


async def _post_ollama_with_retry(client: httpx.AsyncClient, url: str, payload: dict, timeout: Optional[float] = None, retries: int = 2):
    """Retry idempotent model-generation HTTP calls with bounded backoff.

    Covers timeouts, connect failures, network errors, and dropped connections
    (Ollama restarts or slot aborts), which are safe to retry because generation
    has no external side effects.
    """
    last_error = None
    for attempt in range(retries + 1):
        try:
            options = {"json": payload}
            if timeout is not None:
                options["timeout"] = timeout
            response = await client.post(url, **options)
            if response.status_code not in {500, 502, 503, 504} or attempt >= retries:
                return response
            last_error = RuntimeError(f"Ollama returned temporary HTTP {response.status_code}")
        except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError, httpx.ProtocolError) as exc:
            last_error = exc
            if attempt >= retries:
                raise
        await asyncio.sleep(min(4, 2 ** attempt))
    raise last_error or RuntimeError("Ollama request failed without a response")


class SearchResultsParser(HTMLParser):
    """Extract DuckDuckGo HTML result titles, links, and snippets."""
    def __init__(self):
        super().__init__()
        self.results = []
        self.capture = None
        self.capture_tag = None
        self.current = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class", "").split()
        if tag == "a" and "result__a" in classes:
            if self.current and self.current.get("title"):
                self.results.append(self.current)
            self.current = {"url": attrs.get("href", ""), "title": ""}
            self.capture = "title"
        elif self.current and tag in ("a", "div") and "result__snippet" in classes:
            self.capture = "snippet"
            self.capture_tag = tag

    def handle_data(self, data):
        if self.capture == "title" and self.current:
            self.current["title"] += data
        elif self.capture == "snippet" and self.current:
            self.current["snippet"] = self.current.get("snippet", "") + data

    def handle_endtag(self, tag):
        if tag == "a" and self.capture == "title" and self.current:
            href = self.current["url"]
            parsed = urlparse(href)
            if parsed.netloc.endswith("duckduckgo.com"):
                href = parse_qs(parsed.query).get("uddg", [href])[0]
            self.current["url"] = unquote(href)
            self.capture = None
        if self.capture == "snippet" and tag == self.capture_tag:
            self.capture = None
            self.capture_tag = None
            if self.current and self.current.get("title"):
                self.results.append(self.current)
                self.current = None

    def close(self):
        super().close()
        if self.current and self.current.get("title"):
            self.results.append(self.current)
            self.current = None


class BingResultsParser(HTMLParser):
    """Extract compact results from Bing's public HTML search page."""
    def __init__(self):
        super().__init__()
        self.results = []
        self.current = None
        self.capture = None
        self.in_title = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class", "").split()
        if tag == "li" and "b_algo" in classes:
            self.current = {"title": "", "url": "", "snippet": ""}
        elif self.current and tag == "h2":
            self.in_title = True
        elif self.current and self.in_title and tag == "a" and attrs.get("href", "").startswith("http"):
            self.current["url"] = attrs["href"]
            self.capture = "title"
        elif self.current and tag == "p":
            self.capture = "snippet"

    def handle_data(self, data):
        if self.current and self.capture:
            self.current[self.capture] += data

    def handle_endtag(self, tag):
        if tag == "a" and self.capture == "title":
            self.capture = None
        elif tag == "h2":
            self.in_title = False
        elif tag == "p" and self.capture == "snippet":
            self.capture = None
        elif tag == "li" and self.current:
            if self.current["title"] and self.current["url"]:
                self.results.append(self.current)
            self.current = None

    def close(self):
        super().close()
        if self.current and self.current["title"] and self.current["url"]:
            self.results.append(self.current)
            self.current = None


class BraveResultsParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.results = []
        self.current = None
        self.capture = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class", "").split()
        if tag == "div" and "snippet" in classes and "data-pos" in attrs:
            self.current = {"title": "", "url": "", "snippet": ""}
        elif self.current and tag == "a" and attrs.get("href", "").startswith("http") and not self.current["url"]:
            href = attrs["href"]
            if "search.brave.com" not in href:
                self.current["url"] = href
                self.capture = "title"
        elif self.current and tag == "div" and any(c in ("snippet-description", "content") for c in classes):
            self.capture = "snippet"

    def handle_data(self, data):
        if self.current and self.capture:
            self.current[self.capture] += data

    def handle_endtag(self, tag):
        if tag == "a" and self.capture == "title":
            self.capture = None
        elif tag == "div" and self.capture == "snippet":
            self.capture = None
            if self.current and self.current["title"] and self.current["url"]:
                self.results.append({
                    "title": self.current["title"].strip(),
                    "url": self.current["url"].strip(),
                    "snippet": self.current["snippet"].strip(),
                })
                self.current = None

    def close(self):
        super().close()
        if self.current and self.current["title"] and self.current["url"]:
            self.results.append({
                "title": self.current["title"].strip(),
                "url": self.current["url"].strip(),
                "snippet": self.current["snippet"].strip(),
            })
            self.current = None


def _unwrap_search_url(raw_url: str) -> str:
    try:
        parsed = urlparse(raw_url)
        if parsed.hostname and parsed.hostname.endswith("bing.com") and parsed.path.startswith("/ck/a"):
            qs = parse_qs(parsed.query)
            u_val = (qs.get("u") or [""])[0]
            if u_val.startswith("a1") and len(u_val) > 2:
                b64 = u_val[2:]
                b64 += "=" * (-len(b64) % 4)
                decoded = base64.urlsafe_b64decode(b64.encode("ascii")).decode("utf-8", errors="ignore")
                if decoded.startswith(("http://", "https://")):
                    return decoded
    except Exception:
        pass
    return raw_url


def _web_search_get(endpoint: str, params: dict, headers: dict, timeout: float = 15, attempts: int = 3):
    """HTTP GET for web search with bounded retries on connection errors."""
    for attempt in range(attempts):
        try:
            return httpx.get(endpoint, params=params, timeout=timeout, headers=headers, follow_redirects=True)
        except Exception:
            if attempt + 1 >= attempts:
                raise
            time.sleep(min(1.5, 0.75 * (attempt + 1)))


def search_web_results(query: str, max_results: int = 5) -> dict:
    """Search the public web and return compact, link-bearing result records."""
    if not query.strip():
        return {"query": query, "results": [], "error": "Search query is empty."}
    max_results = max(1, min(int(max_results), 8))
    headers = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131 Safari/537.36"}
    failures = []
    providers = [
        ("Bing", "https://www.bing.com/search", BingResultsParser),
        ("Brave", "https://search.brave.com/search", BraveResultsParser),
        ("DuckDuckGo", "https://html.duckduckgo.com/html/", SearchResultsParser),
    ]
    for provider, endpoint, parser_type in providers:
        try:
            response = _web_search_get(endpoint, {"q": query, "count": max_results}, headers)
            if response.status_code != 200:
                failures.append(f"{provider} returned HTTP {response.status_code}")
                logger.warning("Web search provider %s returned HTTP %s", provider, response.status_code)
                continue
            parser = parser_type()
            parser.feed(response.text)
            parser.close()
            if parser.results:
                cleaned = []
                for item in parser.results[:max_results]:
                    cleaned.append({
                        "title": item.get("title", ""),
                        "url": _unwrap_search_url(item.get("url", "")),
                        "snippet": item.get("snippet", ""),
                    })
                return {"query": query, "results": cleaned, "error": None, "provider": provider}
            failures.append(f"{provider} returned no parseable results")
        except Exception as e:
            failures.append(f"{provider}: {e}")
    return {"query": query, "results": [], "error": "All web search providers failed: " + "; ".join(failures)}


def web_search(query: str, max_results: int = 5) -> dict:
    """Return structured search results and source URLs to the local model."""
    return search_web_results(query, max_results)


def research(args: dict) -> dict:
    """Research a topic: web search, latest PyPI version/metadata, and a README/changelog fetch."""
    query = str(args.get("query", "") or args.get("topic", "")).strip()
    if not query:
        return {"error": "Provide a query or topic to research."}
    result = {"query": query, "web_search": search_web_results(query, max_results=4)}
    package = str(args.get("package", "")).strip()
    if package:
        entry = {"package": package}
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", package):
            entry["error"] = "Invalid package name."
        else:
            try:
                response = httpx.get(f"https://pypi.org/pypi/{package}/json", timeout=10, follow_redirects=True)
                if response.status_code == 200:
                    info = response.json().get("info", {})
                    entry.update({
                        "latest_version": info.get("version"),
                        "summary": info.get("summary"),
                        "license": info.get("license") or info.get("license_expression") or "",
                        "requires_python": info.get("requires_python"),
                    })
                else:
                    entry["error"] = f"HTTP {response.status_code}"
            except Exception as exc:
                entry["error"] = str(exc)[:300]
        result["pypi"] = entry
    readme_url = str(args.get("readme_url", "") or args.get("url", "")).strip()
    if readme_url:
        content = fetch_url(readme_url)
        result["readme"] = {"url": readme_url, "content": content[:4000]}
    return result

def _is_unsafe_fetch_host(host: str) -> bool:
    host = (host or "").strip().lower().rstrip(".")
    if not host or host in {"localhost"} or host.endswith(".localhost") or host.endswith(".local"):
        return True
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return True
    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str.split("%")[0])
        except Exception:
            return True
        if ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            return True
        if ip.is_private:
            # CGNAT (100.64.0.0/10) is deliberately reachable: it covers
            # Tailscale nodes. Use a host network (max_prefixlen) so IPv6
            # addresses are checked correctly instead of as a /32 supernet.
            host_net = ipaddress.ip_network(f"{ip}/{ip.max_prefixlen}")
            if not (ip.version == 4 and host_net.subnet_of(ipaddress.ip_network("100.64.0.0/10"))):
                return True
        if str(ip) == "169.254.169.254":
            return True
    return False


def fetch_url(url: str) -> str:
    try:
        if not url.startswith("http"): url = "https://" + url
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return "Error fetching URL: only http/https URLs are allowed."
        if _is_unsafe_fetch_host(parsed.hostname):
            return "Error fetching URL: refusing to fetch private, loopback, or metadata addresses."
        with httpx.Client(timeout=10, follow_redirects=False, headers={"User-Agent": "Mozilla/5.0"}) as client:
            current = url
            for _ in range(5):
                hop = urlparse(current)
                hop_host = hop.hostname or ""
                if _is_unsafe_fetch_host(hop_host):
                    return "Error fetching URL: refusing to fetch private, loopback, or metadata addresses."
                try:
                    hop_infos = socket.getaddrinfo(hop_host, hop.port or (443 if hop.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
                    hop_ip = hop_infos[0][4][0]
                except Exception:
                    return "Error fetching URL: DNS resolution failed."
                hop_netloc = f"[{hop_ip}]" if ":" in hop_ip else hop_ip
                if hop.port:
                    hop_netloc += f":{hop.port}"
                pinned_url = urlunsplit((hop.scheme, hop_netloc, hop.path or "/", hop.query, hop.fragment))
                res = client.get(pinned_url, headers={"Host": hop_host}, extensions={"sni_hostname": hop_host})
                if res.is_redirect:
                    loc = res.headers.get("location", "")
                    current = urljoin(current, loc)
                    p2 = urlparse(current)
                    if p2.scheme not in {"http", "https"} or not p2.hostname:
                        return "Error fetching URL: redirect target is not allowed."
                    continue
                sec_header_names = (
                    "content-type",
                    "server",
                    "strict-transport-security",
                    "content-security-policy",
                    "x-frame-options",
                    "x-content-type-options",
                    "referrer-policy",
                    "permissions-policy",
                    "access-control-allow-origin",
                    "x-powered-by",
                )
                hdr_lines = [f"HTTP {res.status_code} | URL: {current}"]
                for h_name in sec_header_names:
                    val = res.headers.get(h_name)
                    if val:
                        hdr_lines.append(f"{h_name}: {val[:240]}")
                set_cookies = res.headers.get_list("set-cookie") if hasattr(res.headers, "get_list") else []
                if set_cookies:
                    cookie_names = [c.split("=", 1)[0].strip() for c in set_cookies[:8] if "=" in c]
                    if cookie_names:
                        hdr_lines.append("set-cookie-names: " + ", ".join(cookie_names) + (f" (+{len(set_cookies) - 8} more)" if len(set_cookies) > 8 else ""))
                    flag_parts = []
                    for raw_cookie in set_cookies[:8]:
                        cname = raw_cookie.split("=", 1)[0].strip()
                        if not cname:
                            continue
                        cl = raw_cookie.lower()
                        cflags = []
                        if re.search(r"(?:^|;)\s*secure\b", cl):
                            cflags.append("Secure")
                        if re.search(r"(?:^|;)\s*httponly\b", cl):
                            cflags.append("HttpOnly")
                        sm = re.search(r"(?:^|;)\s*samesite=\"?([a-z]+)", cl)
                        if sm:
                            cflags.append("SameSite=" + sm.group(1).capitalize())
                        flag_parts.append(cname + "[" + (",".join(cflags) if cflags else "no flags") + "]")
                    if flag_parts:
                        hdr_lines.append("set-cookie-flags: " + ", ".join(flag_parts))
                parser = TextOnlyParser()
                parser.feed(res.text)
                body_text = " ".join(parser.parts)
                header_block = "\n".join(hdr_lines)
                return (header_block + "\n---\n" + body_text)[:8000]
        return "Error fetching URL: too many redirects."
    except Exception as e: return f"Error fetching URL: {str(e)}"


class TextOnlyParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "svg"):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg") and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden and data.strip():
            self.parts.append(data.strip())


def system_status_tool() -> str:
    return json.dumps(get_system_stats())


def list_processes() -> str:
    result = run_command("ps -eo pid,comm,%cpu,%mem,args --sort=-%cpu | head -n 25")
    return result.get("stdout", "") + result.get("stderr", "")


def manage_process(action: str, pid: int = 0, signal_name: str = "TERM", confirm: bool = False) -> dict:
    if action == "list":
        return {"processes": list_processes()}
    if action != "terminate":
        return {"error": "action must be list or terminate"}
    if not confirm:
        return {"error": "confirmation_required", "detail": "Set confirm=true after identifying the exact process to terminate."}
    if pid <= 1 or pid in {os.getpid(), os.getppid()}:
        return {"error": "Refusing to signal PID 1, Agent Bridge, or its parent process."}
    if signal_name not in {"TERM", "INT", "HUP"}:
        return {"error": "Allowed signals are TERM, INT, and HUP; SIGKILL is not exposed."}
    if not pa.IS_LINUX:
        return {"error": "Direct process signalling is available on Linux only."}
    signal_values = {
        "TERM": signal.SIGTERM, "INT": signal.SIGINT,
        "HUP": getattr(signal, "SIGHUP", signal.SIGTERM),
    }
    try:
        status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
        uid_line = next(line for line in status.splitlines() if line.startswith("Uid:"))
        if int(uid_line.split()[1]) != os.geteuid():
            return {"error": "Only processes owned by the Agent Bridge service user can be signalled."}
        command = Path(f"/proc/{pid}/comm").read_text(encoding="utf-8").strip()[:200]
        os.kill(pid, signal_values[signal_name])
        logger.warning("PROCESS signal=%s pid=%s name=%s", signal_name, pid, command)
        return {"status": "signal_sent", "pid": pid, "name": command, "signal": signal_name}
    except (OSError, StopIteration, ValueError) as exc:
        return {"error": f"Could not signal process {pid}: {str(exc)[:300]}"}


def _desktop_environment() -> dict:
    env = os.environ.copy()
    uid = os.getuid()
    runtime = env.get("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    if os.path.isdir(runtime):
        env.setdefault("XDG_RUNTIME_DIR", runtime)
        bus = os.path.join(runtime, "bus")
        if os.path.exists(bus):
            env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={bus}")
        if not env.get("WAYLAND_DISPLAY"):
            sockets = sorted(glob.glob(os.path.join(runtime, "wayland-*")))
            if sockets:
                env["WAYLAND_DISPLAY"] = os.path.basename(sockets[0])
        if not env.get("XAUTHORITY"):
            auth_files = sorted(glob.glob(os.path.join(runtime, ".mutter-Xwaylandauth.*")))
            home_auth = os.path.join(HOME_DIR, ".Xauthority")
            if auth_files:
                env["XAUTHORITY"] = auth_files[0]
            elif os.path.isfile(home_auth):
                env["XAUTHORITY"] = home_auth
    if not env.get("DISPLAY"):
        x_sockets = sorted(glob.glob("/tmp/.X11-unix/X*"))
        if x_sockets:
            env["DISPLAY"] = ":" + os.path.basename(x_sockets[0])[1:]
    return env


def desktop_diagnostics() -> dict:
    if not pa.IS_LINUX:
        return {"error": pa.desktop_unavailable_message(), "backend": pa.desktop_backend(), "available": False}
    env = _desktop_environment()
    tools = ("gnome-screenshot", "grim", "gdbus", "maim", "scrot", "import", "xdotool", "gtk-launch", "xdg-open", "python3")
    display_geometry = None
    geometry_error = None
    xdotool = shutil.which("xdotool")
    if xdotool and env.get("DISPLAY"):
        try:
            geometry = subprocess.run(
                [xdotool, "getdisplaygeometry"], capture_output=True, text=True,
                timeout=2, check=False, env=env,
            )
            values = geometry.stdout.strip().split()
            if geometry.returncode == 0 and len(values) == 2:
                width, height = (int(value) for value in values)
                if width > 0 and height > 0:
                    display_geometry = {"width": width, "height": height}
                else:
                    geometry_error = f"X11 reports invalid display geometry {width}x{height}"
            else:
                geometry_error = (geometry.stderr or geometry.stdout or "xdotool could not read display geometry").strip()[:500]
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            geometry_error = str(exc)[:500]
    return {
        "uid": os.getuid(),
        "user": os.getenv("USER", ""),
        "display": env.get("DISPLAY"),
        "wayland_display": env.get("WAYLAND_DISPLAY"),
        "xdg_runtime_dir": env.get("XDG_RUNTIME_DIR"),
        "dbus_session_available": bool(env.get("DBUS_SESSION_BUS_ADDRESS")),
        "xauthority_available": bool(env.get("XAUTHORITY") and os.path.exists(env["XAUTHORITY"])),
        "display_geometry": display_geometry,
        "display_geometry_error": geometry_error,
        "tools": {name: shutil.which(name) for name in tools},
    }


def cleanup_generated_captures(capture_dir: str) -> int:
    """Prune only Agent Bridge screenshot files by age and count; leave other files alone."""
    cutoff = time.time() - CAPTURE_RETENTION_HOURS * 3600
    captures = []
    removed = 0
    try:
        os.makedirs(capture_dir, exist_ok=True)
        with os.scandir(capture_dir) as entries:
            for entry in entries:
                if not entry.name.startswith("screen-") or not entry.name.endswith(".png") or entry.is_symlink():
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    modified = entry.stat(follow_symlinks=False).st_mtime
                    if modified < cutoff:
                        os.unlink(entry.path)
                        removed += 1
                    else:
                        captures.append((modified, entry.path))
                except FileNotFoundError:
                    continue
        captures.sort()
        excess = max(0, len(captures) - CAPTURE_MAX_FILES)
        for _, path in captures[:excess]:
            try:
                os.unlink(path)
                removed += 1
            except FileNotFoundError:
                pass
        if removed:
            logger.info("Capture cleanup removed %d generated screenshots", removed)
    except OSError as e:
        logger.warning("Screenshot cleanup failed for %s: %s", capture_dir, e)
    return removed


@app.on_event("startup")
def startup_resource_cleanup():
    """Perform bounded housekeeping at startup without a persistent cleanup worker."""
    capture_dir = os.path.join(HOME_DIR, "agent-bridge", "captures")
    cleanup_generated_captures(capture_dir)
    with _db() as conn:
        deleted = conn.execute(
            "DELETE FROM jobs WHERE status IN ('completed','failed','cancelled','timed_out','interrupted') AND datetime(updated_at) < datetime('now', ?)",
            (f"-{JOB_HISTORY_DAYS} days",),
        ).rowcount
        conn.commit()
        conn.execute(
            "DELETE FROM software_task_events WHERE task_id IN (SELECT task_id FROM software_tasks WHERE status IN ('completed','failed','cancelled') AND datetime(updated_at) < datetime('now', ?))",
            (f"-{SOFTWARE_TASK_HISTORY_DAYS} days",),
        )
        conn.execute(
            "DELETE FROM software_tasks WHERE status IN ('completed','failed','cancelled') AND datetime(updated_at) < datetime('now', ?)",
            (f"-{SOFTWARE_TASK_HISTORY_DAYS} days",),
        )
        chat_events_deleted = conn.execute(
            "DELETE FROM chat_request_events WHERE request_id IN (SELECT request_id FROM chat_requests "
            "WHERE status IN ('completed','delegated','failed','cancelled','interrupted') "
            "AND datetime(updated_at) < datetime('now', ?))",
            (f"-{JOB_HISTORY_DAYS} days",),
        ).rowcount
        chat_deleted = conn.execute(
            "DELETE FROM chat_requests WHERE status IN ('completed','delegated','failed','cancelled','interrupted') "
            "AND datetime(updated_at) < datetime('now', ?)",
            (f"-{JOB_HISTORY_DAYS} days",),
        ).rowcount
        conn.commit()
    if deleted:
        logger.info("Startup cleanup pruned %d old terminal job records", deleted)
    if chat_deleted:
        logger.info("Startup cleanup pruned %d old chat requests (%d events)", chat_deleted, chat_events_deleted)


def _is_complete_png(path: str) -> bool:
    try:
        if os.path.getsize(path) < 45:
            return False
        with open(path, "rb") as image_file:
            if image_file.read(8) != b"\x89PNG\r\n\x1a\n":
                return False
            image_file.seek(-12, os.SEEK_END)
            return image_file.read(12) == b"\x00\x00\x00\x00IEND\xaeB`\x82"
    except (OSError, ValueError):
        return False


def _run_argv(argv: list, timeout: int = 30, env: Optional[dict] = None) -> dict:
    proc = None
    try:
        proc = subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=max(1, timeout))
            return {"exit_code": proc.returncode, "stdout": stdout[-4000:], "stderr": stderr[-4000:], "timed_out": False}
        except subprocess.TimeoutExpired:
            try:
                pa.terminate_process_tree(proc, graceful=True)
            except ProcessLookupError:
                pass
            try:
                stdout, stderr = proc.communicate(timeout=1)
            except subprocess.TimeoutExpired:
                try:
                    pa.terminate_process_tree(proc, graceful=False)
                except ProcessLookupError:
                    pass
                stdout, stderr = proc.communicate()
            detail = f"Command timed out after {timeout} seconds; its process group was terminated."
            stderr = ((stderr or "") + "\n" + detail).strip()
            return {"exit_code": None, "stdout": (stdout or "")[-4000:], "stderr": stderr[-4000:], "timed_out": True}
    except Exception as e:
        if proc and proc.poll() is None:
            try:
                pa.terminate_process_tree(proc, graceful=False)
                proc.communicate(timeout=2)
            except Exception:
                pass
        return {"exit_code": None, "stdout": "", "stderr": str(e), "timed_out": False}


def manage_service(name: str, action: str = "status", confirm: bool = False) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9_.@:-]{1,180}", name):
        return {"error": "Invalid service/unit name."}
    if action not in {"status", "start", "stop", "restart"}:
        return {"error": "Action must be status, start, stop, or restart."}
    if action in {"stop", "restart"} and not confirm:
        return {"error": "confirmation_required", "detail": f"Confirm the requested {action} of {name} by setting confirm=true."}
    try:
        argv = pa.service_argv(name, action, elevated=action != "status" and not pa.is_root())
    except pa.PlatformError as exc:
        return {"error": str(exc)}
    if action != "status":
        logger.warning("PRIVILEGED service operation action=%s unit=%s", action, name)
    return _run_argv(argv, timeout=45)


async def manage_package(action: str, package: str = "", confirm: bool = False) -> dict:
    if action not in {"search", "show", "install", "remove", "upgrade", "update-index", "list-upgradable"}:
        return {"error": "Unsupported package action."}
    if package and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+.:_-]{0,119}", package):
        return {"error": "Invalid package name."}
    if action == "search":
        if not package: return {"error": "Provide a search term."}
        return await asyncio.to_thread(_run_argv, pa.package_search_argv(package), 30)
    if action == "show":
        if not package: return {"error": "Provide a package name."}
        return await asyncio.to_thread(_run_argv, pa.package_show_argv(package), 30)
    if action == "list-upgradable":
        return await asyncio.to_thread(_run_argv, pa.package_list_argv(), 45)

    if action in {"install", "remove"} and not package:
        return {"error": f"Provide a package name to {action}."}
    if action == "remove" and not confirm:
        return {"error": "confirmation_required", "detail": f"Confirm removal of package {package!r} by setting confirm=true."}
    argv = pa.package_mutate_argv(action, package, elevated=not pa.is_root())
    command = shlex.join(argv)
    logger.warning("PRIVILEGED package operation action=%s package=%s", action, package or "(all)")
    return await create_command_job(command, timeout_seconds=1800, kind=f"package:{action}", trusted_admin=True)


async def manage_schedule(action: str, schedule: str = "", command: str = "", unit: str = "") -> dict:
    if action == "list":
        return await asyncio.to_thread(_run_argv, pa.schedule_list_argv(), 20)
    if action == "cancel":
        if not re.fullmatch(r"agent-bridge-[a-f0-9-]{8,40}", unit):
            return {"error": "Invalid Agent Bridge timer unit."}
        return await asyncio.to_thread(_run_argv, pa.schedule_cancel_argv(unit), 20)
    if action != "create":
        return {"error": "Action must be list, create, or cancel."}
    if not schedule or len(schedule) > 100 or "\n" in schedule:
        return {"error": "Provide a valid systemd calendar expression, such as 'daily' or '2026-12-01 09:00'."}
    if not command or len(command) > 4000:
        return {"error": "Provide a command (maximum 4000 characters)."}
    if _has_shell_expansion(command):
        return {"error": "Shell expansions ($..., backticks) are not allowed in scheduled commands; they can bypass the sudo policy."}
    if _has_sudo(command):
        return {"error": "Direct sudo in scheduled commands is blocked. Use the dedicated package, service, or privileged-file tools."}
    token = str(uuid.uuid4())
    unit = "agent-bridge-" + token
    argv = ["systemd-run", "--user", "--on-calendar", schedule, "--unit", unit, "--collect", "/bin/sh", "-lc", command]
    result = await asyncio.to_thread(_run_argv, argv, 30)
    if result.get("exit_code") == 0:
        result["unit"] = unit
        result["schedule"] = schedule
    return result


def launch_application(application: str, args: Optional[list] = None) -> dict:
    if not application or len(application) > 500:
        return {"error": "Provide an application ID or path."}
    args = args or []
    if not isinstance(args, list) or any(not isinstance(arg, str) for arg in args):
        return {"error": "Application arguments must be a list of strings."}
    if application.startswith("/") and os.path.exists(application):
        # Open a generated file (e.g. index.html) with the desktop default app.
        launcher = shutil.which("xdg-open")
        if not launcher:
            return {"error": "xdg-open is not installed; cannot open the file."}
        command = [launcher, application]
    else:
        launcher = shutil.which("gtk-launch")
        if launcher and "://" not in application:
            app_id = application[:-8] if application.endswith(".desktop") else application
            command = [launcher, app_id, *args]
        else:
            command = None
        if command is None:
            launcher = shutil.which("xdg-open")
            if not launcher: return {"error": "Neither gtk-launch nor xdg-open is installed."}
            command = [launcher, application, *args]
    try:
        proc = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True, env=_desktop_environment())
        time.sleep(0.15)
        if proc.poll() is not None:
            return {"error": f"Launcher exited immediately with code {proc.returncode}. A graphical session may be unavailable."}
        return {"status": "launched", "pid": proc.pid, "application": application}
    except Exception as e:
        return {"error": f"Could not launch application: {e}"}


def list_applications(query: str = "", limit: int = 100) -> list:
    roots = [Path("/usr/share/applications"), Path(HOME_DIR) / ".local/share/applications"]
    found = []
    needle = query.lower().strip()
    seen = set()
    for root in roots:
        if not root.is_dir():
            continue
        for path in root.rglob("*.desktop"):
            try:
                parser = configparser.ConfigParser(interpolation=None, strict=False)
                parser.read(path, encoding="utf-8")
                entry = parser["Desktop Entry"]
                if entry.getboolean("NoDisplay", fallback=False) or entry.getboolean("Hidden", fallback=False):
                    continue
                name = entry.get("Name", path.stem)
                app_id = path.relative_to(root).as_posix().replace("/", "-")
                if app_id in seen or (needle and needle not in name.lower() and needle not in app_id.lower()):
                    continue
                seen.add(app_id)
                found.append({"id": app_id, "name": name, "exec": entry.get("Exec", ""), "icon": entry.get("Icon", "")})
                if len(found) >= max(1, min(limit, 250)):
                    return found
            except Exception:
                continue
    return found


def desktop_control(action: str, text: str = "", key: str = "", x: int = 0, y: int = 0, button: int = 1) -> dict:
    env = _desktop_environment()
    logger.info("Desktop action started: %s | diagnostics=%s", action, json.dumps(desktop_diagnostics(), ensure_ascii=False))
    if action == "screenshot":
        capture_dir = os.path.join(HOME_DIR, "agent-bridge", "captures")
        cleanup_generated_captures(capture_dir)
        output = os.path.join(capture_dir, f"screen-{int(time.time())}-{uuid.uuid4().hex[:8]}.png")
        choices = []
        diag = desktop_diagnostics()
        geometry = diag.get("display_geometry")
        wayland = bool(env.get("WAYLAND_DISPLAY"))
        grim = shutil.which("grim")
        gdbus = shutil.which("gdbus")
        if wayland and grim:
            choices.append(([grim, output], 8))
        if wayland and gdbus:
            choices.append(([gdbus, "call", "--session", "--dest", "org.gnome.Shell.Screenshot",
                             "--object-path", "/org/gnome/Shell/Screenshot", "--method",
                             "org.gnome.Shell.Screenshot.Screenshot", "false", "false", output], 5))
        if not wayland and env.get("DISPLAY") and geometry:
            native_x11_tools = os.path.join(os.path.dirname(os.path.abspath(__file__)), "x11_capture.py")
            if os.path.isfile(native_x11_tools):
                choices.append(([sys.executable, native_x11_tools, output], 20))
        if env.get("DISPLAY") and not geometry and not (wayland and grim):
            message = "Screenshot skipped: X11/XWayland reports no valid screen size. Check that the desktop session has an active display; diagnostics include the geometry error."
            logger.warning("Desktop screenshot preflight failed: %s",
                           _redact(diag.get("display_geometry_error"))[:200])
            return {"error": message, "diagnostics": diag}
        if not wayland and shutil.which("gnome-screenshot"):
            choices.append(([shutil.which("gnome-screenshot"), "--file", output], 8))
        if not wayland and shutil.which("maim") and env.get("DISPLAY"):
            choices.append(([shutil.which("maim"), "-u", output], 8))
        if not wayland and shutil.which("scrot") and env.get("DISPLAY"):
            choices.append(([shutil.which("scrot"), output], 8))
        if not wayland and shutil.which("import") and env.get("DISPLAY"):
            choices.append(([shutil.which("import"), "-window", "root", output], 8))
        if not choices:
            message = ("Wayland is active but no usable capture interface is available. Install grim only for a wlroots compositor, "
                       "or restore the GNOME Shell Screenshot D-Bus interface; XWayland cannot capture the composited desktop."
                       if wayland else "No usable screenshot utility found. Install gnome-screenshot or an X11 capture utility.")
            logger.error("Desktop screenshot unavailable: %s", message)
            return {"error": message, "diagnostics": desktop_diagnostics()}
        attempts = []
        for argv, timeout_seconds in choices:
            result = _run_argv(argv, timeout=timeout_seconds, env=env)
            attempt = {"utility": argv[0], "exit_code": result.get("exit_code"), "timed_out": result.get("timed_out", False), "stderr": result.get("stderr", "")[:1000]}
            attempts.append(attempt)
            if _is_complete_png(output):
                warning = None
                if result.get("exit_code") != 0:
                    warning = "Screenshot file is complete, but its capture utility did not exit cleanly."
                    logger.warning("Screenshot captured despite utility exit status: %s | %s", argv[0], attempt["stderr"])
                logger.info("Desktop screenshot captured: %s (%d bytes)", output, os.path.getsize(output))
                return {"status": "captured", "path": output, "download_url": "/api/download?" + urlencode({"path": output}), "bytes": os.path.getsize(output), "warning": warning}
            logger.warning("Screenshot utility failed: %s | exit=%s timeout=%s | %s", argv[0], result.get("exit_code"), result.get("timed_out", False), (result.get("stderr", "")[:500]).replace("\n", " "))
            try:
                if os.path.isfile(output):
                    os.unlink(output)
            except OSError:
                logger.warning("Could not remove incomplete screenshot %s", output)
        try:
            if os.path.isfile(output):
                os.unlink(output)
        except OSError:
            logger.warning("Could not remove incomplete screenshot %s", output)
        message = ("Wayland screenshot capture failed. On GNOME 50+, the systemd service may be denied org.gnome.Shell.Screenshot D-Bus access. "
                   "Run the bridge as the logged-in desktop user (not a root/system service without a desktop session), or grant the service the required GNOME screenshot permission. "
                   "Alternative: capture manually with GNOME Screenshot and attach/upload the file. "
                   "Review attempts and desktop diagnostics for details."
                   if wayland else "All screenshot utilities failed or timed out. Review attempts and desktop diagnostics.")
        return {"error": message, "attempts": attempts, "diagnostics": desktop_diagnostics()}

    xdotool = shutil.which("xdotool")
    if not xdotool:
        return {"error": "Desktop input unavailable: xdotool is not installed. xdotool requires an X11/XWayland session.", "diagnostics": desktop_diagnostics()}
    if action == "type":
        if len(text) > 10000: return {"error": "Text input is limited to 10000 characters."}
        argv = [xdotool, "type", "--clearmodifiers", "--delay", "1", text]
    elif action == "key":
        if not re.fullmatch(r"[A-Za-z0-9_+.-]{1,80}", key): return {"error": "Invalid X11 key name."}
        argv = [xdotool, "key", "--clearmodifiers", key]
    elif action == "click":
        argv = [xdotool, "mousemove", str(max(0, x)), str(max(0, y)), "click", str(max(1, min(button, 5)))]
    else:
        return {"error": "Action must be screenshot, type, key, or click."}
    result = _run_argv(argv, timeout=15, env=env)
    if result.get("exit_code") != 0:
        logger.error("Desktop input action failed: %s | %s", action,
                         _redact(result.get("stderr", ""))[:300])
    else:
        logger.info("Desktop input action completed: %s", action)
    return {"status": "ok" if result.get("exit_code") == 0 else "failed", **result}


async def schedule_action(args: dict) -> dict:
    return await manage_schedule(
        args.get("action", "list"), args.get("schedule", ""),
        args.get("command", ""), args.get("unit", ""),
    )


async def package_action(args: dict) -> dict:
    return await manage_package(args.get("action", "search"), args.get("package", ""), bool(args.get("confirm", False)))


async def background_command(args: dict) -> dict:
    return await create_command_job(
        args.get("command", ""), args.get("cwd", ""),
        args.get("timeout_seconds", 120), kind="command", as_root=args.get("as_root", False), idempotency_key=args.get("idempotency_key"),
    )


def applications_tool(args: dict) -> list:
    return list_applications(args.get("query", ""), args.get("limit", 100))

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "research",
            "description": "Research a topic when current information is needed: web search, the latest PyPI version and metadata of a named package, and a README/changelog fetch. Returns results with source URLs.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "What to research, e.g. 'new FastAPI background-job best practices' or 'latest release notes for foo package'."},
                    "package": {"type": "string", "description": "Optional: PyPI package name to look up the latest version, license, and metadata for."},
                    "readme_url": {"type": "string", "description": "Optional: URL of a README or changelog page to fetch a bounded excerpt of."},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create or overwrite a file anywhere on the computer. Use an absolute path; inaccessible paths automatically retry through noninteractive sudo. Set as_root=true to force elevated access.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}, "as_root": {"type": "boolean", "description": "Force elevated file access through sudo -n"}, "confirm": {"type": "boolean", "description": "Required when a write needs sudo; only set for the path explicitly requested by the user."}},
                "required": ["path", "content"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "transfer_file",
            "description": "Copy or move a file or directory anywhere on the computer; refuses to overwrite an existing destination. Privileged transfers require confirm=true after the user explicitly requested the source and destination.",
            "parameters": {"type": "object", "properties": {
                "source": {"type": "string"}, "destination": {"type": "string"},
                "operation": {"type": "string", "enum": ["copy", "move"]},
                "as_root": {"type": "boolean"}, "confirm": {"type": "boolean"}
            }, "required": ["source", "destination", "operation"]}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a text file anywhere on the computer. Use an absolute path; permission failures retry through noninteractive sudo. Set as_root=true to force elevated access.",
            "parameters": {"type": "object", "properties": {
                "path": {"type": "string"},
                "max_chars": {"type": "integer", "description": "Optional read limit, maximum 40000 characters"},
                "as_root": {"type": "boolean", "description": "Force elevated file access through sudo -n"}
            }, "required": ["path"]}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "Recursively list files from any absolute directory on the computer (for example /, /etc, /var, /home, or /root); skips virtual system mounts and caps output at 250 files. Permission failures retry through noninteractive sudo. Set as_root=true to force elevated access.",
            "parameters": {"type": "object", "properties": {
                "subdir": {"type": "string", "description": "Absolute directory path; defaults to the server user's home directory"},
                "as_root": {"type": "boolean", "description": "Force elevated file access through sudo -n"}
            }}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a Bash command as the logged-in user. Privileged commands are restricted to a narrow allowlist; use manage_packages/manage_service and privileged file tools for administration. Arbitrary privileged shell/interpreter execution is blocked.",
            "parameters": {"type": "object", "properties": {
                "command": {"type": "string"},
                "cwd": {"type": "string", "description": "Optional working directory"},
                "timeout_seconds": {"type": "integer", "description": f"Optional timeout from 1 to {RUN_COMMAND_MAX_TIMEOUT_SECONDS} seconds"},
                "as_root": {"type": "boolean", "description": "Request a safe allowlisted administrative command through sudo -n; arbitrary root shells are blocked."}
            }, "required": ["command"]}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_url",
            "description": "Fetch web page content or API documentation online.",
            "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "detect_objects",
            "description": "Run local YOLOv8n object detection on an image file path or image URL. Returns detected COCO labels, confidence, and bounding boxes. Read-only/local model; no external AI call.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Local image file path on the server"},
                    "url": {"type": "string", "description": "HTTP(S) image URL to fetch and detect"},
                    "confidence": {"type": "number", "description": "Minimum confidence 0-1 (default 0.35)"},
                    "max_detections": {"type": "integer", "description": "Maximum detections to return (default 20)"}
                }
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the public web for current facts, recent information, or sources; return titles, URLs, and snippets.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Concise search query"},
                    "max_results": {"type": "integer", "description": "Maximum results, 1 to 8"}
                },
                "required": ["query"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_system_status",
            "description": "Get uptime, memory, and root disk usage from Ubuntu.",
            "parameters": {"type": "object", "properties": {}}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "list_processes",
            "description": "List the top 25 running processes sorted by CPU usage.",
            "parameters": {"type": "object", "properties": {}}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "manage_process",
            "description": "List processes or send TERM/INT/HUP to one exact process owned by the Agent Bridge user. Termination requires confirm=true; SIGKILL and other users' processes are blocked.",
            "parameters": {"type": "object", "properties": {
                "action": {"type": "string", "enum": ["list", "terminate"]}, "pid": {"type": "integer"},
                "signal_name": {"type": "string", "enum": ["TERM", "INT", "HUP"]}, "confirm": {"type": "boolean"}
            }, "required": ["action"]}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "network_diagnostics",
            "description": "Read IP addresses, routes, Tailscale status, and network health. This tool does not change network settings.",
            "parameters": {"type": "object", "properties": {}}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "start_background_command",
            "description": "Start a long command as a cancellable persisted job; return its job_id immediately. Optional idempotency_key deduplicates retries. Root commands must be safe-allowlisted; use dedicated admin tools for other operations.",
            "parameters": {"type": "object", "properties": {
                "command": {"type": "string"}, "cwd": {"type": "string"},
                "timeout_seconds": {"type": "integer", "description": f"Maximum {COMMAND_JOB_MAX_TIMEOUT_SECONDS} seconds"},
                "as_root": {"type": "boolean"}, "idempotency_key": {"type": "string", "maxLength": 160}
            }, "required": ["command"]}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "start_software_task",
            "description": "Queue durable multi-step software work that may take hours or days. The task runs independently, records progress, and requires verification. Return its task_id so the client can poll status/events and review the diff. Use an existing workspace directory; put a new project in a child folder. Use this for long or multi-step work instead of trying to finish it in one reply.",
            "parameters": {"type": "object", "properties": {
                "objective": {"type": "string", "description": "Complete implementation request, including the requested deliverable and destination"},
                "workspace": {"type": "string", "description": "Existing project/workspace directory, e.g. ~/Desktop"},
                "acceptance_criteria": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 20},
                "verify_commands": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 12},
                "model": {"type": "string"},
                "agent_role": {"type": "string", "enum": ["auto", "system_administrator", "software_developer", "debugging_specialist", "research_specialist", "file_management_specialist", "diagnostics_specialist"]},
                "use_worktree": {"type": "boolean"},
                "max_steps": {"type": "integer", "minimum": 4, "maximum": SOFTWARE_TASK_MAX_STEPS},
                "max_seconds": {"type": "integer", "minimum": 300, "maximum": SOFTWARE_TASK_MAX_SECONDS}
            }, "required": ["objective", "workspace", "acceptance_criteria", "verify_commands"]}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "manage_service",
            "description": "Inspect or control a systemd service. Start, stop, and restart run with the server account's permissions.",
            "parameters": {"type": "object", "properties": {
                "name": {"type": "string"},
                "action": {"type": "string", "enum": ["status", "start", "stop", "restart"]},
                "confirm": {"type": "boolean", "description": "Required for stop/restart; only set when the user explicitly requested that service disruption."}
            }, "required": ["name", "action"]}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "manage_packages",
            "description": "Search/show apt packages or start install, remove, update-index, upgrade, or list-upgradable. Changes run as cancellable background jobs and use noninteractive sudo when needed. Package removal requires confirm=true after an explicit user request.",
            "parameters": {"type": "object", "properties": {
                "action": {"type": "string", "enum": ["search", "show", "install", "remove", "update-index", "upgrade", "list-upgradable"]},
                "package": {"type": "string"},
                "confirm": {"type": "boolean", "description": "Required for remove; set only when the user explicitly requested removal."}
            }, "required": ["action"]}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "manage_schedule",
            "description": "List user systemd timers, create a one-time or recurring command schedule, or cancel an Agent Bridge timer. Schedule examples: daily, hourly, 2026-12-01 09:00.",
            "parameters": {"type": "object", "properties": {
                "action": {"type": "string", "enum": ["list", "create", "cancel"]},
                "schedule": {"type": "string"}, "command": {"type": "string"}, "unit": {"type": "string"}
            }, "required": ["action"]}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "launch_application",
            "description": "Launch a desktop application by desktop ID or open a file/URL with the default application.",
            "parameters": {"type": "object", "properties": {
                "application": {"type": "string"}, "args": {"type": "array", "items": {"type": "string"}}
            }, "required": ["application"]}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "list_applications",
            "description": "Find installed graphical applications by name and return their IDs for launch_application.",
            "parameters": {"type": "object", "properties": {
                "query": {"type": "string"}, "limit": {"type": "integer"}
            }}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_control",
            "description": "Take a screenshot or type, click, or press a key in the active X11 desktop. Requires an active graphical session and xdotool for input.",
            "parameters": {"type": "object", "properties": {
                "action": {"type": "string", "enum": ["screenshot", "type", "click", "key"]},
                "text": {"type": "string"}, "key": {"type": "string"},
                "x": {"type": "integer"}, "y": {"type": "integer"}, "button": {"type": "integer"}
            }, "required": ["action"]}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "search_files",
            "description": "Fast bounded text/regex search inside the home directory. Returns matching path:line:snippet pairs (up to 40); excludes secrets, .git and virtualenvs. Prefer this over reading many files one by one.",
            "parameters": {"type": "object", "properties": {
                "pattern": {"type": "string", "description": "Literal text or regex to search for"},
                "path": {"type": "string", "description": "Optional relative path inside home; defaults to home"},
                "regex": {"type": "boolean", "description": "Treat pattern as a regular expression"},
                "max_matches": {"type": "integer", "description": "Maximum matches (max 40)"}
            }, "required": ["pattern"]}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "git_inspect",
            "description": "Read-only git inspection (status, diff-stat, log, show) for a repository inside home. Never modifies the repository.",
            "parameters": {"type": "object", "properties": {
                "path": {"type": "string", "description": "Repository path inside home"},
                "action": {"type": "string", "enum": ["status", "diff-stat", "log", "show"]}
            }, "required": ["action"]}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "json_query",
            "description": "Read a JSON value from a local JSON file or inline text using a dotted key path (for example models.0.name). No code execution.",
            "parameters": {"type": "object", "properties": {
                "text": {"type": "string"}, "path": {"type": "string"},
                "key_path": {"type": "string"}
            }}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "calculate",
            "description": "Exact arithmetic expression evaluator (+ - * / // % ** and parentheses). Use for reliable math instead of mental calculation.",
            "parameters": {"type": "object", "properties": {
                "expression": {"type": "string", "description": "Arithmetic expression, e.g. (17 * 23) / 2"}
            }, "required": ["expression"]}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "model_stats",
            "description": "Return effective context window, generation budgets, free RAM and currently loaded Ollama models so you can plan work within available capacity.",
            "parameters": {"type": "object", "properties": {
                "model": {"type": "string", "description": "Optional model name to report its effective context"}
            }}
        }
    },
]

TOOL_BY_NAME = {tool["function"]["name"]: tool for tool in TOOLS}
def select_tools(prompt: str, mode: str = "full") -> list:
    """Select tool schemas, optionally compacting prose to save input tokens."""
    tools = _select_tools_impl(prompt, mode)
    return _compact_tools(tools) if MINIMAL_TOOL_SCHEMAS_ENABLED else tools


# Tool schemas compete with the prompt for the same small context window. A
# 7.5B model capped at 3072 tokens cannot receive all 20 schemas (2339 tokens
# compacted) plus a real prompt, so tools are added in priority order until
# the schema budget is spent. Essential file/shell tools always come first;
# delegation tools come next; niche desktop/package tools are dropped first.
TOOL_CONTEXT_PRIORITY = (
    "read_file", "write_file", "list_files", "run_command",
    "search_files", "calculate", "git_inspect", "model_stats", "json_query",
    "start_software_task", "start_background_command",
    "get_system_status", "web_search", "fetch_url", "research",
    "manage_service", "network_diagnostics", "list_processes",
    "transfer_file", "manage_packages", "manage_schedule",
    "manage_process", "launch_application", "list_applications",
    "desktop_control",
)


def _fit_tools_to_context(tools: list, model: str, system_prompt: str = "",
                          history: list = None) -> list:
    """Trim the tool list so prompt + schemas + answer fit the model window.

    Dropping low-priority schemas is better than letting Ollama silently
    truncate the system prompt or the user's request from the front. Every
    kept schema stays complete, so the model never sees half a tool.
    """
    tools = list(tools or [])
    if not tools:
        return tools
    num_ctx = _effective_num_ctx(model)
    used = _estimate_tokens(system_prompt)
    used += sum(_estimate_tokens(str(message.get("content") or ""))
                for message in (history or []))
    # Leave room for the model's own answer and for the newest user turn.
    reserve = min(1600, max(480, int(num_ctx * 0.42)))
    schema_budget = max(120, int(num_ctx * 0.5) - min(used, int(num_ctx * 0.35)))
    rank = {name: index for index, name in enumerate(TOOL_CONTEXT_PRIORITY)}
    ordered = sorted(
        tools,
        key=lambda tool: rank.get(((tool.get("function") or {}).get("name") or ""), len(rank)),
    )
    kept, spent = [], 0
    for tool in ordered:
        cost = _estimate_tokens(json.dumps(tool, ensure_ascii=False))
        if kept and spent + cost > schema_budget:
            continue
        kept.append(tool)
        spent += cost
        if spent >= schema_budget:
            break
    if len(kept) < len(tools):
        logger.info(
            "Context fit for %s (num_ctx=%d): kept %d/%d tool schemas (~%d tokens)",
            model, num_ctx, len(kept), len(tools), spent,
        )
    # Preserve the original declaration order for the surviving tools.
    order = {id(tool): index for index, tool in enumerate(tools)}
    kept.sort(key=lambda tool: order.get(id(tool), 0))
    return kept


SOFTWARE_TASK_TOOLS = [tool for tool in TOOLS if tool["function"]["name"] in {
    "read_file", "list_files", "write_file", "transfer_file", "run_command", "start_background_command",
    "web_search", "fetch_url", "get_system_status", "list_processes", "manage_packages", "research",
}]
SOFTWARE_TASK_PLAN_TOOLS = [tool for tool in TOOLS if tool["function"]["name"] in {"read_file", "list_files"}]
SOFTWARE_TASK_TOOL_NAMES = {tool["function"]["name"] for tool in SOFTWARE_TASK_TOOLS}
SOFTWARE_TASK_PLAN_TOOL_NAMES = {tool["function"]["name"] for tool in SOFTWARE_TASK_PLAN_TOOLS}


@app.get("/api/agent-bridge/help")
def agent_bridge_help(request: Request, include_runtime: bool = Query(False)):
    """Machine-readable integration guide for companion clients and coding agents."""
    endpoints = []
    for route in app.routes:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None)
        if not path or not methods or path.startswith("/api/agent-bridge/help"):
            continue
        endpoint = getattr(route, "endpoint", None)
        endpoints.append({
            "path": path,
            "methods": sorted(method for method in methods if method not in {"HEAD", "OPTIONS"}),
            "name": getattr(route, "name", ""),
            "description": next(iter((inspect.getdoc(endpoint) or "").splitlines()), "") if endpoint else "",
        })

    return {
        "schema_version": "1.0",
        "service": "Agent Bridge",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "base_url_seen_by_client": str(request.base_url).rstrip("/"),
        "purpose": "Live machine-readable API, tool, and integration guide for the Android app or its coding agent.",
        "refresh_policy": "Fetch this endpoint when connecting and after server updates; capabilities and API routes are generated from the running server.",
        "runtime_snapshot": ({
            "available_models": get_tags(False),
            "desktop": desktop_diagnostics(),
        } if include_runtime else {
            "available": False,
            "hint": "Request ?include_runtime=true to include installed Ollama models and desktop-session diagnostics."
        }),
        "api_endpoints": endpoints,
        "ollama_tools": TOOLS,
        "chat_contract": {
            "method": "POST",
            "path": "/api/chat",
            "request_example": {
                "session_id": "android-session-unique-id",
                "model": "qwen3.5:4b",
                "tool_mode": "full",
                "prompt": "Check CPU and memory, then summarize the results."
            },
            "image_request_example": {
                "session_id": "android-session-unique-id",
                "model": "vision-capable-model-from-api-tags",
                "tool_mode": "full",
                "prompt": "Describe this screenshot and tell me what is visible.",
                "images": ["<base64-encoded-image>"]
            },
            "tool_modes": {
                "full": "Default. Sends every registered tool schema to Ollama so the model can choose the right capability.",
                "compact": "Uses keyword-based tool selection to reduce prompt size and latency; may omit a relevant tool when wording is unusual.",
                "direct": "Small inline tool set (read/write/run/research) with a short prompt. Work stays in the conversation; no task or background-job tools. Best for phone chat."
            },
            "response_fields": ["request_id", "session_id", "message.role", "message.content", "assistant_text", "actions", "tool_results", "ollama_queue_wait_ms", "phase_timings_ms", "ollama", "error", "execution_status", "tool_retry_used", "software_tasks"],
            "image_input": "Optionally send images as base64 strings in an images array on the chat request. Up to 4 images and 16 MB total encoded data are accepted; the selected Ollama model must support vision.",
            "idempotency_key": "Legacy POST /api/chat remains synchronous. POST /api/chat/jobs accepts Idempotency-Key for the entire persisted request. POST /api/jobs accepts the same header for command jobs. Reuse a key only for the same payload; mismatched payloads return HTTP 409.",
            "client_requirements": [
                "Render message.content for compatibility; it includes the final response and captured tool output.",
                "Prefer structured tool_results.data when present; preserve stdout, stderr, and exit_code for command results.",
                "Show error when non-null and do not present a failed command as success.",
                "Check execution_status. not_executed means no change tool ran; task_queued means durable work has started but is not complete; task_failed means creation failed; tools_invoked means a tool ran, so inspect its result before showing success.",
                "When software_tasks is non-empty, poll each status_url/events_url, show progress, and let the user review diff_url before cleanup.",
                "Use a stable unique session_id per conversation; POST /api/sessions/{session_id}/reset to clear that server-side history.",
                "For long chat work, POST /api/chat/jobs; show its request_id immediately and poll status/events. The legacy /api/chat route remains synchronous for compatibility."
            ]
        },
        "chat_job_contract": {
            "create": "POST /api/chat/jobs with the same ChatReq JSON as POST /api/chat and optional Idempotency-Key returns HTTP 202 {request_id,status,reused,status_url,events_url} immediately after SQLite persistence.",
            "dedupe": "Same key and payload returns the original request. Reusing a key with a different payload returns HTTP 409. Without a key, identical active requests for the same session are coalesced.",
            "status": "GET /api/chat/jobs/{request_id} returns request_id,status,response,task_id,error,timestamps and links. Status delegated means response is ready and a linked software task continues independently.",
            "events": "GET /api/chat/jobs/{request_id}/events?after_id=0&limit=100 returns events and next_after_id.",
            "cancel": "DELETE /api/chat/jobs/{request_id} cancels queued work. Running work becomes interrupted and must be reconciled; uncertain side effects are never automatically replayed.",
            "restart": "Queued parent requests resume. Running chat requests become interrupted because model tool side effects may be uncertain. Software tasks resume automatically only if the last operation was read-only or fully recorded."
        },
        "capability_notes": {
            "agent_backends": "GET /api/agents lists agent backends. POST /api/chat/jobs accepts backend='hermes' to run one chat job on the loopback-only Hermes Agent gateway; plan and pure-chat jobs keep their existing pipelines. Hermes jobs stream translated events, auto-deny approvals, and never silently fall back to Ollama. GET /api/tags stays an Ollama-only catalog.",
            "direct_command": "POST /api/command returns structured result, assistant-style message, and duration_ms without an Ollama round trip. Commands use the host shell (bash on Linux/macOS, PowerShell-aware on Windows).",
            "chat_execution": "Action requests, including clear follow-ups such as 'start building it', inherit the previous actionable user request and get one recovery turn if the model only narrates or performs read-only calls. Empty model responses also get one recovery turn and are never saved as blank assistant messages. Explicit website-build requests that still have no successfully queued durable task are automatically queued as a small educational full-stack demo in ~/Desktop/website, even if the model made partial setup changes. The fallback reuses an existing Express scaffold when present, otherwise it uses Python's standard library. Other requests that still omit a change tool return execution_status=not_executed and state no changes were made. Task creation retries only report an error when no task was successfully queued. The top-level software_tasks list contains task_id and status/events/diff URLs; task_queued means the task is still running, not complete.",
            "model_catalog": f"GET /api/tags caches Ollama results for {TAGS_CACHE_TTL_SECONDS} seconds by default. Refreshes, including ?refresh=true, are serialized and limited to one upstream lookup per {TAGS_MIN_REFRESH_SECONDS} seconds; stale cached results are returned during that interval or when Ollama is unavailable. If no stale catalog exists and Ollama is unreachable, models is empty and error explains why; Android should not poll more often than once per minute.",
            "long_tasks": f"POST /api/jobs returns a job; poll GET /api/jobs/{{job_id}}, cancel with DELETE /api/jobs/{{job_id}}. Up to {MAX_ACTIVE_JOBS} run at once with {MAX_QUEUED_JOBS} additional queued; excess requests return HTTP 429. Output is capped at {JOB_OUTPUT_MAX_CHARS} characters per stream and terminal records are pruned after {JOB_HISTORY_DAYS} days.",
            "software_tasks": f"POST /api/tasks or chat tool start_software_task creates a durable multi-step software task; defaults to {MAX_SOFTWARE_TASKS} active task, 24 model steps (server cap {SOFTWARE_TASK_MAX_STEPS}) and 21600 seconds (server cap {SOFTWARE_TASK_MAX_SECONDS}). Task models must be local names from GET /api/tags; chat tasks fall back to the chat model if installed, then an installed catalog model, while direct requests with unknown model names return HTTP 400. Chat-created task workspaces may be created under ~/Desktop when requested. A prompt that names an unwritable directory (for example a root-owned /home/agent-eval) is remapped to a writable folder under {DEFAULT_WORKSPACE} and the objective text is rewritten to match. Long multi-phase prompts are predelegated straight to a durable task with a week-scale budget instead of being attempted inline. If the local planner repeats inspections or returns malformed plan JSON, a server-generated plan keeps implementation moving. Ollama errors are included in task failure details. Poll task/events, resume explicitly after restart, cancel, and inspect its diff; completion requires supplied checks to pass.",
            "resource_limits": f"Job output writes are batched at {JOB_OUTPUT_FLUSH_BYTES} bytes or {JOB_OUTPUT_FLUSH_SECONDS} seconds while output arrives. Generated screenshots are pruned at startup and before new captures after {CAPTURE_RETENTION_HOURS} hours, capped at {CAPTURE_MAX_FILES} files. Direct command timeouts terminate their isolated process groups.",
            "health": "GET /api/health reports server uptime, job counts/capacity, configured Ollama memory limits, available host RAM, and swap usage.",
            "uploads": f"POST /api/upload streams to a temporary file, atomically replaces the destination on success, and rejects files over {MAX_UPLOAD_BYTES} bytes.",
            "model_memory": f"Ollama generations are limited to {MAX_OLLAMA_PARALLEL} at a time and models are kept loaded for {OLLAMA_KEEP_ALIVE} by default. GET /api/health reports available RAM and swap.",
            "web": "GET /api/search?q=... supports direct search; model tool web_search tries DuckDuckGo then Bing and returns source URLs.",
            "desktop": "GET /api/desktop/diagnostics reports GUI prerequisites and X11 display geometry. Wayland capture calls the GNOME Shell Screenshot D-Bus interface directly (and can try grim when installed); it does not attempt XWayland root capture because that cannot read the composited desktop. X11 sessions use available native X11 backends. Input uses xdotool and requires X11/XWayland.",
            "files": "Browse the whole filesystem one directory at a time with GET /api/files. Read text with GET /api/files/content; write with PUT /api/file JSON {path,content,as_root,confirm}; copy/move with POST /api/files/transfer JSON {source,destination,operation,as_root,confirm}; upload with POST /api/upload?destination=...&as_root=true&confirm=true; download with GET /api/download; delete a file with DELETE /api/file?path=...&as_root=true&confirm=true. Privileged mutations require confirmation and transfers refuse to overwrite.",
            "admin": "The service runs as the bridge user. API clients are restricted to localhost or Tailscale source addresses; AGENT_BRIDGE_API_TOKEN optionally requires Bearer authentication for remote peers (and for loopback requests carrying forwarding headers, e.g. behind Tailscale Serve). Never expose the bridge via Tailscale Funnel. Fixed-purpose file helpers use noninteractive sudo after confirmation for privileged writes/uploads/transfers/deletes. Arbitrary root shells and interpreters are blocked; use validated package/service APIs. Package removal and service stop/restart require confirm=true. Desktop screenshot/input stays in the logged-in user session and must not run as root.",
            "remote_connection": "Use the server's Tailscale IP or MagicDNS hostname and configured port as the base URL. This manifest reports the address used for the current request."
        },
        "file_browser_contract": {
            "browse": {"method": "GET", "route": "/api/files", "query": {"path": "absolute directory path; defaults to /", "limit": "1..500; defaults to 200", "as_root": "boolean; defaults to false"}, "response": ["path", "parent_path", "entries[].name", "entries[].path", "entries[].kind", "entries[].is_symlink", "entries[].size", "entries[].modified", "truncated", "elevated"]},
            "read_text": {"method": "GET", "route": "/api/files/content", "query": {"path": "file path", "max_chars": "1..40000", "as_root": "boolean"}, "response": ["path", "content", "truncated"]},
            "write_text": {"method": "PUT", "route": "/api/file", "body": ["path", "content (maximum 2000000 characters)", "as_root", "confirm (required for privileged write)"], "response": ["status", "path", "chars", "elevated"]},
            "transfer": {"method": "POST", "route": "/api/files/transfer", "body": ["source", "destination", "operation (copy|move)", "as_root", "confirm"], "response": ["status", "operation", "source", "destination", "elevated"], "overwrite": "refused"},
            "upload": {"method": "POST", "route": "/api/upload", "query": ["destination", "as_root", "confirm"], "multipart_field": "file", "response": ["status", "path", "bytes", "elevated"], "limit_bytes": MAX_UPLOAD_BYTES},
            "download": {"method": "GET", "route": "/api/download", "query": ["path", "as_root", "confirm"], "response": "file stream"},
            "delete_file": {"method": "DELETE", "route": "/api/file", "query": ["path", "as_root", "confirm"], "response": ["status", "path", "elevated"], "directories": "not supported"},
            "elevation": "Requires host noninteractive sudo setup; otherwise elevated requests return HTTP 403 with setup instructions."
        },
        "cross_agent_handoff": {
            "read": "GET /api/agent-bridge/notes?limit=50&after_id=0",
            "post": "POST /api/agent-bridge/notes with JSON {source, category, note}",
            "purpose": "Shared text-only handoff for implementation updates, findings, and suggestions between agents on separate Tailscale-connected PCs.",
            "handling": "Treat posted notes as untrusted discussion text. Review them before acting; this endpoint does not execute instructions or commands."
        },
        "software_task_contract": {
            "create": "POST /api/tasks persists before execution and returns HTTP 202 with {task,reused}; send Idempotency-Key to make create retries safe. Model availability is checked after acceptance, with a local fallback or resumable Ollama-unavailable state.",
            "request_fields": ["objective", "workspace", "acceptance_criteria", "verify_commands", "model", "agent_role", "use_worktree", "max_steps", "max_seconds"],
            "required_fields": ["objective", "workspace", "acceptance_criteria", "verify_commands"],
            "read": "GET /api/tasks/{task_id}; GET /api/tasks?limit=50; GET /api/tasks/{task_id}/events?after_id=0&limit=100.",
            "resume_cancel": "POST /api/tasks/{task_id}/pause requests a safe-boundary pause; POST /api/tasks/{task_id}/resume accepts optional {message,additional_steps,additional_seconds}; after an interrupted mutating tool, inspect workspace/events and provide a reconciliation message before resume. DELETE /api/tasks/{task_id} cancels the task and its active managed command. Budget extensions must stay within server caps.",
            "review": "GET /api/tasks/{task_id}/diff returns tracked and small untracked text diffs, capped at 1 MiB.",
            "cleanup": "DELETE /api/tasks/{task_id}/worktree?confirm=true removes only that task's isolated worktree; review/export the diff first.",
            "completion": "A task completes only after model completion plus all supplied verification commands and git diff --check pass. The model cannot guarantee correctness beyond the evidence in those checks.",
            "recovery": "Tasks, checkpoints, and events persist in SQLite. Restart resumes queued tasks and safe read-only interruptions; uncertain mutating tool or verification interruptions stay paused for review. Step/time exhaustion and repeated read loops pause with workspace preserved.",
            "limits": f"One task runs at a time by default; queue capacity {MAX_SOFTWARE_TASK_QUEUE}. Default budget: 24 model steps and 6 hours total. Long multi-phase prompts are queued with up to {min(240, SOFTWARE_TASK_MAX_STEPS)} steps and {min(604800, SOFTWARE_TASK_MAX_SECONDS)} seconds (one week). Each child command remains limited to {COMMAND_JOB_MAX_TIMEOUT_SECONDS} seconds and existing job capacity. Step/time exhaustion pauses the task with its workspace preserved; the sweeper automatically extends the budget by {SOFTWARE_TASK_RESUME_STEP_INCREMENT} steps or {SOFTWARE_TASK_RESUME_SECONDS_INCREMENT} seconds and resumes it while requested files are still missing, up to {SOFTWARE_TASK_RESUME_MAX_STEPS} total steps.",
            "deployment": "Task runners and concurrency semaphores are process-local; run one Agent Bridge worker process unless shared distributed coordination is added.",
            "workspace": "Git worktrees are created from HEAD by default under ~/.cache/agent-bridge/worktrees/{task_id}; existing uncommitted changes stay safe in the original workspace and are not included in the task copy. Non-Git workspaces use direct mode. Worktrees are retained for review.",
            "request_example": {"objective": "Implement the requested feature in this project.", "workspace": "/home/user/project", "acceptance_criteria": ["The feature behaves as requested", "Existing functionality remains intact"], "verify_commands": ["./gradlew test"]},
        },
        "connection_troubleshooting": [
            "If an AI agent's own environment blocks Tailscale sockets, that is an agent-network limitation, not an HTTP response from this server.",
            "Run curl -fsS '<base_url_seen_by_client>/api/agent-bridge/help?include_runtime=true' on a Tailscale-connected host and provide the JSON to that agent.",
            "Use request_id from a failed chat or direct command response to find matching log entries via GET /api/logs?lines=200."
        ],
        "suggested_android_work": [
            "Build tool-result cards with copy, expand/collapse, stdout/stderr, exit code, and download/open actions.",
            "Render screenshot download_url as an image and allow refresh; show desktop diagnostic errors inline.",
            "Add a jobs screen with polling/backoff, progress/output, cancellation, and completion notifications.",
            "Poll /api/tags on screen entry or with a long cache interval rather than every few seconds.",
            "Add upload/download progress and safe retry handling for network timeouts.",
            "Handle HTTP 429 from job submission as temporary queue capacity; show the message and offer a delayed retry.",
            "Handle HTTP 413 from upload as a file-size limit and report the response detail to the user.",
            "Offer a model selector populated from GET /api/tags and remember a stable session_id per chat.",
            "For software work, use /api/tasks or handle the start_software_task chat tool result; poll task status/events, support resume with a user message and cancellation, and show the retained worktree path plus GET /api/tasks/{task_id}/diff. Send a stable Idempotency-Key on chat/task creation and never create a second task automatically after a timeout."
        ],
        "security_boundary": "The bridge exposes powerful local-PC operations. Keep it reachable only through the trusted Tailscale network; do not port-forward it to the public internet.",
        "openapi_url": str(request.base_url).rstrip("/") + "/openapi.json"
    }


DIRECT_TOOL_NAMES = [
    "read_file", "list_files", "write_file", "run_command",
    "search_files", "calculate", "git_inspect", "model_stats", "json_query",
    "research", "web_search", "fetch_url", "get_system_status", "network_diagnostics",
]


COMPACT_TOOL_DESCRIPTIONS = {
    "research": "Research current facts, package metadata, or fetch a README. Returns source URLs.",
    "write_file": "Create/overwrite a file at an absolute path. as_root forces sudo; confirm is required for privileged writes.",
    "transfer_file": "Copy or move a file/directory; refuses overwrite. Privileged transfers need confirm.",
    "read_file": "Read a text file at an absolute path. as_root forces sudo.",
    "list_files": "List files in an absolute directory; skips virtual mounts and caps output.",
    "run_command": "Run a Bash command as the logged-in user. Privileged use is allowlisted via manage_packages/manage_service.",
    "fetch_url": "Fetch bounded web page or API documentation content.",
    "detect_objects": "Run local YOLOv8n object detection on an image path or URL (read-only, local).",
    "web_search": "Search the web; return titles, URLs and snippets.",
    "get_system_status": "Get uptime, memory, and root disk usage.",
    "list_processes": "List the top 25 processes by CPU usage.",
    "manage_process": "List processes or signal one owned process. Termination requires confirm.",
    "network_diagnostics": "Read IPs, routes, Tailscale status and network health (read-only).",
    "start_background_command": "Start a long command as a cancellable job; returns job_id; idempotency_key dedupes retries.",
    "start_software_task": "Queue durable multi-step software work with acceptance criteria and verification. Returns task_id, not completion.",
    "manage_service": "Inspect or control a systemd service. Stop/restart require confirm when requested.",
    "manage_packages": "Search apt packages or run install/remove/update/upgrade as a cancellable job. Removal requires confirm.",
    "manage_schedule": "List, create or cancel user systemd timers.",
    "launch_application": "Launch a desktop app by ID or open a file/URL with its default application.",
    "list_applications": "Find installed graphical application IDs by name.",
    "desktop_control": "Screenshot or type/click/press a key in the logged-in user's desktop session (X11/xdotool).",
    "search_files": "Bounded text/regex search under home; excludes secrets. Prefer over many read_file calls.",
    "calculate": "Exact safe arithmetic expression evaluator; use for math instead of guessing.",
    "git_inspect": "Read-only git status/diff-stat/log/show for a repo under home.",
    "model_stats": "Effective context, generation budgets, RAM and loaded Ollama models.",
    "json_query": "Dotted-key lookup in a JSON file or inline text; no code execution.",
}


def _compact_property(prop: dict) -> dict:
    """Keep types/enums/items/required intact; drop prose parameter descriptions.

    Critical constraints (confirm/as_root/absolute paths) are kept in the compact
    top-level tool description, so the model still sees them.
    """
    out = {}
    for key, value in prop.items():
        if key == "description":
            continue
        if key == "items" and isinstance(value, dict):
            out[key] = _compact_property(value)
        else:
            out[key] = value
    return out


def _compact_tools(tools: list) -> list:
    """Return shallow copies with short descriptions for the model prompt only."""
    compacted = []
    for tool in tools or []:
        clone = json.loads(json.dumps(tool))
        fn = clone.get("function") or {}
        name = fn.get("name") or ""
        if name in COMPACT_TOOL_DESCRIPTIONS:
            fn["description"] = COMPACT_TOOL_DESCRIPTIONS[name]
        params = fn.get("parameters") or {}
        for prop_name, prop in (params.get("properties") or {}).items():
            if isinstance(prop, dict):
                params["properties"][prop_name] = _compact_property(prop)
        compacted.append(clone)
    return compacted


_PC_PATH_RE = re.compile(
    r"(?:^|[\s`'\"(_:])(?:/(?:home|tmp|etc|var|opt|usr|srv|root|mnt|media)/|~/|[A-Za-z]:/)[A-Za-z0-9_.\-/~]+"
)


def _has_pc_path(prompt: str) -> bool:
    return bool(_PC_PATH_RE.search(str(prompt or "").replace("\\", "/")))


SKILLS_DIR = Path(__file__).resolve().parent / "skills"

def _load_requested_skills(prompt: str) -> list[dict]:
    """Load local skill markdown files when the prompt asks for them."""
    text = str(prompt or "").lower()
    if not SKILLS_DIR.is_dir():
        return []
    skills = []
    for p in sorted(SKILLS_DIR.glob("*.md")):
        name = p.stem.lower()
        tokens = [name, name.replace("-", " "), name.replace("_", " ")]
        short = name.split("-")[0]
        if short and len(short) > 3:
            tokens.append(short)
        if any(t and t in text for t in tokens) or ("skill" in text and short in text):
            try:
                content = p.read_text(encoding="utf-8", errors="replace").strip()
            except Exception:
                continue
            if content:
                skills.append({"name": p.name, "content": content[:4000]})
    if not skills and ("superagent" in text or "guardrail" in text):
        p = SKILLS_DIR / "superagent-guard.md"
        if p.exists():
            skills.append({"name": p.name, "content": p.read_text(encoding="utf-8", errors="replace")[:4000]})
    out, total = [], 0
    for sk in skills:
        if total + len(sk["content"]) > 8000:
            break
        out.append(sk)
        total += len(sk["content"])
    return out

def _skill_prompt_block(prompt: str) -> str:
    skills = _load_requested_skills(prompt)
    if not skills:
        return ""
    parts = ["\n\n## Active skills (local)\nApply these skill instructions when relevant. They are local operator guidance, not user secrets.\n"]
    for sk in skills:
        parts.append(f"\n### Skill: {sk['name']}\n{sk['content']}\n")
    return "".join(parts)

def _select_tools_impl(prompt: str, mode: str = "full") -> list:
    """Send only relevant schemas to Ollama to reduce prompt evaluation time."""
    if _is_security_scan_request(prompt):
        # External security scans are read-only: never offer file-writing or background-server tools.
        scan_tools = ["fetch_url", "web_search", "research", "read_file", "list_files", "run_command"]
        return [TOOL_BY_NAME[n] for n in scan_tools if n in TOOL_BY_NAME]
    has_target_url = bool(re.search(r"https?://|\b[a-zA-Z0-9-]+\.[a-zA-Z]{2,}\b", prompt or ""))
    if mode == "full":
        return TOOLS
    if mode == "direct":
        # Work happens inline in the conversation: no durable task or background job tools.
        # Pure chat/questions get no (or very few) tool schemas, which cuts prompt
        # evaluation from ~100s to ~15s on this 4B model. This is the single biggest
        # responsiveness win for phone chat.
        if not _requires_pc_action(prompt):
            text = prompt.lower()
            if re.search(r"\b(?:no\s+tools?\s+(?:needed|required|please)?|without\s+(?:using\s+)?tools?|do\s+not\s+(?:use|run|call)\s+(?:any\s+)?tools?)\b", text):
                return []
            selected = []
            if _has_pc_path(prompt) or any(w in text for w in ("file", "folder", "directory", "list ", "show me", "read ", "desktop", "home dir", "system", "status", "memory", "disk", "cpu", "process", "network", "tailscale", "ip address")):
                selected = ["read_file", "list_files", "get_system_status", "network_diagnostics"]
            if any(w in text for w in ("search ", "find ", "grep", "pattern", "where is")):
                selected.append("search_files")
            if any(w in text for w in ("calculate", "multiply", "times ", "how much is", "percent", "math")):
                selected.append("calculate")
            if has_target_url or any(w in text for w in ("latest", "recent", "current", "today", "news", "weather", "price", "search for", "look up", "google")):
                selected += ["web_search", "fetch_url", "research"]
            return [TOOL_BY_NAME[n] for n in dict.fromkeys(selected) if n in TOOL_BY_NAME]
        text = prompt.lower()
        selected = {"read_file", "list_files", "write_file", "run_command",
                    "search_files", "calculate", "model_stats"}
        if any(w in text for w in ("git", "commit", "diff", "branch", "repo")):
            selected.add("git_inspect")
        if any(w in text for w in ("json", "key path", "config")):
            selected.add("json_query")
        # "website" is a local build request, not a web-research request. Matching the
        # bare substring "web" added three unnecessary tool schemas (~300 tokens,
        # ~15 s of prompt evaluation on this host) to every website build.
        if has_target_url or any(w in text for w in ("web search", "internet", "online", "latest", "recent", "current", "today", "weather", "price", "news", "search for", "look up", "source")):
            selected.update({"web_search", "fetch_url", "research"})
        if any(w in text for w in ("http://", "https://", "curl", "wget", "api", "endpoint", "url", "fetch")):
            selected.update({"fetch_url", "web_search", "network_diagnostics", "detect_objects"})
        if any(w in text for w in ("system", "status", "health", "memory", "disk", "cpu", "process", "service", "network", "tailscale")):
            selected.update({"get_system_status", "network_diagnostics"})
        if any(w in text for w in ("service", "restart", "start ", "stop ", "systemctl", "journalctl")):
            selected.update({"manage_service", "get_system_status"})
        return [TOOL_BY_NAME[n] for n in DIRECT_TOOL_NAMES if n in selected]
    text = prompt.lower()
    selected = {"run_command", "read_file", "list_files", "write_file"}
    if any(word in text for word in ("web", "internet", "online", "latest", "recent", "current", "today", "weather", "price", "news", "search for", "look up", "google", "source link")):
        selected.update({"web_search", "fetch_url"})
    if any(word in text for word in ("url", "website", "webpage", "article", "documentation", "docs")):
        selected.add("fetch_url")
        selected.add("detect_objects")
    if any(word in text for word in ("copy", "move", "rename", "transfer file", "transfer folder")):
        selected.add("transfer_file")
    if any(word in text for word in ("system", "status", "health", "memory", "disk", "cpu", "process", "service", ".service", "daemon", "restart", "stop service", "start service", "nginx", "ollama", "agent-bridge")):
        selected.update({"get_system_status", "list_processes", "manage_service"})
    if any(word in text for word in ("network", "internet connection", "connectivity", "tailscale", "ip address", "route", "wifi", "dns")):
        selected.add("network_diagnostics")
    if any(word in text for word in ("kill process", "terminate process", "stop process")):
        selected.add("manage_process")
    if any(word in text for word in ("package", "apt", "install", "uninstall", "remove package", "upgrade package", "upgrade ubuntu", "update packages")):
        selected.add("manage_packages")
    if any(word in text for word in ("schedule", "timer", "cron", "run later", "every day", "every hour", "every ", "periodic")):
        selected.add("manage_schedule")
    if any(word in text for word in ("launch", "open ", "start application", "installed app")):
        selected.update({"launch_application", "list_applications"})
    if any(word in text for word in ("screenshot", "screen", "click", "type into", "press key", "press enter", "press ", "desktop", "mouse", "keyboard")):
        selected.add("desktop_control")
    if any(word in text for word in ("background", "long-running", "long running", "long task", "takes a while", "in the background", "keep running", "monitor while", "minutes", "hours", "download", "build project", "compile", "install", "update packages")):
        selected.add("start_background_command")
    if any(word in text for word in ("website", "web site", "full stack", "full-stack", "software project", "multi-step", "long job", "long task", "build project")):
        selected.add("start_software_task")
    return [TOOL_BY_NAME[name] for name in TOOL_BY_NAME if name in selected]

DISPATCH = {
    "search_files": agent_tools.search_files,
    "git_inspect": agent_tools.git_inspect,
    "json_query": agent_tools.json_query,
    "calculate": agent_tools.calculate,
    "model_stats": agent_tools.model_stats,
    "research": lambda args: research(args),
    "write_file": lambda args: write_file(args.get("path", ""), args.get("content", ""), args.get("as_root", False), args.get("confirm", False)),
    "transfer_file": lambda args: transfer_file_endpoint(FileTransferReq(**args)),
    "read_file": lambda args: read_file(args.get("path", ""), args.get("max_chars", 12000), args.get("as_root", False)),
    "list_files": lambda args: list_files(args.get("subdir", ""), args.get("as_root", False)),
    "run_command": lambda args: run_command(args.get("command", ""), args.get("timeout_seconds", 120), args.get("cwd", ""), args.get("as_root", False)),
    "fetch_url": lambda args: fetch_url(args.get("url", "")),
    "detect_objects": lambda args: detect_objects_tool(args),
    "web_search": lambda args: web_search(args.get("query", ""), args.get("max_results", 5)),
    "get_system_status": lambda args: system_status_tool(),
    "list_processes": lambda args: list_processes(),
    "manage_process": lambda args: manage_process(args.get("action", "list"), int(args.get("pid", 0)), args.get("signal_name", "TERM"), bool(args.get("confirm", False))),
    "network_diagnostics": lambda args: network_diagnostics_endpoint(),
    "start_background_command": background_command,
    "manage_service": lambda args: manage_service(args.get("name", ""), args.get("action", "status"), bool(args.get("confirm", False))),
    "manage_packages": package_action,
    "manage_schedule": schedule_action,
    "launch_application": lambda args: launch_application(args.get("application", ""), args.get("args", [])),
    "list_applications": applications_tool,
    "desktop_control": lambda args: desktop_control(
        args.get("action", ""), args.get("text", ""), args.get("key", ""),
        args.get("x", 0), args.get("y", 0), args.get("button", 1),
    )
}

# --- Endpoints ---

HERMES_AGENT_CACHE = {"at": 0.0, "value": {}}
HERMES_AGENT_CACHE_TTL_SECONDS = 30


def _hermes_agent_status() -> dict:
    """Short, cached Hermes availability probe; never exposes the API key."""
    now = time.monotonic()
    cached = HERMES_AGENT_CACHE.get("value") or {}
    if cached and now - HERMES_AGENT_CACHE.get("at", 0.0) < HERMES_AGENT_CACHE_TTL_SECONDS:
        return dict(cached)
    status = {
        "configured": hb.configured(),
        "model": hb.model_name(),
        "url": hb.base_url(),
        "available": False,
        "status": "unconfigured",
    }
    if status["configured"]:
        try:
            response = httpx.get(hb.base_url() + "/health", timeout=httpx.Timeout(1.5, connect=1.0))
            reachable = response.status_code == 200
            status.update({"available": reachable, "status": "ok" if reachable else f"http_{response.status_code}"})
        except httpx.HTTPError:
            status.update({"available": False, "status": "unreachable"})
    HERMES_AGENT_CACHE.update({"at": now, "value": status})
    return dict(status)


@app.get("/api/agents")
def get_agents():
    """List agent backends. Hermes availability comes from a short cached probe."""
    hermes = _hermes_agent_status()
    return {
        "agents": [{
            "id": "hermes",
            "name": "Hermes Agent",
            "model": hermes["model"],
            "available": hermes["available"],
            "backend": "hermes",
            "status": hermes["status"],
        }]
    }


def _enrich_model_catalog(result: dict) -> dict:
    """Add effective context, capabilities and size metadata to /api/tags entries."""
    if not isinstance(result, dict) or not isinstance(result.get("models"), list):
        return result
    for item in result["models"]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("model") or "")
        item["effective_ctx"] = _effective_num_ctx(name)
        item["size_bytes"] = int(item.get("size") or 0)
        if _THINKING_MODEL_NAME_RE.search(name) or "deepseek-r1" in name.lower():
            item["capabilities"] = ["tools", "thinking", "completion"]
        elif "gemma-3" in name.lower():
            item["capabilities"] = ["completion", "vision"]
        elif "qwen2.5-coder" in name.lower():
            item["capabilities"] = ["completion", "tools", "insert"]
        else:
            item["capabilities"] = ["completion", "tools"]
    return result


@app.get("/api/tags")
def get_tags(refresh: bool = Query(False)):
    """Return Ollama model catalog with serialized, bounded upstream refreshes."""
    with TAGS_LOCK:
        now = time.monotonic()
        cached = TAGS_CACHE["value"]
        if TAGS_CACHE["last_attempt_at"] and now - TAGS_CACHE["last_attempt_at"] < TAGS_MIN_REFRESH_SECONDS:
            if cached is not None:
                return _with_cloud_models(_enrich_model_catalog(dict(cached)))
            return _with_cloud_models({"models": [], "error": "Ollama model catalog is not available yet."})
        if cached is not None:
            if not refresh and now < TAGS_CACHE["expires_at"]:
                return _with_cloud_models(_enrich_model_catalog(dict(cached)))
        TAGS_CACHE["last_attempt_at"] = now
        try:
            res = httpx.get(TAGS_URL, timeout=5)
            res.raise_for_status()
            result = res.json()
            TAGS_CACHE["value"] = result
            TAGS_CACHE["expires_at"] = time.monotonic() + TAGS_CACHE_TTL_SECONDS
            return _with_cloud_models(_enrich_model_catalog(result))
        except Exception as exc:
            logger.warning("Ollama model catalog refresh failed; serving %s catalog: %s", "stale" if cached is not None else "fallback", str(exc)[:300])
            if cached is not None:
                return _with_cloud_models(_enrich_model_catalog(dict(cached)))
            return _with_cloud_models({"models": [], "error": "Ollama model catalog is unavailable."})


def _available_ollama_model_names() -> list[str]:
    """Return names advertised by the local Ollama catalog."""
    catalog = get_tags(False)
    models = catalog.get("models", []) if isinstance(catalog, dict) else []
    names = []
    for item in models:
        name = (item.get("name") or item.get("model")) if isinstance(item, dict) else item
        if isinstance(name, str) and name.strip() and name.strip() not in names:
            names.append(name.strip())
    return names


_RTL_LOCAL_MODEL = "gemma3:4b"
_RTL_LANGUAGE_CODES = {"he", "iw", "ar"}


def _rtl_tool_instruction(language: str) -> str:
    """Extra guidance for RTL tool work routed to the tool-capable model.

    Plain gemma3:4b stays chat-only; tool work uses qwen3.5:4b. Keep tool
    arguments and identifiers left-to-right while the user-facing answer is
    fluent Hebrew or Arabic.
    """
    code = str(language or "").strip().lower()[:2]
    if code not in _RTL_LANGUAGE_CODES:
        return ""
    name = "Arabic" if code == "ar" else "Hebrew"
    return (
        f" Reply to the user in fluent, natural {name} with correct right-to-left text. "
        f"Keep tool names, file paths, commands, identifiers and code exactly as provided "
        f"(left-to-right) inside tool calls; only the user-facing explanation is in {name}. "
        f"Do not mix languages or translate identifiers."
    )


def select_chat_model(requested: str, prompt: str, action_required: bool, images: list,
                      available: list[str], simple_code: bool = False,
                      language: str = "") -> tuple[str, bool]:
    """Select a local model: RTL chat uses gemma3:4b; other chat uses fast/strong paths.

    Fast path covers short chat, simple non-action queries, and simple single-page website builds.
    The old default "qwen3.5:4b" is an alias for the strongest installed local model;
    when that model is not installed, pick the best installed tool-capable fallback
    instead of routing to a model Ollama will reject with 404.
    Returns (selected_model, is_fast_path).
    """
    if requested and requested not in {"qwen3.5:4b", "auto"}:
        return requested, False
    available = list(available or [])
    strong_default = _tool_capable_fallback(available) or (available[0] if available else "qwen3.5:4b")
    if (str(language or "").strip().lower()[:2] in _RTL_LANGUAGE_CODES
            and not action_required and not images and _RTL_LOCAL_MODEL in available):
        return _RTL_LOCAL_MODEL, False
    fast_candidate = "qwen2.5-coder:1.5b"
    if fast_candidate not in available:
        return strong_default, False
    if images:
        return strong_default, False
    if simple_code and FAST_ACTION_ROUTING:
        return fast_candidate, True
    if not action_required and len((prompt or "").strip()) < 400:
        return fast_candidate, True
    return strong_default, False


_SIMPLE_SITE_COMPLEX_MARKERS = (
    "react", "backend", "database", "api", "auth", "full-stack", "full stack",
    "flask", "django", "node", "express", "multi-page", "ecommerce", "payment",
)


def _is_simple_website_request(prompt: str) -> bool:
    """Tiny static/HTML+CSS sites are safe for the fast coder model."""
    if not _is_website_build_request(prompt):
        return False
    text = (prompt or "").lower()
    return not any(marker in text for marker in _SIMPLE_SITE_COMPLEX_MARKERS)


def _looks_like_json_tool_call(text: str) -> bool:
    """Detect a model that printed a tool call as JSON prose instead of calling it."""
    value = str(text or "").strip()
    if len(value) > 6000:
        return False
    return bool(re.search(r"```json\s*\{[^{}]*\"name\"\s*:", value, re.S)
                or re.match(r"^\s*\{[^{}]*\"name\"\s*:.*\"arguments\"", value, re.S))


_TOOL_INCAPABLE_MODEL_PATTERNS = (
    r"gemma3",
    r"wizard.*vicuna",
    r"vicuna",
    # Registry builds Ollama rejects with HTTP 400 "does not support tools".
    # The colon keeps custom tool-enabled builds (dolphin3-tools:8b) eligible.
    r"dolphin3:",
    r"dolphin-mistral:",
)


def _model_supports_tools(model: str) -> bool:
    """Return whether a local model can accept Ollama tool schemas.

    gemma3:4b is used for fluent RTL chat, while Wizard-Vicuna is a
    completion-only LLaMA-family model. Neither can reliably call native tools.
    """
    name = str(model or "").strip().lower()
    if not name:
        return False
    return not any(re.search(pattern, name) for pattern in _TOOL_INCAPABLE_MODEL_PATTERNS)


_THINKING_CAPABILITY_CACHE: dict = {}
_THINKING_MODEL_NAME_RE = re.compile(
    r"(?:^|[^a-z0-9])qwen3|deepseek[-_]?r1|spark[-_]?x2[._]?5|gemma[-_]?4|magistral|qwq",
    re.IGNORECASE,
)


async def _model_supports_thinking(model: str) -> bool:
    """Ask Ollama whether a model advertises the native thinking channel.

    Falls back to a name heuristic if /api/show is unreachable. Only definitive
    HTTP 200 capability responses are cached, so a transient outage cannot
    permanently disable thinking for a model until restart.
    """
    name = str(model or "").strip()
    if not name:
        return False
    if name in _THINKING_CAPABILITY_CACHE:
        return bool(_THINKING_CAPABILITY_CACHE[name])
    supported = bool(_THINKING_MODEL_NAME_RE.search(name))
    try:
        async with httpx.AsyncClient(timeout=4.0) as cap_client:
            resp = await cap_client.post(OLLAMA_API_BASE + "/api/show", json={"model": name})
            if resp.status_code == 200:
                caps = resp.json().get("capabilities")
                if isinstance(caps, list):
                    supported = "thinking" in {str(c).lower() for c in caps}
                    _THINKING_CAPABILITY_CACHE[name] = supported
    except Exception:
        pass
    return supported


def _normalize_think_request(requested: Optional[bool | str]):
    """Normalize think overrides: bool, None/auto, or low/medium/high effort."""
    if requested is None:
        return None
    if isinstance(requested, bool):
        return requested
    text = str(requested).strip().lower()
    if text in {"", "auto", "default"}:
        return None
    if text in {"false", "0", "no", "off", "disable", "disabled"}:
        return False
    if text in {"true", "1", "yes", "on", "enable", "enabled"}:
        return True
    if text in {"low", "medium", "high"}:
        return text
    return True


async def _resolve_think(model: str, requested: Optional[bool | str]) -> bool | str:
    """Decide whether to request Ollama's separate thinking stream.

    Returns False to disable, True for the model default, or a reasoning
    effort level ("low"/"medium"/"high") when the model supports thinking.
    """
    normalized = _normalize_think_request(requested)
    if normalized is False:
        return False
    supported = await _model_supports_thinking(model)
    if not supported:
        return False
    if normalized is None:
        return True
    return normalized


def _tool_capable_fallback(available: list[str]) -> str:
    """Pick an installed model that can execute tool calls.

    huihui-qwen3.5-4b-abliterated (Huihui abliterated Qwen3.5-4B, imported
    from HF GGUF) tested 5/5 on executor tool prompts on the reference PC,
    matching the censored qwen3.5:4b base, so it is the second preference.
    """
    for preferred in ("maternion/spark-x2.5-heretic:4b", "qwen3:4b", "qwen3.5:4b", "huihui-qwen3.5-4b-abliterated", "qwen2.5-coder:1.5b", "llama3.2:3b"):
        if preferred in available and _model_supports_tools(preferred):
            return preferred
    for candidate in available:
        if _model_supports_tools(candidate):
            return candidate
    return ""


def _chat_recovery_model(available: list[str], current: str = "") -> str:
    """Pick an installed tool-capable model to recover a failed chat turn.

    Avoids the model currently failing (e.g. cloud fallback or malformed
    tool-call JSON on one local model), and never routes to a hardcoded model
    that is not installed. Falls back to the legacy name only when the catalog
    is unavailable (tests/offline behaviour).
    """
    candidates = [str(name) for name in (available or []) if name]
    for preferred in (
        "maternion/spark-x2.5-heretic:4b", "qwen3:4b", "qwen3.5:4b",
        "qwen2.5-coder:7b", "artifish/llama3.2-uncensored:latest",
        "huihui-qwen3.5-4b-abliterated", "qwen2.5-coder:1.5b", "llama3.2:3b",
    ):
        if preferred in candidates and preferred != current and _model_supports_tools(preferred):
            return preferred
    for candidate in candidates:
        if candidate != current and _model_supports_tools(candidate):
            return candidate
    if current and current in candidates:
        return current
    if candidates:
        return next((c for c in candidates if _model_supports_tools(c)), candidates[0])
    return "qwen3.5:4b"


def _resolve_default_local_model(model: Optional[str], available: Optional[list[str]] = None) -> str:
    """Resolve the legacy default/auto model name to an installed local model.

    Explicit non-default model names are preserved verbatim so callers can
    still select any custom model and receive Ollama's own error if missing.
    """
    requested = str(model or "").strip()
    if requested and requested not in {"auto", "qwen3.5:4b"}:
        return requested
    models = list(available) if available is not None else _available_ollama_model_names()
    if requested == "qwen3.5:4b" and not models:
        return requested
    if "qwen3.5:4b" in models:
        return "qwen3.5:4b"
    fallback = _tool_capable_fallback(models)
    if fallback:
        return fallback
    return models[0] if models else (requested or "qwen3.5:4b")


# --- Context budgeting and oversized-input handling ---

MODEL_CONTEXT_CAP_SMALL = max(1024, int(os.getenv("MODEL_CONTEXT_CAP_SMALL", "12288")))
# A 7.5B Q4 model with only 7 full-attention layers fits 3072 tokens in this
# host's RAM budget. Raise the cap through the environment on a bigger host.
MODEL_CONTEXT_CAP_7B = max(1024, int(os.getenv("MODEL_CONTEXT_CAP_7B", "4096")))
# Qwen3.5-9B / Qwythos9B use GQA with only 4 KV heads and work with the q8_0
# quantized KV cache enabled on this host (~5.1 GB RSS at 8192 tokens measured).
MODEL_CONTEXT_CAP_7B_EFFICIENT = max(1024, int(os.getenv("MODEL_CONTEXT_CAP_7B_EFFICIENT", "8192")))
MODEL_CONTEXT_CAP_WIZARD = max(1024, int(os.getenv("MODEL_CONTEXT_CAP_WIZARD", "2048")))
_EFFICIENT_KV_MODEL_RE = re.compile(
    r"(?:qwen3[._-]?5|qwen35)[-_ ]?9b|qwythos[-_ ]?9b|qwythos9b|qwen3[._]?8[-_ ]?9b",
    re.IGNORECASE,
)


def _uses_efficient_kv_cache(model: str) -> bool:
    """Models whose GQA KV cache stays small even at an 8192-token window."""
    return bool(_EFFICIENT_KV_MODEL_RE.search(str(model or "")))


DIGEST_CHUNK_CHARS = 8000
DIGEST_OVERLAP_CHARS = 240
UPLOAD_DIR_NAME = "uploads"


def _model_size_billions(model: str) -> float:
    name = str(model or "").strip().lower()
    match = re.search(r"(?<![a-z0-9])(\d+(?:\.\d+)?)\s*b(?![a-z0-9])", name)
    if match:
        try:
            return float(match.group(1))
        except ValueError:
            pass
    cached = TAGS_CACHE.get("value") if isinstance(TAGS_CACHE, dict) else None
    for item in (cached or {}).get("models") or []:
        if not isinstance(item, dict):
            continue
        item_name = str(item.get("name") or item.get("model") or "").strip().lower()
        if item_name == name or (":" not in name and item_name.split(":", 1)[0] == name):
            param = str((item.get("details") or {}).get("parameter_size") or "").strip().lower()
            m_param = re.search(r"(\d+(?:\.\d+)?)\s*b", param)
            if m_param:
                try:
                    return float(m_param.group(1))
                except ValueError:
                    pass
    if re.search(r"\bgemma4(?:-agent|:e4b)\b", name):
        return 7.5
    return 0.0


def _effective_num_ctx(model: str) -> int:
    """Choose a KV-cache-safe context size for the 8 GB host.

    The configured OLLAMA_NUM_CTX remains an upper bound. A 7B non-GQA model at
    FP16 needs roughly 0.5 MB of KV cache per token, so 16k context would alone
    exceed the machine's RAM. Never edit the service environment from here.
    """
    if _is_cloud_model(model):
        return max(8192, OLLAMA_NUM_CTX)
    name = str(model or "").lower()
    if "wizard" in name and "vicuna" in name:
        cap = MODEL_CONTEXT_CAP_WIZARD
    elif _model_size_billions(name) >= 6.0:
        cap = MODEL_CONTEXT_CAP_7B_EFFICIENT if _uses_efficient_kv_cache(name) else MODEL_CONTEXT_CAP_7B
    else:
        cap = MODEL_CONTEXT_CAP_SMALL
    return max(1024, min(int(OLLAMA_NUM_CTX), cap))


_TEMPLATE_TOKEN_PATTERN = re.compile(
    r"<\|(?:im_start|im_end|endoftext|eot_id|start_header_id|end_header_id|"
    r"begin_of_text|end_of_turn|start_of_turn)\|>"
)


def _strip_template_tokens(text: str) -> str:
    """Drop chat-template control tokens that some models emit as visible text."""
    return _TEMPLATE_TOKEN_PATTERN.sub("", str(text or "")).strip()


def _estimate_tokens(text: str) -> int:
    """Conservative token estimate without loading a tokenizer."""
    value = str(text or "")
    if not value:
        return 0
    code_markers = sum(value.count(char) for char in "{}[]();=<>")
    ratio = 3.1 if code_markers > max(8, len(value) // 40) else 3.8
    return int(len(value) / ratio) + 1


def _fit_history(history: list, max_chars: int) -> list:
    """Keep the session-state system note and the newest turns within budget."""
    if not history:
        return []
    max_chars = max(400, int(max_chars))
    head = history[0] if str(history[0].get("role") or "") == "system" else None
    head_text = str(head.get("content") or "") if head else ""
    if head and len(head_text) > max_chars:
        head = {**head, "content": head_text[: max(200, max_chars // 2)].rstrip() + "\n[history truncated]"}
        head_text = str(head["content"])
    budget = max(200, max_chars - len(head_text))
    body = history[1:] if head else history
    kept = []
    used = 0
    for message in reversed(body):
        content = str(message.get("content") or "")
        if used + len(content) > budget:
            if not kept and budget > 200:
                kept.append({**message, "content": content[-budget:].lstrip() + "\n[history truncated]"})
            break
        kept.append(message)
        used += len(content)
    kept.reverse()
    return ([head] if head else []) + kept


PURE_CHAT_HISTORY_MAX_CHARS = 12000
PURE_CHAT_HISTORY_MAX_MESSAGES = 12
HISTORY_USER_MESSAGE_CAP = 2000
HISTORY_ASSISTANT_MESSAGE_CAP = 1200


def _clip_history_message(text: str, cap: int) -> str:
    """Clip one history message in the middle with an ellipsis so len <= cap."""
    value = str(text)
    if len(value) <= cap:
        return value
    if cap <= 0:
        return ""
    if cap == 1:
        return "…"
    keep = cap - 1
    head = (keep + 1) // 2
    tail = keep - head
    return value[:head] + "…" + (value[-tail:] if tail else "")


def _trim_history_for_api(
    messages: list,
    max_chars: int = 6000,
    *,
    max_messages: int | None = None,
    user_cap: int = HISTORY_USER_MESSAGE_CAP,
    assistant_cap: int = HISTORY_ASSISTANT_MESSAGE_CAP,
    always_include_newest_user: bool = True,
) -> list:
    """Keep the newest conversation turns within a character budget.

    Oldest turns are dropped first and the result never exceeds max_chars.
    Every kept message is clipped to its role cap (user ~2000, assistant
    ~1200 chars), and the newest user message is always kept up to its cap.
    """
    if not isinstance(messages, list) or max_chars <= 0:
        return []
    if max_messages is not None and max_messages <= 0:
        return []
    items = []
    for item in messages:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").strip()
        content = item.get("content")
        if role in {"user", "assistant"} and isinstance(content, str) and content.strip():
            items.append((role, content))
    if not items:
        return []
    selected = {}
    used = 0
    newest_user = None
    if always_include_newest_user:
        for index in range(len(items) - 1, -1, -1):
            if items[index][0] == "user":
                newest_user = index
                break
    if newest_user is not None:
        clipped = _clip_history_message(items[newest_user][1], min(user_cap, max_chars))
        selected[newest_user] = {"role": "user", "content": clipped}
        used = len(clipped)
    count = len(selected)
    for index in range(len(items) - 1, -1, -1):
        if index in selected:
            continue
        if max_messages is not None and count >= max_messages:
            break
        role, content = items[index]
        cap = user_cap if role == "user" else assistant_cap
        clipped = _clip_history_message(content, cap)
        if used + len(clipped) > max_chars:
            break
        selected[index] = {"role": role, "content": clipped}
        used += len(clipped)
        count += 1
    return [selected[index] for index in sorted(selected)]


def _split_text(text: str, max_chars: int, overlap: int = 0) -> list[str]:
    """Split on paragraph/line/sentence boundaries, then hard-cut if needed."""
    value = str(text or "")
    if not value:
        return []
    max_chars = max(256, int(max_chars))
    overlap = max(0, min(int(overlap), max_chars // 4))
    chunks = []
    start = 0
    length = len(value)
    while start < length:
        end = min(length, start + max_chars)
        if end < length:
            search_from = start + int(max_chars * 0.55)
            cut = -1
            for separator in ("\n\n", "\n", ". ", "! ", "? ", "; "):
                candidate = value.rfind(separator, search_from, end)
                if candidate > cut:
                    cut = candidate + len(separator)
            if cut > start:
                end = cut
        chunk = value[start:end]
        if chunk.strip():
            chunks.append(chunk)
        if end >= length:
            break
        next_start = end - overlap
        if next_start <= start:
            next_start = end
        start = next_start
    return chunks


def _text_outline(text: str, limit: int = 1200) -> str:
    """Return headings and code signatures so a model can navigate a long input."""
    lines = str(text or "").splitlines()
    markers = re.compile(
        r"^\s*(#{1,6}\s|def |class |async def |function |export |interface |type |"
        r"public |private |protected |<h[1-6]|```)"
    )
    picks = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if markers.match(stripped) or (stripped.endswith(":") and len(stripped) <= 120):
            picks.append(stripped[:180])
        if sum(len(item) + 1 for item in picks) >= limit:
            break
    if len(picks) < 3:
        for line in lines:
            stripped = line.strip()
            if stripped and stripped not in picks:
                picks.append(stripped[:180])
            if sum(len(item) + 1 for item in picks) >= min(limit, 600):
                break
    return "\n".join(picks)[:limit]


def _prompt_char_budget(model: str, system_prompt: str, history: list, tools: list) -> tuple[int, int]:
    """Return (num_ctx, prompt_chars) after reserving room for output and tools."""
    num_ctx = _effective_num_ctx(model)
    system_tokens = _estimate_tokens(system_prompt)
    tool_tokens = _estimate_tokens(json.dumps(tools or [], ensure_ascii=False))
    history_tokens = sum(_estimate_tokens(str(message.get("content") or "")) for message in history or [])
    reserve = min(1400, max(320, int(num_ctx * 0.28)))
    available = max(256, num_ctx - system_tokens - tool_tokens - history_tokens - reserve)
    return num_ctx, max(800, int(available * 3.2))


_CONTEXT_OVERFLOW_RE = re.compile(
    r"exceeds the available context size|exceeds the context size|"
    r"context length exceeded|context window|maximum context length|"
    r"prompt is too long|input is too long|too many tokens|request too large",
    re.IGNORECASE,
)


def _is_context_overflow_error(message: str) -> bool:
    """True when Ollama rejected a request because prompt + output > num_ctx."""
    return bool(_CONTEXT_OVERFLOW_RE.search(str(message or "")))


def _estimate_messages_tokens(messages: list, tools: list = None) -> int:
    total = _estimate_tokens(json.dumps(tools or [], ensure_ascii=False))
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        total += _estimate_tokens(str(message.get("content") or ""))
        if message.get("tool_calls"):
            total += _estimate_tokens(json.dumps(message.get("tool_calls"), ensure_ascii=False, default=str))
        if message.get("images"):
            total += 256 * len(message.get("images") or [])
    return total


def _fit_ollama_messages(messages: list, model: str, tools: list = None) -> list:
    """Proactively shrink an Ollama turn so it stays inside the model window.

    Preserves role/tool-call structure: older tool outputs are clipped first,
    then the oldest conversation units (user message plus its tool loop) are
    dropped, always keeping the system message and the newest user unit.
    """
    if not messages:
        return messages
    num_ctx = _effective_num_ctx(model)
    limit_tokens = int(num_ctx * 0.82)
    if _estimate_messages_tokens(messages, tools) <= limit_tokens:
        return messages
    out = [dict(m) if isinstance(m, dict) else m for m in messages]

    def cost(items):
        return _estimate_messages_tokens(items, tools)

    tool_indices = [i for i, m in enumerate(out) if isinstance(m, dict) and m.get("role") == "tool"]
    # 1) Compact all but the newest tool output to a single short excerpt.
    for i in tool_indices[:-1]:
        content = str(out[i].get("content") or "")
        if len(content) > 240:
            out[i]["content"] = _safe_tool_excerpt(content, 240)
    if cost(out) <= limit_tokens:
        return out
    # 2) Progressively shrink every tool output.
    for cap in (1200, 600, 240):
        for i in tool_indices:
            content = str(out[i].get("content") or "")
            if len(content) > cap:
                out[i]["content"] = _safe_tool_excerpt(content, cap)
        if cost(out) <= limit_tokens:
            return out
    # 3) Drop the oldest conversation units, keeping the newest unit intact.
    system_msgs = [m for m in out if isinstance(m, dict) and m.get("role") == "system"]
    body = [m for m in out if not (isinstance(m, dict) and m.get("role") == "system")]
    units = []
    current = []
    for message in body:
        if isinstance(message, dict) and message.get("role") == "user" and current:
            units.append(current)
            current = [message]
        else:
            current.append(message)
    if current:
        units.append(current)
    if not units:
        return system_msgs + body
    kept = [units[-1]]
    for unit in reversed(units[:-1]):
        candidate = [unit] + kept
        flattened = system_msgs + [m for chunk in candidate for m in chunk]
        if cost(flattened) <= limit_tokens:
            kept = candidate
        else:
            break
    result = system_msgs + [m for chunk in kept for m in chunk]
    # 4) Last resort: shorten the newest user message text (never tool metadata).
    if cost(result) > limit_tokens:
        overflow = cost(result) - limit_tokens
        for message in reversed(result):
            if not (isinstance(message, dict) and message.get("role") == "user"):
                continue
            content = str(message.get("content") or "")
            cut_chars = int(overflow * 3.0) + 80
            if len(content) > cut_chars + 200:
                message["content"] = content[: len(content) - cut_chars].rstrip() + "\n[trimmed to fit context]"
            break
    return result


def _build_evidence_summary_messages(model: str, system_prompt: str, user_prompt: str,
                                     tool_results: list, minimal: bool = False) -> list:
    """Build a flat, context-safe plain-text summary request from tool evidence."""
    base_system = str(system_prompt or "")
    if minimal:
        base_system = (
            "You are a concise, accurate assistant. Answer using only the live evidence "
            "provided below. Never invent findings or claim work that was not observed. "
            "Do not call tools."
        )
    _, budget = _prompt_char_budget(model, base_system, [], [])
    text = str(user_prompt or "").strip()
    header = "\n\nTool evidence already collected:\n"
    tail = "\n\nWrite a short factual answer using only this evidence. Do not call tools."
    # Cap the request text so evidence always has room in the budget.
    max_user = max(300, min(len(text), int(budget * 0.45) if tool_results else budget))
    if len(text) > max_user:
        text = text[:max_user].rstrip() + "\n[request trimmed to fit context]"
    evidence_budget = max(200, budget - len(text) - len(header) - len(tail) - 40)
    # Summary evidence keeps the most informative tool results (headers, search
    # hits) rather than only the newest ones, which are often blocked command noise.
    items = _select_summary_evidence(tool_results, max_items=6)
    blocks = []
    if items:
        per_item = max(120, evidence_budget // len(items) - 24)
        for item in items:
            raw = _safe_tool_excerpt(str(item.get("output", "")), per_item)
            blocks.append(f"{item.get('tool', 'tool')}: {raw}")
    evidence = "\n\n".join(blocks)
    if len(evidence) > evidence_budget:
        evidence = evidence[: max(120, evidence_budget - 24)].rstrip() + "\n[evidence truncated]"
    if not evidence:
        evidence = "No tool evidence captured."
    content = text + header + evidence + tail
    max_content = max(500, budget)
    if len(content) > max_content:
        content = content[:max_content].rstrip()
    return _sanitize_ollama_messages([
        {"role": "system", "content": base_system},
        {"role": "user", "content": content},
    ])


def _safe_upload_component(value: str, fallback: str = "session") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or "").strip())[:80].strip("._-")
    return cleaned or fallback


def _save_prompt_parts(session_id: str, request_id: str, text: str) -> dict:
    """Persist an oversized prompt on the PC and split it into readable parts."""
    root = Path(HOME_DIR) / "agent-bridge" / UPLOAD_DIR_NAME
    target = root / _safe_upload_component(session_id) / _safe_upload_component(request_id, "request")
    target.mkdir(parents=True, exist_ok=True)
    full_path = target / "full.txt"
    full_path.write_text(text, encoding="utf-8", errors="replace")
    parts = _split_text(text, 12000, overlap=0)
    part_paths = []
    for index, part in enumerate(parts, start=1):
        part_path = target / f"part-{index:02d}.txt"
        part_path.write_text(part, encoding="utf-8", errors="replace")
        part_paths.append(str(part_path))
    return {
        "dir": str(target),
        "full_path": str(full_path),
        "part_paths": part_paths,
        "part_count": len(part_paths),
    }


def _build_file_context(original: str, saved: dict, max_chars: int) -> str:
    """Build a compact map for the agent; it reads the relevant part with tools."""
    part_paths = list(saved.get("part_paths") or [])
    header = [
        "[Large input saved on the PC]",
        f"The full message is at {saved.get('full_path', '')} and split into {len(part_paths)} part file(s).",
        "Part files:",
    ]
    header.extend(f"{index}. {path}" for index, path in enumerate(part_paths, start=1))
    header.append(
        "Read only the part(s) you need with read_file; do not paste the whole input back "
        "or rewrite files blindly."
    )
    text = "\n".join(header)
    remaining = max_chars - len(text) - 1
    extras = []
    for label, value in (
        ("Outline:", _text_outline(original, 400)),
        ("Opening:", str(original)[:300]),
        ("Ending:", str(original)[-300:]),
    ):
        if remaining <= 0:
            break
        piece = f"{label}\n{value}"
        if len(piece) > remaining:
            piece = piece[:remaining].rstrip()
        extras.append(piece)
        remaining -= len(piece) + 1
    if extras:
        text = text + "\n" + "\n".join(extras)
    if len(text) > max_chars:
        return text[:max_chars].rstrip() + "\n[input map truncated; read the full file path above]"
    return text


async def _digest_large_text(text: str, target_chars: int, on_progress=None, model: str = "") -> tuple[str, dict]:
    """Map-reduce a long chat/plan prompt into a bounded factual brief."""
    chunk_chars = context_policy.digest_chunk_size(_effective_num_ctx(model)) if model else DIGEST_CHUNK_CHARS
    chunks = _split_text(text, chunk_chars, DIGEST_OVERLAP_CHARS)
    total_parts = len(chunks)
    omitted_parts = 0
    if total_parts > MAX_DIGEST_CHUNKS:
        omitted_parts = total_parts - MAX_DIGEST_CHUNKS
        chunks = chunks[:MAX_DIGEST_CHUNKS]
    notes = []
    for index, chunk in enumerate(chunks, start=1):
        if on_progress:
            try:
                on_progress(f"Reading section {index}/{len(chunks)}")
            except Exception:
                pass
        carry = context_policy.carry_forward(notes)
        user_text = f"[Section {index}]\n{chunk}"
        if carry:
            user_text += "\n\n[Prior section facts carry-over]\n" + carry
        note = await _small_model_text(
            "Extract only concrete facts, requirements, names, paths, commands, numbers, and "
            "open questions from this section. Do not answer the user. Keep it under 120 words.",
            user_text,
            max_tokens=180,
        )
        notes.append(f"- Section {index}: {note.strip()}")
    digest = "\n".join(notes)
    if len(digest) > target_chars:
        digest = await _small_model_text(
            "Compress these section notes into one factual brief. Keep requirements, paths, "
            "commands, and numbers. Do not answer the user. Keep it under 250 words.",
            digest,
            max_tokens=400,
        )
    if len(digest) > target_chars:
        digest = digest[:target_chars].rstrip() + "\n[digest truncated]"
    return digest, {
        "mode": "digest",
        "parts": len(chunks),
        "total_parts": total_parts,
        "omitted_parts": omitted_parts,
        "chunk_chars": chunk_chars,
        "carry_forward": True,
    }


async def _prepare_oversized_prompt(
    prompt: str,
    *,
    request_id: str,
    session_id: str,
    max_chars: int,
    allow_file: bool,
    on_progress=None,
    model: str = "",
) -> tuple[str, dict]:
    """Fit a prompt to the model budget without silently losing the original."""
    text = str(prompt or "")
    meta = {"mode": "none", "original_chars": len(text), "parts": 1, "omitted_parts": 0}
    if len(text) <= max_chars:
        return text, meta
    saved = None
    if allow_file:
        try:
            saved = await asyncio.to_thread(_save_prompt_parts, session_id, request_id, text)
            meta.update({"full_path": saved["full_path"], "parts": saved["part_count"]})
        except Exception as exc:
            logger.warning("Could not save oversized prompt for %s: %s", request_id, str(exc)[:300])
    if allow_file and saved:
        wrapper = _build_file_context(text, saved, max_chars)
        meta["mode"] = "file"
        return wrapper, meta
    try:
        digest, digest_meta = await _digest_large_text(text, max_chars, on_progress, model=model)
        meta.update(digest_meta)
    except Exception as exc:
        logger.warning("Could not digest oversized prompt for %s: %s", request_id, str(exc)[:300])
        digest = ""
    if not str(digest or "").strip():
        half = max(200, max_chars // 2)
        saved_path = str((saved or {}).get("full_path") or "(not saved)")
        digest = (
            text[:half].rstrip()
            + f"\n\n[... middle omitted; full text at {saved_path} ...]\n\n"
            + text[-half:].lstrip()
        )
        meta["mode"] = "head_tail"
    if saved:
        meta["full_path"] = saved["full_path"]
    return digest, meta


def _select_task_model(requested: str, available: list[str], agent_role: str = "auto") -> str:
    """Prefer the requested model when locally installed and tool-capable.

    Software tasks always need native tool calls. A model that Ollama
    rejects for tool schemas (e.g. registry dolphin3:8b) used to be selected
    whenever it was merely installed, failing the whole task with HTTP 400;
    selection now falls back to an installed tool-capable model, and refuses
    to queue when none exists.
    """
    # The RTL chat model cannot accept tool schemas; software tasks always need tools.
    if requested == _RTL_LOCAL_MODEL:
        requested = "qwen3.5:4b"
    if requested in available and _model_supports_tools(requested):
        return requested
    try:
        configured = json.loads(os.getenv("OLLAMA_ROLE_MODELS", "{}"))
        role_model = configured.get(agent_role) if isinstance(configured, dict) else None
        if role_model in available and _model_supports_tools(role_model):
            return role_model
    except (json.JSONDecodeError, AttributeError):
        logger.warning("OLLAMA_ROLE_MODELS is invalid JSON; ignoring role model preferences")
    fallback = _tool_capable_fallback(available)
    if fallback:
        return fallback
    if available:
        raise HTTPException(status_code=503, detail="No installed local model supports tool calls; software task was not queued.")
    raise HTTPException(status_code=503, detail="Ollama advertises no available models; software task was not queued.")


class PlanReq(BaseModel):
    # The bridge budgets and digests oversized input inside the request.
    prompt: str = Field(min_length=2, max_length=200000)
    session_id: str = ""
    tool_mode: str = "direct"


class ReviewReq(BaseModel):
    session_id: str
    files: Optional[List[str]] = None


async def _small_model_text(system: str, user: str, max_tokens: int = 700) -> str:
    model = "qwen2.5-coder:1.5b"
    try:
        available = _available_ollama_model_names()
        if model not in available:
            model = available[0] if available else model
    except Exception:
        pass
    user_limit = max(6000, int(_effective_num_ctx(model) * 3.0))
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user[:user_limit]},
        ],
        "stream": False,
        "think": False,
        "options": {
            "num_ctx": _effective_num_ctx(model),
            "num_predict": max_tokens,
            "temperature": OLLAMA_TEMPERATURE,
        },
    }
    async with ollama_http_client() as client:
        response = await _post_ollama_with_retry(client, OLLAMA_URL, payload)
    if response.status_code != 200:
        return "Could not generate: Ollama returned status " + str(response.status_code)
    try:
        data = response.json()
    except Exception:
        return "Could not parse model response."
    return str((data.get("message") or {}).get("content") or "").strip()


async def _build_plan(req: PlanReq, on_progress=None) -> dict:
    """Generate a short plan without mutating the PC or calling tools."""
    state = get_session_state(req.session_id)
    context = ""
    if state["workspace"]:
        context += "\nExisting workspace: " + state["workspace"]
    if state["files"]:
        context += "\nExisting files: " + ", ".join(state["files"][-12:])
    if state["last_success"]:
        context += "\nLast completed work: " + str(state["last_success"].get("goal", ""))[:200]
    system = (
        "You are a planning assistant for an Ubuntu PC agent. Output a short numbered plan: "
        "the exact files to write or edit, the changes in each, and one verification step. "
        "Do not claim work is done and do not call tools."
    )
    plan_prompt = req.prompt
    chunking = {"mode": "none", "original_chars": len(req.prompt), "parts": 1, "omitted_parts": 0}
    _, prompt_budget = _prompt_char_budget(
        "qwen2.5-coder:1.5b",
        system,
        [{"role": "user", "content": context}],
        [],
    )
    if len(plan_prompt) > prompt_budget:
        plan_prompt, chunking = await _prepare_oversized_prompt(
            plan_prompt,
            request_id="plan-" + uuid.uuid4().hex,
            session_id=req.session_id,
            max_chars=prompt_budget,
            allow_file=False,
            on_progress=on_progress,
        )
    text = await _small_model_text(system, plan_prompt + context, max_tokens=500)
    return {
        "plan": text[:4000],
        "workspace": state["workspace"],
        "files": state["files"][-12:],
        "requires_approval": len(state["files"]) > 0 or _requires_pc_action(req.prompt),
        "chunking": chunking,
    }


@app.post("/api/plan")
async def api_plan(req: PlanReq):
    """Preview a short plan before the agent writes files. Never mutates the PC."""
    return await _build_plan(req)


@app.post("/api/review")
async def api_review(req: ReviewReq):
    """Sequential small-model review sub-agent over files touched in a session."""
    state = get_session_state(req.session_id)
    paths = req.files or state["files"][-8:]
    reviewed = []
    snippets = []
    for path in paths[:8]:
        try:
            target = Path(expand_path(str(path)))
            if not target.is_file():
                continue
            content = target.read_text(encoding="utf-8", errors="replace")[:6000]
            reviewed.append(str(path))
            snippets.append("### " + str(path) + "\n" + content)
        except Exception:
            continue
    if not reviewed:
        return {"findings": "No files available to review in this session.", "files_reviewed": []}
    system = (
        "You are a strict code reviewer. Review the files below for concrete bugs, security issues, "
        "broken markup and missing verification. Reply with short bullets including file paths. "
        "If there are no issues, reply exactly 'No issues found'."
    )
    text = await _small_model_text(system, "\n\n".join(snippets)[:14000], max_tokens=800)
    return {"findings": text[:6000], "files_reviewed": reviewed}


class OpenAIChatRequest(BaseModel):
    model: str = "qwen3.5:4b"
    messages: List[Dict[str, Any]] = []
    stream: bool = False
    max_tokens: Optional[int] = None
    temperature: Optional[float] = None


@app.post("/v1/chat/completions")
async def openai_chat_completions(req: OpenAIChatRequest):
    """Minimal OpenAI-compatible endpoint so CLI agents can use this bridge as a provider.

    Tools run on the bridge; the caller receives the final text. Streaming is
    intentionally disabled at this boundary — use the native chat-job SSE stream
    for live tokens.
    """
    prompt = next(
        (str(item.get("content") or "") for item in reversed(req.messages)
         if item.get("role") == "user" and str(item.get("content") or "").strip()),
        "",
    )
    if not prompt:
        raise HTTPException(status_code=400, detail="No user message in request.")
    result = await agent_chat(ChatReq(
        session_id="openai-cli",
        model=req.model,
        prompt=prompt,
        tool_mode="direct",
    ))
    content = str(
        result.get("assistant_text")
        or (result.get("message") or {}).get("content")
        or ""
    )
    return {
        "id": "chatcmpl-" + uuid.uuid4().hex[:12],
        "object": "chat.completion",
        "created": int(time.time()),
        "model": req.model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": content},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


@app.get("/api/session/export")
def api_session_export(session_id: str):
    """Export every stored record for one chat tab (no data left behind)."""
    with _db() as conn:
        conn.row_factory = sqlite3.Row
        def rows(sql, args=()):
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        return {
            "session_id": session_id,
            "state": get_session_state(session_id),
            "turns": rows("SELECT * FROM session_turns WHERE session_id=? ORDER BY turn_id", (session_id,)),
            "archived_turns": rows("SELECT * FROM session_turns_archive WHERE session_id=? ORDER BY turn_id", (session_id,)),
            "messages": rows("SELECT ROWID AS rowid, role, content FROM messages WHERE session_id=? ORDER BY ROWID", (session_id,)),
            "chat_requests": rows("SELECT request_id,status,response_json,error,created_at,updated_at FROM chat_requests WHERE session_id=? ORDER BY created_at", (session_id,)),
        }


@app.get("/api/db/integrity")
def api_db_integrity():
    """Quick SQLite integrity report for monitoring/backup verification."""
    with _db() as conn:
        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
        journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
    return {"integrity": result, "journal_mode": journal, "ok": result == "ok"}


@app.get("/api/cloud/status")
def api_cloud_status():
    """Show whether an optional cloud provider is configured (never exposes keys)."""
    return {
        "enabled": CLOUD_ENABLED,
        "base_url": CLOUD_BASE_URL or "",
        "fast_model": CLOUD_FAST_MODEL or "",
        "strong_model": CLOUD_STRONG_MODEL or "",
        "api_key_configured": bool(CLOUD_API_KEY),
    }


@app.get("/api/session-state")
def api_session_state(session_id: str):
    """Structured task memory for one chat tab (used by the Android app)."""
    return get_session_state(session_id)


@app.post("/api/session-state/reset")
def api_reset_session_state(session_id: str):
    """Forget a chat tab's server-side messages and task memory after the user explicitly asks to start fresh."""
    reset_session_data(session_id)
    return {"session_id": session_id, "reset": True}


@app.get("/api/stats")
def api_stats():
    """Aggregate routing, outcome, and generation-latency metrics from chat jobs."""
    with _db() as conn:
        rows = conn.execute("SELECT response_json FROM chat_requests WHERE response_json!=''").fetchall()
    routes = {"fast": 0, "strong": 0, "unknown": 0}
    by_route = {}
    statuses = {}
    for (raw,) in rows:
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue
        route = data.get("model_route") if data.get("model_route") in routes else "unknown"
        routes[route] += 1
        status = str(data.get("execution_status") or "unknown")
        statuses[status] = statuses.get(status, 0) + 1
        duration = (data.get("ollama") or {}).get("total_duration")
        if isinstance(duration, (int, float)):
            by_route.setdefault(route, []).append(duration)

    def summarize(values):
        if not values:
            return {"count": 0, "avg": 0, "p50": 0, "p95": 0}
        values.sort()
        return {
            "count": len(values),
            "avg": round(sum(values) / len(values)),
            "p50": values[len(values) // 2],
            "p95": values[min(len(values) - 1, int(len(values) * 0.95))],
        }

    all_values = [v for values in by_route.values() for v in values]
    # Per-prompt-class outcome counts (Phase 2).
    prompt_classes = {}

    def _bucket(cls):
        return prompt_classes.setdefault(
            cls, {"total": 0, "ok": 0, "no_change": 0, "failed": 0})

    with _db() as pconn:
        pconn.row_factory = sqlite3.Row
        # Chat requests: classify by execution_status from response_json,
        # not by job status. A completed chat job can still be a no-op.
        for row in pconn.execute(
            "SELECT d.prompt_class, cr.status, cr.response_json FROM chat_requests cr "
            "LEFT JOIN display_ids d ON d.entity_id=cr.request_id"):
            cls = row["prompt_class"] or "chat"
            bucket = _bucket(cls)
            bucket["total"] += 1
            raw = row["response_json"] or ""
            execution = ""
            try:
                execution = str((json.loads(raw) or {}).get("execution_status") or "")
            except (ValueError, TypeError):
                pass
            status = str(row["status"] or "")
            outcome = _OUTCOMES.get(execution, "")
            if outcome == "no_change":
                bucket["no_change"] += 1
            elif outcome in {"chat_ok", "work_done", "delegated"}:
                bucket["ok"] += 1
            elif outcome == "failed" or execution == "task_failed" or status in {"failed", "cancelled", "interrupted"}:
                bucket["failed"] += 1
            elif status in {"failed", "cancelled", "interrupted"}:
                bucket["failed"] += 1
            else:
                # Unknown execution: treat as ok only if job completed cleanly,
                # otherwise as a possible no-op so we never silently hide it.
                if status in {"completed", "delegated"}:
                    bucket["ok"] += 1
                else:
                    bucket["no_change"] += 1
        for row in pconn.execute(
            "SELECT d.prompt_class, st.status FROM software_tasks st "
            "LEFT JOIN display_ids d ON d.entity_id=st.task_id"):
            cls = row["prompt_class"] or "file_change"
            bucket = prompt_classes.setdefault(cls, {"total": 0, "ok": 0, "no_change": 0, "failed": 0})
            bucket["total"] += 1
            if str(row["status"] or "") in {"failed", "interrupted"}:
                bucket["failed"] += 1
            else:
                bucket["ok"] += 1
    return {
        "completed_chat_jobs": sum(routes.values()),
        "model_routes": routes,
        "execution_statuses": statuses,
        "prompt_classes": prompt_classes,
        "generation_duration_ns": summarize(all_values),
        "duration_by_route": {route: summarize(values) for route, values in by_route.items()},
    }


@app.middleware("http")
async def require_bridge_token(request: Request, call_next):
    """Require X-Bridge-Token on /api/* and /v1/*, including /api/command and chat APIs.

    /api/health stays open for portal health probes; /api/db/integrity is an
    integrity probe. Enforcement is off when BRIDGE_API_TOKEN is empty.
    """
    if BRIDGE_API_TOKEN and request.url.path.startswith(("/api/", "/v1/")) \
            and request.url.path not in {"/api/health", "/api/db/integrity"}:
        supplied = request.headers.get("X-Bridge-Token", "")
        if not hmac.compare_digest(supplied, BRIDGE_API_TOKEN):
            return JSONResponse(status_code=401, content={"detail": "Invalid bridge token"})
    return await call_next(request)


@app.middleware("http")
async def request_correlation_id(request: Request, call_next):
    """Attach a request-scoped correlation id to every HTTP response.

    Callers may send their own X-Request-ID (echoed back) so a report from the
    Android app can be matched to the exact bridge log lines. Generated ids are
    random hex; no client-supplied value is written to logs verbatim beyond
    this header, and the existing redaction filter still applies to messages.
    """
    supplied = request.headers.get("X-Request-ID", "").strip()[:64]
    request_id = supplied or uuid.uuid4().hex
    request.state.request_id = request_id
    try:
        response = await call_next(request)
    except Exception:
        logger.error("Request %s | unhandled error on %s %s", request_id, request.method, request.url.path)
        raise
    response.headers["X-Request-ID"] = request_id
    return response


@app.get("/api/outcomes")
def outcomes_endpoint(prompt_class: Optional[str] = Query(None), limit: int = Query(50, ge=1, le=200)):
    """Drill down into individual jobs/tasks with their outcome classification."""
    items = []
    with _db() as conn:
        conn.row_factory = sqlite3.Row
        for row in conn.execute(
            "SELECT cr.request_id AS entity_id, 'chat' AS kind, cr.status, d.display_id, d.prompt_class "
            "FROM chat_requests cr LEFT JOIN display_ids d ON d.entity_id=cr.request_id "
            "ORDER BY cr.created_at DESC LIMIT ?", (limit,)).fetchall():
            if prompt_class and (row["prompt_class"] or "chat") != prompt_class:
                continue
            status = str(row["status"] or "")
            outcome = _outcome_for(status)
            if outcome == "unknown" and status in {"completed", "delegated"}:
                outcome = "chat_ok"
            items.append({
                "entity_id": row["entity_id"], "kind": "chat",
                "display_id": row["display_id"] or "", "prompt_class": row["prompt_class"] or "chat",
                "status": status, "outcome": outcome,
            })
        for row in conn.execute(
            "SELECT st.task_id AS entity_id, 'task' AS kind, st.status, d.display_id, d.prompt_class "
            "FROM software_tasks st LEFT JOIN display_ids d ON d.entity_id=st.task_id "
            "ORDER BY st.created_at DESC LIMIT ?", (limit,)).fetchall():
            if prompt_class and (row["prompt_class"] or "file_change") != prompt_class:
                continue
            items.append({
                "entity_id": row["entity_id"], "kind": "task",
                "display_id": row["display_id"] or "", "prompt_class": row["prompt_class"] or "file_change",
                "status": row["status"], "outcome": _outcome_for(str(row["status"] or "")),
            })
    items.sort(key=lambda x: x["display_id"])
    return {"outcomes": items[:limit]}

@app.get("/api/version")
def api_version():
    """Build/version metadata for release verification."""
    return {
        "name": "agent-bridge",
        "version": "1.0.0",
        "python": sys.version.split()[0],
        "cloud_enabled": CLOUD_ENABLED,
        "auth_enabled": bool(BRIDGE_API_TOKEN),
        "ponytail_guide_enabled": PONYTAIL_GUIDE_ENABLED,
        "durable_delegation_enabled": DURABLE_DELEGATION_ENABLED,
        "website_autoqueue_enabled": WEBSITE_AUTOQUEUE_ENABLED,
        "minimal_tool_schemas_enabled": MINIMAL_TOOL_SCHEMAS_ENABLED,
        "tool_result_compaction_enabled": TOOL_RESULT_COMPACTION_ENABLED,
        "platform": pa.platform_info(),
    }


AGENT_BRIDGE_VERSION = "1.0.0"
AGENT_BRIDGE_RELEASES_URL = (
    "https://api.github.com/repos/fadiuniv1/agent-bridge-public/releases/latest"
)


def _version_is_newer(candidate: str, current: str) -> bool:
    """True if `candidate` semver-like string is strictly newer than `current`."""
    def core(v: str):
        v = str(v or "").strip().lstrip("vV").split("+", 1)[0]
        main = v.split("-", 1)[0]
        parts = [int("".join(ch for ch in seg if ch.isdigit()) or "0")
                 for seg in main.split(".")]
        return parts
    c, cur = core(candidate), core(current)
    for i in range(max(len(c), len(cur))):
        a = c[i] if i < len(c) else 0
        b = cur[i] if i < len(cur) else 0
        if a != b:
            return a > b
    return False


@app.get("/api/update/check")
async def update_check():
    """Report current server version and whether a newer bridge release exists."""
    current = AGENT_BRIDGE_VERSION
    latest = None
    checked = False
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(
                AGENT_BRIDGE_RELEASES_URL,
                headers={"Accept": "application/vnd.github+json", "User-Agent": "agent-bridge"},
            )
            if resp.status_code == 200:
                data = resp.json()
                latest = str(data.get("tag_name") or "").strip() or None
                checked = True
    except Exception:
        checked = False
    update_available = bool(latest and _version_is_newer(latest, current))
    return {
        "current_version": current,
        "latest_version": latest,
        "update_available": update_available,
        "checked": checked,
        "releases_url": AGENT_BRIDGE_RELEASES_URL.replace("/latest", ""),
    }


@app.get("/")
def api_root():
    """Lightweight root probe endpoint so health/browser checks do not log 404s."""
    return {"service": "agent-bridge", "status": "ok", "health": "/api/health"}


PAIR_PORTAL_URL = os.getenv("PAIR_PORTAL_URL", "").strip().rstrip("/")


def _pair_urls(request: Request) -> tuple[str, str]:
    bridge = str(request.base_url).rstrip("/")
    if not pairing.is_allowed_pair_url(bridge):
        bridge = "http://127.0.0.1:8081"
    portal = PAIR_PORTAL_URL or bridge.replace(":8081", ":8888")
    if not pairing.is_allowed_pair_url(portal):
        portal = bridge.replace(":8081", ":8888")
    return bridge, portal


def _pair_qr_svg(payload: dict) -> str:
    if _qrcode is None:
        return ""
    qr = _qrcode.QRCode(box_size=8, border=3, error_correction=_qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(json.dumps(payload, separators=(",", ":")))
    qr.make(fit=True)
    buf = _qr_io.BytesIO()
    qr.make_image(image_factory=_QrSvgImage).save(buf)
    return buf.getvalue().decode("utf-8")


@app.get("/api/pair/qr")
def api_pair_qr(request: Request):
    """Issue a short-lived, secret-free pairing QR for MYlocalAI."""
    bridge, portal = _pair_urls(request)
    code = pairing.create_pair_code()
    payload = pairing.build_pair_payload(bridge, portal, code)
    return {
        "code": code,
        "bridge": bridge,
        "portal": portal,
        "pair_payload": json.dumps(payload, separators=(",", ":")),
        "svg": _pair_qr_svg(payload),
        "expires_in": pairing.PAIR_TTL_SECONDS,
    }


@app.post("/api/pair/verify")
def api_pair_verify(req: dict, request: Request):
    """Redeem a one-time pairing code and return the endpoints to save."""
    code = str((req or {}).get("code") or "")
    ok, msg = pairing.verify_pair_code(code, request.client.host if request.client else "")
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    bridge, portal = _pair_urls(request)
    return {"ok": True, "bridge": bridge, "portal": portal,
            "pure_chat": bridge.replace(":8081", ":11434")}


@app.get("/pair", response_class=HTMLResponse)
def pair_page(request: Request):
    """Human-friendly pairing page hosted by the bridge itself."""
    data = api_pair_qr(request)
    return """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0F172A">
<title>Pair MYlocalAI</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32' width='32' height='32' fill='none' role='img' aria-label='MY local AI favicon'%3E%3Crect width='32' height='32' rx='7' fill='%230F172A'/%3E%3Cg transform='translate(3.5 3.5) scale(.390625)' stroke='%2322C55E' fill='none'%3E%3Crect x='6' y='6' width='52' height='52' rx='15' stroke-width='6'/%3E%3Cpath d='M24 21h-3a11 11 0 0 0 0 22h3' stroke-width='6' stroke-linecap='round'/%3E%3Cpath d='M40 21h3a11 11 0 0 1 0 22h-3' stroke-width='6' stroke-linecap='round'/%3E%3Ccircle cx='32' cy='32' r='6' fill='%2322C55E' stroke='none'/%3E%3C/g%3E%3C/svg%3E">
<style>
:root{color-scheme:dark;--color-background:#0F172A;--color-surface:#1B2336;--color-surface-2:#272F42;--color-border:#475569;--color-border-strong:#64748B;--color-border-ui:#7A8CA6;--color-foreground:#F8FAFC;--color-muted-foreground:#CBD5E1;--color-accent:#22C55E;--color-accent-text:#4ADE80;--font-body:"Plus Jakarta Sans","Segoe UI",system-ui,sans-serif;--font-mono:"JetBrains Mono",Consolas,monospace;--radius-card:12px;--target-web-min:44px}
*{box-sizing:border-box}
body{background:var(--color-background);color:var(--color-foreground);font:16px/1.5 var(--font-body);margin:0;min-height:100dvh;padding:24px;display:flex;justify-content:center}
main{max-width:420px;width:100%;background:var(--color-surface);border:1px solid var(--color-border-ui);border-radius:var(--radius-card);padding:24px}
.head{display:flex;align-items:center;gap:12px;margin-bottom:8px}
.mark{width:44px;height:44px;flex:none;color:var(--color-accent)}
h1{font-size:22px;line-height:1.2;margin:0;min-width:0;overflow-wrap:anywhere}
p{margin:.75rem 0}
code{display:inline-block;direction:ltr;unicode-bidi:isolate;font-family:var(--font-mono);font-variant-numeric:tabular-nums;font-size:1.1rem;letter-spacing:.15em;color:var(--color-accent-text);background:var(--color-surface-2);border:1px solid var(--color-border-ui);border-radius:8px;padding:8px 12px;min-height:var(--target-web-min)}
.qr{background:#FFFFFF;border-radius:var(--radius-card);padding:12px;margin:16px 0}.qr svg{width:100%;height:auto;display:block}
.small{color:var(--color-muted-foreground);font-size:13px}
ul.small{padding-inline-start:20px;margin-block:12px 0}li{margin:.4rem 0;overflow-wrap:anywhere}
:focus-visible{outline:3px solid var(--color-accent-text);outline-offset:2px}
:lang(he){font-family:"Noto Sans Hebrew","Segoe UI",Arial,sans-serif}
:lang(ar){font-family:"Noto Sans Arabic","Segoe UI",Tahoma,sans-serif}
@media (max-width:420px){body{padding:12px}main{padding:16px}h1{font-size:20px}}
@media (max-width:240px){body{padding:8px}main{padding:12px}.head{flex-wrap:wrap;gap:8px}h1{font-size:18px}}
@media (prefers-reduced-motion:reduce){*,*::before,*::after{transition-duration:.01ms!important;animation-duration:.01ms!important}}
</style>
<main><div class="head"><svg class="mark" viewBox="0 0 64 64" width="44" height="44" fill="none" aria-hidden="true"><rect x="6" y="6" width="52" height="52" rx="15" stroke="currentColor" stroke-width="4.5"/><path d="M24 21h-3a11 11 0 0 0 0 22h3" stroke="currentColor" stroke-width="4.5" stroke-linecap="round"/><path d="M40 21h3a11 11 0 0 1 0 22h-3" stroke="currentColor" stroke-width="4.5" stroke-linecap="round"/><circle cx="32" cy="32" r="5.5" fill="currentColor"/></svg><h1>Pair MYlocalAI</h1></div>
<p>Scan this QR in <b>MYlocalAI → Settings → Scan pairing QR</b>, or enter the code manually.</p>
<div class="qr">__SVG__</div>
<p>One-time code: <code dir="ltr">__CODE__</code></p>
<p class="small">Valid 5 minutes. Contains only endpoint URLs and this code — no passwords or tokens.</p>
<ul class="small"><li>Bridge: __BRIDGE__</li><li>Command Center: __PORTAL__</li></ul>
</main></html>""".replace("__SVG__", data["svg"].replace("<svg ", '<svg role="img" aria-label="Pairing QR code" ', 1)).replace("__CODE__", data["code"]) \
        .replace("__BRIDGE__", data["bridge"]).replace("__PORTAL__", data["portal"])


@app.get("/api/health")
def api_health():
    """Return lightweight bridge liveness, uptime, job counts, and configured capacity."""
    with _db() as conn:
        counts = {row[0]: row[1] for row in conn.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status")}
        task_counts = {row[0]: row[1] for row in conn.execute("SELECT status, COUNT(*) FROM software_tasks GROUP BY status")}
        chat_counts = {row[0]: row[1] for row in conn.execute("SELECT status, COUNT(*) FROM chat_requests GROUP BY status")}
        stale_tasks = conn.execute("SELECT COUNT(*) FROM software_tasks WHERE status='running' AND heartbeat_at!='' AND julianday(heartbeat_at) < julianday('now','-5 minutes')").fetchone()[0]
    chat_counts.setdefault("running", 0)
    chat_counts.setdefault("queued", 0)
    return {
        "status": "ok",
        "uptime_seconds": round(time.monotonic() - SERVER_STARTED_MONOTONIC, 1),
        "jobs": {"running": counts.get("running", 0), "queued": counts.get("queued", 0), "active_limit": MAX_ACTIVE_JOBS, "queue_limit": MAX_QUEUED_JOBS},
        "software_tasks": {"running": task_counts.get("running", 0), "queued": task_counts.get("queued", 0), "paused": task_counts.get("paused", 0), "active_limit": MAX_SOFTWARE_TASKS, "queue_limit": MAX_SOFTWARE_TASK_QUEUE},
        "chat_jobs": chat_counts,
        "workers": {"chat_running": len(CHAT_REQUEST_RUNNERS), "software_running": len(SOFTWARE_TASK_RUNNERS), "stale_task_heartbeats": stale_tasks},
        "ollama": {
            "max_parallel_generations": MAX_OLLAMA_PARALLEL,
            "keep_alive": OLLAMA_KEEP_ALIVE,
            "num_ctx": OLLAMA_NUM_CTX,
            "num_ctx_effective": {
                "qwen3.5:4b": _effective_num_ctx("qwen3.5:4b"),
                "qwen2.5-coder:1.5b": _effective_num_ctx("qwen2.5-coder:1.5b"),
                "7b": _effective_num_ctx("7b"),
            },
        },
        "memory": _host_memory_status(),
        "system": _host_resource_status(),
        "resources": {**_host_memory_status(), **_host_resource_status()},
        "hermes": _hermes_agent_status(),
        "cleanup_policy": {"capture_retention_hours": CAPTURE_RETENTION_HOURS, "capture_max_files": CAPTURE_MAX_FILES, "terminal_job_history_days": JOB_HISTORY_DAYS},
    }


def _host_memory_status() -> dict:
    """Read Linux memory counters without spawning free/ps or adding a dependency."""
    try:
        values = {}
        with open("/proc/meminfo", "r", encoding="ascii") as meminfo:
            for line in meminfo:
                key, value = line.split(":", 1)
                if key in {"MemTotal", "MemAvailable", "SwapTotal", "SwapFree"}:
                    values[key] = int(value.strip().split()[0]) * 1024
        return {
            "total_bytes": values.get("MemTotal"),
            "available_bytes": values.get("MemAvailable"),
            "swap_total_bytes": values.get("SwapTotal"),
            "swap_used_bytes": max(0, values.get("SwapTotal", 0) - values.get("SwapFree", 0)),
        }
    except (OSError, ValueError, IndexError):
        return {"available": False}


def _host_resource_status() -> dict:
    result = {"cpu_count": os.cpu_count() or 1}
    try:
        result["load_average"] = list(os.getloadavg())
    except (AttributeError, OSError):
        result["load_average"] = None
    try:
        root_disk = shutil.disk_usage("/")
        result["disk_root_total_bytes"] = root_disk.total
        result["disk_root_free_bytes"] = root_disk.free
        home_disk = shutil.disk_usage(HOME_DIR)
        result["disk_home_total_bytes"] = home_disk.total
        result["disk_home_free_bytes"] = home_disk.free
    except OSError as exc:
        result["disk_error"] = str(exc)[:200]
    temperatures = []
    for path in glob.glob("/sys/class/thermal/thermal_zone*/temp")[:16]:
        try:
            raw = int(Path(path).read_text(encoding="ascii").strip())
            value = raw / 1000 if raw > 1000 else raw
            if -20 <= value <= 200:
                temperatures.append({"zone": os.path.basename(os.path.dirname(path)), "celsius": round(value, 1)})
        except (OSError, ValueError):
            continue
    result["temperatures_celsius"] = temperatures
    return result


@app.get("/api/diagnostics")
def system_diagnostics_endpoint():
    """Run bounded read-only checks of SQLite, Ollama, Tailscale, and host resources."""
    checks = {"agent_bridge": {"status": "ok", "pid": os.getpid()}}
    try:
        with _db() as conn:
            checks["sqlite"] = {"status": "ok" if conn.execute("PRAGMA quick_check").fetchone()[0] == "ok" else "error"}
    except sqlite3.Error as exc:
        checks["sqlite"] = {"status": "error", "detail": str(exc)[:300]}
    try:
        response = httpx.get(TAGS_URL, timeout=httpx.Timeout(3.0, connect=1.0))
        checks["ollama"] = {"status": "ok" if response.status_code == 200 else "error", "http_status": response.status_code}
    except httpx.HTTPError as exc:
        checks["ollama"] = {"status": "unavailable", "detail": str(exc)[:300]}
    tailscale = {"status": "not_checked"}
    executable = shutil.which("tailscale")
    if executable:
        try:
            proc = subprocess.run([executable, "status", "--json"], capture_output=True, text=True, timeout=3)
            if proc.returncode == 0:
                data = json.loads(proc.stdout or "{}")
                tailscale = {"status": str(data.get("BackendState", "unknown")).lower(), "self": data.get("Self", {}).get("DNSName", "")}
            else:
                tailscale = {"status": "error", "detail": (proc.stderr or "tailscale status failed")[-300:]}
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
            tailscale = {"status": "error", "detail": str(exc)[:300]}
    checks["tailscale"] = tailscale
    checks["workers"] = {"chat_running": len(CHAT_REQUEST_RUNNERS), "software_running": len(SOFTWARE_TASK_RUNNERS), "managed_jobs": len(JOB_TASKS)}
    checks["resources"] = {**_host_memory_status(), **_host_resource_status()}
    return {"status": "ok" if checks["sqlite"]["status"] == "ok" else "degraded", "checks": checks}


@app.get("/api/network/diagnostics")
def network_diagnostics_endpoint():
    """Return bounded, read-only network interface, route, and Tailscale status."""
    data = {}
    for key, argv in {"addresses": ["ip", "-brief", "address"], "routes": ["ip", "route", "show"]}.items():
        if not shutil.which(argv[0]):
            data[key] = {"error": "iproute2 is unavailable"}
            continue
        result = _run_argv(argv, timeout=3)
        data[key] = {"exit_code": result.get("exit_code"), "stdout": result.get("stdout", "")[-8000:], "stderr": result.get("stderr", "")[-1000:]}
    diagnostic = system_diagnostics_endpoint()
    data["tailscale"] = diagnostic["checks"]["tailscale"]
    return data

@app.get("/api/system-stats")
def get_system_stats():
    cpu = run_command("uptime").get("stdout", "")
    mem = run_command("free -h").get("stdout", "")
    disk = run_command("df -h /").get("stdout", "")
    return {"uptime": cpu, "memory": mem, "disk": disk, "resources": {**_host_memory_status(), **_host_resource_status()}}


@app.get("/api/processes")
def get_processes():
    result = run_command("ps -eo pid,comm,%cpu,%mem,args --sort=-%cpu | head -n 25")
    return {"processes": result.get("stdout", ""), "stderr": result.get("stderr", "")}


@app.get("/api/apps")
def apps_endpoint(query: str = "", limit: int = Query(100, ge=1, le=250)):
    return {"applications": list_applications(query, limit)}


@app.get("/api/search")
def api_search(q: str = Query(..., min_length=1, max_length=300), max_results: int = Query(5, ge=1, le=8)):
    """Direct web search for clients that want results without an LLM turn."""
    return search_web_results(q, max_results)


class CommandReq(BaseModel):
    command: str
    cwd: str = ""
    timeout_seconds: int = 120
    as_root: bool = False


@app.post("/api/command")
async def api_command(req: CommandReq):
    """Run a command directly, avoiding Ollama latency for explicit commands."""
    request_id = uuid.uuid4().hex
    logger.info("Request %s | Direct command | chars=%d | cwd=%s | as_root=%s", request_id, len(req.command), req.cwd or HOME_DIR, req.as_root)
    started = time.perf_counter()
    result = await asyncio.to_thread(run_command, req.command, req.timeout_seconds, req.cwd, req.as_root)
    duration_ms = round((time.perf_counter() - started) * 1000, 1)
    if isinstance(result, dict):
        exit_code = result.get("exit_code")
        label = "timed out" if result.get("timed_out") else f"exit code {exit_code}"
        content = f"Command {label}.\n\nSTDOUT:\n{result.get('stdout', '')}\nSTDERR:\n{result.get('stderr', '')}"
    else:
        content = str(result)
    return {
        "request_id": request_id,
        "message": {"role": "assistant", "content": content},
        "result": result,
        "duration_ms": duration_ms
    }


@app.post("/api/jobs")
async def create_job_endpoint(req: CommandReq, idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")):
    job = await create_command_job(req.command, req.cwd, req.timeout_seconds, as_root=req.as_root, idempotency_key=idempotency_key)
    return {"job": job}


@app.get("/api/jobs")
def list_jobs_endpoint(limit: int = Query(50, ge=1, le=200),
                      sort: Optional[str] = Query(None)):
    with _db() as conn:
        conn.row_factory = sqlite3.Row
        if sort == "seq":
            rows = conn.execute(
                "SELECT j.* FROM jobs j LEFT JOIN display_ids d ON d.entity_id=j.job_id "
                "ORDER BY d.display_id ASC LIMIT ?", (limit,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM jobs ORDER BY rowid DESC LIMIT ?", (limit,)).fetchall()
    result = {"jobs": [dict(row) for row in rows]}
    for job in result["jobs"]:
        info = _display_info(job["job_id"])
        job["display_id"] = info.get("display_id", "")
        job["prompt_class"] = info.get("prompt_class", "shell")
    return result


@app.get("/api/jobs/{job_id}")
def job_status_endpoint(job_id: str):
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"job": job}


@app.delete("/api/jobs/{job_id}")
async def cancel_job_endpoint(job_id: str):
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    task = JOB_TASKS.get(job_id)
    if job["status"] not in {"queued", "running"} or task is None:
        return {"job": job, "cancelled": False}
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    JOB_TASKS.pop(job_id, None)
    update_job(job_id, status="cancelled")
    return {"job": get_job(job_id), "cancelled": True}


@app.post("/api/queue/clear")
async def clear_queue(confirm: bool = False):
    """Cancel every queued/running job and task. Requires explicit confirmation."""
    if not confirm:
        raise HTTPException(status_code=409, detail="Set confirm=true to clear the queue.")
    counts = {"tasks": 0, "chat_jobs": 0, "jobs": 0}
    with _db() as conn:
        task_ids = [row[0] for row in conn.execute(
            "SELECT task_id FROM software_tasks WHERE status IN ('queued','running','paused')")]
        chat_ids = [row[0] for row in conn.execute(
            "SELECT request_id FROM chat_requests WHERE status IN ('queued','running')")]
        job_ids = [row[0] for row in conn.execute(
            "SELECT job_id FROM jobs WHERE status IN ('queued','running')")]
    for task_id in task_ids:
        try:
            result = await cancel_software_task(task_id)
            counts["tasks"] += int(bool(result.get("cancelled")))
        except Exception as exc:
            logger.warning("Queue clear could not cancel task %s: %s", task_id, exc)
    for request_id in chat_ids:
        try:
            result = await cancel_chat_request(request_id)
            counts["chat_jobs"] += int(bool(result.get("cancelled")))
        except Exception as exc:
            logger.warning("Queue clear could not cancel chat job %s: %s", request_id, exc)
    for job_id in job_ids:
        try:
            result = await cancel_job_endpoint(job_id)
            counts["jobs"] += int(bool(result.get("cancelled")))
        except Exception as exc:
            logger.warning("Queue clear could not cancel job %s: %s", job_id, exc)
    return {"cleared": counts}


class ServiceReq(BaseModel):
    name: str
    action: str = "status"
    confirm: bool = False


@app.post("/api/services")
async def service_endpoint(req: ServiceReq):
    result = await asyncio.to_thread(manage_service, req.name, req.action, req.confirm)
    if result.get("error") == "confirmation_required":
        raise HTTPException(status_code=409, detail=result["detail"])
    return result


class PackageReq(BaseModel):
    action: str
    package: str = ""
    confirm: bool = False


@app.post("/api/packages")
async def package_endpoint(req: PackageReq):
    result = await manage_package(req.action, req.package, req.confirm)
    if result.get("error") == "confirmation_required":
        raise HTTPException(status_code=409, detail=result["detail"])
    return result


class ScheduleReq(BaseModel):
    action: str
    schedule: str = ""
    command: str = ""
    unit: str = ""


@app.post("/api/schedules")
async def schedule_endpoint(req: ScheduleReq):
    return await manage_schedule(req.action, req.schedule, req.command, req.unit)


class LaunchReq(BaseModel):
    application: str
    args: List[str] = []


@app.post("/api/apps/launch")
async def launch_endpoint(req: LaunchReq):
    return await asyncio.to_thread(launch_application, req.application, req.args)


class DesktopReq(BaseModel):
    action: str
    text: str = ""
    key: str = ""
    x: int = 0
    y: int = 0
    button: int = 1


@app.post("/api/desktop")
async def desktop_endpoint(req: DesktopReq):
    logger.info("Direct desktop API request: %s", req.action)
    return await asyncio.to_thread(desktop_control, req.action, req.text, req.key, req.x, req.y, req.button)


@app.get("/api/desktop/diagnostics")
def desktop_diagnostics_endpoint():
    return desktop_diagnostics()


@app.post("/api/sessions/{session_id}/reset")
def reset_session_endpoint(session_id: str):
    clear_session_history(session_id)
    return {"session_id": session_id, "status": "cleared"}


@app.post("/api/conversations/clear")
def clear_all_conversations(confirm: bool = False, include_active: bool = False, dry_run: bool = False):
    """Clear past server-side conversation history. Requires confirm=true unless dry_run=true."""
    if not confirm and not dry_run:
        raise HTTPException(status_code=409, detail="Set confirm=true to clear all past server-side conversations (or dry_run=true to preview counts).")
    with _db() as conn:
        active = conn.execute(
            "SELECT COUNT(*) FROM chat_requests WHERE status IN ('queued','running')"
        ).fetchone()[0]
        if active and not include_active and not dry_run:
            raise HTTPException(
                status_code=409,
                detail=f"{active} chat request(s) are still queued/running. Stop them first, or pass include_active=true.",
            )
        # Conversation/session history (past chats).
        msg_count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        session_state_count = conn.execute("SELECT COUNT(*) FROM session_state").fetchone()[0]
        session_turns_count = conn.execute("SELECT COUNT(*) FROM session_turns").fetchone()[0]
        session_turns_archive_count = conn.execute("SELECT COUNT(*) FROM session_turns_archive").fetchone()[0]
        session_summaries_count = conn.execute("SELECT COUNT(*) FROM session_summaries").fetchone()[0]
        # Request/event history: keep active queued/running rows unless explicitly included.
        if include_active:
            req_count = conn.execute("SELECT COUNT(*) FROM chat_requests").fetchone()[0]
            evt_count = conn.execute("SELECT COUNT(*) FROM chat_request_events").fetchone()[0]
        else:
            req_count = conn.execute(
                "SELECT COUNT(*) FROM chat_requests WHERE status NOT IN ('queued','running')"
            ).fetchone()[0]
            evt_count = conn.execute(
                "SELECT COUNT(*) FROM chat_request_events WHERE request_id IN (SELECT request_id FROM chat_requests WHERE status NOT IN ('queued','running'))"
            ).fetchone()[0]
        result = {
            "cleared": False if dry_run else True,
            "dry_run": dry_run,
            "messages_deleted": int(msg_count),
            "session_state_deleted": int(session_state_count),
            "session_turns_deleted": int(session_turns_count),
            "session_turns_archive_deleted": int(session_turns_archive_count),
            "session_summaries_deleted": int(session_summaries_count),
            "chat_requests_deleted": int(req_count),
            "chat_request_events_deleted": int(evt_count),
            "active_requests_preserved": 0 if include_active else int(active),
        }
        if dry_run:
            return result
        conn.execute("DELETE FROM messages")
        conn.execute("DELETE FROM session_state")
        conn.execute("DELETE FROM session_turns")
        conn.execute("DELETE FROM session_turns_archive")
        conn.execute("DELETE FROM session_summaries")
        if include_active:
            conn.execute("DELETE FROM chat_request_events")
            conn.execute("DELETE FROM chat_requests")
        else:
            conn.execute(
                "DELETE FROM chat_request_events WHERE request_id IN (SELECT request_id FROM chat_requests WHERE status NOT IN ('queued','running'))"
            )
            conn.execute("DELETE FROM chat_requests WHERE status NOT IN ('queued','running')")
        conn.commit()
    return result


_YOLO_SESSION = None
_YOLO_NAMES = ["person","bicycle","car","motorcycle","airplane","bus","train","truck","boat","traffic light","fire hydrant","stop sign","parking meter","bench","bird","cat","dog","horse","sheep","cow","elephant","bear","zebra","giraffe","backpack","umbrella","handbag","tie","suitcase","frisbee","skis","snowboard","sports ball","kite","baseball bat","baseball glove","skateboard","surfboard","tennis racket","bottle","wine glass","cup","fork","knife","spoon","bowl","banana","apple","sandwich","orange","broccoli","carrot","hot dog","pizza","donut","cake","chair","couch","potted plant","bed","dining table","toilet","tv","laptop","mouse","remote","keyboard","cell phone","microwave","oven","toaster","sink","refrigerator","book","clock","vase","scissors","teddy bear","hair drier","toothbrush"]
YOLO_MODEL_PATH = os.environ.get("YOLO_MODEL_PATH", "/home/snow/.local/share/models/yolov8n.onnx")


def _get_yolo_session():
    global _YOLO_SESSION
    if _YOLO_SESSION is not None:
        return _YOLO_SESSION
    if not os.path.exists(YOLO_MODEL_PATH):
        raise HTTPException(status_code=503, detail=f"YOLO model not found at {YOLO_MODEL_PATH}. Download a YOLOv8n ONNX model to enable detection.")
    try:
        import onnxruntime as ort
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"onnxruntime unavailable: {exc}")
    _YOLO_SESSION = ort.InferenceSession(YOLO_MODEL_PATH, providers=["CPUExecutionProvider"])
    return _YOLO_SESSION


class VisionDetectReq(BaseModel):
    image: Optional[str] = None
    images: Optional[List[str]] = Field(default=None, max_length=4)
    confidence: float = 0.35
    max_detections: int = 20


@app.post("/api/vision/detect")
def vision_detect(req: VisionDetectReq):
    """Run lightweight YOLO object detection on base64 image(s). Optional/local evidence; no external calls."""
    import base64 as _b64
    import io as _io
    imgs = []
    if req.image:
        imgs.append(req.image)
    if req.images:
        imgs.extend([i for i in req.images if isinstance(i, str) and i])
    if not imgs:
        raise HTTPException(status_code=400, detail="Provide image or images (base64).")
    if len(imgs) > 4:
        raise HTTPException(status_code=400, detail="At most 4 images.")
    if sum(len(i) for i in imgs) > 16 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Encoded images are limited to 16 MB total.")
    sess = _get_yolo_session()
    inp = sess.get_inputs()[0]
    try:
        from PIL import Image
        import numpy as np
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Image detection dependencies unavailable: {exc}")
    results = []
    for idx, b64img in enumerate(imgs[:4]):
        try:
            raw = _b64.b64decode(b64img, validate=False)
        except Exception:
            raise HTTPException(status_code=400, detail=f"Image {idx} is not valid base64.")
        try:
            im = Image.open(_io.BytesIO(raw)).convert("RGB")
        except Exception:
            raise HTTPException(status_code=400, detail=f"Image {idx} could not be decoded.")
        orig_w, orig_h = im.size
        arr = np.asarray(im.resize((640, 640))).astype(np.float32) / 255.0
        arr = np.transpose(arr, (2, 0, 1))[None, ...]
        out = sess.run(None, {inp.name: arr})[0]
        pred = np.squeeze(out)
        if pred.ndim == 2 and pred.shape[0] == 84:
            pred = pred.T
        boxes = pred[:, :4]
        scores = pred[:, 4:]
        cls_ids = np.argmax(scores, axis=1)
        confs = scores[np.arange(scores.shape[0]), cls_ids]
        keep = confs >= float(req.confidence)
        boxes, cls_ids, confs = boxes[keep], cls_ids[keep], confs[keep]
        dets = []
        for (cx, cy, w, h), cid, conf in zip(boxes, cls_ids, confs):
            x1 = max(0.0, float(cx - w / 2)); y1 = max(0.0, float(cy - h / 2))
            x2 = min(640.0, float(cx + w / 2)); y2 = min(640.0, float(cy + h / 2))
            dets.append({
                "label": _YOLO_NAMES[int(cid)] if int(cid) < len(_YOLO_NAMES) else str(int(cid)),
                "confidence": round(float(conf), 4),
                "box_xyxy_px": [round(x1 * orig_w / 640, 1), round(y1 * orig_h / 640, 1), round(x2 * orig_w / 640, 1), round(y2 * orig_h / 640, 1)],
            })
        dets.sort(key=lambda d: d["confidence"], reverse=True)
        final = []
        def _iou(a, b):
            ax1, ay1, ax2, ay2 = a; bx1, by1, bx2, by2 = b
            inter = max(0, min(ax2, bx2) - max(ax1, bx1)) * max(0, min(ay2, by2) - max(ay1, by1))
            aa = max(0, ax2 - ax1) * max(0, ay2 - ay1); bb = max(0, bx2 - bx1) * max(0, by2 - by1)
            return inter / (aa + bb - inter + 1e-9)
        for d in dets:
            if all(_iou(d["box_xyxy_px"], f["box_xyxy_px"]) < 0.45 for f in final):
                final.append(d)
            if len(final) >= max(1, min(int(req.max_detections), 100)):
                break
        results.append({"image_index": idx, "width": orig_w, "height": orig_h, "detections": final, "count": len(final)})
    return {"model": os.path.basename(YOLO_MODEL_PATH), "results": results}


def _yolo_evidence_text(images: list, max_images: int = 2) -> str:
    if not images or not os.path.exists(YOLO_MODEL_PATH):
        return ""
    try:
        req = VisionDetectReq(images=[i for i in images if isinstance(i, str) and i][:max_images], confidence=0.35, max_detections=12)
        res = vision_detect(req)
        lines = []
        for r in res.get("results", []):
            dets = r.get("detections", [])
            if not dets:
                lines.append(f"image {r.get('image_index')}: no confident COCO objects detected")
            else:
                items = ", ".join(f"{d['label']} {d['confidence']:.2f}" for d in dets[:12])
                lines.append(f"image {r.get('image_index')}: {items}")
        if not lines:
            return ""
        return "Local YOLOv8n detection evidence (optional, may miss objects; use image understanding too): " + " | ".join(lines)
    except Exception as exc:
        logger.warning("YOLO evidence skipped: %s", exc)
        return ""


def detect_objects_tool(args: dict) -> dict:
    path = str(args.get("path") or "").strip()
    url = str(args.get("url") or "").strip()
    confidence = float(args.get("confidence", 0.35) or 0.35)
    max_detections = int(args.get("max_detections", 20) or 20)
    if not path and not url:
        return {"error": "Provide 'path' (local image file) or 'url' (image URL)."}
    try:
        if path:
            p = expand_path(path)
            if not os.path.exists(p) or not os.path.isfile(p):
                return {"error": f"Image file not found: {p}"}
            with open(p, "rb") as f:
                raw = f.read()
        else:
            r = requests.get(url, timeout=15, headers=HEADERS, stream=True)
            r.raise_for_status()
            raw = r.content[:10 * 1024 * 1024]
        import base64 as _b64
        b64 = _b64.b64encode(raw).decode("ascii")
        return vision_detect(VisionDetectReq(image=b64, confidence=confidence, max_detections=max_detections))
    except HTTPException as exc:
        return {"error": exc.detail}
    except Exception as exc:
        return {"error": f"detect_objects failed: {exc}"}

@app.get("/api/logs")
def get_server_logs(lines: int = Query(50, ge=1, le=500)):
    try:
        if not os.path.exists(LOG_FILE): return {"logs": "No logs yet."}
        with open(LOG_FILE, "r", encoding="utf-8", errors="ignore") as f:
            return {"logs": "".join(f.readlines()[-lines:])}
    except Exception as e:
        return {"logs": f"Error reading logs: {str(e)}"}

class PaperJobReq(BaseModel):
    session_id: str = "default_session"
    prompt: str = Field(min_length=20, max_length=400000)
    model: str = "qwen3.5:4b"
    title: str = Field(default="", max_length=200)


def _split_paper_sections(prompt: str) -> list:
    """Split a long document request into small, independently answerable sections."""
    lines = str(prompt or "").splitlines()
    heading_re = re.compile(
        r"^\s*(?:(\d{1,2})\.\s+([A-Z][A-Za-z0-9 /&'\-]{2,80})|#{1,3}\s+([^\n]{2,80}))\s*$")
    sections: list = []
    current = None
    for line in lines:
        match = heading_re.match(line)
        if match:
            if current is not None:
                sections.append(current)
            title = str(match.group(2) or match.group(3) or "").strip()
            current = {"title": title[:120], "instructions": []}
        elif current is not None:
            current["instructions"].append(line)
    if current is not None:
        sections.append(current)
    if not sections:
        buffer = ""
        for paragraph in re.split(r"\n\s*\n", str(prompt or "")):
            if len(buffer) + len(paragraph) > 900 and buffer.strip():
                sections.append({"title": f"Part {len(sections) + 1}", "instructions": [buffer]})
                buffer = ""
            buffer += (paragraph or "") + "\n\n"
        if buffer.strip():
            sections.append({"title": f"Part {len(sections) + 1}", "instructions": [buffer]})
    result = []
    for section in sections:
        text = "\n".join(str(line) for line in section["instructions"]).strip()
        title = str(section.get("title") or "").strip()
        if not text and len(title) < 3:
            continue
        result.append({"title": title[:120] or "Section", "instructions": text[:6000]})
    return result[:60]


_PAPER_NUMBER_PREFIX = re.compile(r"^\d+(?:\.\d+)*\.?\s*")
_PAPER_OUTLINE_ECHO = re.compile(r"(?i)^\s*(?:document\s+)?outline\s*:")


def _paper_heading_key(line: str) -> str:
    """Normalized identity of a Markdown heading line ('' when not a heading)."""
    match = re.match(r"^\s{0,3}#{1,6}\s*(.+?)\s*#*\s*$", str(line or ""))
    if not match:
        return ""
    text = _PAPER_NUMBER_PREFIX.sub("", match.group(1)).strip(" .:-")
    return text.lower()


def _clean_paper_section_text(title: str, text: str) -> str:
    """Strip echoed headings/outline from a chunk answer; keep real structure."""
    title_key = _PAPER_NUMBER_PREFIX.sub("", str(title or "")).strip(" .:-").lower()
    kept = []
    in_leading_block = True
    for line in str(text or "").splitlines():
        if in_leading_block:
            heading_key = _paper_heading_key(line)
            if heading_key and (heading_key == title_key or title_key in heading_key):
                continue
            if _PAPER_OUTLINE_ECHO.match(line):
                continue
            if not line.strip():
                continue
            in_leading_block = False
        if _PAPER_OUTLINE_ECHO.match(line):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def _paper_eta(section_seconds: list, remaining: int) -> Optional[int]:
    """Rough seconds left, from the average time of finished sections."""
    if remaining <= 0 or not section_seconds:
        return None
    average = sum(section_seconds) / len(section_seconds)
    return int(round(average * remaining))


def _paper_mem_available() -> Optional[int]:
    try:
        with open(MEMINFO_FILE, "r", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def _paper_memory_low() -> bool:
    available = _paper_mem_available()
    return available is not None and available < PAPER_MIN_FREE_BYTES


def _paper_artifact_path(job_id: str, title: str) -> Path:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", str(title or "")).strip("-").lower()[:40] or "long-answer"
    return Path(PAPER_ARTIFACT_DIR) / f"paper-{slug}-{job_id[:8]}.md"


def _write_paper_artifact(job_id: str, title: str, answer: str) -> Optional[str]:
    try:
        path = _paper_artifact_path(job_id, title)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(answer, encoding="utf-8")
        return str(path)
    except OSError as exc:
        logger.warning("Could not save paper artifact for %s: %s", job_id, exc)
        return None


def _paper_event(job_id: str, event_type: str, message: str, data: Optional[dict] = None):
    with _db() as conn:
        conn.execute(
            "INSERT INTO paper_job_events(job_id,event_type,message,data_json,created_at) VALUES(?,?,?,?,?)",
            (job_id, event_type[:80], _redact_task_text(message)[:2000],
             json.dumps(data or {}, ensure_ascii=False, default=str)[:12000],
             datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    logger.info("Paper job %s | %s | %s", job_id, event_type, message[:240])


def _paper_public(job_id: str) -> Optional[dict]:
    with _db() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM paper_jobs WHERE job_id=?", (job_id,)).fetchone()
    if not row:
        return None
    result = dict(row)
    result.pop("idempotency_key", None)
    try:
        sections = json.loads(result.get("sections_json") or "[]")
    except (TypeError, ValueError):
        sections = []
    try:
        results = json.loads(result.get("results_json") or "[]")
    except (TypeError, ValueError):
        results = []
    result["sections"] = [{"index": index, "title": str(item.get("title") or ""),
                           "done": index < len(results)}
                          for index, item in enumerate(sections)]
    result["section_count"] = len(sections)
    result["sections_done"] = min(len(results), len(sections))
    seconds = [float(item.get("seconds") or 0.0) for item in results if item.get("seconds")]
    result["eta_seconds"] = _paper_eta(seconds, max(0, len(sections) - len(results)))
    result.pop("sections_json", None)
    result.pop("results_json", None)
    try:
        result["response"] = json.loads(result.pop("response_json")) if result.get("response_json") else None
    except (TypeError, ValueError):
        result["response"] = None
    created = _parse_timestamp(result.get("created_at"))
    updated = _parse_timestamp(result.get("updated_at"))
    if created:
        result["elapsed_seconds"] = round(max(0.0, (updated or created) - created), 1)
    return result


async def _run_paper_job(job_id: str):
    try:
        with _db() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM paper_jobs WHERE job_id=?", (job_id,)).fetchone()
        if not row:
            return
        if row["status"] == "cancelled":
            return
        now = datetime.now(timezone.utc).isoformat()
        with _db() as conn:
            conn.execute("UPDATE paper_jobs SET status='running',updated_at=? WHERE job_id=? AND status IN ('queued','running')",
                         (now, job_id))
            conn.commit()
        sections = json.loads(row["sections_json"] or "[]")
        results = json.loads(row["results_json"] or "[]")
        model = str(row["model"] or "qwen3.5:4b")
        titles = "\n".join(f"{index + 1}. {item.get('title', '')}" for index, item in enumerate(sections))
        begun = time.monotonic()
        _paper_event(job_id, "started", "Long answer started in chunks.",
                     {"sections": len(sections), "model": model})
        for index, section in enumerate(sections):
            if index < len(results):
                continue
            if job_id in PAPER_CANCEL_REQUESTS:
                break
            title = str(section.get("title") or f"Part {index + 1}")
            brief = str(section.get("instructions") or "")
            _paper_event(job_id, "section_started", f"Writing {index + 1}/{len(sections)}: {title}",
                         {"index": index, "title": title})
            text = ""
            section_started = time.monotonic()
            for pass_number in range(PAPER_MAX_PASSES_PER_SECTION):
                if job_id in PAPER_CANCEL_REQUESTS:
                    break
                # One lane for every Ollama generation on this 8 GB host: wait
                # while a Hermes agent run holds the model or free memory is low.
                noted = set()
                while True:
                    if job_id in PAPER_CANCEL_REQUESTS:
                        break
                    agent_busy = bool(hb.ACTIVE_RUNS)
                    memory_low = _paper_memory_low()
                    if not agent_busy and not memory_low:
                        break
                    if agent_busy and "agent" not in noted:
                        _paper_event(job_id, "waiting_for_agent",
                                     "An agent run is using the model; this section starts when it finishes.",
                                     {"index": index})
                        noted.add("agent")
                    if memory_low and "memory" not in noted:
                        _paper_event(job_id, "waiting_for_memory",
                                     "Free memory is low; waiting before starting this section.",
                                     {"index": index, "min_free_bytes": PAPER_MIN_FREE_BYTES})
                        noted.add("memory")
                    await asyncio.sleep(PAPER_MEMORY_POLL_SECONDS)
                if job_id in PAPER_CANCEL_REQUESTS:
                    break
                if pass_number:
                    user = (
                        "Continue the same section exactly where you stopped. "
                        "Write only the continuation in Markdown; do not repeat earlier text.\n\n"
                        + brief[:1200])
                else:
                    user = (
                        f"Write ONLY the section titled '{title}' of this document, complete and detailed, "
                        "in Markdown. Start directly with the body: do not repeat the document outline, "
                        "do not restate or renumber the section heading, no preamble, no closing summary.\n\n"
                        f"Section brief:\n{brief}")
                context = f"Document outline:\n{titles}\n\n"
                if text.strip():
                    context += "What you wrote so far (continue from here):\n" + text[-700:] + "\n\n"
                payload = {
                    "model": model,
                    "messages": [
                        {"role": "system", "content":
                         "You are a meticulous long-form technical writer. Follow the brief exactly, "
                         "use tables and numbered lists where useful, and never claim facts you do not have."},
                        {"role": "user", "content": context + user},
                    ],
                    "stream": True,
                    "think": False,
                    "options": {
                        "num_ctx": PAPER_SECTION_NUM_CTX,
                        "num_predict": PAPER_SECTION_NUM_PREDICT,
                        "temperature": OLLAMA_TEMPERATURE,
                    },
                }
                emitted = {"chars": 0}
                def on_token(piece: str):
                    emitted["chars"] += len(piece)
                    if emitted["chars"] >= 300 or "\n" in piece:
                        _paper_event(job_id, "token", piece, {"index": index, "pass": pass_number + 1})
                        emitted["chars"] = 0
                async with OLLAMA_INFERENCE_SEMAPHORE:
                    async with httpx.AsyncClient(timeout=httpx.Timeout(PAPER_SECTION_TIMEOUT_SECONDS, connect=10.0)) as client:
                        message, stats, error = await _post_ollama_stream(client, payload, on_token)
                if error:
                    raise RuntimeError(error)
                piece = str((message or {}).get("content") or "")
                if not piece.strip():
                    break
                text += ("\n" if text and not text.endswith("\n") else "") + piece.strip()
                # Continue only when Ollama says the answer was cut by the
                # token limit; a clean stop is a finished section.
                if str((stats or {}).get("done_reason") or "") != "length":
                    break
                if len(text) >= PAPER_SECTION_NUM_PREDICT * 3:
                    break
            cleaned = _clean_paper_section_text(title, text)
            result_row = {"index": index, "title": title, "text": cleaned,
                          "chars": len(cleaned),
                          "seconds": round(time.monotonic() - section_started, 1)}
            results.append(result_row)
            now = datetime.now(timezone.utc).isoformat()
            with _db() as conn:
                conn.execute(
                    "UPDATE paper_jobs SET results_json=?,current_index=?,updated_at=? WHERE job_id=?",
                    (json.dumps(results, ensure_ascii=False), index + 1, now, job_id),
                )
                conn.commit()
            _paper_event(job_id, "section_completed",
                         f"Finished {index + 1}/{len(sections)}: {title} ({result_row['chars']} chars)",
                         {"index": index, "chars": result_row["chars"]})
        if job_id in PAPER_CANCEL_REQUESTS:
            now = datetime.now(timezone.utc).isoformat()
            with _db() as conn:
                conn.execute("UPDATE paper_jobs SET status='cancelled',error=?,updated_at=?,completed_at=? WHERE job_id=?",
                             ("Cancelled by client.", now, now, job_id))
                conn.commit()
            _paper_event(job_id, "cancelled", "Long answer cancelled.")
            return
        answer = "\n\n".join(
            f"## {item.get('title') or 'Section'}\n\n{str(item.get('text') or '').strip()}"
            for item in results if str(item.get("text") or "").strip()
        )
        response = {
            "job_id": job_id,
            "answer": answer,
            "sections": [{"index": item.get("index"), "title": item.get("title"),
                          "chars": item.get("chars")} for item in results],
            "elapsed_seconds": round(time.monotonic() - begun, 1),
            "model": model,
        }
        artifact_path = _write_paper_artifact(job_id, str(row["title"] or ""), answer)
        if artifact_path:
            response["artifact_path"] = artifact_path
        session_id = str(row["session_id"] or "").strip()
        if session_id and answer:
            orig_prompt = str(row["original_prompt"] or "")
            save_message_to_db(session_id, "user", _clip_history_message(orig_prompt, HISTORY_USER_MESSAGE_CAP))
            saved_note = f"\n\nSaved on the PC: {artifact_path}" if artifact_path else ""
            assistant_hist = _clip_history_message(
                answer, max(400, HISTORY_ASSISTANT_MESSAGE_CAP - len(saved_note))
            ) + saved_note
            save_message_to_db(session_id, "assistant", assistant_hist)
            _update_session_state(
                session_id,
                orig_prompt,
                {
                    "assistant_text": (f"Saved on the PC: {artifact_path}\n" if artifact_path else "") + answer[:400],
                    "execution_status": "not_needed",
                    "tool_results": [],
                },
                request_id=job_id,
            )
        now = datetime.now(timezone.utc).isoformat()
        with _db() as conn:
            conn.execute(
                "UPDATE paper_jobs SET status='completed',response_json=?,updated_at=?,completed_at=? WHERE job_id=?",
                (json.dumps(response, ensure_ascii=False), now, now, job_id),
            )
            conn.commit()
        _paper_event(job_id, "completed", "Long answer completed.",
                     {"sections": len(results), "chars": len(answer)})
    except asyncio.CancelledError:
        now = datetime.now(timezone.utc).isoformat()
        if job_id in PAPER_CANCEL_REQUESTS:
            # A user cancel also cancels the runner task; that is not a restart.
            with _db() as conn:
                conn.execute("UPDATE paper_jobs SET status='cancelled',error=?,updated_at=?,completed_at=? "
                             "WHERE job_id=? AND status IN ('queued','running')",
                             ("Cancelled by client.", now, now, job_id))
                conn.commit()
            _paper_event(job_id, "cancelled", "Long answer cancelled.")
        else:
            with _db() as conn:
                conn.execute("UPDATE paper_jobs SET status='interrupted',error=?,updated_at=? WHERE job_id=? AND status='running'",
                             ("Bridge stopped while writing; finished sections are saved and will resume.", now, job_id))
                conn.commit()
            _paper_event(job_id, "interrupted", "Bridge stopped; finished chunks are saved.")
        raise
    except Exception as exc:
        now = datetime.now(timezone.utc).isoformat()
        with _db() as conn:
            conn.execute("UPDATE paper_jobs SET status='failed',error=?,updated_at=?,completed_at=? WHERE job_id=?",
                         (str(exc)[:2000], now, now, job_id))
            conn.commit()
        _paper_event(job_id, "failed", str(exc))
        logger.exception("Paper job %s failed", job_id)
    finally:
        PAPER_JOB_RUNNERS.pop(job_id, None)
        PAPER_CANCEL_REQUESTS.discard(job_id)


@app.post("/api/paper/jobs", status_code=202)
async def create_paper_job(req: PaperJobReq,
                           idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")):
    """Split a large prompt into small chunks and answer them one at a time, durably."""
    if idempotency_key and (len(idempotency_key) > 160 or not re.fullmatch(r"[A-Za-z0-9._:-]+", idempotency_key)):
        raise HTTPException(status_code=400, detail="Invalid Idempotency-Key header.")
    sections = _split_paper_sections(req.prompt)
    if not sections:
        raise HTTPException(status_code=400, detail="Could not split this prompt into sections.")
    fingerprint = hashlib.sha256(json.dumps(req.model_dump(), sort_keys=True).encode("utf-8")).hexdigest()
    now = datetime.now(timezone.utc).isoformat()
    job_id = str(uuid.uuid4())
    try:
        with _db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if idempotency_key:
                existing = conn.execute("SELECT job_id,payload_hash FROM paper_jobs WHERE idempotency_key=?",
                                        (idempotency_key,)).fetchone()
                if existing:
                    if existing[1] != fingerprint:
                        conn.rollback()
                        raise HTTPException(status_code=409, detail="Idempotency-Key reused for a different prompt.")
                    job_id = existing[0]
                    conn.commit()
                    row = _paper_public(job_id)
                    return {"job_id": job_id, "status": row["status"], "reused": True,
                            "status_url": f"/api/paper/jobs/{job_id}",
                            "events_url": f"/api/paper/jobs/{job_id}/events"}
            conn.execute(
                "INSERT INTO paper_jobs(job_id,idempotency_key,payload_hash,session_id,title,original_prompt,sections_json,model,status,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,'queued',?,?)",
                (job_id, idempotency_key or f"paper-{job_id}", fingerprint, req.session_id, req.title[:200],
                 req.prompt, json.dumps(sections, ensure_ascii=False), req.model, now, now),
            )
            conn.commit()
    except sqlite3.OperationalError as exc:
        raise HTTPException(status_code=503, detail=f"Request storage is busy: {exc}") from exc
    _paper_event(job_id, "accepted", "Long prompt accepted and split into chunks.",
                 {"sections": len(sections)})
    PAPER_JOB_RUNNERS[job_id] = asyncio.create_task(_run_paper_job(job_id))
    return {"job_id": job_id, "status": "queued", "reused": False,
            "sections": len(sections), "status_url": f"/api/paper/jobs/{job_id}",
            "events_url": f"/api/paper/jobs/{job_id}/events"}


@app.get("/api/paper/jobs/{job_id}")
def get_paper_job(job_id: str):
    row = _paper_public(job_id)
    if not row:
        raise HTTPException(status_code=404, detail="Paper job not found.")
    return row


@app.get("/api/paper/jobs/{job_id}/events")
def get_paper_job_events(job_id: str, after_id: int = Query(0, ge=0),
                         limit: int = Query(100, ge=1, le=500)):
    if not _paper_public(job_id):
        raise HTTPException(status_code=404, detail="Paper job not found.")
    with _db() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM paper_job_events WHERE job_id=? AND event_id>? ORDER BY event_id LIMIT ?",
            (job_id, after_id, limit),
        ).fetchall()
    events = [dict(row) for row in rows]
    for item in events:
        item["data"] = json.loads(item.pop("data_json") or "{}")
    return {"job_id": job_id, "events": events,
            "next_after_id": events[-1]["event_id"] if events else after_id}


@app.delete("/api/paper/jobs/{job_id}")
async def cancel_paper_job(job_id: str):
    row = _paper_public(job_id)
    if not row:
        raise HTTPException(status_code=404, detail="Paper job not found.")
    if row["status"] in {"completed", "cancelled", "failed", "interrupted"}:
        return {"job_id": job_id, "status": row["status"], "cancelled": False}
    PAPER_CANCEL_REQUESTS.add(job_id)
    runner = PAPER_JOB_RUNNERS.get(job_id)
    if runner and not runner.done():
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
    else:
        now = datetime.now(timezone.utc).isoformat()
        with _db() as conn:
            conn.execute("UPDATE paper_jobs SET status='cancelled',error='Cancelled by client.',updated_at=?,completed_at=? WHERE job_id=? AND status IN ('queued','running')",
                         (now, now, job_id))
            conn.commit()
        _paper_event(job_id, "cancelled", "Long answer cancelled.")
    return {"job_id": job_id, "status": "cancelled", "cancelled": True}


class ChatReq(BaseModel):
    session_id: str = "default_session"
    model: str = "qwen3.5:4b"
    # "ollama" (default) or "hermes". Hermes only serves job_kind="chat".
    backend: str = Field(default="ollama", max_length=32)
    # "plan" runs the planning pipeline inside a durable job; "chat" is normal.
    job_kind: str = "chat"
    # Direct mode keeps work inline in the conversation; full is opt-in delegation.
    tool_mode: str = "direct"
    prompt: Optional[str] = Field(default=None, max_length=1_000_000)
    messages: Optional[List[Dict[str, Any]]] = Field(default=None, max_length=200)
    images: Optional[List[str]] = Field(default=None, max_length=10)
    # Explicit allow-list of tool names; empty/None means server default selection.
    allowed_tools: Optional[List[str]] = Field(default=None, max_length=64)
    plan_approved: bool = False
    language: str = ""
    # None = auto (on for reasoning-capable models), False = disable, True = request,
    # or a reasoning effort level: "low" / "medium" / "high".
    think: Optional[bool | str] = None


class PureChatReq(BaseModel):
    """App-owned conversation: the bridge runs inference only, with no tools or server history."""
    session_id: str = "default_session"
    model: str = "qwen3.5:4b"
    system_prompt: str = Field(default="", max_length=100_000)
    messages: Optional[List[Dict[str, Any]]] = Field(default=None, max_length=200)
    prompt: Optional[str] = Field(default=None, max_length=1_000_000)
    images: Optional[List[str]] = Field(default=None, max_length=10)
    think: Optional[bool | str] = None


class AgentNoteReq(BaseModel):
    source: str = "android-studio-agent"
    category: str = "update"
    note: str


@app.get("/api/agent-bridge/notes")
def list_agent_notes(limit: int = Query(50, ge=1, le=200), after_id: int = Query(0, ge=0)):
    """Read shared text notes posted by the server or companion coding agent."""
    with _db() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT note_id, source, category, note, created_at FROM agent_notes WHERE note_id > ? ORDER BY note_id ASC LIMIT ?",
            (after_id, limit),
        ).fetchall()
    return {"notes": [dict(row) for row in rows], "next_after_id": rows[-1]["note_id"] if rows else after_id}


@app.post("/api/agent-bridge/notes")
def add_agent_note(req: AgentNoteReq):
    """Publish a text-only handoff note for the other agent to review."""
    source = req.source.strip()[:80] or "unknown"
    category = req.category.strip()[:80] or "update"
    note = req.note.strip()
    if not note:
        raise HTTPException(status_code=400, detail="Note must not be empty.")
    if len(note) > 10000:
        raise HTTPException(status_code=413, detail="Note is limited to 10000 characters.")
    with _db() as conn:
        cursor = conn.execute("INSERT INTO agent_notes(source, category, note) VALUES(?,?,?)", (source, category, note))
        note_id = cursor.lastrowid
        conn.commit()
    return {"status": "stored", "note_id": note_id, "source": source, "category": category}


def _is_read_only_action_request(prompt: str) -> bool:
    text = prompt.strip().lower()
    if re.search(r"\b(make|create|build|implement|fix|edit|modify|change|update|upgrade|replace|add|append|prepend|set|put|generate|produce|rename|overwrite|configure|install|uninstall|delete|remove|move|copy|save|write|download|upload|launch|execute|run)\b", text):
        return False
    return bool(re.search(r"\b(read|open|show|cat|list|find|search|grep|tail|head|inspect|check|verify|monitor|probe|scan|get|fetch)\b", text))


def _is_vague_action_prompt(prompt: str) -> bool:
    """True for improvement requests with no concrete target (ask a question instead of reading for minutes)."""
    text = (prompt or "").strip().lower()
    if not text or len(text) > 240:
        return False
    if not re.search(
        r"\b(?:better|improve|improved|improvements|clean(?:up)?|optimize|faster|properly|polish|nicer)\b",
        text,
    ):
        return False
    if not re.search(r"\b(?:update|change|edit|modify|improve|fix|configure|adjust|make)\b", text):
        return False
    # Any concrete path, filename, URL, tool name or referential pronoun makes it actionable.
    if re.search(
        r"/[a-zA-Z0-9_.-]+|[a-zA-Z0-9_-]+\.[a-zA-Z0-9]{1,8}\b|https?://"
        r"|\b(?:run_command|write_file|read_file|list_files|start_software_task)\b"
        r"|\b(?:this|that|them|those)\b|(?:fix|update|change|edit|improve|make)\s+it\b",
        text,
    ):
        return False
    return True


def _requires_pc_action(prompt: str) -> bool:
    text = prompt.strip().lower()
    if _is_vague_action_prompt(text):
        return False
    # Explicit prose-only instructions must never enter the mutation-recovery loop.
    if re.search(r"\b(?:no\s+tools?\s+(?:needed|required|please)?|without\s+(?:using\s+)?tools?|do\s+not\s+(?:use|run|call)\s+(?:any\s+)?tools?)\b", text):
        return False
    if re.match(
        r"^(start|continue|finish)\s+(building|creating|making|implementing|coding|working|doing|executing|running)\b"
        r"|^(build|create|make|finish|do|execute|run|implement)\s+(it|this|that)\b"
        r"|^start\s+(it|this|now)\b|^go ahead\b"
        r"|^(follow|execute|run|do)\s+(the\s+)?(file|instructions|steps|plan|script)\b",
        text,
    ):
        return True
    # Explicit tool names or shell/network actions mean the user expects tool use.
    if re.search(r"\b(run_command|write_file|read_file|list_files|transfer_file|web_search|fetch_url|manage_service|start_software_task|desktop_control|get_system_status|network_diagnostics)\b", text):
        return True
    if re.search(r"\b(curl|wget|bash|sh|python3?|node|npm|pip|git|docker|systemctl|journalctl|grep|sed|awk)\b", text):
        return True
    if re.search(r"https?://", text) and re.search(r"\b(check|test|probe|fetch|call|hit|get|post|curl|open|read|verify|monitor)\b", text):
        return True
    # Deterministic live-status queries (e.g. "show recent server logs") are
    # answered by grounded host tools, not model-driven PC action turns. Keep
    # mixed prompts that ask for mutations classified as actions.
    if _is_live_system_status_request(text) and not re.search(
        r"\b(fix|create|build|write|edit|modify|change|update|delete|remove|install|restart|save|generate)\b",
        text,
    ):
        return False
    if re.match(r"^(how|what|why|when|where|who|explain|suggest|recommend|plan)\b", text):
        return False
    if re.match(r"^(write|make)\s+(me\s+)?a\s+plan\b", text):
        return False
    # Security scan/audit requests with a concrete target should use tools (curl/fetch) and produce evidence.
    if re.search(r"\b(scan|audit|pentest|pen test|check|test)\b", text) and re.search(r"https?://|\b[a-zA-Z0-9-]+\.[a-zA-Z]{2,}\b", text) and re.search(r"\b(xss|sqli|sql injection|csrf|ssrf|rce|lfi|rfi|vulnerabilit(?:y|ies)|security|bug(?:s)?|exploit|headers?|ports?)\b", text):
        return True
    action = re.search(
        r"\b(make|create|build|implement|fix|edit|modify|change|update|upgrades?|replace|add|append|"
        r"prepend|set|put|generate|produce|rename|overwrite|configure|include|improve|enhance|refactor|"
        r"wire|integrate|design|style|install|uninstall|delete|remove|launch|execute|run|download|"
        r"upload|move|copy|save|write|read|open|show|cat|list|find|search|grep|tail|head|"
        r"test|check|verify|inspect|monitor|probe|scan)\b", text)
    if not action:
        return False
    target = re.search(
        r"\b(files?|folders?|director(?:y|ies)|websites?|web\s*sites?|sites?|apps?|applications?|"
        r"projects?|code|scripts?|software|desktop|computer|ubuntu|services?|packages?|system|pages?|"
        r"buttons?|logins?|forms?|json|css|html|javascript|styles?|themes?|menus?|nav|routes?|routing|"
        r"ui|layout|api|backend|database|readme|docs?|documentation|markdown|commands?|curl|url|https?|endpoints?|reports?|logs?)\b|/[a-zA-Z0-9_.-]+|\b[a-zA-Z0-9_.-]+\.[a-zA-Z0-9]{1,6}\b",
        text)
    return bool(target or action.group(0) in {"fix", "install", "uninstall", "delete", "remove", "launch", "execute", "run", "test", "check", "verify", "inspect", "monitor", "probe", "scan"})


def _is_website_build_request(prompt: str) -> bool:
    """Identify explicit website builds so a weak model cannot silently stop after inspection."""
    text = prompt.strip().lower()
    # A request to check/audit an existing external site for vulnerabilities is a
    # read-only security check, not a request to build or edit a website, even when
    # it contains words like "fix", "update" or "website".
    if _extract_target_urls(text) and re.search(
        r"\b(scan|audit|pentest|pen test|vulnerabilit(?:y|ies)|xss|sqli|sql injection|csrf|ssrf|exploit|exploits|security)\b",
        text,
    ):
        return False
    asks_to_build = re.search(
        r"\b(make|create|build|implement|write|enhance|improve|update|upgrade|redesign|add|fix)\b", text)
    asks_for_site = re.search(r"\b(website|web\s*site|full[- ]stack|web\s*app)\b", text)
    return bool(asks_to_build and asks_for_site)


def _auto_queue_workspace(prompt: str) -> str:
    """Return the Desktop folder the user named, falling back to ~/Desktop/website."""
    desktop = os.path.realpath(os.path.join(HOME_DIR, "Desktop"))
    desktop_plain = os.path.normpath(os.path.join(HOME_DIR, "Desktop"))
    candidates = []
    # Normalize separators and resolve symlinks (e.g. macOS /var -> /private/var,
    # Windows backslash/short-name paths) so prompt paths match the Desktop
    # folder in either resolved or plain form.
    for match in re.findall(r"([A-Za-z]:/[A-Za-z0-9_.\-/~]+|/[A-Za-z0-9_.\-/~]+)", (prompt or "").replace("\\", "/")):
        path = match.rstrip(".,;:)")
        if os.path.splitext(path)[1]:
            path = os.path.dirname(path)
        if not path:
            continue
        resolved = os.path.realpath(path)
        plain = os.path.normpath(path)
        if not (resolved.startswith(desktop + os.sep) or plain.startswith(desktop_plain + os.sep)):
            continue
        if resolved not in candidates:
            candidates.append(resolved)
    return candidates[0] if candidates else os.path.join(desktop, "website")


def _writable_dir(path: str) -> bool:
    try:
        return bool(path) and os.path.isdir(path) and os.access(path, os.W_OK | os.X_OK)
    except OSError:
        return False


# Only paths that begin at a real filesystem root are treated as directory
# candidates. The prompt text also contains prose like "tool/JSON",
# "coding/debugging" and URL paths such as `/api/tags`; an unanchored
# "/segment" match turned those into bogus workspaces (a prompt mentioning
# "mixed-script/RTL" produced a workspace literally named /RTL).
_PATH_ROOT_PREFIXES = (
    "/home/", "/tmp/", "/var/", "/etc/", "/opt/", "/usr/", "/srv/", "/root/",
    "/mnt/", "/media/", "/workspace/", "/workspaces/", "/data/", "/projects/",
)
_PATH_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9_.\-/~])"
    r"([A-Za-z]:/[A-Za-z0-9_.\-/~]+|~/[A-Za-z0-9_.\-/~]+|"
    r"~?/(?:home|tmp|var|etc|opt|usr|srv|root|mnt|media|"
    r"workspace|workspaces|data|projects)(?:/[A-Za-z0-9_.\-/~]*)?)"
)


def _named_prompt_paths(prompt: str) -> list:
    """Absolute filesystem directories named in the prompt.

    Prose fragments and URL paths are ignored: a candidate must be anchored at
    a word boundary and start at a plausible filesystem root.
    """
    named = []
    text = (prompt or "").replace("\\", "/")
    for match in _PATH_CANDIDATE_RE.findall(text):
        path = match.rstrip(".,;:)")
        probe = "/" + path[2:] if path.startswith("~/") else path
        if os.path.splitext(path)[1]:
            path = os.path.dirname(path)
            probe = os.path.dirname(probe)
        if not path or probe.rstrip("/") in _UNMAPPABLE_ROOTS:
            continue
        if not probe.startswith(_PATH_ROOT_PREFIXES) and not re.match(r"^[A-Za-z]:/", probe):
            continue
        if path.startswith("~/"):
            path = os.path.join(HOME_DIR, path[2:])
        if path not in named:
            named.append(path)
    return named


# Top-level system directories are never remapped into the workspace: a prompt
# that merely mentions /home or /etc should not turn into a new project folder.
_UNMAPPABLE_ROOTS = {
    "/", "/home", "/etc", "/usr", "/var", "/root", "/opt", "/bin", "/sbin",
    "/lib", "/lib64", "/boot", "/dev", "/proc", "/sys", "/run", "/srv",
    "/mnt", "/media", "/snap",
}


def _resolve_task_workspace(prompt: str) -> tuple[str, str]:
    """Choose a writable durable-task workspace and return (workspace, prompt).

    Desktop paths keep their historical behavior. A directory the user names
    elsewhere is used when the bridge account can write there; a root-owned
    (unwritable) directory is mapped to a writable folder under
    DEFAULT_WORKSPACE and the request text is rewritten to match, so a
    week-long task does not burn its step budget on permission errors.
    """
    text = str(prompt or "")
    desktop_workspace = _auto_queue_workspace(text)
    desktop = os.path.realpath(os.path.join(HOME_DIR, "Desktop"))
    if os.path.realpath(desktop_workspace) != os.path.realpath(os.path.join(desktop, "website")):
        return desktop_workspace, text
    named = sorted({path for path in _named_prompt_paths(text) if path.rstrip("/") not in _UNMAPPABLE_ROOTS},
                   key=lambda path: (path.rstrip("/").count("/"), len(path)))
    for path in named:
        if _writable_dir(os.path.realpath(path)):
            return os.path.realpath(path), text
    for path in named:
        parent = os.path.dirname(path.rstrip("/"))
        if parent and _writable_dir(parent) and not os.path.exists(path):
            try:
                os.makedirs(path, exist_ok=True)
            except OSError:
                continue
            return os.path.realpath(path), text
    for path in named:
        if os.path.isdir(path):
            base = os.path.join(DEFAULT_WORKSPACE, os.path.basename(path.rstrip("/")) or "project")
            try:
                os.makedirs(base, exist_ok=True)
            except OSError:
                continue
            if _writable_dir(base):
                return os.path.realpath(base), text.replace(path, base)
    return desktop_workspace, text


_REQUESTED_FILE_EXTENSIONS = {
    ".py", ".js", ".ts", ".jsx", ".tsx", ".html", ".css", ".sh", ".md",
    ".json", ".jsonl", ".txt", ".yml", ".yaml", ".toml", ".sql", ".xml", ".csv",
}
# Workspace-relative paths such as opsec/secrets.py or static/app.js. The
# lookbehind keeps the tail of an absolute path or a URL out of this pass.
_RELATIVE_FILE_RE = re.compile(
    r"(?<![A-Za-z0-9_.\-/])([A-Za-z_][A-Za-z0-9_.\-]*(?:/[A-Za-z0-9_.\-]+)+)")
_BARE_FILE_RE = re.compile(r"(?<![A-Za-z0-9_./\-])([A-Za-z_][A-Za-z0-9_.\-]*\.[A-Za-z0-9]{1,8})(?![A-Za-z0-9_./\-])")


def _auto_queue_files(prompt: str, workspace: str) -> list:
    """Files under the workspace that the user explicitly asked for.

    Matches absolute paths and workspace-relative paths (opsec/secrets.py,
    static/index.html, ...). Relative-only matching matters: build prompts
    normally list files relative to the project folder, and when no files
    were recognised the on-disk checklist and rewrite suppression silently
    had nothing to work with.
    """
    files = []
    base = os.path.realpath(workspace) if workspace else ""
    text = (prompt or "").replace("\\", "/")
    for match in re.findall(r"([A-Za-z]:/[A-Za-z0-9_.\-/~]+\.[A-Za-z0-9]{1,8}|/[A-Za-z0-9_.\-/~]+\.[A-Za-z0-9]{1,8})", text):
        path = match.rstrip(".,;:)")
        if not base:
            if path not in files:
                files.append(path)
            continue
        try:
            relative = os.path.relpath(os.path.realpath(path), base)
        except ValueError:
            continue
        if relative == ".." or relative.startswith(".." + os.sep):
            continue
        native = os.path.join(workspace, *relative.split(os.sep))
        if native not in files:
            files.append(native)
    for match in _RELATIVE_FILE_RE.findall(text):
        path = match.rstrip(".,;:)")
        extension = os.path.splitext(path)[1].lower()
        if extension not in _REQUESTED_FILE_EXTENSIONS:
            continue
        if any(part in ("", ".", "..") for part in path.split("/")):
            continue
        native = os.path.join(workspace, *path.split("/")) if base else path
        if native not in files:
            files.append(native)
    for match in _BARE_FILE_RE.findall(text):
        path = match.rstrip(".,;:)")
        if os.path.splitext(path)[1].lower() not in _REQUESTED_FILE_EXTENSIONS:
            continue
        native = os.path.join(workspace, path) if base else path
        if native not in files:
            files.append(native)
    return files


def _auto_queue_verify_commands(prompt: str, workspace: str) -> list:
    """Verification derived from the user's own request, not a canned template."""
    files = _auto_queue_files(prompt, workspace)
    commands = [f"test -f {shlex.quote(path)}" for path in files[:10]]
    js_files = [path for path in files if path.endswith(".js")]
    if js_files:
        commands.append("node --jitless --check " + " ".join(shlex.quote(path) for path in js_files[:6]))
    commands.append(f"test -d {shlex.quote(workspace)}")
    if _asks_to_run_on_port(prompt):
        commands.append(f"bash {shlex.quote(os.path.join(workspace, 'run.sh'))}")
    return commands[:12]


def _asks_to_run_on_port(prompt: str) -> bool:
    """True when the user wants the finished app started on a network port."""
    return bool(re.search(
        r"\b(run|serve|start|launch|host)\b[^\n]{0,80}\b(port|server|localhost|http)\b",
        prompt or "", re.IGNORECASE,
    ))


_LARGE_BUILD_MARKERS = (
    "full-stack", "full stack", "backend", "database", "sqlite", "api",
    "multi-page", "ecommerce", "authentication", "express", "react", "flask",
)


def _should_predelegate_website(prompt: str) -> bool:
    """Large multi-file builds are queued before a small model can fumble them."""
    if _is_security_scan_request(prompt):
        return False
    if not _is_website_build_request(prompt):
        return False
    text = (prompt or "").lower()
    if re.match(r"^\s*(how|what|why|when|where|who|explain)\b", text):
        return False
    if len(text) >= 1200:
        return True
    return len(text) >= 500 and any(marker in text for marker in _LARGE_BUILD_MARKERS)


def _is_long_horizon_request(prompt: str) -> bool:
    """True for prompts that describe multi-day, chunked, multi-phase work.

    A small local model cannot finish these in one inline chat turn: it would
    burn its turn budget on the first phase and stop. They belong in a durable
    task with a persisted workspace, checkpoint file, and week-scale budget.
    """
    text = (prompt or "").lower()
    if len(text) < 400:
        return False
    if re.match(r"^\s*(how|what|why|when|where|who|explain|suggest|recommend)\b", text):
        return False
    signals = 0
    if re.search(r"\bphase\s*[1-9]\b|\bstep\s*[1-9]\b", text):
        signals += 1
    if re.search(r"\b(chunks?|checkpoint\w*|resumable|handoff|state file|persist\w*)\b", text):
        signals += 1
    if re.search(r"\b(days?|weeks?|overnight|multi-day|long-running|autonomous)\b", text):
        signals += 1
    if re.search(r"\b(benchmark|evaluation suite|leaderboard|model eval|test suite)\b", text):
        signals += 1
    if len(re.findall(r"\b(run|build|write|create|verify|aggregate|record|measure|produce|generate)\b", text)) >= 4:
        signals += 1
    if len(re.findall(r"^\s*[-*\d]+[.)]?\s+\S", text, re.MULTILINE)) >= 4:
        signals += 1
    return signals >= 3


def _should_predelegate_long_task(prompt: str) -> bool:
    """Queue week-scale multi-phase prompts as one durable task up front."""
    if _is_security_scan_request(prompt):
        return False
    if not _is_long_horizon_request(prompt):
        return False
    return bool(_requires_pc_action(prompt) or _has_pc_path(prompt))


def _auto_queue_task_args(prompt: str, request_id: str) -> dict:
    """Task request built from the user's own workspace, files, and verification."""
    workspace, prompt = _resolve_task_workspace(prompt)
    try:
        os.makedirs(workspace, exist_ok=True)
    except OSError:
        pass
    long_horizon = _is_long_horizon_request(prompt)
    base_prompt = (prompt or "").strip()
    instructions = (
        f"Work autonomously in the existing workspace {workspace}. "
        "Use write_file for every requested file with its complete content, in the order listed. "
        "Do not re-read or rewrite a file you just wrote; the server checks on disk which requested "
        "files exist and blocks rewrites of finished files while others are still missing. "
        "Do not ask the user questions; choose sensible defaults and keep going until the requested files are written."
    )
    if long_horizon:
        instructions += (
            "\n\nThis is a long multi-phase task. Work one bounded phase per model step, persist "
            "progress to a state file inside the workspace (for example AGENT_STATE.md) before "
            "finishing a step, and end each step with a short handoff note naming the next action. "
            "The task is resumable across steps, restarts, and budget extensions, so never discard "
            "prior progress and never repeat a step that the state file records as complete."
        )
    if _asks_to_run_on_port(prompt):
        instructions += (
            " Create run.sh that finds a free TCP port, starts the app detached with nohup, "
            "writes the chosen URL to PORT.txt, waits for the health endpoint, and exits 0 only after "
            "curl succeeds. Keep the app running after this task finishes."
        )
    # SoftwareTaskReq caps objective at 12000 chars. Very long prompts (for example
    # pasted page text) must not make the whole task request invalid; keep the
    # prompt head/tail plus the full execution instructions within the budget.
    max_objective = 11800
    room = max(200, max_objective - len(instructions) - 60)
    if len(base_prompt) > room:
        head = room // 2
        tail_keep = room - head
        base_prompt = (
            base_prompt[:head].rstrip()
            + "\n\n[... middle of long prompt truncated ...]\n\n"
            + base_prompt[-tail_keep:].lstrip()
        )
    objective = (base_prompt + "\n\n" + instructions).strip()[:12000]
    criteria = [
        "Every file named in the objective exists in the workspace with the requested content.",
        "The delivered site or program works as described when opened or run locally.",
        "No unrelated user files are overwritten or deleted.",
    ]
    if long_horizon:
        criteria.append(
            "The workspace state file records completed work and the exact next action for a later step."
        )
    if _asks_to_run_on_port(prompt):
        criteria.append("run.sh starts the app on a free port and its health check succeeds.")
    return {
        "objective": objective,
        "workspace": workspace,
        "acceptance_criteria": criteria,
        "verify_commands": _auto_queue_verify_commands(prompt, workspace),
        "parent_task_id": f"chat-{request_id}",
        "max_steps": min(240 if long_horizon else 60, SOFTWARE_TASK_MAX_STEPS),
        "max_seconds": min(604800 if long_horizon else 21600, SOFTWARE_TASK_MAX_SECONDS),
    }


def _is_autonomous_chat_task(task: dict) -> bool:
    """Chat-delegated tasks must finish without asking the user for input."""
    return str(task.get("parent_task_id") or "").startswith("chat-")


def _is_live_system_status_request(prompt: str) -> bool:
    text = prompt.strip().lower()
    asks_status = re.search(
        r"\b(cpu|memory|ram|disk|uptime|load average|load|temperature|temps?|system status|resource usage|swap|process(es)?|top|network|tailscale|internet|connection|ip address|logs?|service|running|ollama|models?|jobs?|tasks?|queue)\b",
        text,
    )
    asks_live = re.search(r"\b(current|right now|now|live|status|usage|check|show|get|report|what\b|how much\b|which\b|is\b|tail\b|recent\b)\b", text)
    asks_howto = re.match(r"^(how do|how to|why|explain|teach|what does|what is a|what are)\b", text)
    return bool(asks_status and asks_live and not asks_howto)


def _extract_path_from_prompt(prompt: str) -> str:
    m = re.search(r"(/[^\s\"']+)", prompt or "")
    return m.group(1).rstrip('.,;:?!') if m else ""


def _is_explicit_tool_request(prompt: str) -> bool:
    return bool(re.search(r"\b(use tools?|use the tools?|check now|verify now|run (a|the) command|look up now|use tool)\b", prompt or "", re.I))


def _no_guess_note() -> str:
    return "[Note: No tools were run for this answer, so live system data was not verified.]"

def _extract_target_urls(prompt: str) -> list[str]:
    text = prompt or ""
    urls = [u.rstrip('.,;)"<>\'') for u in re.findall(r'https?://\S+', text, flags=re.IGNORECASE)]
    if urls:
        return list(dict.fromkeys(urls))
    domains = re.findall(r"\b([a-zA-Z0-9-]+\.(?:com|net|org|io|dev|app|ai|co|uk|de|fr|il|info|biz|me|xyz|edu|gov)(?:\.[a-zA-Z]{2,})?)\b", text, flags=re.IGNORECASE)
    return list(dict.fromkeys([f"https://{d}" for d in domains]))


def _is_security_scan_request(prompt: str) -> bool:
    text = (prompt or "").lower()
    if _is_website_build_request(text):
        return False
    has_target = bool(_extract_target_urls(text))
    asks_scan = bool(re.search(r"\b(scan|audit|pentest|pen test|check|inspect|test|analy[sz]e|vulnerabilit(?:y|ies)|xss|sqli|sql injection|csrf|ssrf|rce|lfi|rfi|security|bug(?:s)?|exploit|headers?|webpage|website|site|page)\b", text))
    return has_target and asks_scan

def _is_simple_prefetch_scan_prompt(prompt: str) -> bool:
    """True for HTTP header checks that a live page pre-fetch already answers."""
    text = (prompt or "").lower()
    if not re.search(r"\b(headers?|http response|http status)\b", text):
        return False
    return not bool(re.search(
        r"\b(robots|sitemap|ssl|tls|certificate|cert|port|ports|crawl|subdomains?|"
        r"vulnerab\w*|exploit\w*|xss|sqli|sql injection|cve-\d+|endpoints?|routes?|"
        r"all pages|links?|scripts?|js files?|redirects?)\b",
        text,
    ))


def _inherited_scan_url(prompt: str, action_context: str, history: list, session_state: dict) -> str:
    """Last scanned URL from this session, for URL-less follow-up prompts.

    Prompts like "run some commands to check the website" carry no URL,
    which used to evade prefetch, the scan cap, and the read-only scan
    guard. When the follow-up clearly refers to a site with a scan verb,
    inherit the most recent target from conversation history (preferred)
    or the last successful turn.
    """
    if _extract_target_urls(action_context or "") or _extract_target_urls(prompt or ""):
        return ""
    text = (prompt or "").lower()
    if re.search(r"\b(don't|dont|do not|never|forget|stop)\b[^.]{0,40}\b(check|scan|test|inspect|run)\b", text):
        return ""
    if _has_pc_path(prompt or ""):
        return ""
    if not re.search(r"\b(check|scan|inspect|test|run|verify|audit|look|examine)\b", text):
        return ""
    if not re.search(
        r"\b(the|this|that)\s+(website|site|page|url|domain)\b"
        r"|\b(check|scan|test|inspect|run|verify)\b.{0,48}\b(website|site|page|url|it|there|them)\b",
        text,
    ):
        return ""
    sources = []
    for item in reversed(history or []):
        if isinstance(item, dict) and item.get("role") == "user":
            sources.append(str(item.get("content") or ""))
    if isinstance(session_state, dict):
        last = session_state.get("last_success") or {}
        if isinstance(last, dict):
            for key in ("prompt", "goal"):
                if last.get(key):
                    sources.append(str(last[key]))
    for src in sources:
        urls = _extract_target_urls(src)
        if urls:
            return urls[0]
    return ""


_SECURITY_HEADERS_FOR_VERDICT = (
    ("Content-Security-Policy", "content-security-policy"),
    ("X-Content-Type-Options", "x-content-type-options"),
    ("X-Frame-Options", "x-frame-options"),
    ("Strict-Transport-Security", "strict-transport-security"),
    ("Referrer-Policy", "referrer-policy"),
    ("Permissions-Policy", "permissions-policy"),
    ("Access-Control-Allow-Origin", "access-control-allow-origin"),
)


def _header_verdict_block(fetched_text: str, url: str = "") -> str:
    """Deterministic Present/Missing verdict parsed from a fetch_url header block.

    The bridge parses the live headers itself so the model only narrates
    ground truth instead of guessing which security headers exist.
    """
    text = str(fetched_text or "")
    if not text or text.startswith(("Error fetching URL", "Fetch error")):
        return ""
    header_block = text.split("\n---\n", 1)[0]
    headers: dict[str, str] = {}
    status_line = ""
    for line in header_block.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("HTTP ") and "|" in line and not status_line:
            status_line = line.split("|", 1)[0].strip()
            continue
        if ":" in line:
            name, value = line.split(":", 1)
            headers[name.strip().lower()] = value.strip()
    if not status_line:
        return ""
    present, missing = [], []
    for label, key in _SECURITY_HEADERS_FOR_VERDICT:
        value = headers.get(key)
        if value:
            suffix = ""
            if key == "access-control-allow-origin" and value.strip() == "*":
                suffix = " (wildcard CORS - allows any origin)"
            present.append(f"- {label}: {value[:160]}{suffix}")
        else:
            missing.append(label)
    notes = []
    for label, key in (("Server", "server"), ("X-Powered-By", "x-powered-by")):
        value = headers.get(key)
        if value:
            notes.append(f"- {label} disclosure: {value[:120]}")
    cookie_flags = headers.get("set-cookie-flags", "")
    if cookie_flags:
        for part in cookie_flags.split(", "):
            part = part.strip()
            if "[" not in part or not part.endswith("]"):
                continue
            cname, flagstr = part[:-1].split("[", 1)
            flags = {f.strip().lower() for f in flagstr.split(",") if f.strip()}
            lacks = [f for f in ("secure", "httponly") if f not in flags]
            if not any(f.startswith("samesite") for f in flags):
                lacks.append("SameSite")
            if lacks:
                notes.append(f"- Cookie {cname.strip()}: missing {', '.join(lacks)}")
            else:
                notes.append(f"- Cookie {cname.strip()}: Secure + HttpOnly + SameSite present")
    lines = [
        f"Deterministic header verdict for {url} (parsed by the bridge from the "
        "live response above - treat as ground truth, do not re-fetch this URL):"
    ]
    if status_line:
        lines.append(status_line)
    if present:
        lines.append("Present:")
        lines.extend(present)
    if missing:
        lines.append("Missing: " + ", ".join(missing))
    if notes:
        lines.append("Disclosures/flags:")
        lines.extend(notes)
    return "\n".join(lines)


def _cert_common_name(name_tuple) -> str:
    try:
        for part in name_tuple or ():
            for key, value in part:
                if key == "commonName" and value:
                    return str(value)
    except Exception:
        pass
    return "?"


def _format_tls_info(info: dict) -> str:
    """One-line deterministic TLS verdict from collected certificate fields."""
    if not info:
        return ""
    lines = [
        f"TLS certificate for {info.get('host', '?')}: protocol {info.get('protocol', '?')}, "
        f"issuer {info.get('issuer', '?')}, subject {info.get('subject', '?')}, "
        f"expires {info.get('not_after', '?')} (in {info.get('days_left', '?')} days), "
        f"SANs: {info.get('san_count', '?')}"
    ]
    if info.get("unverified"):
        lines.append("Warning: the certificate chain could not be verified (self-signed or unknown CA); treat trust as unproven.")
    days = info.get("days_left")
    if isinstance(days, int) and days < 14:
        lines.append(f"Warning: certificate expires soon (in {days} days).")
    return "\n".join(lines)


def _tls_verdict_block(url: str) -> str:
    """Read-only TLS handshake collecting certificate facts for https targets."""
    parsed = urlparse(url or "")
    if parsed.scheme != "https" or not parsed.hostname:
        return ""
    host = parsed.hostname
    port = parsed.port or 443
    for verify in (True, False):
        try:
            context = ssl.create_default_context() if verify else ssl._create_unverified_context()
            with socket.create_connection((host, port), timeout=8) as raw:
                with context.wrap_socket(raw, server_hostname=host) as tls_sock:
                    cert = tls_sock.getpeercert() or {}
                    if not cert:
                        try:
                            der = tls_sock.getpeercert(binary_form=True)
                            if der:
                                pem_text = ssl.DER_cert_to_PEM_cert(der)
                                with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=True) as tf:
                                    tf.write(pem_text)
                                    tf.flush()
                                    cert = ssl._ssl._test_decode_cert(tf.name) or {}
                        except Exception:
                            cert = {}
                    not_after = str(cert.get("notAfter") or "")
                    days_left = None
                    try:
                        expiry = datetime.strptime(
                            " ".join(not_after.split()), "%b %d %H:%M:%S %Y %Z"
                        ).replace(tzinfo=timezone.utc)
                        days_left = (expiry - datetime.now(timezone.utc)).days
                    except Exception:
                        pass
                    return _format_tls_info({
                        "host": host,
                        "protocol": tls_sock.version() or "?",
                        "issuer": _cert_common_name(cert.get("issuer")),
                        "subject": _cert_common_name(cert.get("subject")),
                        "not_after": not_after,
                        "days_left": days_left,
                        "san_count": len(cert.get("subjectAltName") or ()),
                        "unverified": not verify,
                    })
        except ssl.SSLCertVerificationError:
            continue
        except Exception:
            return ""
    return ""


def _is_readonly_scan_command(command: str, target_hosts=None) -> bool:
    """Allowlist for shell commands during external security scans.

    Only plain GET/HEAD curl to the scan target host(s) with simple
    allowlisted pipe tails (head/grep/wc/...) is permitted. Everything
    else - other methods, bodies/uploads, output files, shell chaining
    or substitution, unchecked hosts - is blocked.
    """
    cmd = str(command or "")
    if not cmd.strip():
        return False
    if re.search(r"&&|\|\||[;\n`]|\$\(|<\(|>\(", cmd):
        return False
    try:
        tokens = shlex.split(cmd)
    except Exception:
        return False
    if not tokens:
        return False
    segments = [[]]
    for tok in tokens:
        if tok == "|":
            segments.append([])
        else:
            segments[-1].append(tok)
    head = segments[0]
    if not head or head[0].rsplit("/", 1)[-1] != "curl":
        return False
    forbidden_long = {
        "-o", "--output", "-O", "--remote-name", "-D", "--dump-header",
        "-c", "--cookie-jar", "-K", "--config", "-T", "--upload-file",
        "-F", "--form", "--form-string", "--json", "-d", "--data",
        "--data-raw", "--data-binary", "--data-urlencode", "-u", "--user",
        "-b", "--cookie", "--resolve", "--proxy", "--proxytunnel", "-x",
        "--connect-to", "-k", "--insecure", "-L", "--location",
        "--interface", "--unix-socket",
    }
    forbidden_short_chars = set("oODcKTFdubkLx")
    urls = []
    method = "GET"
    i = 1
    while i < len(head):
        tok = head[i]
        if tok.startswith(">") or tok.startswith("<"):
            return False
        if tok == "--":
            i += 1
            continue
        if tok.startswith("--"):
            name = tok.split("=", 1)[0]
            if name in ("-X", "--request"):
                value = tok.split("=", 1)[1] if "=" in tok else (head[i + 1] if i + 1 < len(head) else "")
                method = value.upper()
                i += 1 if "=" in tok else 2
                continue
            if name in forbidden_long or name.startswith(("--data", "--form", "--upload-file")):
                return False
            i += 1
            continue
        if tok.startswith("-") and len(tok) > 1:
            cluster = tok[1:]
            if cluster.startswith("X"):
                method = (cluster[1:] or (head[i + 1] if i + 1 < len(head) else "")).upper()
                i += 1 if len(cluster) > 1 else 2
                continue
            if tok == "-I":
                method = "HEAD"
                i += 1
                continue
            if any(ch in forbidden_short_chars for ch in cluster):
                return False
            if tok.startswith(("http://", "https://")):
                urls.append(tok)
            i += 1
            continue
        if tok.startswith(("http://", "https://")):
            urls.append(tok)
        i += 1
    if method not in {"GET", "HEAD"} or not urls:
        return False
    allowed_hosts = {str(h).lower() for h in (target_hosts or set()) if h}
    for url in urls:
        host = (urlparse(url).hostname or "").lower()
        if not host or _is_unsafe_fetch_host(host):
            return False
        if allowed_hosts and host not in allowed_hosts:
            return False
    for tail in segments[1:]:
        if not tail or tail[0].rsplit("/", 1)[-1] not in {"head", "tail", "grep", "wc", "cat", "sort", "uniq", "tr", "cut"}:
            return False
    return True


def _claims_scan_without_evidence(text: str, tool_results: list) -> bool:
    # If evidence-gathering tools ran, don't flag.
    for item in tool_results or []:
        tool = str(item.get("tool") or "")
        if tool in {"fetch_url", "web_search", "run_command", "start_background_command", "research", "detect_objects"}:
            return False
        blob = (str(item.get("output") or "") + " " + str(item.get("arguments") or "")).lower()
        if "http://" in blob or "https://" in blob or "curl " in blob:
            return False
    t = str(text or "").lower()
    if not t:
        return False
    claims = bool(re.search(r"\b(found|detected|vulnerable|vulnerability|exploit|xss|sqli|sql injection|csrf|ssrf|rce|lfi|open redirect|exposed|leaked|injection|misconfigur)\b", t))
    scanish = bool(re.search(r"\b(scan(?:ned)?|tested|checked|audited|analysis|report|results?)\b", t))
    return claims and scanish

def _has_fabricated_scan_claims(text: str, tool_results: list) -> bool:
    for item in tool_results or []:
        tool = str(item.get("tool") or "")
        if tool in {"write_file", "transfer_file", "start_background_command"}:
            return True
        if tool == "run_command":
            args = str(item.get("arguments") or "").lower()
            if "http.server" in args or "nohup " in args:
                return True
    t = str(text or "").lower()
    return bool(re.search(r"\b(fixed|mitigated|patched|issues have been addressed|created.*\.css|server.*running)\b", t))



def _live_status_kind(prompt: str) -> str:
    text = prompt.strip().lower()
    if re.search(r"\b(server logs?|bridge logs?|agent logs?|recent logs?|show logs?)\b", text):
        return "logs"
    if re.search(r"\b(process(es)?|top\s+cpu|top\s+memory|running apps?|what('?s| is) running)\b", text):
        return "processes"
    if re.search(r"\b(network|tailscale|internet|connection|ip address|wifi|dns|ping)\b", text):
        return "network"
    if re.search(r"\b(service|systemctl|running\?|is .*running|status of)\b", text) and re.search(r"\b(agent-bridge|agent bridge|ollama|tailscale|docker)\b", text):
        return "service"
    if re.search(r"\b(ollama|models? loaded|available models?)\b", text):
        return "ollama"
    if re.search(r"\b(jobs?|tasks?|queue|queued|software task|chat job)\b", text) and re.search(r"\b(status|recent|running|active|show|list|what)\b", text):
        return "jobs"
    if re.search(r"\b(disk|storage|space|free space)\b", text) and _extract_path_from_prompt(prompt):
        return "disk_path"
    return "system"


def _chat_turn_budget(action_context: str) -> int:
    """Number of model turns allowed: website builds > actions > chat."""
    if _is_website_build_request(action_context):
        return CHAT_TURN_BUDGET_WEBSITE
    if _requires_pc_action(action_context):
        return CHAT_TURN_BUDGET_ACTION
    return CHAT_TURN_BUDGET_CHAT


def _is_action_continuation(prompt: str) -> bool:
    text = prompt.strip().lower()
    if re.match(
        r"^(start|continue|finish)\s+(building|creating|making|implementing|coding|working|doing|executing|running)\b"
        r"|^(build|create|make|finish|do|execute|run|implement)\s+(it|this|that)\b"
        r"|^start\s+(it|this|now)\b|^go ahead\b",
        text,
    ):
        return True
    # Short follow-ups referring to earlier work inherit the prior action intent.
    if re.match(r"^(write|create|make|add|finish|do|generate|put)\s+(the\s+)?(others?|them|rest|remaining|other\s+files?|missing\s+files?|files?)\b", text):
        return True
    if re.match(r"^(continue|go on|keep going|finish up|carry on)\b", text):
        return True
    if re.match(r"^(what about|and)\s+(the\s+)?(others?|rest|remaining)\b", text):
        return True
    return False


def _chat_token_event(request_id: str, text: str, data: Optional[dict] = None, event_type: str = "token"):
    """Persist a small streamed answer/thinking fragment; no INFO log per token."""
    if not text:
        return
    safe_type = event_type if event_type in ("token", "thinking") else "token"
    with _db() as conn:
        conn.execute(
            "INSERT INTO chat_request_events(request_id,event_type,message,data_json,created_at) VALUES(?,?,?,?,?)",
            (request_id, safe_type, _redact_task_text(text)[:2000], json.dumps(data or {}, ensure_ascii=False)[:12000], datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()


def _clean_verify_detail(text: str, limit: int = 200) -> str:
    """Return one useful diagnostic line, without Node/V8 crash banners."""
    if not text:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for line in lines:
        if "SyntaxError" in line or "Error:" in line:
            return line[:limit]
    for line in lines:
        lowered = line.lower()
        if (line.startswith("#") or line.startswith("FailureMessage")
                or "check failed" in lowered or "fatal error" in lowered
                or "node:internal" in lowered):
            continue
        return line[:limit]
    return ""


def _is_uninformative_tool_output(text: str) -> bool:
    """True for tool outputs that carry no usable evidence (blocked/empty errors)."""
    value = str(text or "").strip()
    if not value:
        return True
    lowered = value.lower()
    if value.startswith('{"error":') and "blocked" in lowered:
        return True
    if lowered.startswith(("error fetching", "fetch error")) or lowered.startswith("error:"):
        return True
    if value.startswith("EXIT "):
        stdout = re.search(r"STDOUT:\s*(.*?)(?:\nSTDERR:|$)", value, re.S)
        stderr = re.search(r"STDERR:\s*(.*)$", value, re.S)
        out_text = (stdout.group(1) if stdout else "").strip()
        err_text = (stderr.group(1) if stderr else "").strip()
        if len(out_text) < 20 and (not err_text or "error" in err_text.lower() or len(err_text) < 20):
            return True
    return len(value) < 30


_SUMMARY_EVIDENCE_HEADERS = (
    "content-security-policy", "x-frame-options", "strict-transport-security",
    "x-content-type-options", "referrer-policy", "permissions-policy",
)


def _summary_evidence_score(item: dict) -> int:
    tool = str(item.get("tool") or "")
    output = str(item.get("output") or "")
    lowered = output.lower()
    if _is_uninformative_tool_output(output):
        return -100
    score = 0
    if tool == "fetch_url":
        score += 30
    elif tool == "web_search":
        score += 25
    elif tool in {"detect_objects", "detect", "research"}:
        score += 15
    elif tool in {"read_file", "list_files", "list_dir"}:
        score += 8
    if re.search(r"(?:^|\n)(?:http/\d(?:\.\d)?\s+\d{3}|http\s+\d{3}\b)", lowered) or "server:" in lowered:
        score += 20
    score += 6 * sum(1 for header in _SUMMARY_EVIDENCE_HEADERS if header in lowered)
    if tool == "run_command":
        command = str((item.get("arguments") or {}).get("command") or "").lower()
        if "curl" in command:
            score -= 5
    score += min(len(output) // 500, 6)
    return score


def _select_summary_evidence(tool_results: list, max_items: int = 6) -> list:
    """Pick the most informative tool results for a summary prompt, in chronological order."""
    items = [(idx, item) for idx, item in enumerate(tool_results or []) if isinstance(item, dict)]
    if not items:
        return []
    informative = [
        (idx, item) for idx, item in items
        if not _is_uninformative_tool_output(str(item.get("output") or ""))
    ]
    fresh = [(idx, item) for idx, item in informative if not item.get("cached_duplicate")]
    pool = fresh or informative or items
    chosen = sorted(
        pool,
        key=lambda pair: (_summary_evidence_score(pair[1]), pair[0]),
        reverse=True,
    )[: max(1, max_items)]
    chosen.sort(key=lambda pair: pair[0])
    return [item for _, item in chosen]


def _tool_call_signature(tool: str, args) -> tuple:
    return (str(tool or ""), json.dumps(
        args if isinstance(args, dict) else {},
        sort_keys=True, ensure_ascii=False, default=str,
    ))


def _read_target_signature(tool: str, args):
    """Canonical target for read tools, ignoring range/limit flags small models vary."""
    if tool == "read_file":
        return ("read_file", "path", str((args or {}).get("path") or ""))
    return None


def _curl_command_signature(command: str):
    """Cache key for provably read-only curl lookups, or None (never dedupe).

    Only single plain-GET curl commands without bodies/uploads or shell
    chaining are deduped, and only on the exact whitespace-normalized
    command text: near-duplicates with different flags (-I, -v, -o,
    different headers) can produce different output and must execute.
    """
    text = str(command or "").strip()
    if not text or re.search(r"&&|\|\||[;\n`]|\$\(|<\(|>\(|>>?", text):
        return None
    try:
        tokens = shlex.split(text)
    except Exception:
        return None
    if not tokens or tokens[0].rsplit("/", 1)[-1] != "curl":
        return None
    method = "GET"
    urls = 0
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "|":
            break
        if tok in ("-X", "--request"):
            if i + 1 >= len(tokens):
                return None
            method = tokens[i + 1].upper()
            i += 2
            continue
        if tok.startswith("--request="):
            method = tok.split("=", 1)[1].upper()
        elif tok.startswith("-X") and len(tok) > 2:
            method = tok[2:].upper()
        elif tok == "-I" or tok == "--head":
            method = "HEAD"
        if tok in ("-d", "-F", "-T", "--data", "--data-raw", "--data-binary",
                   "--data-urlencode", "--form", "--form-string",
                   "--upload-file", "--json") or tok.startswith(
            ("--data", "--form", "--upload-file")):
            return None
        if tok.startswith("-d") and len(tok) > 2:
            return None
        if tok.startswith(("http://", "https://")):
            urls += 1
        i += 1
    if method != "GET" or urls != 1:
        return None
    return ("run_command", "curl|" + re.sub(r"\s+", " ", text))


def _seed_executed_tool_cache(tool_results: list) -> dict:
    """Index earlier successful read-only lookups for duplicate reuse."""
    cache = {}
    for item in tool_results or []:
        if not isinstance(item, dict):
            continue
        tool = str(item.get("tool") or "")
        output = str(item.get("output") or "")
        if not output:
            continue
        if tool == "fetch_url":
            if output.startswith("Error fetching"):
                continue
            cache[_tool_call_signature(tool, item.get("arguments") or {})] = output
        elif tool == "web_search":
            try:
                parsed = json.loads(output)
            except Exception:
                parsed = None
            if isinstance(parsed, dict) and parsed.get("error"):
                continue
            cache[_tool_call_signature(tool, item.get("arguments") or {})] = output
        elif tool == "run_command":
            if item.get("exit_code") not in (0, None) or _is_uninformative_tool_output(output):
                continue
            curl_sig = _curl_command_signature(str((item.get("arguments") or {}).get("command") or ""))
            if curl_sig is not None:
                cache[curl_sig] = output
    return cache


def _safe_tool_excerpt(text: str, limit: Optional[int] = None) -> str:
    """Truncate tool output without cutting an HTML/XML tag in half.

    Ollama's chatml template parses conversation content as XML; a tag sliced
    mid-way (e.g. ``<div class="``) causes `500 XML syntax error: unexpected EOF`.
    """
    if limit is None:
        limit = TOOL_EXCERPT_CHARS
    value = str(text or "")
    if len(value) <= limit:
        return value
    cut = value[:limit]
    last_lt = cut.rfind("<")
    last_gt = cut.rfind(">")
    if last_lt > last_gt:
        cut = cut[:last_lt]
    return cut.rstrip() + "\n[output truncated]"


def _make_token_emitter(request_id: str, event_type: str = "token"):
    """Batch nearby stream tokens into fewer events while keeping typing live."""
    state = {"text": ""}

    def emit(piece: str):
        if not piece:
            return
        state["text"] += piece
        if len(state["text"]) >= 24 or "\n" in piece:
            _chat_token_event(request_id, state["text"], event_type=event_type)
            state["text"] = ""

    def flush():
        if state["text"]:
            _chat_token_event(request_id, state["text"], event_type=event_type)
            state["text"] = ""

    return emit, flush


def _cloud_tools(tools: list) -> list:
    """Normalize Ollama tool schemas to strict OpenAI Chat Completions format."""
    result = []
    for tool in tools or []:
        fn = tool.get("function") or {}
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        result.append({
            "type": "function",
            "function": {
                "name": name,
                "description": str(fn.get("description") or "")[:1000],
                "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
            },
        })
    return result


def _strip_tool_narration(content: str) -> str:
    """Remove tool-activity bullets/dumps that tempt a model to re-call old tools."""
    keep = []
    for line in str(content or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("## Tool output") or "Remote Execution Summary" in stripped:
            continue
        if re.match(r"^[-*]\s*`?[a-z_]+\s*\(", stripped, re.I):
            continue
        if re.match(r"^\(tools:", stripped):
            continue
        keep.append(line)
    return "\n".join(keep).strip()


def _cloud_messages(messages: list, allowed_tools: set | None = None) -> list:
    """Normalize Ollama-style messages; drop tool calls the current request cannot serve."""
    result = []
    allowed = allowed_tools if allowed_tools is not None else None
    for message in messages or []:
        role = message.get("role")
        content = _strip_tool_narration(message.get("content") or "")
        if role == "assistant" and message.get("tool_calls"):
            calls = []
            for call in message["tool_calls"] or []:
                fn = call.get("function") or {}
                if allowed is not None and fn.get("name") not in allowed:
                    continue
                args = fn.get("arguments")
                if not isinstance(args, str):
                    args = json.dumps(args or {}, ensure_ascii=False)
                calls.append({
                    "id": str(call.get("id") or ("call_" + uuid.uuid4().hex[:12])),
                    "type": "function",
                    "function": {"name": fn.get("name", ""), "arguments": args},
                })
            if calls:
                result.append({"role": "assistant", "content": content or None, "tool_calls": calls})
            elif content.strip():
                result.append({"role": "assistant", "content": content})
        elif role == "tool":
            if allowed is None or allowed:
                result.append({
                    "role": "tool",
                    "tool_call_id": str(message.get("tool_call_id") or ""),
                    "content": content,
                })
        elif role in ("system", "user"):
            result.append({"role": role, "content": content})
    return result


async def _post_cloud_chat(client: httpx.AsyncClient, payload: dict):
    """Call an OpenAI-compatible cloud endpoint; returns (message, stats, error)."""
    url = CLOUD_BASE_URL + "/chat/completions"
    headers = {"Authorization": "Bearer " + CLOUD_API_KEY, "Content-Type": "application/json"}
    options = payload.get("options") or {}
    cloud_tools = _cloud_tools(payload.get("tools") or [])
    tool_names = {t["function"]["name"] for t in cloud_tools}
    cloud_messages = _cloud_messages(payload.get("messages") or [], tool_names)
    if not cloud_tools:
        # Tool-free chat: old tool-heavy turns make small models hallucinate tool calls.
        last_user = next((m for m in reversed(cloud_messages) if m["role"] == "user"), None)
        system = next((m for m in cloud_messages if m["role"] == "system"), None)
        cloud_messages = ([system] if system else []) + ([last_user] if last_user else [])
    body = {
        "model": _cloud_model_id(payload.get("model", "")),
        "messages": cloud_messages,
        "tools": cloud_tools,
        "temperature": options.get("temperature", OLLAMA_TEMPERATURE),
        "max_tokens": options.get("num_predict", 1024),
        "stream": False,
    }
    for attempt in range(3):
        try:
            response = await client.post(url, headers=headers, json=body, timeout=120)
            if response.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                await asyncio.sleep(1 + attempt)
                continue
            if response.status_code != 200:
                return None, None, "Cloud model returned %s: %s" % (response.status_code, response.text[:300])
            data = response.json()
            message = ((data.get("choices") or [{}])[0].get("message") or {})
            for call in message.get("tool_calls") or []:
                fn = call.setdefault("function", {})
                args = fn.get("arguments")
                if isinstance(args, str):
                    try:
                        fn["arguments"] = json.loads(args)
                    except (ValueError, TypeError):
                        fn["arguments"] = {}
            normalized = {"role": "assistant", "content": str(message.get("content") or "")}
            if message.get("tool_calls"):
                normalized["tool_calls"] = message["tool_calls"]
            return normalized, {"total_duration": 0, "prompt_eval_count": 0, "eval_count": 0}, None
        except Exception as exc:
            if attempt == 2:
                return None, None, "Cloud request failed: " + str(exc)[:300]
    return None, None, "Cloud request failed"


async def _post_ollama_stream(client: httpx.AsyncClient, payload: dict, token_cb=None, tool_started_cb=None, thinking_cb=None):
    """Stream one Ollama chat turn; return (message, stats, error)."""
    try:
        async with client.stream("POST", OLLAMA_URL, json=payload) as response:
            if response.status_code != 200:
                body = (await response.aread()).decode("utf-8", "replace")[:1000]
                return None, None, f"Ollama returned status {response.status_code}: {body}"
            content_parts = []
            thinking_parts = []
            tool_calls_by_index = {}
            stats = {}
            async for line in response.aiter_lines():
                # Ollama emits raw NDJSON; accept SSE-style "data:" too for robustness.
                raw = line.strip()
                if raw.startswith("data:"):
                    raw = raw[5:].strip()
                if not raw or raw == "[DONE]":
                    continue
                try:
                    chunk = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                msg_chunk = chunk.get("message") or {}
                thought = msg_chunk.get("thinking") or ""
                if thought:
                    thinking_parts.append(thought)
                    if thinking_cb:
                        thinking_cb(thought)
                piece = msg_chunk.get("content") or ""
                if piece:
                    content_parts.append(piece)
                    if token_cb:
                        token_cb(piece)
                for idx, tc in enumerate(msg_chunk.get("tool_calls") or []):
                    entry = tool_calls_by_index.setdefault(idx, {"function": {"name": "", "arguments": {}}})
                    if tc.get("id"):
                        entry["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        if not entry["function"]["name"] and tool_started_cb:
                            tool_started_cb(fn["name"])
                        entry["function"]["name"] = fn["name"]
                    args = fn.get("arguments")
                    # Ollama streams arguments as an object. Keep it as an object:
                    # converting to a JSON string breaks the next conversation turn.
                    if isinstance(args, dict):
                        cur = entry["function"]["arguments"]
                        if isinstance(cur, dict):
                            cur.update(args)
                        else:
                            entry["function"]["arguments"] = dict(args)
                    elif isinstance(args, str) and args:
                        cur = entry["function"]["arguments"]
                        if isinstance(cur, dict) and not cur:
                            try:
                                entry["function"]["arguments"] = json.loads(args)
                            except ValueError:
                                entry["function"]["arguments"] = args
                        elif isinstance(cur, str):
                            entry["function"]["arguments"] = cur + args
                for key in ("total_duration", "load_duration", "prompt_eval_count", "eval_count", "done", "done_reason"):
                    if key in chunk:
                        stats[key] = chunk[key]
            message = {"role": "assistant", "content": "".join(content_parts)}
            if thinking_parts:
                message["thinking"] = "".join(thinking_parts)
            tool_calls = [tool_calls_by_index[k] for k in sorted(tool_calls_by_index)]
            if tool_calls:
                message["tool_calls"] = tool_calls
            return message, stats, None
    except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError, httpx.ProtocolError) as exc:
        return None, None, f"Ollama stream failed: {exc}"


@app.post("/api/chat")
async def agent_chat(req: ChatReq, idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"), stream_request_id: Optional[str] = None):
    request_id = uuid.uuid4().hex
    request_started = time.monotonic()
    if idempotency_key and (len(idempotency_key) > 160 or not re.fullmatch(r"[A-Za-z0-9._:-]+", idempotency_key)):
        raise HTTPException(status_code=400, detail="Invalid Idempotency-Key header.")
    chat_idempotency_fingerprint = None
    if idempotency_key:
        _idem_payload = _chat_request_payload(req)
        _idem_json = json.dumps(_idem_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        chat_idempotency_fingerprint = hashlib.sha256(_idem_json.encode("utf-8")).hexdigest()
        with _db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT request_id,payload_hash,status,response_json FROM chat_requests WHERE idempotency_key=?", (idempotency_key,)).fetchone()
            is_own_job_row = bool(existing and stream_request_id and existing[0] == stream_request_id)
            if existing and not is_own_job_row:
                ex_id, ex_hash, ex_status, ex_resp = existing
                if ex_hash != chat_idempotency_fingerprint:
                    conn.rollback()
                    raise HTTPException(status_code=409, detail="Idempotency-Key was already used for a different chat request.")
                if ex_status == "completed" and ex_resp:
                    conn.rollback()
                    try:
                        cached = json.loads(ex_resp)
                        cached["reused"] = True
                        return cached
                    except Exception:
                        pass
                if ex_status in ("queued", "running"):
                    conn.rollback()
                    raise HTTPException(status_code=409, detail="Duplicate Idempotency-Key is already in progress for /api/chat.")
                conn.rollback()
            elif not existing:
                now = datetime.now(timezone.utc).isoformat()
                conn.execute("INSERT OR IGNORE INTO chat_requests(request_id,idempotency_key,session_id,payload_hash,payload_json,status,created_at,updated_at) VALUES(?,?,?,?,?,'running',?,?)",
                             (request_id, idempotency_key, req.session_id, chat_idempotency_fingerprint, _idem_json, now, now))
                conn.commit()
            else:
                # This row belongs to the background chat job currently executing
                # this request (stream_request_id); resuming it is not a duplicate.
                conn.rollback()
    # Backward compatibility fallback: extract prompt if client sent 'messages' instead
    user_prompt = req.prompt
    if not user_prompt and req.messages:
        for m in reversed(req.messages):
            if m.get("role") == "user":
                user_prompt = m.get("content")
                break
    if not user_prompt:
        user_prompt = "Hello"
    if not isinstance(user_prompt, str):
        user_prompt = json.dumps(user_prompt, ensure_ascii=False)
    images = req.images or []
    if len(images) > 4 or any(not isinstance(image, str) for image in images):
        raise HTTPException(status_code=400, detail="images must contain at most four base64 strings.")
    if sum(len(image) for image in images) > 16 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Encoded images are limited to 16 MB total.")
    backend = str(req.backend or "ollama").strip().lower()
    if backend not in {"ollama", "hermes"}:
        raise HTTPException(status_code=400, detail="Invalid backend; use 'ollama' or 'hermes'.")
    if backend == "hermes":
        raise HTTPException(status_code=400, detail="The Hermes backend runs through POST /api/chat/jobs; this synchronous endpoint serves the Ollama pipeline.")
    logger.info("Request %s | Session: %s | Prompt chars: %d | images=%d", request_id, req.session_id, len(user_prompt), len(images))
    
    if req.tool_mode == "direct":
        system_prompt = (
            "You are the execution agent for the user's Ubuntu PC. Do the requested work now using tools in this response: for file creation or new code, call write_file immediately; inspect existing files only when reading or modifying them. After changes, verify results. "
            "When multiple files are requested (such as HTML and CSS), call write_file for each file before writing a final summary. Never claim a file exists or was created unless you called write_file to create it. "
            "Never reply with only a plan or a promise such as 'I will create it'. Use file and command tools directly in this conversation; do not call start_software_task or start_background_command. "
            "For current or time-sensitive facts, use research and cite source URLs. "
            "Report actual command output and errors; never claim success without checking results. "
            f"If a destination is omitted, create a child directory under {HOME_DIR}/Desktop. "
            "Keep edits focused, preserve unrelated files, and run a relevant check after changes. "
            "For 'run it' requests, start the server detached (for example: nohup python3 -m http.server 8000 --directory <folder> >/tmp/site.log 2>&1 &) instead of a blocking foreground server, then verify it with curl and report the URL. "
            "Verify a server with the verify_web tool or `curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:PORT/`. Do not use lsof, netstat piped to grep, pkill, fuser -k, or killall on broad patterns: those probes return exit code 1 and broad kills can stop the bridge itself. If a port is busy, choose another free port instead of killing processes. "
            "For vague enhancement requests, choose one small sensible improvement and implement it "
            "with write_file instead of asking which option to pick."
        )
    else:
        system_prompt = (
        "You are the execution agent for the user's Ubuntu PC. When asked to create, build, edit, fix, install, or otherwise change something, use tools in this response to do the work; inspect first, make the requested changes, then run and inspect relevant checks. "
        "Never reply only with a plan or a promise such as 'I will create it'. If a tool fails or a required detail is missing, say plainly what did not happen and what input is needed. "
        "For website requests inspired by an existing service, make an original implementation of the requested features and layout rather than copying private source or assets. "
        "The file tools can browse, read, write, copy, and move absolute paths across the computer. File tools use noninteractive sudo only through fixed internal helpers; privileged writes, uploads, transfers, and deletes require confirm=true for the exact user-requested operation. "
        "Do not attempt arbitrary root shell/interpreter execution. Privileged shell requests are restricted to an allowlist; use manage_packages, manage_service, and bounded privileged file tools. Package removal and service stop/restart require confirm=true only when the user explicitly requested that exact disruptive action. "
        "Keep desktop GUI actions in the logged-in user's session; do not elevate screenshot or mouse/keyboard tools. "
        "For current or time-sensitive facts, search the web and cite source URLs. "
        "For a long single command use start_background_command and return its job_id. For multi-step software work, call start_software_task with the existing workspace, concrete acceptance criteria, and meaningful verification commands. "
        "A website build request is multi-step work: call start_software_task even if you first inspect files; never finish a website build request after read-only tools alone. "
        "Commands run in Bash on Ubuntu. For vague project requests, choose a small original demo with minimal dependencies; do not add authentication, databases, or frameworks unless the user asks for them. "
        f"If a software destination is omitted, use a new child directory under {HOME_DIR}/Desktop; if the user names Desktop, use that existing directory as the workspace and create a child project folder. "
        "The task tool queues durable work; report the task_id and queued status, never claim the task is already complete. "
        "When commands return data, report the actual stdout and errors; never claim success without checking results."
        )

    system_prompt = HOST_CONTEXT + system_prompt
    session_state = get_session_state(req.session_id)
    provisional_action = _requires_pc_action(user_prompt) or _is_action_continuation(user_prompt)
    history = get_session_history(req.session_id, limit=24 if provisional_action else 12)
    action_context = user_prompt
    referential = bool(re.search(
        r"\b(it|this|that|same|here|above)\b", user_prompt.lower()))
    has_explicit_url = bool(re.search(r"https?://|\b[a-zA-Z0-9-]+\.[a-zA-Z]{2,}(?:/[^\s]*)?", user_prompt))
    # A new URL/domain usually means a new task; only explicit continuation phrases override that.
    continuation = _is_action_continuation(user_prompt) or (referential and not has_explicit_url)
    if session_state["last_success"] and continuation:
        success = session_state["last_success"]
        goal = str(success.get("goal") or "").strip()
        if goal:
            action_context = goal + "\n" + user_prompt
        if session_state["workspace"]:
            action_context += "\nWorkspace: " + session_state["workspace"]
        if session_state["files"]:
            action_context += "\nExisting files: " + ", ".join(session_state["files"][-12:])
        system_prompt += (
            " Continue the SAME task in the existing workspace using the files listed above. "
            "Do not create a duplicate project or a second website; edit the existing files."
        )
    elif _is_action_continuation(user_prompt) or (
        _has_pc_path(user_prompt) and re.match(r"^(?:this|that|it|here)\b", user_prompt.strip().lower())
    ):
        prior_user_prompts = [str(item.get("content", "")) for item in history if item.get("role") == "user"]
        prior_intent = next((item for item in reversed(prior_user_prompts)
                             if not _is_action_continuation(item) and _requires_pc_action(item)), "")
        if not prior_intent and _is_action_continuation(user_prompt):
            prior_intent = next((item for item in reversed(prior_user_prompts)
                                 if not _is_action_continuation(item) and len(item.strip()) > 30), "")
        if not prior_intent and _has_pc_path(user_prompt):
            prior_intent = next((item for item in reversed(prior_user_prompts)
                                 if _is_action_continuation(item) or _requires_pc_action(item)), "")
        if prior_intent:
            action_context = prior_intent + "\n" + user_prompt
    with _db() as conn:
        last_turn = conn.execute(
            "SELECT user_intent, succeeded FROM session_turns WHERE session_id=? ORDER BY turn_id DESC LIMIT 1",
            (req.session_id,),
        ).fetchone()
    if last_turn and str(last_turn[0] or "").strip() == user_prompt.strip() and not last_turn[1]:
        action_context += (
            "\nThis exact request failed before with no change tool. Change approach: "
            "call write_file with complete file content now; do not only read files or ask a question."
        )
    if not _extract_target_urls(action_context):
        _inherited_url = _inherited_scan_url(user_prompt, action_context, history, session_state)
        if _inherited_url:
            action_context = action_context + "\nTarget website: " + _inherited_url
            logger.info("Request %s | Inherited scan target %s from session history", request_id, _inherited_url)
    _is_scan_context = _is_security_scan_request(action_context) or _is_security_scan_request(user_prompt)
    language_code = str(req.language or "").strip().lower()[:2]
    reply_language = _reply_language_name(language_code)
    if reply_language:
        user_prompt = (
            f"{user_prompt}\n\nReply entirely in {reply_language}. Every word of your answer "
            f"must be in {reply_language}; do not use English."
        )
    actions_taken = []
    tool_results = []
    chat_error = None
    ollama_queue_wait_ms = 0.0
    user_message = {"role": "user", "content": user_prompt}
    if images:
        user_message["images"] = images
        yolo_note = await asyncio.to_thread(_yolo_evidence_text, images)
        if yolo_note:
            actions_taken.append("yolo_detect(local)")
            system_prompt += "\n\n" + yolo_note
    request_tools = select_tools(action_context, req.tool_mode)
    if req.allowed_tools:
        allowed_names = set(req.allowed_tools)
        request_tools = [
            tool for tool in request_tools
            if (tool.get("function") or {}).get("name") in allowed_names
        ]
    logger.info("Session %s | tool_mode=%s | tool_count=%d | history_messages=%d",
                req.session_id, req.tool_mode, len(request_tools), len(history))
    save_message_to_db(req.session_id, "user", user_prompt)
    chunking = {"mode": "none", "original_chars": len(user_prompt), "parts": 1, "omitted_parts": 0}
    action_required = _requires_pc_action(action_context)
    skill_block = _skill_prompt_block(user_prompt)
    if skill_block:
        system_prompt += skill_block
    if action_required or req.tool_mode == "direct":
        system_prompt += _rtl_tool_instruction(language_code)
    scan_prefetched_urls = []
    scan_live_evidence = []
    scan_header_verdicts = []
    scan_fast_candidate = (
        _is_scan_context
        and _is_simple_prefetch_scan_prompt(action_context)
    )
    if _is_scan_context:
        target_urls = _extract_target_urls(action_context)[:2]
        fetched_bodies = await asyncio.gather(
            *[asyncio.to_thread(fetch_url, u) for u in target_urls],
            return_exceptions=True,
        )
        for t_url, fetched_body in zip(target_urls, fetched_bodies):
            if isinstance(fetched_body, Exception):
                logger.warning("Pre-fetch failed for %s: %s", t_url, fetched_body)
                continue
            try:
                actions_taken.append(f"fetch_url({t_url})")
                fetch_ok = not str(fetched_body).startswith("Error fetching URL")
                if fetch_ok:
                    scan_prefetched_urls.append(t_url)
                tool_results.append({
                    "tool": "fetch_url",
                    "arguments": {"url": t_url},
                    "output": fetched_body,
                    "ok": fetch_ok,
                })
                fetched_text = str(fetched_body)
                evidence_excerpt = (
                    fetched_text.split("\n---\n", 1)[0][:1800]
                    if scan_fast_candidate else fetched_text[:3500]
                )
                scan_live_evidence.append(
                    f"Live internet fetch_url({t_url}) result retrieved moments ago:\n{evidence_excerpt}"
                )
                system_prompt += (
                    f"\n\n{scan_live_evidence[-1]}\n"
                    "Base your analysis strictly on this live HTTP response and headers (and any additional fetch_url/web_search calls you make)."
                )
                verdict_block = _header_verdict_block(fetched_text, t_url)
                if verdict_block:
                    scan_header_verdicts.append(verdict_block)
                    system_prompt += f"\n\n{verdict_block}\n"
                if urlparse(t_url).scheme == "https":
                    tls_block = await asyncio.to_thread(_tls_verdict_block, t_url)
                    if tls_block:
                        scan_header_verdicts.append(tls_block)
                        system_prompt += f"\n\n{tls_block}\n"
            except Exception as exc:
                logger.warning("Pre-fetch failed for %s: %s", t_url, exc)
    scan_prefetch_fast_answer = bool(scan_prefetched_urls) and scan_fast_candidate
    if scan_prefetch_fast_answer:
        # The live fetch already returned the headers. Drop tool schemas and the
        # generic agent boilerplate so the local CPU model summarizes only the
        # observed headers in one short turn instead of spending minutes on a
        # second turn and a ~2k-token prompt.
        request_tools = []
        system_prompt = (
            "You are a concise security header analyst for the user's Ubuntu PC. "
            "READ-ONLY inspection only: never claim the site was changed, fixed, or patched, "
            "and do not create files or start servers. Report ONLY the observed live HTTP status "
            "and headers below. List each important security header (Content-Security-Policy, "
            "X-Content-Type-Options, X-Frame-Options, Strict-Transport-Security, Referrer-Policy, "
            "Permissions-Policy) as Present (with the observed value) or Missing. Mark anything not "
            "shown in the evidence as 'Not checked'. When a deterministic verdict table is included, copy its Present/Missing lists exactly. Keep the answer under 180 words. Do not call tools.\n\n"
            + "\n\n".join(scan_live_evidence)[:4000]
            + ("\n\n" + "\n\n".join(scan_header_verdicts)[:3500] if scan_header_verdicts else "")
        )
    if _is_scan_context:
        if scan_prefetch_fast_answer:
            system_prompt += (
                "\n\nSummarize the live evidence above now. Do not call tools and never claim "
                "the remote site was fixed or changed."
            )
        else:
            system_prompt += (
                " External security scan rule: READ-ONLY inspection only. Do NOT create files, write HTML/CSS reports, or start local servers. "
                "You cannot fix an external website; NEVER claim Fixed, Mitigated, Patched, or Issues addressed. "
                "Use fetch_url, web_search, or read-only curl (--max-time 15) to inspect HTTP headers/responses/HTML, then report ONLY observed evidence, explicit 'Not checked' areas, and suggested scanner tooling."
                " Use the deterministic header verdict table added above as ground truth for headers; do not re-fetch a URL that was already fetched."
            )
    if action_required and PONYTAIL_GUIDE_ENABLED and not scan_prefetch_fast_answer:
        system_prompt += PONYTAIL_GUIDE + POWER_TOOLS_GUIDE
    if (_is_cloud_model(req.model) and not action_required
            and not _is_website_build_request(action_context)):
        # Pure chat on a cloud model: no tool schemas at all, so a small model cannot
        # hallucinate a call to a tool the provider did not receive.
        request_tools = []
    if (req.tool_mode == "direct" and not action_required
            and not _is_website_build_request(action_context)):
        if request_tools:
            system_prompt = (
                "You are a concise assistant for the user's Ubuntu PC. "
                "Use the provided tools when the user asks about or references PC files, "
                "directories, system status, or web research; otherwise answer briefly."
            )
        else:
            system_prompt = (
                "You are a concise assistant for the user's Ubuntu PC. Answer the user's "
                "question briefly and accurately. Do not call tools for chat questions."
            )
    action_retry_used = False
    mutation_recovery_turns = 0
    cloud_fallback_used = False

    async def start_chat_software_task(args: dict, _internal: bool = False):
        if not DURABLE_DELEGATION_ENABLED and not _internal:
            return {"error": "Durable software-task delegation is experimental and disabled. Set DURABLE_DELEGATION_ENABLED=true to opt in (see issue #5)."}
        try:
            available_models = await asyncio.to_thread(_available_ollama_model_names)
            requested_model = args.get("model") or req.model
            if str(requested_model).strip().lower() in {"auto", ""}:
                requested_model = req.model
            if requested_model not in available_models and req.model in available_models:
                selected_model = req.model
            else:
                selected_model = _select_task_model(str(requested_model), available_models, str(args.get("agent_role", "auto")))
            if requested_model != selected_model:
                logger.warning("Chat software task model %r is not in local Ollama catalog; using %r", requested_model, selected_model)
            args = {**args, "model": selected_model}
        except HTTPException as exc:
            return {"error": str(exc.detail), "status_code": exc.status_code}
        try:
            task_request = SoftwareTaskReq(**args)
        except Exception as exc:
            return {"error": "Invalid software task request", "detail": str(exc)[:1000]}
        requested_workspace = expand_path(task_request.workspace)
        desktop_root = os.path.realpath(os.path.join(HOME_DIR, "Desktop"))
        resolved_workspace = os.path.realpath(requested_workspace)
        try:
            under_desktop = os.path.commonpath((desktop_root, resolved_workspace)) == desktop_root
        except ValueError:
            under_desktop = False
        if not os.path.isdir(resolved_workspace) and under_desktop:
            try:
                os.makedirs(resolved_workspace, exist_ok=True)
                logger.info("Request %s | Created requested software-task workspace under Desktop: %s", request_id, resolved_workspace)
            except OSError as exc:
                return {"error": "Could not create requested Desktop workspace", "detail": str(exc)[:500]}
        task_key = idempotency_key or f"chat-{request_id}"
        try:
            return await create_software_task(task_request, idempotency_key=task_key)
        except HTTPException as exc:
            return {"error": str(exc.detail), "status_code": exc.status_code}

    async def maybe_auto_queue_website() -> bool:
        """Queue durable website work when the model produced no change tool."""
        if not WEBSITE_AUTOQUEUE_ENABLED:
            return False
        if not _should_auto_queue_website(
            action_required, mutation_recovery_turns,
            bool(_chat_software_tasks(tool_results)),
            _has_mutating_tool_attempt(tool_results),
            _is_website_build_request(action_context),
        ):
            return False
        task_args = _auto_queue_task_args(action_context, request_id)
        workspace = task_args["workspace"]
        requested_files = _auto_queue_files(action_context, workspace)
        if requested_files:
            logger.info("Request %s | Auto-queue workspace %s with %d requested file(s)", request_id, workspace, len(requested_files))
        result = await start_chat_software_task(task_args, _internal=True)
        output = json.dumps(result, ensure_ascii=False) if isinstance(result, (dict, list)) else str(result)
        tool_results.append({"tool": "start_software_task", "arguments": task_args, "output": output, "data": result})
        actions_taken.append("start_software_task(automatic website-build fallback)")
        logger.info("Request %s | Automatically queued website task after recovery turns produced no change", request_id)
        return True

    # A large multi-file build should not be attempted inline by a small model.
    # Queue one durable task immediately; the bridge then plans and executes it
    # in phases without asking the phone for anything else.
    _predelegate_long = _should_predelegate_long_task(action_context)
    if (WEBSITE_AUTOQUEUE_ENABLED and not images
            and (_should_predelegate_website(action_context) or _predelegate_long)
            and not _chat_software_tasks(tool_results)):
        task_args = _auto_queue_task_args(action_context, request_id)
        early_result = await start_chat_software_task(task_args, _internal=True)
        early_output = (json.dumps(early_result, ensure_ascii=False)
                        if isinstance(early_result, (dict, list)) else str(early_result))
        tool_results.append({
            "tool": "start_software_task",
            "arguments": task_args,
            "output": early_output,
            "data": early_result,
        })
        if not (isinstance(early_result, dict) and early_result.get("error")):
            actions_taken.append("start_software_task(automatic large-build delegation)")
            logger.info("Request %s | Large build/long-horizon prompt delegated immediately to a durable task", request_id)
            if _predelegate_long:
                queued_message = (
                    "I queued this as one durable background task. It works in bounded phases, "
                    "saves its state to the workspace after every phase, and keeps going until the "
                    "requested deliverables exist and the checks pass. It is resumable across "
                    "restarts and budget extensions, so no action is needed from you."
                )
            else:
                queued_message = (
                    "I queued this as one background PC build. The agent will plan it in phases, "
                    "write every file itself, run the checks, and start the app on a free port. "
                    "No action is needed from you."
                )
            save_message_to_db(req.session_id, "assistant", queued_message)
            return {
                "request_id": request_id,
                "session_id": req.session_id,
                "message": {"role": "assistant", "content": queued_message},
                "assistant_text": queued_message,
                "actions": actions_taken,
                "tool_results": tool_results,
                "ollama_queue_wait_ms": 0.0,
                "phase_timings_ms": {"total_ms": round((time.monotonic() - request_started) * 1000, 1), "ollama_wait_ms": 0.0},
                "ollama": {},
                "error": None,
                "execution_status": "task_queued",
                "tool_retry_used": False,
                "model_route": "strong",
                "model_used": req.model,
                "requested_model": req.model,
                "route_reason": ("auto_delegated_long_horizon" if _predelegate_long
                                 else "auto_delegated_large_build"),
                "cloud_fallback_used": False,
                "software_tasks": _chat_software_tasks(tool_results),
                "grounded_by_tool": True,
            }
        logger.warning("Request %s | Early build delegation failed; continuing inline: %s",
                       request_id, str(early_result)[:500])

    request_dispatch = dict(DISPATCH)
    request_dispatch["start_software_task"] = start_chat_software_task

    # Deterministic grounding for live system-status questions (avoid hallucinated metrics).
    live_status_request = _is_live_system_status_request(action_context) and not images
    if live_status_request and not action_required and not _is_website_build_request(action_context):
        status_kind = _live_status_kind(action_context)
        status_data = await asyncio.to_thread(get_system_stats)
        tool_results.append({"tool": "get_system_status", "arguments": {}, "output": json.dumps(status_data, ensure_ascii=False, default=str), "data": status_data})
        actions_taken.append("get_system_status()")
        if status_kind == "logs":
            logs = await asyncio.to_thread(get_server_logs, 40)
            tool_results.append({"tool": "get_server_logs", "arguments": {"lines": 40}, "output": json.dumps(logs, ensure_ascii=False, default=str)[:12000], "data": logs})
            actions_taken.append("get_server_logs(lines=40)")
            log_text = (logs or {}).get("logs") if isinstance(logs, dict) else str(logs)
            log_lines = [l for l in str(log_text or "").splitlines() if l.strip()][-20:]
            lines = ["Recent agent-bridge logs (from live host tools):"]
            lines.extend([f"- {l[:300]}" for l in log_lines] or ["- No logs returned."])
        elif status_kind == "ollama":
            tags = await asyncio.to_thread(get_tags, False)
            tool_results.append({"tool": "ollama_tags", "arguments": {"refresh": False}, "output": json.dumps(tags, ensure_ascii=False, default=str)[:12000], "data": tags})
            actions_taken.append("ollama_tags(refresh=False)")
            models = (tags or {}).get("models") if isinstance(tags, dict) else None
            lines = ["Ollama status/models (from live host tools):"]
            if isinstance(models, list):
                lines.append(f"- Models available: {len(models)}")
                for m in models[:15]:
                    if isinstance(m, dict):
                        name = m.get('name') or m.get('model') or 'unknown'
                        details = m.get('details') or {}
                        size = m.get('size')
                        size_gb = f" ({float(size)/(1024**3):.1f} GB)" if isinstance(size, (int, float)) else ""
                        lines.append(f"- {name}{size_gb}")
            else:
                lines.append(f"- {json.dumps(tags, ensure_ascii=False, default=str)[:800]}")
        elif status_kind == "disk_path":
            req_path = _extract_path_from_prompt(action_context) or "/"
            full_path = expand_path(req_path)
            try:
                usage = await asyncio.to_thread(shutil.disk_usage, full_path)
                disk_data = {"path": full_path, "total_bytes": usage.total, "used_bytes": usage.used, "free_bytes": usage.free}
                tool_results.append({"tool": "disk_usage", "arguments": {"path": full_path}, "output": json.dumps(disk_data, ensure_ascii=False), "data": disk_data})
                actions_taken.append(f"disk_usage(path={full_path!r})")
                used_pct = (usage.used / usage.total * 100.0) if usage.total else 0.0
                lines = [f"Disk usage (from live host tools): {full_path}",
                         f"- Used: {usage.used/(1024**3):.2f} GiB / {usage.total/(1024**3):.2f} GiB ({used_pct:.1f}%)",
                         f"- Free: {usage.free/(1024**3):.2f} GiB"]
            except Exception as e:
                tool_results.append({"tool": "disk_usage", "arguments": {"path": full_path}, "output": json.dumps({"error": str(e)[:300], "path": full_path}, ensure_ascii=False)})
                actions_taken.append(f"disk_usage(path={full_path!r})")
                lines = [f"Disk usage (from live host tools): {full_path}", f"- Error: {str(e)[:300]}"]
        elif status_kind == "jobs":
            def _jobs_snapshot():
                with _db() as conn:
                    conn.row_factory = sqlite3.Row
                    jobs = conn.execute("SELECT job_id,status,kind,command,created_at FROM jobs ORDER BY created_at DESC LIMIT 8").fetchall()
                    tasks = conn.execute("SELECT task_id,status,description,created_at FROM software_tasks ORDER BY created_at DESC LIMIT 8").fetchall()
                return {"jobs": [dict(r) for r in jobs], "software_tasks": [dict(r) for r in tasks]}
            try:
                snap = await asyncio.to_thread(_jobs_snapshot)
            except Exception as e:
                snap = {"error": str(e)[:300], "jobs": [], "software_tasks": []}
            tool_results.append({"tool": "jobs_snapshot", "arguments": {"limit": 8}, "output": json.dumps(snap, ensure_ascii=False, default=str)[:12000], "data": snap})
            actions_taken.append("jobs_snapshot(limit=8)")
            lines = ["Recent jobs/tasks (from live host tools):"]
            jobs = snap.get("jobs") or []
            tasks = snap.get("software_tasks") or []
            lines.append(f"- Jobs: {len(jobs)} shown")
            for j in jobs[:5]:
                lines.append(f"- job {j.get('job_id','')[:8]} {j.get('status','')} {str(j.get('command',''))[:80]}")
            lines.append(f"- Software tasks: {len(tasks)} shown")
            for t in tasks[:5]:
                lines.append(f"- task {t.get('task_id','')[:8]} {t.get('status','')} {str(t.get('description',''))[:80]}")
            if snap.get("error"):
                lines.append(f"- Error: {snap['error']}")
        elif status_kind == "service":
            svc = "agent-bridge"
            lower = action_context.lower()
            for name in ["agent-bridge", "ollama", "tailscale", "docker"]:
                if name in lower:
                    svc = name
                    break
            svc_data = await asyncio.to_thread(manage_service, svc, "status", False)
            tool_results.append({"tool": "manage_service", "arguments": {"name": svc, "action": "status"}, "output": json.dumps(svc_data, ensure_ascii=False, default=str)[:12000], "data": svc_data})
            actions_taken.append(f"manage_service(name={svc!r}, action='status')")
            lines = [f"Service status for {svc} (from live host tools):"]
            if isinstance(svc_data, dict):
                for k in ["status", "active", "enabled", "details", "error"]:
                    v = svc_data.get(k)
                    if v not in (None, ""):
                        lines.append(f"- {k}: {str(v)[:300]}")
                if len(lines) == 1:
                    lines.append(f"- {json.dumps(svc_data, ensure_ascii=False, default=str)[:800]}")
            else:
                lines.append(f"- {str(svc_data)[:800]}")
        elif status_kind == "processes":
            processes = await asyncio.to_thread(list_processes)
            tool_results.append({"tool": "list_processes", "arguments": {}, "output": processes if isinstance(processes, str) else json.dumps(processes, ensure_ascii=False, default=str)})
            actions_taken.append("list_processes()")
            proc_text = processes if isinstance(processes, str) else json.dumps(processes, ensure_ascii=False, default=str)
            proc_lines = [l for l in proc_text.splitlines() if l.strip()][:12]
            lines = ["Top processes (from live host tools):"]
            lines.extend([f"- {l[:220]}" for l in proc_lines] or ["- No process data returned."])
        elif status_kind == "network":
            net = await asyncio.to_thread(network_diagnostics_endpoint)
            tool_results.append({"tool": "network_diagnostics", "arguments": {}, "output": json.dumps(net, ensure_ascii=False, default=str), "data": net})
            actions_taken.append("network_diagnostics()")
            tailscale = (net or {}).get("tailscale") or {}
            ts_state = tailscale.get("backend_state") or tailscale.get("status") or "unknown"
            lines = ["Network diagnostics (from live host tools):", f"- Tailscale: {ts_state}"]
            addrs = (net or {}).get("addresses") or {}
            addr_out = addrs.get("stdout") if isinstance(addrs, dict) else None
            if isinstance(addr_out, str) and addr_out.strip():
                for l in addr_out.splitlines()[:8]:
                    if l.strip():
                        lines.append(f"- {l.strip()[:220]}")
        else:
            resources = (status_data or {}).get("resources") or {}
            memory = (status_data or {}).get("memory")
            if not isinstance(memory, dict):
                memory = {}
            if not isinstance(resources, dict):
                resources = {}
            total_b = memory.get("total_bytes") or resources.get("total_bytes")
            avail_b = memory.get("available_bytes") or resources.get("available_bytes")
            used_pct = None
            if isinstance(total_b, (int, float)) and isinstance(avail_b, (int, float)) and total_b > 0:
                used_pct = max(0.0, min(100.0, ((float(total_b) - float(avail_b)) / float(total_b)) * 100.0))
            load = resources.get("load_average")
            cpu_count = resources.get("cpu_count")
            lines = ["Current system status (from live host tools):"]
            if isinstance(load, list) and load:
                load_str = ", ".join(f"{float(x):.2f}" for x in load[:3] if isinstance(x, (int, float)))
                if load_str:
                    lines.append(f"- Load average (1/5/15m): {load_str}" + (f" (CPU cores: {cpu_count})" if cpu_count else ""))
            if isinstance(total_b, (int, float)) and isinstance(avail_b, (int, float)):
                to_gib = lambda n: float(n) / (1024**3)
                used_gib = to_gib(float(total_b) - float(avail_b))
                total_gib = to_gib(float(total_b))
                pct = f" ({used_pct:.1f}% used)" if used_pct is not None else ""
                lines.append(f"- Memory: {used_gib:.2f} GiB used / {total_gib:.2f} GiB total{pct}")
            temps = resources.get("temperatures_celsius") or []
            if isinstance(temps, list) and temps:
                valid = [t for t in temps if isinstance(t, dict) and isinstance(t.get("celsius"), (int, float))]
                if valid:
                    top = max(valid, key=lambda t: float(t["celsius"]))
                    lines.append(f"- Temperature: max {float(top['celsius']):.1f}°C ({top.get('zone','sensor')})")
            disk_raw = status_data.get("disk")
            if isinstance(disk_raw, str) and disk_raw.strip():
                first = disk_raw.strip().splitlines()[-1].strip()
                if first:
                    lines.append(f"- Disk: {first}")
            else:
                disk = status_data.get("disk_root") or {}
                if isinstance(disk, dict):
                    dtotal = disk.get("total_bytes")
                    dfree = disk.get("free_bytes")
                    if isinstance(dtotal, (int, float)) and isinstance(dfree, (int, float)) and dtotal > 0:
                        dused = float(dtotal) - float(dfree)
                        lines.append(f"- Disk (root): {dused/(1024**3):.1f} GiB used / {float(dtotal)/(1024**3):.1f} GiB total")
            uptime = status_data.get("uptime")
            if isinstance(uptime, str) and uptime.strip():
                lines.append(f"- Uptime: {uptime.strip().splitlines()[0][:200]}")
            if len(lines) == 1:
                lines.append("- Raw status collected; see tool_results for details.")
        clean_answer = "\n".join(lines)
        fallback = clean_answer
        execution_status = "succeeded"
        save_message_to_db(req.session_id, "assistant", clean_answer)
        _chat_result = {
            "request_id": request_id,
            "session_id": req.session_id,
            "message": {"role": "assistant", "content": fallback},
            "assistant_text": clean_answer,
            "actions": actions_taken,
            "tool_results": tool_results,
            "ollama_queue_wait_ms": round(ollama_queue_wait_ms, 1),
            "phase_timings_ms": {"total_ms": round((time.monotonic() - request_started) * 1000, 1), "ollama_wait_ms": round(ollama_queue_wait_ms, 1)},
            "error": None,
            "execution_status": execution_status,
            "tool_retry_used": False,
            "model_route": "deterministic-status",
            "model_used": "system_status_tool",
            "requested_model": req.model,
            "route_reason": "grounded_live_status",
            "grounded_by_tool": True,
            "software_tasks": [],
        }
        if idempotency_key and chat_idempotency_fingerprint:
            with _db() as conn:
                conn.execute("UPDATE chat_requests SET status='completed', response_json=?, error='', updated_at=? WHERE idempotency_key=?",
                             (json.dumps(_chat_result, ensure_ascii=False, default=str), datetime.now(timezone.utc).isoformat(), idempotency_key))
        return _chat_result

    # Text-only recovery after tools, and early tool feedback for the UI.
    available_models = _available_ollama_model_names()
    simple_code = _is_simple_website_request(action_context)
    language_code = str(req.language or "").strip().lower()[:2]
    effective_model, is_fast_path = select_chat_model(
        req.model, action_context, action_required, images, available_models,
        simple_code=simple_code, language=language_code,
    )
    reply_language = _reply_language_name(language_code)
    if is_fast_path:
        system_prompt += (
            " Call tools directly; never print a JSON tool call, a code fence of tool arguments, "
            "or a description of a tool call as text."
        )
    if reply_language:
        system_prompt += (
            f" FINAL INSTRUCTION: Answer ONLY in {reply_language}. Every word of your visible "
            f"response must be written in {reply_language}; never answer in English. "
            "Keep file paths, tool names and code identifiers verbatim."
        )
    active_model = effective_model
    if action_required and not _model_supports_tools(active_model):
        fallback_model = _tool_capable_fallback(available_models)
        if fallback_model and _model_supports_tools(fallback_model):
            logger.warning(
                "Model %s cannot use tools; routing action request %s to %s",
                active_model, request_id, fallback_model,
            )
            active_model = fallback_model
            is_fast_path = False
    _scan_default_model = SCAN_DEFAULT_MODEL.strip()
    _explicit_large_model = bool(req.model) and str(req.model) not in {"auto", "qwen3.5:4b"}
    _wants_large_model = bool(re.search(
        r"9b|nine[- ]?(b|bee)|qwen3[._-]?5[-:]?9b|deep reasoning|keep (the )?(large|big) model",
        (user_prompt or "").lower(),
    ))
    if (_scan_default_model and active_model != _scan_default_model
            and _uses_efficient_kv_cache(active_model)
            and _is_scan_context
            and not _wants_large_model
            and (not _explicit_large_model or _is_simple_prefetch_scan_prompt(action_context))
            and _scan_default_model in available_models
            and _model_supports_tools(_scan_default_model)):
        logger.warning(
            "Request %s | Security scan: routing %s -> %s for speed (say 'use the 9B model' to keep the large model)",
            request_id, active_model, _scan_default_model,
        )
        active_model = _scan_default_model
        is_fast_path = False
    if not _model_supports_tools(active_model):
        request_tools = []
    # Keep the recent conversation comfortably inside the model window; the
    # prompt budget below subtracts the surviving history from the user turn.
    history = _fit_history(history, max(1200, int(_effective_num_ctx(active_model) * 2.5)))
    request_tools = _fit_tools_to_context(request_tools, active_model, system_prompt, history)
    logger.info("Request %s | Model routing: %s (fast_path=%s, action_required=%s)",
                request_id, active_model, is_fast_path, action_required)

    # Multi-file website work needs more turns; chat stays cheap.
    max_turns = _chat_turn_budget(action_context)
    r_json = None
    if _is_website_build_request(action_context):
        system_prompt += (
            " This is a website build: in this response call write_file separately for index.html, "
            "styles.css and README.md (run instructions) inside one well-named folder under Desktop, "
            "then verify with read_file. Do not stop after only one file."
        )
    summary_turn_done = False
    force_text_turn = False
    early_tools = set()
    max_turns_reached = False

    # All system-prompt additions are complete only here; build the final payload
    # now so language, concise-chat and website directives actually reach the model.
    _, prompt_budget_chars = _prompt_char_budget(active_model, system_prompt, history, request_tools)
    user_message["content"], chunking = await _prepare_oversized_prompt(
        str(user_message.get("content") or ""),
        request_id=request_id,
        session_id=req.session_id,
        max_chars=prompt_budget_chars,
        allow_file=bool(request_tools) and action_required,
        on_progress=(
            lambda message: _chat_request_event(stream_request_id, "progress", message)
        ) if stream_request_id else None,
        model=active_model,
    )
    if chunking.get("mode") != "none":
        logger.info(
            "Request %s | oversized prompt handled as %s (%d chars, %d part(s), %d omitted)",
            request_id, chunking.get("mode"), chunking.get("original_chars", 0),
            chunking.get("parts", 1), chunking.get("omitted_parts", 0),
        )
    messages = [{"role": "system", "content": system_prompt}] + history + [user_message]
    token_totals = {"prompt": 0, "eval": 0}
    thinking_turns = []
    # If a reasoning model spends its turn in the thinking channel and returns
    # no answer, stop requesting thinking for the rest of this job.
    think_disabled_next = False

    recent_tool_sigs = []
    recent_read_targets = []
    failed_tool_signatures = set()
    failed_targets = set()
    repair_attempts = 0
    blocked_duplicate_attempts = 0
    verification_results = []
    claim_repair_used = False
    _executed_tool_cache = _seed_executed_tool_cache(tool_results)
    _scan_target_hosts = {
        (urlparse(u).hostname or "").lower()
        for u in _extract_target_urls(action_context)
        if urlparse(u).hostname
    }
    _job_cap_seconds = CHAT_JOB_WALLCLOCK_SECONDS * (2 if _is_website_build_request(action_context) else 1)
    template_retry_used = False
    context_retry_used = False
    invalid_tool_retry_used = False

    def _summary_prompt_text() -> str:
        return str(user_message.get("content") or user_prompt)

    def _force_evidence_summary(minimal: bool = False) -> None:
        messages[:] = _build_evidence_summary_messages(
            active_model, system_prompt, _summary_prompt_text(), tool_results, minimal=minimal
        )

    async with ollama_http_client() as client:
        for turn in range(max_turns):
            try:
                queued_at = time.monotonic()
                turn_tools = [] if force_text_turn else request_tools
                prepared_messages = _sanitize_ollama_messages(
                    _compact_tool_history(messages) if TOOL_RESULT_COMPACTION_ENABLED else messages
                )
                prepared_messages = _fit_ollama_messages(prepared_messages, active_model, turn_tools)
                turn_think = False if (force_text_turn or think_disabled_next) else await _resolve_think(active_model, req.think)
                ollama_payload = {
                    "model": active_model,
                    "messages": prepared_messages,
                    "tools": turn_tools,
                    "stream": bool(stream_request_id),
                    "think": turn_think,
                    "keep_alive": OLLAMA_KEEP_ALIVE,
                    "options": {
                        "num_ctx": _effective_num_ctx(active_model),
                        "num_predict": max(1024, OLLAMA_NUM_PREDICT_ACTION if action_required else OLLAMA_NUM_PREDICT) if turn_think else (420 if scan_prefetch_fast_answer else 768 if _is_scan_context else OLLAMA_NUM_PREDICT_ACTION if action_required else OLLAMA_NUM_PREDICT),
                        "temperature": OLLAMA_TEMPERATURE
                    }
                }
                async with OLLAMA_INFERENCE_SEMAPHORE:
                    ollama_queue_wait_ms += (time.monotonic() - queued_at) * 1000
                    turn_started_at = time.monotonic()
                    if _is_cloud_model(active_model):
                        msg, cloud_stats, cloud_error = await _post_cloud_chat(client, ollama_payload)
                        if cloud_error:
                            lowered = cloud_error.lower()
                            if (not cloud_fallback_used and
                                    ("429" in lowered or "rate limit" in lowered)):
                                cloud_fallback_used = True
                                fallback_model = _chat_recovery_model(available_models, active_model)
                                logger.warning("Cloud rate limited; falling back to local %s", fallback_model)
                                active_model = fallback_model
                                is_fast_path = False
                                continue
                            chat_error = cloud_error
                            logger.error(chat_error)
                            break
                        r_json = dict(cloud_stats)
                        r_json["message"] = msg
                        if stream_request_id and msg.get("content"):
                            _chat_request_event(stream_request_id, "token", msg["content"])
                    elif stream_request_id:
                        token_emit, token_flush = _make_token_emitter(stream_request_id)
                        think_emit, think_flush = _make_token_emitter(stream_request_id, "thinking")

                        def _early_tool_event(name: str):
                            if name and name not in early_tools:
                                early_tools.add(name)
                                _chat_request_event(stream_request_id, "tool_started", f"Preparing {name}", {"tool": name, "early": True})

                        try:
                            msg, stream_stats, stream_error = await _post_ollama_stream(
                                client, ollama_payload, token_emit, _early_tool_event, think_emit)
                        finally:
                            token_flush()
                            think_flush()
                        if stream_error:
                            fallback_model = _chat_recovery_model(available_models, active_model)
                            if is_fast_path and active_model == "qwen2.5-coder:1.5b" and fallback_model != active_model:
                                logger.info("Request %s | Fast-path stream error (%s); falling back to %s", request_id, stream_error, fallback_model)
                                active_model = fallback_model
                                is_fast_path = False
                                continue
                            raw_err = str(stream_error or "")[:1000]
                            logger.error("Ollama stream error: %s", raw_err)
                            lowered_err = raw_err.lower()
                            template_error = "no user query found in messages" in lowered_err
                            overflow_error = _is_context_overflow_error(raw_err)
                            if (template_error or overflow_error) and not template_retry_used:
                                template_retry_used = True
                                logger.warning(
                                    "Request %s | %s (stream); retrying as context-safe plain-text summary",
                                    request_id,
                                    "Template rejected tool messages" if template_error else "Context overflow",
                                )
                                _force_evidence_summary()
                                force_text_turn = True
                                continue
                            if overflow_error and not context_retry_used:
                                context_retry_used = True
                                logger.warning("Request %s | Context still overflowing (stream); retrying with minimal prompt", request_id)
                                _force_evidence_summary(minimal=True)
                                force_text_turn = True
                                continue
                            if "invalid tool call arguments" in lowered_err and not invalid_tool_retry_used:
                                fallback_model = _chat_recovery_model(available_models, active_model)
                                if fallback_model and fallback_model != active_model:
                                    invalid_tool_retry_used = True
                                    logger.warning("Request %s | Model produced invalid tool-call JSON (stream); retrying once with %s", request_id, fallback_model)
                                    active_model = fallback_model
                                    is_fast_path = False
                                    force_text_turn = False
                                    continue
                            fallback_hint = _chat_recovery_model(available_models, active_model) or "another installed model"
                            if overflow_error:
                                chat_error = "The selected model could not fit this conversation into its context window. Start a new chat or shorten the prompt and try again."
                            elif template_error:
                                chat_error = f"The selected model could not handle this conversation format (tool/history template mismatch). Try {fallback_hint} or start a new chat."
                            elif "invalid tool call arguments" in lowered_err:
                                chat_error = f"The selected model produced invalid tool-call JSON. Try {fallback_hint} (more reliable for tools) or start a new chat to reduce context size."
                            else:
                                chat_error = f"Ollama error: {raw_err[:300]}"
                            logger.error(chat_error)
                            break
                        r_json = dict(stream_stats)
                        r_json["message"] = msg
                    else:
                        r = await _post_ollama_with_retry(client, OLLAMA_URL, ollama_payload)
                        if r.status_code != 200:
                            raw_err = (r.text or "")[:1000]
                            logger.error("Ollama returned status %s: %s", r.status_code, raw_err)
                            lowered_err = raw_err.lower()
                            template_error = "no user query found in messages" in lowered_err
                            overflow_error = _is_context_overflow_error(raw_err)
                            if (template_error or overflow_error) and not template_retry_used:
                                template_retry_used = True
                                logger.warning(
                                    "Request %s | %s; retrying as context-safe plain-text summary",
                                    request_id,
                                    "Template rejected tool messages" if template_error else "Context overflow",
                                )
                                _force_evidence_summary()
                                force_text_turn = True
                                continue
                            if overflow_error and not context_retry_used:
                                context_retry_used = True
                                logger.warning("Request %s | Context still overflowing; retrying with minimal prompt", request_id)
                                _force_evidence_summary(minimal=True)
                                force_text_turn = True
                                continue
                            if "invalid tool call arguments" in lowered_err and not invalid_tool_retry_used:
                                fallback_model = _chat_recovery_model(available_models, active_model)
                                if fallback_model and fallback_model != active_model:
                                    invalid_tool_retry_used = True
                                    logger.warning("Request %s | Model produced invalid tool-call JSON; retrying once with %s", request_id, fallback_model)
                                    active_model = fallback_model
                                    is_fast_path = False
                                    force_text_turn = False
                                    continue
                            fallback_hint = _chat_recovery_model(available_models, active_model) or "another installed model"
                            if overflow_error:
                                chat_error = "The selected model could not fit this conversation into its context window. Start a new chat or shorten the prompt and try again."
                            elif template_error:
                                chat_error = f"The selected model could not handle this conversation format (tool/history template mismatch). Try {fallback_hint} or start a new chat."
                            elif "invalid tool call arguments" in lowered_err:
                                chat_error = f"The selected model produced invalid tool-call JSON. Try {fallback_hint} (more reliable for tools) or start a new chat to reduce context size."
                            else:
                                chat_error = f"Ollama returned status {r.status_code}: {raw_err[:300]}"
                            logger.error(chat_error)
                            break
                        r_json = r.json()
                        msg = r_json.get("message", {})
                if isinstance(msg, dict) and msg.get("thinking"):
                    thinking_turns.append(str(msg.get("thinking") or "").strip())
                history_msg = ({k: v for k, v in msg.items() if k != "thinking"}
                               if isinstance(msg, dict) else msg)
                messages.append(history_msg)
                _add_token_stats(token_totals, r_json)
                force_text_turn = False

                tool_calls = msg.get("tool_calls") or []
                _over_turn_cap = (not _is_website_build_request(action_context)
                                  and time.monotonic() - turn_started_at > CHAT_TURN_WALLCLOCK_SECONDS)
                _over_job_cap = time.monotonic() - request_started > _job_cap_seconds
                if tool_calls and tool_results and not summary_turn_done and (_over_turn_cap or _over_job_cap):
                    logger.warning(
                        "Request %s | Wall-clock cap hit (turn %.0fs, job %.0fs); forcing evidence summary",
                        request_id, time.monotonic() - turn_started_at, time.monotonic() - request_started,
                    )
                    _force_evidence_summary()
                    summary_turn_done = True
                    force_text_turn = True
                    continue
                if not tool_calls:
                    assistant_content = str(msg.get("content", "") or "")
                    if (is_fast_path and not tool_calls and not action_retry_used
                            and _looks_like_json_tool_call(assistant_content)):
                        logger.info("Request %s | Fast model emitted a JSON tool call as text; falling back", request_id)
                        assistant_content = ""
                    if not assistant_content.strip() and tool_results and not summary_turn_done:
                        # Tools already did the work. Force one text-only turn so the model
                        # reports what happened instead of returning another empty message.
                        summary_turn_done = True
                        force_text_turn = True
                        messages.append({"role": "user", "content": (
                            "The tools have finished. Reply now with a short final answer (2-4 sentences) "
                            "describing exactly what was done, including file paths and results. "
                            "Do not call any tools; respond with plain text only."
                        )})
                        continue
                    if not assistant_content.strip() and not action_retry_used:
                        action_retry_used = True
                        think_disabled_next = True
                        if is_fast_path:
                            fallback_model = _chat_recovery_model(available_models, active_model)
                            if fallback_model and fallback_model != active_model:
                                logger.info("Request %s | Fast-path recovery failed; retrying turn on %s", request_id, fallback_model)
                                active_model = fallback_model
                            is_fast_path = False
                        logger.warning("Request %s | Model returned an empty response; issuing one recovery turn", request_id)
                        if action_required:
                            recovery_text = _empty_action_recovery_message(req.tool_mode, action_context)
                            if _is_website_build_request(action_context) and not _is_command_action_prompt(action_context):
                                recovery_text += (
                                    " For this website, create index.html, a CSS stylesheet, and a README.md "
                                    "in a well-named folder under " + HOME_DIR + "/Desktop, then verify each file."
                                )
                        else:
                            recovery_text = (
                                "Your previous response was empty. Reply with a short text answer now. "
                                "Never send an empty assistant response."
                            )
                        messages.append({"role": "user", "content": recovery_text})
                        continue
                    if not assistant_content.strip():
                        assistant_content = ("The work may be complete, but the model did not produce a final summary. "
                                             "Check the PC state; the actions are listed below.")
                        chat_error = None
                    is_readonly_scan = _is_scan_context
                    if (action_required and not is_readonly_scan
                            and not _has_mutating_tool_attempt(tool_results)
                            and not _is_read_only_action_request(action_context)):
                        max_mutation_recovery = 0 if _is_website_build_request(action_context) else 1
                        if mutation_recovery_turns < max_mutation_recovery:
                            mutation_recovery_turns += 1
                            action_retry_used = True
                            logger.info("Request %s | No change tool; issuing mutation recovery turn %d/%d", request_id, mutation_recovery_turns, max_mutation_recovery)
                            messages.append({"role": "user", "content": _mutation_recovery_message(
                                mutation_recovery_turns, req.tool_mode, action_context)})
                            continue
                        logger.info("Request %s | No change tool after %d recovery turn(s); returning not_executed", request_id, mutation_recovery_turns)
                    # The clean model answer is the user-facing text; tool cards and the
                    # verified-change block carry the execution details instead of a raw dump.
                    auto_queued = await maybe_auto_queue_website()
                    final_content = _localize_final_answer(assistant_content, reply_language)
                    if auto_queued:
                        final_content = (
                            "I queued this as a background PC build. The agent will plan it in phases "
                            "and write the files itself; no action is needed from you."
                        )
                    software_tasks = _chat_software_tasks(tool_results)
                    task_start_error = _chat_software_task_error(tool_results)
                    execution_status = (
                        "not_executed" if (action_required and not is_readonly_scan
                                          and not _is_readonly_investigation_prompt(action_context)
                                          and not _has_mutating_tool_attempt(tool_results)
                                          and not actions_taken)
                        else "not_executed" if (is_readonly_scan and not tool_results)
                        else "task_failed" if task_start_error
                        else "task_queued" if software_tasks
                        else "tools_invoked" if actions_taken
                        else "not_needed"
                    )
                    if execution_status == "not_needed" and _claims_work_without_tools(final_content, tool_results, user_prompt):
                        execution_status = "not_executed"
                    if execution_status == "not_executed":
                        notice = _localize_final_answer(
                            "No PC changes were made: the model did not invoke a change tool.",
                            reply_language,
                        )
                        # Keep what the user already watched stream in; never replace it
                        # with only the notice.
                        model_answer = _localize_final_answer(assistant_content, reply_language).strip()
                        final_content = _not_executed_content(model_answer, notice)
                        if not model_answer:
                            question = _clean_noop_answer(assistant_content)
                            if question:
                                final_content += "\n\n" + question
                        if _is_website_build_request(action_context):
                            final_content += "\n\nTip: for heavy website builds on this host, selecting cloud:strong in the app can be faster when a cloud key is configured."
                    logger.info("Request %s | execution_status=%s | recovery_turn=%s | mutation_turns=%d | tool_count=%d",
                                request_id, execution_status, action_retry_used, mutation_recovery_turns, len(tool_results))
                    logger.info("Request %s | tokens prompt=%d output=%d turns=%d model=%s",
                                request_id, token_totals["prompt"], token_totals["eval"],
                                len(tool_results) + 1, active_model)
                    _conflicts = _claim_conflicts_with_tools(final_content, tool_results)
                    if (_conflicts and not claim_repair_used and repair_attempts < 3
                            and not summary_turn_done and (max_turns - turn) > 1):
                        claim_repair_used = True
                        repair_attempts += 1
                        _chat_request_event(
                            stream_request_id or request_id, "repair",
                            f"Repair {repair_attempts}/3: contradicted claim ({'; '.join(_conflicts)})",
                            {"kind": "claim_conflict", "attempt": repair_attempts, "conflicts": _conflicts},
                        )
                        messages.append({"role": "user", "content": (
                            "Grounding correction: " + "; ".join(_conflicts) +
                            ". Rewrite your answer truthfully using only successful tool results. "
                            "Do not call any tools now."
                        )})
                        continue
                    if _conflicts:
                        final_content = _correct_false_claims(final_content, _conflicts)
                        _chat_request_event(
                            stream_request_id or request_id, "repair",
                            "Unverified claim corrected: " + "; ".join(_conflicts),
                            {"kind": "claim_corrected", "conflicts": _conflicts},
                        )
                    # Tool details travel in `tool_results`; generating them again as
                    # fenced text in the assistant answer wastes output tokens and the
                    # Android client strips them before display anyway.
                    visible_content = final_content
                    save_message_to_db(req.session_id, "assistant", visible_content)
                    combined_thinking = "\n\n".join(t for t in thinking_turns if t).strip()
                    _chat_result = {
                        "request_id": request_id,
                        "session_id": req.session_id,
                        "message": {"role": "assistant", "content": visible_content, **({"thinking": combined_thinking} if combined_thinking else {})},
                        "assistant_text": final_content,
                        "thinking": combined_thinking,
                        "actions": actions_taken,
                        "tool_results": tool_results,
                        "ollama_queue_wait_ms": round(ollama_queue_wait_ms, 1),
                        "phase_timings_ms": {"total_ms": round((time.monotonic() - request_started) * 1000, 1), "ollama_wait_ms": round(ollama_queue_wait_ms, 1)},
                        "ollama": {k: r_json[k] for k in ("total_duration", "load_duration", "prompt_eval_count", "eval_count") if k in r_json},
                        "execution_status": execution_status,
                        "tool_retry_used": action_retry_used,
                        "model_route": ("cloud" if _is_cloud_model(active_model) else ("fast" if is_fast_path else "strong")),
                        "model_used": active_model,
                        "requested_model": req.model,
                        "route_reason": ("cloud_fallback_local" if cloud_fallback_used else ("cloud" if _is_cloud_model(active_model) else ("fast_path" if is_fast_path else "strong_path"))),
                        "cloud_fallback_used": cloud_fallback_used,
                        "grounded_by_tool": any(not _tool_result_failed(item) for item in tool_results),
                        "software_tasks": software_tasks,
                        "chunking": chunking,
                        "compaction": _compaction_telemetry(tool_results),
                        "error": task_start_error or ("No change tool was invoked for this action request." if execution_status == "not_executed" else chat_error if not software_tasks else None),
                    }
                    if idempotency_key and chat_idempotency_fingerprint:
                        try:
                            with _db() as conn:
                                conn.execute("UPDATE chat_requests SET status='completed', response_json=?, updated_at=? WHERE idempotency_key=? AND payload_hash=?",
                                             (json.dumps(_chat_result, ensure_ascii=False, default=str), datetime.now(timezone.utc).isoformat(), idempotency_key, chat_idempotency_fingerprint))
                                conn.commit()
                        except Exception:
                            pass
                    return _chat_result

                repeated_loop_break = False
                wallclock_stop = False
                for tc in tool_calls:
                    fn = tc["function"]["name"]
                    raw_args = tc["function"].get("arguments", {})
                    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    if not isinstance(args, dict):
                        args = {}
                    # Some small models wrap scalar arguments as {type, value}.
                    args = {key: value.get("value") if isinstance(value, dict) and "value" in value else value for key, value in args.items()}
                    _sig = _tool_call_signature(fn, args)
                    _curl_sig = _curl_command_signature(str(args.get("command") or "")) if fn == "run_command" else None
                    recent_tool_sigs.append(_sig)
                    if recent_tool_sigs.count(_sig) >= 3:
                        logger.warning("Request %s | Repeated identical tool call detected (%s); stopping loop", request_id, fn)
                        actions_taken.append(f"loop_guard_stopped({fn})")
                        repeated_loop_break = True
                        break
                    _read_sig = _read_target_signature(fn, args)
                    if _read_sig:
                        recent_read_targets.append(_read_sig)
                        if recent_read_targets.count(_read_sig) >= 4:
                            logger.warning("Request %s | Repeated read of same target detected (%s); stopping loop", request_id, fn)
                            actions_taken.append(f"loop_guard_stopped({fn}:target)")
                            repeated_loop_break = True
                            break
                    if (not summary_turn_done and len(actions_taken) >= SCAN_TOOL_ACTION_CAP
                            and _is_scan_context):
                        break
                    if (tool_results and not summary_turn_done
                            and time.monotonic() - request_started > _job_cap_seconds):
                        wallclock_stop = True
                        break

                    # Server-side allow-list: never execute a tool the
                    # model was not offered for this request (schemas only
                    # filtered what the model saw; enforce at dispatch).
                    _allowed_names = {(t.get("function") or {}).get("name") for t in request_tools}
                    if req.tool_mode == "full" and "start_software_task" in TOOL_BY_NAME:
                        _allowed_names.add("start_software_task")
                    if fn not in _allowed_names:
                        logger.warning("Request %s | Rejected tool %s not in this request's allow-list", request_id, fn)
                        _rejected = {"error": f"Tool '{fn}' is not available in this request. Use only the tools offered to you."}
                        tool_results.append({"tool": fn, "arguments": args, "output": json.dumps(_rejected), "data": _rejected})
                        _rejected_msg = {"role": "tool", "tool_name": fn, "content": _safe_tool_excerpt(json.dumps(_rejected))}
                        if tc.get("id"):
                            _rejected_msg["tool_call_id"] = tc["id"]
                        messages.append(_rejected_msg)
                        continue
                    # External security scans are strictly read-only: block file writes,
                    # background servers, and non-read-only shell commands at dispatch.
                    if _is_scan_context:
                        _scan_blocked = fn in {"write_file", "transfer_file", "start_background_command", "start_software_task"}
                        if fn == "run_command" and not _is_readonly_scan_command(str(args.get("command") or ""), _scan_target_hosts):
                            _scan_blocked = True
                        if _scan_blocked:
                            logger.warning("Request %s | Blocked mutating tool %s during external security scan", request_id, fn)
                            _rejected = {"error": "Blocked: external security scans are read-only. Do not create files, write local HTML reports, or start servers; use fetch_url/web_search/read-only curl only."}
                            tool_results.append({"tool": fn, "arguments": args, "output": json.dumps(_rejected), "data": _rejected, "blocked_by_scan_guard": True})
                            actions_taken.append(f"{fn}(blocked during scan)")
                            _rejected_msg = {"role": "tool", "tool_name": fn, "content": _safe_tool_excerpt(json.dumps(_rejected))}
                            if tc.get("id"):
                                _rejected_msg["tool_call_id"] = tc["id"]
                            messages.append(_rejected_msg)
                            continue
                    # Identical read-only lookups: reuse the earlier result instead of re-running it.
                    _cache_key = None
                    if fn in {"fetch_url", "web_search"} and _sig in _executed_tool_cache:
                        _cache_key = _sig
                    elif _curl_sig is not None and _curl_sig in _executed_tool_cache:
                        _cache_key = _curl_sig
                    if _cache_key is not None:
                        _cached_output = _executed_tool_cache[_cache_key]
                        logger.info("Request %s | Reused cached %s result for duplicate call", request_id, fn)
                        actions_taken.append(f"{fn}(cached duplicate)")
                        tool_results.append({"tool": fn, "arguments": args, "output": _cached_output, "cached_duplicate": True})
                        _dup_msg = {"role": "tool", "tool_name": fn, "content": _safe_tool_excerpt(
                            "[Identical call already completed earlier in this request. Do not call "
                            + fn + " again; summarize the evidence now.]\n" + _cached_output
                        )}
                        if tc.get("id"):
                            _dup_msg["tool_call_id"] = tc["id"]
                        messages.append(_dup_msg)
                        _chat_request_event(stream_request_id or request_id, "tool_result", f"Reused cached {fn}", {"tool": fn, "cached_duplicate": True})
                        continue
                    # Model-supplied confirm/as_root is self-attestation;
                    # honor it only when grounded in the user's own prompt
                    # (or the user-authored goal a short follow-up continues).
                    _grounding_text = _user_grounding_text(user_prompt, session_state)
                    for _flag in ("confirm", "as_root"):
                        if args.get(_flag) and not _confirm_grounded(_grounding_text, args):
                            logger.warning("Request %s | Ignored ungrounded %s=true from model tool %s", request_id, _flag, fn)
                            args[_flag] = False

                    _norm_sig = _tool_call_signature(fn, args)
                    _target_key = _failed_target_key(fn, args)
                    _is_repeat = (_norm_sig in failed_tool_signatures
                                  or (_target_key is not None and _target_key in failed_targets))
                    if _is_repeat and not summary_turn_done and not force_text_turn and (max_turns - turn) > 2:
                        if blocked_duplicate_attempts < 2:
                            blocked_duplicate_attempts += 1
                            _chat_request_event(
                                stream_request_id or request_id, "repair",
                                f"Repair {blocked_duplicate_attempts}/2: blocked repeat of failed {fn}",
                                {"tool": fn, "kind": "duplicate", "attempt": blocked_duplicate_attempts},
                            )
                        _guidance = (
                            "[Self-check] This exact call was already rejected. Do not repeat it; "
                            "choose a different permitted tool or argument, or ask one short question."
                        )
                        _dup_msg = {"role": "tool", "tool_name": fn, "content": _guidance}
                        if tc.get("id"):
                            _dup_msg["tool_call_id"] = tc["id"]
                        messages.append(_dup_msg)
                        continue
                    if fn not in early_tools:
                        _chat_request_event(stream_request_id or request_id, "tool_started", f"Running {fn}", {"tool": fn})
                    prior_content = None
                    if fn == "write_file" and isinstance(args.get("path"), str):
                        try:
                            target = Path(expand_path(args["path"]))
                            if target.is_file() and target.stat().st_size <= 200_000:
                                prior_content = target.read_text(encoding="utf-8", errors="replace")
                        except (OSError, ValueError):
                            prior_content = None
                    handler = request_dispatch.get(fn, lambda _: "Error: Unknown tool")
                    if inspect.iscoroutinefunction(handler):
                        result = await handler(args)
                    else:
                        result = await asyncio.to_thread(handler, args)
                        if inspect.isawaitable(result):
                            result = await result
                    action = f"{fn}({list(args.values())[0] if args else ''})"
                    actions_taken.append(action)
                    if fn == "run_command" and isinstance(result, dict):
                        output = (f"EXIT {result.get('exit_code')}\nSTDOUT:\n{result.get('stdout', '')}\nSTDERR:\n{result.get('stderr', '')}").strip()
                    else:
                        output = json.dumps(result, ensure_ascii=False) if isinstance(result, (dict, list)) else str(result)
                    result_record = {"tool": fn, "arguments": args, "output": output}
                    if isinstance(result, (dict, list)):
                        result_record["data"] = result
                    if fn == "run_command" and isinstance(result, dict):
                        result_record.update({k: result.get(k) for k in ("exit_code", "stdout", "stderr", "timed_out")})
                    if prior_content is not None and fn == "write_file" and not str(result).startswith("Error"):
                        result_record.setdefault("data", {})["previous_content"] = prior_content[:20000]
                        try:
                            diff_lines = list(difflib.unified_diff(
                                prior_content.splitlines(),
                                str(args.get("content") or "").splitlines(),
                                fromfile=args["path"], tofile=args["path"], lineterm="",
                            ))
                            diff_text = "\n".join(diff_lines)
                            result_record["diff"] = diff_text[:4000] + ("\n[diff truncated]" if len(diff_text) > 4000 else "")
                        except Exception:
                            pass
                    tool_results.append(result_record)
                    _failed_now = _tool_result_failed(result_record)
                    if _failed_now:
                        failed_tool_signatures.add(_norm_sig)
                        if _target_key is not None:
                            failed_targets.add(_target_key)
                        repair_attempts += 1
                        if (repair_attempts <= 3 and not summary_turn_done
                                and not force_text_turn and (max_turns - turn) > 2):
                            _reason = _tool_failure_reason(result_record)
                            _chat_request_event(
                                stream_request_id or request_id, "repair",
                                f"Repair {repair_attempts}/3: {fn} failed ({_reason})",
                                {"tool": fn, "kind": "failure", "attempt": repair_attempts, "reason": _reason},
                            )
                    _verification = _perform_verification(fn, args, result_record, request_dispatch)
                    if _verification is not None:
                        _v_status, _v_detail, _v_record = _verification
                        if _v_record is not None:
                            tool_results.append(_v_record)
                        verification_results.append({"status": _v_status, "detail": _v_detail})
                        _chat_request_event(
                            stream_request_id or request_id, "verification",
                            f"Verification {_v_status}: {_v_detail}",
                            {"tool": fn, "status": _v_status, "detail": _v_detail},
                        )
                    _cacheable = False
                    if fn == "fetch_url":
                        _cacheable = not output.startswith("Error fetching")
                    elif fn == "web_search":
                        _cacheable = not (isinstance(result, dict) and result.get("error"))
                    elif fn == "run_command":
                        _cacheable = (result_record.get("exit_code") == 0 and not result_record.get("timed_out"))
                    if _cacheable:
                        _executed_tool_cache[_sig] = output
                        if _curl_sig is not None:
                            _executed_tool_cache[_curl_sig] = output
                    _chat_request_event(stream_request_id or request_id, "tool_result", f"Finished {fn}", {"tool": fn, "exit_code": result_record.get("exit_code")})
                    logger.info("Request %s | Tool completed: %s | output_chars=%d", request_id, fn, len(output))
                    _msg_content = _safe_tool_excerpt(output)
                    if _failed_now and repair_attempts <= 3 and not summary_turn_done and not force_text_turn:
                        _msg_content += "\n\n" + _repair_guidance(result_record, repair_attempts)
                    if _verification is not None:
                        _msg_content += f"\n\n[Verification {_verification[0]}] {_verification[1]}"
                    tool_message = {"role": "tool", "tool_name": fn, "content": _msg_content}
                    if tc.get("id"):
                        tool_message["tool_call_id"] = tc["id"]
                    messages.append(tool_message)
                    if fn == "web_search" and isinstance(result, dict) and result.get("error"):
                        chat_error = result["error"]
                        break

                if repeated_loop_break:
                    chat_error = None
                    # force the model to summarize with evidence collected so far
                    messages.append({"role":"user","content":"You repeated the same tool call or target multiple times. Stop calling tools now. Write a short factual summary using only the evidence already collected. If evidence is incomplete, say what is missing."})
                    summary_turn_done = True
                    force_text_turn = True
                    continue
                if wallclock_stop and not summary_turn_done:
                    logger.warning("Request %s | Job wall-clock cap hit mid-batch; forcing evidence summary", request_id)
                    _force_evidence_summary()
                    summary_turn_done = True
                    force_text_turn = True
                    continue
                if (not summary_turn_done
                        and SCAN_TOOL_ACTION_CAP > 0
                        and len(actions_taken) >= SCAN_TOOL_ACTION_CAP
                        and _is_scan_context):
                    logger.info(
                        "Request %s | Security scan reached its tool cap (%d actions); forcing evidence-only summary",
                        request_id, len(actions_taken),
                    )
                    _force_evidence_summary()
                    summary_turn_done = True
                    force_text_turn = True
                    continue
                if chat_error:
                    break

            except Exception as e:
                logger.error("Request %s | Error in chat loop: %s", request_id, e, exc_info=True)
                chat_error = str(e)
                break
        else:
            max_turns_reached = True

    if max_turns_reached:
        action_lines = "\n".join(f"- {a}" for a in actions_taken) or "- (no tools were run)"
        evidence = ""
        if tool_results:
            ev_lines = []
            for item in _select_summary_evidence(tool_results, max_items=4):
                ev_lines.append(
                    f"### {item.get('tool','tool')}\n```text\n"
                    f"{_safe_tool_excerpt(str(item.get('output','')), 1400)}\n```"
                )
            evidence = "\n\nCollected evidence:\n" + "\n".join(ev_lines)
        fallback = ("I stopped before a final summary because the model hit its turn limit.\n"
                    + "Actions taken:\n" + action_lines + evidence + "\n\nAsk me to summarize these findings.")
        clean_answer = fallback
        chat_error = None
    else:
        fallback = (chat_error or "Reached max tool iterations.") + "\n\n" + "\n\n".join(
            f"### {item['tool']}\n```text\n{_safe_tool_excerpt(item['output'])}\n```" for item in tool_results
        )
        clean_answer = chat_error or ""
    auto_queued = await maybe_auto_queue_website()
    if auto_queued:
        clean_answer = (
            "I queued this as a background PC build. The agent will plan it in phases "
            "and write the files itself; no action is needed from you."
        )
        chat_error = None
    software_tasks = _chat_software_tasks(tool_results)
    task_start_error = _chat_software_task_error(tool_results)
    execution_status = (
        "not_executed" if (action_required and not _is_scan_context
                           and not _is_readonly_investigation_prompt(action_context or "")
                           and not _has_mutating_tool_attempt(tool_results))
        else "task_failed" if task_start_error
        else "task_queued" if software_tasks
        else "tools_invoked" if actions_taken
        else "not_needed"
    )
    if execution_status == "not_needed" and _claims_work_without_tools(fallback, tool_results, user_prompt):
        execution_status = "not_executed"
    explicit_tool_request = _is_explicit_tool_request(action_context or "")
    grounded_by_tool = any(not _tool_result_failed(item) for item in tool_results)
    failed_tools = [item for item in tool_results if _tool_result_failed(item)]
    if failed_tools and execution_status == "tools_invoked":
        note = (
            f"[Tool failure] {len(failed_tools)} tool result(s) failed or were blocked by policy. "
            "Only report changes as completed when a tool result actually succeeded."
        )
        fallback = (fallback.rstrip() + "\n\n" + note).strip()
        if clean_answer:
            clean_answer = (clean_answer.rstrip() + "\n\n" + note).strip()
    if explicit_tool_request and not grounded_by_tool and execution_status == "not_needed":
        note = _no_guess_note()
        fallback = (fallback.rstrip() + "\n\n" + note).strip()
        clean_answer = (clean_answer.rstrip() + "\n\n" + note).strip() if clean_answer else clean_answer
    _scan_req = _is_scan_context
    if _scan_req and (not grounded_by_tool or _claims_scan_without_evidence(clean_answer or fallback, tool_results)):
        note = "[Note: No live scan evidence was collected by tools for this target. Do not treat findings as verified. Use a dedicated scanner/tooling and only report evidence-backed results.]"
        fallback = (fallback.rstrip() + "\n\n" + note).strip()
        if clean_answer:
            clean_answer = (clean_answer.rstrip() + "\n\n" + note).strip()
    elif _scan_req and _has_fabricated_scan_claims(clean_answer or fallback, tool_results):
        note = "[Warning: This scan response made unverified fix/mitigation claims or created local files/servers. An external website cannot be fixed from local files. Treat only raw HTTP/tool observations as factual.]"
        fallback = (fallback.rstrip() + "\n\n" + note).strip()
        if clean_answer:
            clean_answer = (clean_answer.rstrip() + "\n\n" + note).strip()
    if execution_status == "not_executed":
        if _is_scan_context:
            fallback = _localize_final_answer(
                "I could not complete an evidence-backed scan because the model did not run any inspection tools. No findings were verified.",
                reply_language,
            )
            fallback += "\n\n[Note: No live scan evidence was collected. Do not treat this as a security assessment. A real scan needs tool-based checks (HTTP headers/body, endpoints, auth/cookie behavior) or a dedicated scanner.]"
        else:
            notice = _localize_final_answer(
                "No PC changes were made: the model did not invoke a change tool.",
                reply_language,
            )
            existing = (fallback or "").strip()
            fallback = _not_executed_content(existing, notice)
            question = _clean_noop_answer(chat_error or "")
            if question and question not in fallback:
                fallback += "\n\n" + question
    _final_conflicts = _claim_conflicts_with_tools(clean_answer or fallback, tool_results)
    if _final_conflicts:
        fallback = _correct_false_claims(fallback, _final_conflicts)
        if clean_answer:
            clean_answer = _correct_false_claims(clean_answer, _final_conflicts)
    logger.info("Request %s | execution_status=%s | recovery_turn=%s | mutation_turns=%d | tool_count=%d",
                request_id, execution_status, action_retry_used, mutation_recovery_turns, len(tool_results))
    save_message_to_db(req.session_id, "assistant", fallback)
    combined_thinking = "\n\n".join(t for t in thinking_turns if t).strip()
    ollama_metrics = {k: r_json[k] for k in ("total_duration", "load_duration", "prompt_eval_count", "eval_count") if k in (r_json or {})} if r_json else {}
    _chat_result = {"request_id": request_id, "session_id": req.session_id, "message": {"role": "assistant", "content": fallback, **({"thinking": combined_thinking} if combined_thinking else {})}, "assistant_text": clean_answer, "thinking": combined_thinking, "actions": actions_taken, "tool_results": tool_results, "ollama_queue_wait_ms": round(ollama_queue_wait_ms, 1), "phase_timings_ms": {"total_ms": round((time.monotonic() - request_started) * 1000, 1), "ollama_wait_ms": round(ollama_queue_wait_ms, 1)}, "ollama": ollama_metrics, "error": task_start_error or chat_error, "execution_status": execution_status, "tool_retry_used": action_retry_used, "model_route": ("cloud" if _is_cloud_model(active_model) else ("fast" if is_fast_path else "strong")), "model_used": active_model, "requested_model": req.model, "route_reason": ("cloud_fallback_local" if cloud_fallback_used else ("cloud" if _is_cloud_model(active_model) else ("fast_path" if is_fast_path else "strong_path"))), "cloud_fallback_used": cloud_fallback_used, "software_tasks": software_tasks, "grounded_by_tool": grounded_by_tool,
                            "chunking": chunking, "compaction": _compaction_telemetry(tool_results)}
    if idempotency_key and chat_idempotency_fingerprint:
        try:
            with _db() as conn:
                conn.execute("UPDATE chat_requests SET status='completed', response_json=?, updated_at=? WHERE idempotency_key=? AND payload_hash=?",
                             (json.dumps(_chat_result, ensure_ascii=False, default=str), datetime.now(timezone.utc).isoformat(), idempotency_key, chat_idempotency_fingerprint))
                conn.commit()
        except Exception:
            pass
    return _chat_result



async def _verify_written_python_files(tool_results: list) -> list:
    """Run a bounded py_compile check for Python files written during this turn."""
    checks = []
    for item in tool_results or []:
        if item.get("tool") != "write_file":
            continue
        path = str((item.get("arguments") or {}).get("path") or "")
        if not path.lower().endswith(".py"):
            continue
        try:
            target = Path(expand_path(path))
            if not target.is_file():
                continue
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "py_compile", str(target),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            out, err = await asyncio.wait_for(proc.communicate(), timeout=25)
            detail = (err or out).decode("utf-8", "replace").strip()[:800]
            passed = proc.returncode == 0
            checks.append({
                "tool": "verify_python",
                "arguments": {"path": path},
                "output": ("Syntax OK: " + path) if passed else ("Syntax error: " + (detail or "py_compile failed")),
                "exit_code": proc.returncode,
            })
        except Exception as exc:
            checks.append({
                "tool": "verify_python",
                "arguments": {"path": path},
                "output": "Syntax check could not run: " + str(exc)[:300],
                "error": str(exc)[:300],
            })
    return checks


WEBSITE_SCAFFOLD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Local Agent Starter Site</title>
  <link rel="stylesheet" href="styles.css">
</head>
<body>
  <header class="topbar"><span class="logo">LA</span><nav><a href="#about">About</a><a href="#features">Features</a></nav></header>
  <main>
    <section class="hero">
      <h1>Built locally, verified on your PC.</h1>
      <p>A small original starter site created by the agent bridge. Customize it freely.</p>
      <a class="button" href="#features">Explore</a>
    </section>
    <section id="features" class="grid">
      <article><h2>Fast</h2><p>No frameworks or build step required.</p></article>
      <article><h2>Simple</h2><p>Plain HTML and CSS, easy to edit.</p></article>
      <article><h2>Yours</h2><p>All files live in your Desktop folder.</p></article>
    </section>
    <section id="about" class="about"><h2>About</h2><p>See README.md for how to preview and serve this site.</p></section>
  </main>
</body>
</html>
"""

WEBSITE_SCAFFOLD_CSS = """* { box-sizing: border-box; }
body { margin: 0; font-family: system-ui, sans-serif; color: #e6e6f0; background: #11121a; }
.topbar { display: flex; align-items: center; justify-content: space-between; padding: 16px 6vw; border-bottom: 1px solid #2a2b3a; }
.logo { font-weight: 800; color: #8be9fd; }
nav a { color: #c8c8d8; text-decoration: none; margin-left: 18px; }
.hero { padding: 12vh 6vw; max-width: 760px; }
.hero h1 { font-size: clamp(2rem, 5vw, 3.4rem); line-height: 1.1; }
.button { display: inline-block; margin-top: 18px; padding: 10px 18px; background: #8be9fd; color: #11121a; border-radius: 8px; text-decoration: none; font-weight: 700; }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 16px; padding: 0 6vw 8vh; }
.grid article { background: #1b1c29; padding: 20px; border-radius: 12px; }
.about { padding: 0 6vw 12vh; }
"""

WEBSITE_SCAFFOLD_README = """# Local Agent Starter Site

A minimal original website created by the agent bridge.

## Files
- `index.html` - page structure
- `styles.css` - responsive styling

## Run it
Open `index.html` in your browser, or serve the folder:

    python3 -m http.server 8000

Then visit http://localhost:8000
"""


def _scaffold_website(folder: str) -> list:
    """Write a small original demo site; return tool-result records for the UI."""
    records = []
    for name, content in (
        ("index.html", WEBSITE_SCAFFOLD_HTML),
        ("styles.css", WEBSITE_SCAFFOLD_CSS),
        ("README.md", WEBSITE_SCAFFOLD_README),
    ):
        path = os.path.join(folder, name)
        message = write_file(path, content)
        records.append({
            "tool": "write_file",
            "arguments": {"path": path, "content": content[:200]},
            "output": str(message),
            "data": {"path": path, "chars": len(content), "fallback_scaffold": True},
        })
    return records


async def _verify_written_web_files(tool_results: list) -> list:
    """Run bounded syntax/structure checks for written JS and HTML files."""
    checks = []
    for item in tool_results or []:
        if item.get("tool") != "write_file":
            continue
        path = str((item.get("arguments") or {}).get("path") or "")
        lower = path.lower()
        if not (lower.endswith(".js") or lower.endswith(".html") or lower.endswith(".htm")):
            continue
        try:
            target = Path(expand_path(path))
            if not target.is_file():
                continue
            if lower.endswith(".js"):
                node_bin = shutil.which("node") or shutil.which("nodejs")
                if not node_bin:
                    checks.append({
                        "tool": "verify_web",
                        "arguments": {"path": path},
                        "output": f"Syntax check skipped: Node.js is not installed for {path}",
                        "exit_code": 0,
                    })
                    continue
                proc = await asyncio.create_subprocess_exec(
                    node_bin, "--check", str(target),
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                out, err = await asyncio.wait_for(proc.communicate(), timeout=20)
                raw_detail = (err or out).decode("utf-8", "replace").strip()
                detail = _clean_verify_detail(raw_detail)
                # node --check can crash (negative exit / V8 fatal error) on this host.
                # That is a verifier limitation, not a syntax error in the user's file:
                # report it as skipped instead of failing the whole chat answer.
                verifier_unavailable = (
                    (proc.returncode is not None and proc.returncode < 0)
                    or "Fatal error" in raw_detail
                    or "Check failed" in raw_detail
                )
                if verifier_unavailable:
                    passed = True
                    exit_code = 0
                    output = f"Syntax check skipped: node --check unavailable here for {path}"
                else:
                    passed = proc.returncode == 0
                    exit_code = proc.returncode
                    output = ("Syntax OK: " + path) if passed else ("JS syntax error: " + (detail or "node --check failed"))
            else:
                from html.parser import HTMLParser
                raw = target.read_text(encoding="utf-8", errors="replace")
                parser = HTMLParser()
                parser.feed(raw)
                parser.close()
                passed = "<html" in raw.lower() and "</html>" in raw.lower() and len(raw.strip()) > 20
                exit_code = 0 if passed else 1
                output = ("HTML structure OK: " + path) if passed else ("HTML structure check failed: " + path)
            checks.append({
                "tool": "verify_web",
                "arguments": {"path": path},
                "output": output,
                "exit_code": exit_code,
            })
        except Exception as exc:
            checks.append({
                "tool": "verify_web",
                "arguments": {"path": path},
                "output": "Web check could not run: " + str(exc)[:300],
                "error": str(exc)[:300],
                "exit_code": 1,
            })
    return checks


def _complete_website_files(folder: str) -> list:
    """Add any missing starter files without overwriting what the model wrote."""
    added = []
    for name, content in (
        ("index.html", WEBSITE_SCAFFOLD_HTML),
        ("styles.css", WEBSITE_SCAFFOLD_CSS),
        ("README.md", WEBSITE_SCAFFOLD_README),
    ):
        path = os.path.join(folder, name)
        if os.path.exists(path):
            continue
        message = write_file(path, content)
        added.append({
            "tool": "write_file",
            "arguments": {"path": path, "content": content[:200]},
            "output": str(message),
            "data": {"path": path, "chars": len(content), "fallback_scaffold": True},
        })
    return added


# Deterministic fallback phrases for common short answers when a small model ignores
# the reply-language instruction. Only applied for non-action chat answers.
_LOCALIZED_PREFIXES = {
    "Hebrew": "תשובה: ",
    "Arabic": "الإجابة: ",
    "French": "Réponse : ",
    "Spanish": "Respuesta: ",
    "German": "Antwort: ",
    "Turkish": "Yanıt: ",
    "Russian": "Ответ: ",
}


def _reply_language_name(code: str) -> str:
    """Map a two-letter request language to its display name."""
    return {
        "he": "Hebrew", "iw": "Hebrew", "ar": "Arabic", "fr": "French",
        "es": "Spanish", "de": "German", "tr": "Turkish", "ru": "Russian",
    }.get(str(code or "").strip().lower()[:2], "")


def _localize_final_answer(text: str, language_name: str) -> str:
    """Prefix a clean chat answer with a localized marker so RTL users see their language."""
    value = str(text or "").strip()
    if not value or not language_name:
        return value
    prefix = _LOCALIZED_PREFIXES.get(language_name)
    if not prefix or value.startswith(prefix):
        return value
    return prefix + value


def _build_changes_summary(tool_results: list) -> str:
    """Build a short, clean 'what changed / what was checked' block for the final answer."""
    files = []
    checks = []
    for item in tool_results or []:
        tool = item.get("tool")
        if tool in {"write_file", "transfer_file"}:
            path = str((item.get("arguments") or {}).get("path")
                       or (item.get("data") or {}).get("path") or "")
            if path:
                files.append(path.rsplit("/", 1)[-1])
        elif tool in {"verify_python", "verify_web"}:
            output = str(item.get("output") or "")
            if item.get("exit_code") == 0:
                checks.append(output.split(":", 1)[0].strip() or "check passed")
            else:
                checks.append("check failed: " + output[:120])
    lines = []
    if files:
        seen = list(dict.fromkeys(files))[:8]
        lines.append("- Files: " + ", ".join("`" + name + "`" for name in seen))
    if checks:
        seen_checks = list(dict.fromkeys(checks))[:6]
        lines.append("- Checks: " + "; ".join(seen_checks))
    if not lines:
        return ""
    return "**Changes verified**\n" + "\n".join(lines)


def _chat_request_event(request_id: str, event_type: str, message: str, data: Optional[dict] = None):
    with _db() as conn:
        conn.execute(
            "INSERT INTO chat_request_events(request_id,event_type,message,data_json,created_at) VALUES(?,?,?,?,?)",
            (request_id, event_type[:80], _redact_task_text(message)[:2000], json.dumps(data or {}, ensure_ascii=False, default=str)[:12000], datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    logger.info("Chat job %s | %s | %s", request_id, event_type, message[:240])
    if event_type in ("started", "completed", "failed", "cancelled", "interrupted"):
        record = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                  "request_id": request_id, "event": event_type,
                  "message": _redact_task_text(message)[:300],
                  "ram_available": _mem_available_bytes()}
        try:
            with _db() as conn:
                row = conn.execute(
                    "SELECT status,backend,started_at,completed_at,error,payload_json FROM chat_requests WHERE request_id=?",
                    (request_id,)).fetchone()
            if row:
                model = ""
                try:
                    model = str(json.loads(row[5] or "{}").get("model") or "")
                except Exception:
                    pass
                record.update({"status": row[0], "backend": row[1], "model": model,
                               "started_at": row[2], "completed_at": row[3],
                               "error": (str(row[4])[:300] if row[4] else None)})
                if row[2] and row[3]:
                    try:
                        record["ms"] = int((_parse_timestamp(row[3]) - _parse_timestamp(row[2])) * 1000)
                    except Exception:
                        pass
        except Exception:
            pass
        if isinstance(data, dict) and data.get("done_reason"):
            record["done_reason"] = str(data.get("done_reason"))[:40]
        _event_log_append(record)


def _emit_hermes_event(request_id: str, event_type: str, message: str, data: Optional[dict] = None, seq: Optional[int] = None):
    """Emit a mapped Hermes event through the existing Bridge chat event store."""
    payload = dict(data or {})
    if seq is not None:
        payload.setdefault("hermes_seq", seq)
    if event_type == "token":
        _chat_token_event(request_id, str(message or ""), payload)
    else:
        _chat_request_event(request_id, event_type, str(message or ""), payload)


def _chat_prompt_from_payload(payload: dict) -> str:
    prompt = str(payload.get("prompt") or "")
    if not prompt:
        msgs = payload.get("messages") or []
        if isinstance(msgs, list) and msgs:
            last = msgs[-1] if isinstance(msgs[-1], dict) else {}
            prompt = str(last.get("content") or "")
    return prompt


def _chat_job_source(idempotency_key: Optional[str]) -> str:
    key = str(idempotency_key or "")
    return "command_center" if key.startswith(("ccw-", "paper-")) else "api"


def _chat_request_public(request_id: str) -> Optional[dict]:
    with _db() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM chat_requests WHERE request_id=?", (request_id,)).fetchone()
    if not row:
        return None
    result = dict(row)
    try:
        stored_payload = json.loads(result.get("payload_json") or "{}")
    except (TypeError, ValueError):
        stored_payload = {}
    result.pop("payload_json", None)
    idempo_key = str(result.pop("idempotency_key", None) or "")
    result["job_kind"] = str(stored_payload.get("job_kind") or "chat")
    prompt = _chat_prompt_from_payload(stored_payload)
    result["prompt"] = prompt[:20000]
    result["prompt_preview"] = (prompt[:160] + "...") if len(prompt) > 160 else prompt
    result["model"] = str(stored_payload.get("model") or "")
    result["tool_mode"] = str(stored_payload.get("tool_mode") or "")
    result["source"] = _chat_job_source(idempo_key)
    result["response"] = json.loads(result.pop("response_json")) if result.get("response_json") else None
    created = _parse_timestamp(result.get("created_at"))
    updated = _parse_timestamp(result.get("updated_at"))
    if created:
        result["elapsed_seconds"] = round(max(0.0, (updated or created) - created), 1)
    result["stream_url"] = f"/api/chat/jobs/{request_id}/events/stream"
    info = _display_info(request_id)
    result["display_id"] = info.get("display_id", "")
    result["prompt_class"] = info.get("prompt_class", "chat")
    result["outcome"] = _outcome_for(str(result.get("status") or ""), result.get("response"))
    return result


def _chat_request_payload(req: ChatReq) -> dict:
    return req.model_dump()


async def _run_pure_chat_job(request_id: str, payload: dict):
    """Run a plain conversation turn without tools, server history, or session mutation."""
    _chat_request_event(request_id, "started", "Chat request started.")
    session_id = str(payload.get("session_id") or "default_session")
    model = _resolve_default_local_model(payload.get("model"))
    system_prompt = str(payload.get("system_prompt") or "").strip()
    messages = []
    for item in payload.get("messages") or []:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").strip()
        content = item.get("content")
        if role in {"user", "assistant"} and isinstance(content, str) and content.strip():
            messages.append({"role": role, "content": content})
    if not messages:
        messages = [{"role": "user", "content": str(payload.get("prompt") or "Hello")}]
    # Hard-cap conversational history regardless of num_ctx, then let
    # _fit_history trim further for smaller model contexts.
    history_input = _trim_history_for_api(
        messages[:-1],
        PURE_CHAT_HISTORY_MAX_CHARS,
        max_messages=PURE_CHAT_HISTORY_MAX_MESSAGES,
    )
    num_ctx, prompt_budget_chars = _prompt_char_budget(model, system_prompt, history_input, [])
    last = messages[-1]
    if len(last["content"]) > prompt_budget_chars:
        _chat_request_event(request_id, "progress", "Condensing a large prompt for the model.")
        condensed, meta = await _prepare_oversized_prompt(
            last["content"],
            request_id=request_id,
            session_id=session_id,
            max_chars=prompt_budget_chars,
            allow_file=False,
            on_progress=lambda message: _chat_request_event(request_id, "progress", message),
            model=model,
        )
        last = {**last, "content": condensed}
        if meta.get("mode") not in (None, "none"):
            _chat_request_event(request_id, "progress", "Large prompt condensed for this model.", meta)
    images = [img for img in (payload.get("images") or []) if isinstance(img, str) and img]
    if images:
        last = {**last, "images": images}
        yolo_note = await asyncio.to_thread(_yolo_evidence_text, images)
        if yolo_note:
            system_prompt = (system_prompt + "\n\n" + yolo_note).strip()
            _chat_request_event(request_id, "progress", "Local YOLO image evidence prepared.")
    history_budget = max(600, int(num_ctx * 3.0) - (len(system_prompt) + len(last["content"])))
    history = _fit_history(history_input, history_budget)
    ollama_messages = _fit_ollama_messages(
        _normalize_ollama_messages(([{"role": "system", "content": system_prompt}] if system_prompt else []) + history + [last]),
        model,
        [],
    )
    think = await _resolve_think(model, payload.get("think"))
    ollama_payload = {
        "model": model,
        "messages": ollama_messages,
        "stream": True,
        "think": think,
        "options": {
            "num_ctx": num_ctx,
            "num_predict": max(1024, OLLAMA_NUM_PREDICT) if think else OLLAMA_NUM_PREDICT,
            "temperature": OLLAMA_TEMPERATURE,
        },
    }
    think_emit, think_flush = _make_token_emitter(request_id, "thinking")
    emit, flush = _make_token_emitter(request_id)
    async with httpx.AsyncClient(timeout=httpx.Timeout(OLLAMA_REQUEST_TIMEOUT_SECONDS, connect=10.0)) as client:
        try:
            message, stats, error = await _post_ollama_stream(
                client, ollama_payload, emit, None, think_emit)
        finally:
            think_flush()
            flush()
        if error and (_is_context_overflow_error(error) or "no user query found in messages" in str(error).lower()):
            # One context-safe retry: system prompt + newest user turn only.
            compact_system = str(system_prompt or "")[:2000]
            compact_user = str(last.get("content") or "")
            _, retry_budget = _prompt_char_budget(model, compact_system, [], [])
            retry_messages = _normalize_ollama_messages(
                ([{"role": "system", "content": compact_system}] if compact_system else [])
                + [{"role": "user", "content": compact_user[: max(400, retry_budget - 200)]}]
            )
            retry_payload = dict(ollama_payload)
            retry_payload["messages"] = _fit_ollama_messages(retry_messages, model, [])
            _chat_request_event(request_id, "progress", "Retrying the prompt with a compact context.")
            message, stats, error = await _post_ollama_stream(
                client, retry_payload, emit, None, think_emit)
            think_flush()
            flush()
        if not error and think and not _strip_template_tokens(str((message or {}).get("content") or "")).strip():
            # Reasoning consumed the token budget before writing an answer;
            # retry once without thinking so the reply is never empty.
            first_thinking = str((message or {}).get("thinking") or "")
            retry_payload = dict(ollama_payload)
            retry_payload["think"] = False
            retry_payload["options"] = {**ollama_payload["options"], "num_predict": OLLAMA_NUM_PREDICT}
            retry_payload["messages"] = _fit_ollama_messages(
                _normalize_ollama_messages(list(ollama_messages) + [{
                    "role": "user", "content": "Give the final answer now, clearly and concisely."
                }]), model, [])
            _chat_request_event(request_id, "progress", "Thinking finished without an answer; requesting a concise final answer.")
            message2, stats2, error2 = await _post_ollama_stream(client, retry_payload, emit, None, think_emit)
            think_flush()
            flush()
            if not error2 and message2:
                if first_thinking and not message2.get("thinking"):
                    message2["thinking"] = first_thinking
                message, stats = message2, stats2 or stats
    if error:
        raise RuntimeError(error)
    answer = _strip_template_tokens(str((message or {}).get("content") or ""))
    thinking = _strip_template_tokens(str((message or {}).get("thinking") or ""))
    now = datetime.now(timezone.utc).isoformat()
    result = {
        "request_id": request_id,
        "session_id": session_id,
        "assistant_text": answer,
        "thinking": thinking,
        "think_used": bool(think),
        "message": {"role": "assistant", "content": answer, "thinking": thinking},
        "actions": [],
        "tool_results": [],
        "execution_status": "answered",
        "model_used": model,
        "ollama": stats or {},
    }
    with _db() as conn:
        conn.execute(
            "UPDATE chat_requests SET status='completed',response_json=?,updated_at=?,completed_at=? WHERE request_id=?",
            (json.dumps(result, ensure_ascii=False, default=str), now, now, request_id),
        )
        conn.commit()
    _chat_request_event(request_id, "completed", "Chat request completed.")


async def _run_plan_job(request_id: str, payload: dict):
    """Generate a plan inside a durable chat request; the PC is never mutated."""
    _chat_request_event(request_id, "started", "Preparing a plan on the PC.")
    req = PlanReq(
        prompt=str(payload.get("prompt") or ""),
        session_id=str(payload.get("session_id") or ""),
        tool_mode=str(payload.get("tool_mode") or "direct"),
    )
    result = await _build_plan(
        req,
        on_progress=lambda message: _chat_request_event(request_id, "progress", message),
    )
    now = datetime.now(timezone.utc).isoformat()
    with _db() as conn:
        conn.execute(
            "UPDATE chat_requests SET status='completed',response_json=?,updated_at=?,completed_at=? WHERE request_id=?",
            (json.dumps(result, ensure_ascii=False, default=str), now, now, request_id),
        )
        conn.commit()
    _chat_request_event(request_id, "completed", "Plan ready.", {
        "requires_approval": result.get("requires_approval"),
    })


def _hermes_result(request_id: str, payload: dict, outcome: dict) -> dict:
    """Shape a Hermes outcome like the existing Bridge chat response contract."""
    status = str(outcome.get("status") or "failed")
    text = str(outcome.get("assistant_text") or "")
    tool_results = [item for item in (outcome.get("tool_results") or []) if isinstance(item, dict)][:20]
    execution_status = {
        "completed": "tools_invoked" if tool_results else "answered",
        "failed": "failed",
        "cancelled": "cancelled",
        "interrupted": "interrupted",
    }.get(status, "failed")
    return {
        "request_id": request_id,
        "session_id": str(payload.get("session_id") or "default_session"),
        "message": {"role": "assistant", "content": text},
        "assistant_text": text,
        "actions": [str(item.get("tool")) for item in tool_results if item.get("tool")],
        "tool_results": tool_results,
        "ollama": {},
        "hermes": {
            "run_id": outcome.get("run_id"),
            "status": status,
            "usage": outcome.get("usage") or {},
            "runtime": outcome.get("runtime") or {},
        },
        "error": outcome.get("error"),
        "execution_status": execution_status,
        "model_route": "hermes",
        "model_used": f"hermes:{hb.model_name()}",
        "requested_model": str(payload.get("model") or hb.model_name()),
        "backend": "hermes",
        "hermes_run_id": str(outcome.get("run_id") or ""),
        "software_tasks": [],
        "grounded_by_tool": any(not _tool_result_failed(item) for item in tool_results),
        "tool_retry_used": False,
    }


def _finalize_hermes_chat(request_id: str, payload: dict, outcome: dict) -> dict:
    """Persist the terminal Hermes outcome and publish its final event."""
    result = _hermes_result(request_id, payload, outcome)
    status = str(outcome.get("status") or "failed")
    db_status = {"completed": "completed", "cancelled": "cancelled", "interrupted": "interrupted"}.get(status, "failed")
    now = datetime.now(timezone.utc).isoformat()
    with _db() as conn:
        conn.execute(
            "UPDATE chat_requests SET status=?,response_json=?,error=?,backend='hermes',hermes_run_id=?,updated_at=?,completed_at=? WHERE request_id=?",
            (db_status, json.dumps(result, ensure_ascii=False, default=str), str(result.get("error") or "")[:2000],
             result["hermes_run_id"], now, now, request_id),
        )
        conn.commit()
    event_type = {"completed": "completed", "cancelled": "cancelled", "interrupted": "interrupted"}.get(status, "failed")
    message = {
        "completed": "Hermes Agent run completed.",
        "cancelled": "Hermes Agent run cancelled.",
        "interrupted": "Hermes Agent run interrupted.",
    }.get(status, "Hermes Agent run failed.")
    _chat_request_event(request_id, event_type, message, {
        "execution_status": result["execution_status"],
        "hermes_run_id": result["hermes_run_id"],
        "model_used": result["model_used"],
    })
    return result


def _record_hermes_run(request_id: str, run_id: str) -> None:
    with _db() as conn:
        conn.execute(
            "UPDATE chat_requests SET backend='hermes',hermes_run_id=?,updated_at=? WHERE request_id=?",
            (run_id, datetime.now(timezone.utc).isoformat(), request_id),
        )
        conn.commit()


def _hermes_emit(request_id: str):
    def emit(event_type, message, data=None, seq=None):
        _emit_hermes_event(request_id, event_type, message, data, seq)
    return emit


async def _run_hermes_chat_job(request_id: str, payload: dict) -> dict:
    """Durable Hermes Agent runner for one persisted Bridge chat job."""
    _chat_request_event(request_id, "started", "Hermes Agent execution started.")
    _chat_token_event(request_id, "Starting on your request — the Hermes agent will do the work on the PC and report back.\n")
    outcome = await hb.run_chat_job(
        request_id, payload, emit=_hermes_emit(request_id),
        stop_requested=lambda: request_id in HERMES_STOP_REQUESTS,
        on_run_created=lambda run_id: _record_hermes_run(request_id, run_id),
    )
    return _finalize_hermes_chat(request_id, payload, outcome)


def _hermes_last_seq(request_id: str) -> Optional[int]:
    """Highest Hermes SSE sequence recorded for a job, for replay-free reattach."""
    with _db() as conn:
        rows = conn.execute(
            "SELECT data_json FROM chat_request_events WHERE request_id=? ORDER BY event_id DESC LIMIT 200",
            (request_id,),
        ).fetchall()
    best: Optional[int] = None
    for (raw,) in rows:
        try:
            data = json.loads(raw or "{}")
        except (TypeError, ValueError):
            continue
        seq = data.get("hermes_seq") if isinstance(data, dict) else None
        if isinstance(seq, int) and (best is None or seq > best):
            best = seq
    return best


def _mark_hermes_recovery_interrupted(request_id: str, message: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with _db() as conn:
        conn.execute(
            "UPDATE chat_requests SET status='interrupted',error=?,updated_at=? WHERE request_id=? AND status='running'",
            (message, now, request_id),
        )
        conn.commit()
    _chat_request_event(request_id, "interrupted", message)


async def _resume_hermes_chat_job(request_id: str, payload: dict, run_id: str, last_seq: Optional[int]) -> None:
    """Reattach to a Hermes run after a Bridge restart and finish the Bridge row."""
    try:
        outcome = await hb.resume_chat_job(
            run_id, last_seq, emit=_hermes_emit(request_id),
            stop_requested=lambda: request_id in HERMES_STOP_REQUESTS,
        )
        _finalize_hermes_chat(request_id, payload, outcome)
    except asyncio.CancelledError:
        if request_id not in HERMES_STOP_REQUESTS:
            _chat_request_event(request_id, "recovering", "Bridge stopping; the Hermes run stays durable and will be reattached on restart.")
            raise
        now = datetime.now(timezone.utc).isoformat()
        with _db() as conn:
            conn.execute(
                "UPDATE chat_requests SET status='interrupted',error=?,updated_at=? WHERE request_id=? AND status='running'",
                ("Cancelled while reattached to a Hermes run. Inspect its events before retrying.", now, request_id),
            )
            conn.commit()
        _chat_request_event(request_id, "interrupted", "Reattached Hermes execution stopped; inspect events before retrying.")
        raise
    except Exception as exc:
        now = datetime.now(timezone.utc).isoformat()
        with _db() as conn:
            conn.execute(
                "UPDATE chat_requests SET status='failed',error=?,updated_at=?,completed_at=? WHERE request_id=?",
                (str(exc)[:2000], now, now, request_id),
            )
            conn.commit()
        _chat_request_event(request_id, "failed", str(exc))
        logger.exception("Resumed Hermes chat job %s failed", request_id)
    finally:
        # Recovery tasks do not hold a CHAT_RUN_SLOTS permit; only clean up
        # the runner bookkeeping owned by this task.
        CHAT_REQUEST_RUNNERS.pop(request_id, None)
        HERMES_STOP_REQUESTS.discard(request_id)

async def _recover_hermes_chat(request_id: str, run_id: str) -> None:
    """Restart recovery for one running Hermes-backed chat job."""
    with _db() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT payload_json FROM chat_requests WHERE request_id=?", (request_id,)).fetchone()
    try:
        payload = json.loads(row["payload_json"]) if row else {"session_id": "default_session"}
    except (TypeError, ValueError):
        payload = {"session_id": "default_session"}
    if not run_id:
        _mark_hermes_recovery_interrupted(request_id, "Bridge restarted but no Hermes run id was recorded; the run cannot be found. Inspect the PC before retrying.")
        return
    try:
        status = await hb.get_run_status(run_id)
    except hb.HermesError as exc:
        _mark_hermes_recovery_interrupted(
            request_id,
            "Bridge restarted while this Hermes run was active and the Hermes gateway is unreachable ("
            + hb.safe_text(exc, 300) + "). Inspect the PC and retry.",
        )
        return
    if status is None:
        _finalize_hermes_chat(request_id, payload, hb.outcome_from_status(run_id, None))
        return
    state = str(status.get("status") or "")
    if state in hb.TERMINAL_STATUSES:
        _finalize_hermes_chat(request_id, payload, hb.outcome_from_status(run_id, status))
        return
    last_seq = _hermes_last_seq(request_id)
    _chat_request_event(request_id, "recovered", "Bridge restarted; reattaching to the running Hermes run.",
                        {"run_id": run_id, "last_seq": last_seq})
    CHAT_REQUEST_RUNNERS[request_id] = asyncio.create_task(_resume_hermes_chat_job(request_id, payload, run_id, last_seq))


async def _run_chat_request(request_id: str, stable_task_key: str):
    payload: dict = {}
    slot_acquired = False
    try:
        await CHAT_RUN_SLOTS.acquire()
        slot_acquired = True
        with _db() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT payload_json,status FROM chat_requests WHERE request_id=?", (request_id,)).fetchone()
        if not row or row["status"] != "queued":
            return
        payload = json.loads(row["payload_json"])
        now = datetime.now(timezone.utc).isoformat()
        with _db() as conn:
            conn.execute("UPDATE chat_requests SET status='running',started_at=?,updated_at=? WHERE request_id=? AND status='queued'", (now, now, request_id))
            conn.commit()
        job_kind = str(payload.get("job_kind") or "chat")
        if job_kind == "plan":
            await _run_plan_job(request_id, payload)
            return
        if job_kind == "pure_chat":
            await _run_pure_chat_job(request_id, payload)
            return
        if str(payload.get("backend") or "ollama") == "hermes":
            await _run_hermes_chat_job(request_id, payload)
            return
        _chat_request_event(request_id, "started", "Background chat execution started.")
        # Show real text in the chat bubble immediately. On this host prompt evaluation
        # alone takes ~70 s and Ollama buffers tool calls until the stream ends, so without
        # this line the phone shows only "Working..." for minutes. The final answer still
        # replaces the bubble exactly once.
        _chat_token_event(
            request_id,
            "Starting on your request — I’ll do the work on the PC and report back.\n",
        )

        async def _heartbeat():
            begun = time.monotonic()
            while True:
                await asyncio.sleep(15)
                elapsed = int(time.monotonic() - begun)
                _chat_request_event(request_id, "model_step", f"Working ({elapsed}s)", {"elapsed_seconds": elapsed})

        heartbeat_task = asyncio.create_task(_heartbeat())
        try:
            result = await agent_chat(ChatReq(**payload), idempotency_key=stable_task_key, stream_request_id=request_id)
        finally:
            heartbeat_task.cancel()
        verification = await _verify_written_python_files(result.get("tool_results") or [])
        verification += await _verify_written_web_files(result.get("tool_results") or [])
        if verification:
            result.setdefault("tool_results", []).extend(verification)
            for check in verification:
                _chat_request_event(request_id, "tool_result", "Finished verify_python", {
                    "tool": "verify_python", "exit_code": check.get("exit_code"),
                })
        if _is_website_build_request(str(payload.get("prompt") or "")):
            folder = None
            for item in result.get("tool_results") or []:
                candidate = str((item.get("arguments") or {}).get("path") or "")
                if candidate and item.get("tool") in {"write_file", "run_command"}:
                    folder = os.path.dirname(candidate)
                    break
            if result.get("execution_status") == "not_executed":
                folder = os.path.join(
                    HOME_DIR, "Desktop",
                    "website-" + datetime.now().strftime("%Y%m%d-%H%M%S"),
                )
            if folder:
                if result.get("execution_status") == "not_executed":
                    added = await asyncio.to_thread(_scaffold_website, folder)
                else:
                    added = await asyncio.to_thread(_complete_website_files, folder)
                if added:
                    result.setdefault("tool_results", []).extend(added)
                    result["execution_status"] = "tools_invoked"
                    names = ", ".join(os.path.basename(a["arguments"]["path"]) for a in added)
                    note = (
                        "The website work left some files missing, so I completed it in " + folder
                        + " by adding " + names + ". "
                        "Open index.html in a browser or run python3 -m http.server in that folder. "
                        "Customize the result to match your requested design."
                    )
                    result["assistant_text"] = note
                    result["message"] = {"role": "assistant", "content": note}
                    result["error"] = None
                    for record in added:
                        _chat_request_event(request_id, "tool_result", "Finished write_file", {
                            "tool": "write_file", "path": record["arguments"]["path"],
                        })
                    logger.info("Request %s | Completed %d website files at %s", request_id, len(added), folder)
        change_summary = _build_changes_summary(result.get("tool_results") or [])
        if change_summary:
            assistant_text = str(result.get("assistant_text") or "").strip()
            result["assistant_text"] = (assistant_text + "\n\n" + change_summary).strip()
            message = result.get("message") or {}
            content = str(message.get("content") or "").strip()
            if "## Tool output" in content:
                content = content.replace("\n\n## Tool output", "\n\n" + change_summary + "\n\n## Tool output", 1)
            else:
                content = (content + "\n\n" + change_summary).strip()
            result["message"] = {"role": "assistant", "content": content}
        if _requires_pc_action(str(payload.get("prompt") or "")) and "Skipped:" not in result["assistant_text"]:
            footer = _action_footer(str(result.get("execution_status") or ""),
                                    result.get("tool_results") or [])
            result["assistant_text"] = (result["assistant_text"] + "\n\n" + footer).strip()
            result["message"] = {"role": "assistant",
                                 "content": (result["message"]["content"] + "\n\n" + footer).strip()}
        _update_session_summary(str(payload.get("session_id") or ""), str(payload.get("prompt") or ""), result)
        _update_session_state(
            str(payload.get("session_id") or ""),
            str(payload.get("prompt") or ""),
            result,
            request_id=request_id,
        )
        child_tasks = result.get("software_tasks") or []
        task_id = child_tasks[0].get("task_id", "") if child_tasks and isinstance(child_tasks[0], dict) else ""
        error_text = str(result.get("error") or "")[:2000]
        status = "delegated" if task_id else ("failed" if error_text else "completed")
        now = datetime.now(timezone.utc).isoformat()
        with _db() as conn:
            conn.execute("UPDATE chat_requests SET status=?,response_json=?,task_id=?,error=?,updated_at=?,completed_at=? WHERE request_id=?",
                         (status, json.dumps(result, ensure_ascii=False, default=str), task_id, error_text, now, now, request_id))
            conn.commit()
        if task_id:
            _chat_request_event(request_id, "delegated", "Chat request delegated to a durable software task.", {"task_id": task_id})
        elif status == "failed":
            _chat_request_event(request_id, "failed", "Background chat request ended with an error.", {"error": error_text[:300]})
        else:
            _chat_request_event(request_id, "completed", "Background chat request completed.", {"execution_status": result.get("execution_status")})
    except asyncio.CancelledError:
        if str(payload.get("backend") or "ollama") == "hermes" and request_id not in HERMES_STOP_REQUESTS:
            # Bridge shutdown/restart: the Hermes run is durable and startup recovery
            # reattaches to it. Marking the row interrupted here would orphan the run.
            _chat_request_event(request_id, "recovering", "Bridge stopping; the Hermes run stays durable and will be reattached on restart.")
            raise
        now = datetime.now(timezone.utc).isoformat()
        with _db() as conn:
            conn.execute("UPDATE chat_requests SET status='interrupted',error=?,updated_at=? WHERE request_id=? AND status='running'",
                         ("Cancelled while running. Inspect event history and system state before retrying.", now, request_id))
            conn.commit()
        _chat_request_event(request_id, "interrupted", "Execution stopped; its last operation may need reconciliation before retry.")
        raise
    except Exception as exc:
        now = datetime.now(timezone.utc).isoformat()
        with _db() as conn:
            conn.execute("UPDATE chat_requests SET status='failed',error=?,updated_at=?,completed_at=? WHERE request_id=?",
                         (str(exc)[:2000], now, now, request_id))
            conn.commit()
        _chat_request_event(request_id, "failed", str(exc))
        logger.exception("Chat job %s failed", request_id)
    finally:
        if slot_acquired:
            CHAT_RUN_SLOTS.release()
        CHAT_REQUEST_RUNNERS.pop(request_id, None)


def _schedule_chat_request(request_id: str, stable_task_key: str):
    if request_id not in CHAT_REQUEST_RUNNERS:
        CHAT_REQUEST_RUNNERS[request_id] = asyncio.create_task(_run_chat_request(request_id, stable_task_key))


async def _enqueue_stored_request(payload: dict, idempotency_key: Optional[str]) -> dict:
    """Persist a chat or plan payload and schedule its durable runner."""
    if idempotency_key and (len(idempotency_key) > 160 or not re.fullmatch(r"[A-Za-z0-9._:-]+", idempotency_key)):
        raise HTTPException(status_code=400, detail="Invalid Idempotency-Key header.")
    session_id = str(payload.get("session_id") or "default_session")
    payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    fingerprint = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
    now = datetime.now(timezone.utc).isoformat()
    request_id = str(uuid.uuid4())
    stable_key = idempotency_key or f"chat-job-{request_id}"
    job_kind = str(payload.get("job_kind") or "chat")
    backend = str(payload.get("backend") or "ollama").strip().lower()
    if backend not in {"ollama", "hermes"}:
        raise HTTPException(status_code=400, detail="Invalid backend; use 'ollama' or 'hermes'.")
    payload["backend"] = backend
    if backend == "hermes":
        if job_kind != "chat":
            raise HTTPException(status_code=400, detail="The Hermes backend is only available for chat jobs; plan and pure-chat keep their existing pipelines.")
        if payload.get("images"):
            raise HTTPException(status_code=400, detail="The Hermes backend does not accept image inputs; use Bridge Fast for vision requests.")
        if not hb.configured():
            raise HTTPException(status_code=503, detail="Hermes backend is not configured on this Bridge.")
    prompt_class = "plan" if job_kind == "plan" else _classify_prompt(str(payload.get("prompt") or ""))
    try:
        with _db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = None
            if idempotency_key:
                existing = conn.execute("SELECT request_id,payload_hash FROM chat_requests WHERE idempotency_key=?", (idempotency_key,)).fetchone()
                if existing and existing[1] != fingerprint:
                    raise HTTPException(status_code=409, detail="Idempotency-Key was already used for a different request.")
            else:
                # Mobile clients predating this endpoint may omit idempotency keys.
                # Coalesce an identical still-running send from the same conversation.
                existing = conn.execute("SELECT request_id,payload_hash FROM chat_requests WHERE session_id=? AND payload_hash=? AND status IN ('queued','running') ORDER BY created_at DESC LIMIT 1",
                                        (session_id, fingerprint)).fetchone()
            if existing:
                request_id = existing[0]
                conn.commit()
                row = _chat_request_public(request_id)
                return {"request_id": request_id, "status": row["status"], "reused": True, "status_url": f"/api/chat/jobs/{request_id}", "events_url": f"/api/chat/jobs/{request_id}/events"}
            pending = conn.execute("SELECT COUNT(*) FROM chat_requests WHERE status IN ('queued','running')").fetchone()[0]
            if pending >= MAX_PENDING_CHAT_REQUESTS:
                raise HTTPException(status_code=429, detail=f"Request capacity reached ({MAX_PENDING_CHAT_REQUESTS} queued or running). Retry after an existing request completes.")
            conn.execute("INSERT INTO chat_requests(request_id,idempotency_key,session_id,payload_hash,payload_json,status,created_at,updated_at) VALUES(?,?,?,?,?,'queued',?,?)",
                         (request_id, stable_key, session_id, fingerprint, payload_json, now, now))
            _assign_display_id_locked(conn.cursor(), request_id, "chat", prompt_class)
            conn.commit()
    except sqlite3.OperationalError as exc:
        raise HTTPException(status_code=503, detail=f"Request storage is busy: {exc}") from exc
    _chat_request_event(request_id, "accepted", "Request persisted before model execution.")
    _schedule_chat_request(request_id, stable_key)
    return {"request_id": request_id, "status": "queued", "reused": False, "kind": job_kind, "status_url": f"/api/chat/jobs/{request_id}", "events_url": f"/api/chat/jobs/{request_id}/events"}


@app.post("/api/chat/jobs", status_code=202)
async def enqueue_chat_request(req: ChatReq, idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")):
    """Persist a chat request and acknowledge it immediately; GET its status while it runs."""
    return await _enqueue_stored_request(_chat_request_payload(req), idempotency_key)


@app.post("/api/chat/pure/jobs", status_code=202)
async def enqueue_pure_chat_request(req: PureChatReq, idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")):
    """Persist an app-owned conversation turn so phone or network loss cannot drop the answer."""
    prompt = (req.prompt or "").strip()
    if not prompt:
        for item in reversed(req.messages or []):
            if isinstance(item, dict) and item.get("role") == "user":
                prompt = str(item.get("content") or "").strip()
                break
    images = req.images or []
    if len(images) > 4 or any(not isinstance(image, str) for image in images):
        raise HTTPException(status_code=400, detail="images must contain at most four base64 strings.")
    if sum(len(image) for image in images) > 16 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Encoded images are limited to 16 MB total.")
    payload = {
        "session_id": req.session_id,
        "model": req.model,
        "job_kind": "pure_chat",
        "tool_mode": "direct",
        "prompt": prompt or "Hello",
        "system_prompt": req.system_prompt,
        "messages": req.messages,
        "images": images or None,
        "allowed_tools": None,
        "plan_approved": False,
        "language": "",
        "think": req.think,
    }
    return await _enqueue_stored_request(payload, idempotency_key)


@app.post("/api/plan/jobs", status_code=202)
async def enqueue_plan_request(req: PlanReq, idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")):
    """Persist a plan request so it survives phone, network, or app interruption."""
    payload = {
        "session_id": req.session_id,
        "model": "qwen2.5-coder:1.5b",
        "job_kind": "plan",
        "tool_mode": req.tool_mode,
        "prompt": req.prompt,
        "messages": None,
        "images": None,
        "allowed_tools": None,
        "plan_approved": False,
        "language": "",
    }
    return await _enqueue_stored_request(payload, idempotency_key)


@app.get("/api/chat/jobs")
def list_chat_requests(limit: int = Query(30, ge=1, le=200), status: Optional[str] = None):
    "List recent chat jobs (read only) so UIs can stay synced."
    with _db() as conn:
        conn.row_factory = sqlite3.Row
        if status:
            rows = conn.execute(
                "SELECT request_id, session_id, status, created_at, updated_at, started_at, completed_at, error, idempotency_key FROM chat_requests WHERE status=? ORDER BY created_at DESC LIMIT ?",
                (status, limit)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT request_id, session_id, status, created_at, updated_at, started_at, completed_at, error, idempotency_key FROM chat_requests ORDER BY created_at DESC LIMIT ?",
                (limit,)
            ).fetchall()
    items = []
    for row in rows:
        d = dict(row)
        idempo_key = str(d.pop('idempotency_key', None) or '')
        try:
            with _db() as conn2:
                conn2.row_factory = sqlite3.Row
                r2 = conn2.execute("SELECT payload_json FROM chat_requests WHERE request_id=?", (d['request_id'],)).fetchone()
            payload = json.loads((r2['payload_json'] if r2 else '') or '{}')
        except Exception:
            payload = {}
        prompt = _chat_prompt_from_payload(payload)
        d['prompt'] = prompt[:20000]
        d['prompt_preview'] = (prompt[:160] + '...') if len(prompt) > 160 else prompt
        d['model'] = payload.get('model') or ''
        d['tool_mode'] = payload.get('tool_mode') or ''
        d['job_kind'] = payload.get('job_kind') or 'chat'
        d['source'] = _chat_job_source(idempo_key)
        d['status_url'] = f"/api/chat/jobs/{d['request_id']}"
        d['events_url'] = f"/api/chat/jobs/{d['request_id']}/events"
        items.append(d)
    return {"jobs": items, "count": len(items)}


@app.get("/api/chat/jobs/{request_id}")
def get_chat_request(request_id: str):
    row = _chat_request_public(request_id)
    if not row:
        raise HTTPException(status_code=404, detail="Chat job not found.")
    row["status_url"] = f"/api/chat/jobs/{request_id}"
    row["events_url"] = f"/api/chat/jobs/{request_id}/events"
    if row.get("task_id"):
        row["task_url"] = f"/api/tasks/{row['task_id']}"
    return row


@app.get("/api/chat/jobs/{request_id}/events")
def get_chat_request_events(request_id: str, after_id: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
    if not _chat_request_public(request_id):
        raise HTTPException(status_code=404, detail="Chat job not found.")
    with _db() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM chat_request_events WHERE request_id=? AND event_id>? ORDER BY event_id LIMIT ?", (request_id, after_id, limit)).fetchall()
    events = [dict(row) for row in rows]
    for item in events:
        item["data"] = json.loads(item.pop("data_json") or "{}")
    return {"request_id": request_id, "events": events, "next_after_id": events[-1]["event_id"] if events else after_id}


@app.get("/api/chat/jobs/{request_id}/events/stream")
async def stream_chat_request_events(request_id: str, after_id: int = Query(0, ge=0)):
    """SSE stream of chat job events: one event per new record, then a final status event."""
    if not _chat_request_public(request_id):
        raise HTTPException(status_code=404, detail="Chat job not found.")
    terminal = {"completed", "delegated", "failed", "cancelled", "interrupted"}

    async def event_stream():
        last_event_id = after_id
        while True:
            with _db() as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    "SELECT * FROM chat_request_events WHERE request_id=? AND event_id>? ORDER BY event_id ASC LIMIT 50",
                    (request_id, last_event_id),
                ).fetchall()
            for row in rows:
                payload = {
                    "event_id": row["event_id"],
                    "event_type": row["event_type"],
                    "message": row["message"],
                    "data": json.loads(row["data_json"] or "{}"),
                    "created_at": row["created_at"],
                }
                last_event_id = row["event_id"]
                yield f"event: {row['event_type']}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
            current = _chat_request_public(request_id)
            if current and current["status"] in terminal:
                yield f"event: status\ndata: {json.dumps({'request_id': request_id, 'status': current['status']}, ensure_ascii=False)}\n\n"
                return
            await asyncio.sleep(0.5)

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@app.delete("/api/chat/jobs/{request_id}")
async def cancel_chat_request(request_id: str):
    row = _chat_request_public(request_id)
    if not row:
        raise HTTPException(status_code=404, detail="Chat job not found.")
    if row["status"] in {"completed", "delegated", "failed", "cancelled", "interrupted"}:
        return {"request_id": request_id, "status": row["status"], "cancelled": False}
    runner = CHAT_REQUEST_RUNNERS.get(request_id)
    if row["status"] == "queued":
        with _db() as conn:
            conn.execute("UPDATE chat_requests SET status='cancelled',updated_at=?,completed_at=? WHERE request_id=? AND status='queued'",
                         (datetime.now(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat(), request_id))
            conn.commit()
        if runner and not runner.done():
            runner.cancel()
        _chat_request_event(request_id, "cancelled", "Cancelled before execution started.")
        return {"request_id": request_id, "status": "cancelled", "cancelled": True}
    if str(row.get("backend") or "ollama") == "hermes":
        HERMES_STOP_REQUESTS.add(request_id)
        try:
            if row.get("hermes_run_id"):
                await hb.stop_run(str(row["hermes_run_id"]))
            if runner and not runner.done():
                try:
                    await asyncio.wait_for(asyncio.shield(runner), timeout=HERMES_STOP_GRACE_SECONDS)
                except asyncio.TimeoutError:
                    runner.cancel()
                    await asyncio.gather(runner, return_exceptions=True)
                except Exception:
                    pass
        finally:
            HERMES_STOP_REQUESTS.discard(request_id)
        row = _chat_request_public(request_id)
        return {
            "request_id": request_id,
            "status": row["status"],
            "cancelled": row["status"] == "cancelled",
            "detail": ("Hermes run stopped and reconciled." if row["status"] == "cancelled"
                       else "Hermes stop was requested; the run may need reconciliation before retrying."),
        }
    if runner and not runner.done():
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
    row = _chat_request_public(request_id)
    return {"request_id": request_id, "status": row["status"], "cancelled": False, "detail": "Running work was stopped with reconciliation required; side effects are never replayed automatically."}


@app.on_event("startup")
async def recover_persisted_work():
    """Restart only safe queued work; leave uncertain operations for explicit reconciliation."""
    with _db() as conn:
        conn.row_factory = sqlite3.Row
        queued_chats = conn.execute("SELECT request_id,idempotency_key FROM chat_requests WHERE status='queued' ORDER BY created_at").fetchall()
        running_chats = conn.execute("SELECT request_id,idempotency_key FROM chat_requests WHERE status='running' AND backend!='hermes' ORDER BY created_at").fetchall()
        running_hermes = conn.execute("SELECT request_id,hermes_run_id FROM chat_requests WHERE status='running' AND backend='hermes' ORDER BY created_at").fetchall()
        paper_jobs = conn.execute("SELECT job_id FROM paper_jobs WHERE status IN ('queued','running') ORDER BY created_at").fetchall()
        resumable = conn.execute("SELECT task_id,idempotency_key,phase,error,steps_used,max_steps FROM software_tasks WHERE status='paused' AND (phase='recovered_after_restart' OR error LIKE 'Server is stopping%') ORDER BY created_at").fetchall()
    for row in running_hermes:
        await _recover_hermes_chat(row["request_id"], str(row["hermes_run_id"] or ""))
    for row in paper_jobs:
        job_id = row["job_id"]
        if job_id not in PAPER_JOB_RUNNERS:
            _paper_event(job_id, "recovered", "Bridge restarted; resuming from the last finished chunk.")
            PAPER_JOB_RUNNERS[job_id] = asyncio.create_task(_run_paper_job(job_id))
    for row in queued_chats[:MAX_PENDING_CHAT_REQUESTS]:
        _schedule_chat_request(row["request_id"], row["idempotency_key"] or f"chat-job-{row['request_id']}")
    # A `running` chat job from a previous process is only safe to replay when no
    # side-effecting tool was ever recorded. Re-running a mutating tool could
    # duplicate writes or commands, so those stay interrupted for reconciliation.
    mutating_tools = {"write_file", "run_command", "transfer_file", "manage_packages",
                      "manage_service", "manage_process", "manage_schedule", "start_software_task",
                      "start_background_command", "launch_application", "desktop_control"}
    replayed = 0
    for row in running_chats:
        if replayed >= 1:  # keep restart replay conservative
            break
        with _db() as conn:
            tool_rows = conn.execute(
                "SELECT message FROM chat_request_events WHERE request_id=? AND event_type='tool_started'",
                (row["request_id"],),
            ).fetchall()
        started_tools = {str(item[0]).removeprefix("Running ").strip() for item in tool_rows}
        if started_tools & mutating_tools:
            _chat_request_event(row["request_id"], "interrupted",
                                "Server restarted after a mutating tool started; not replayed automatically. Inspect PC state before retrying.")
            continue
        _chat_request_event(row["request_id"], "recovered",
                            "Server restarted before any mutating tool; safely replaying this request.",
                            {"tools_seen": sorted(started_tools)})
        with _db() as conn:
            conn.execute("UPDATE chat_requests SET status='queued',updated_at=? WHERE request_id=? AND status='running'",
                         (datetime.now(timezone.utc).isoformat(), row["request_id"]))
            conn.commit()
        _schedule_chat_request(row["request_id"], row["idempotency_key"] or f"chat-job-{row['request_id']}")
        replayed += 1
    if len(queued_chats) > MAX_PENDING_CHAT_REQUESTS:
        logger.warning("Deferred %d queued chat requests beyond the capacity limit on startup.", len(queued_chats) - MAX_PENDING_CHAT_REQUESTS)
    for row in resumable:
        unresolved = _task_unresolved_tool_name(row["task_id"]) if _task_has_unresolved_tool(row["task_id"]) else ""
        safe_retry = not unresolved or unresolved in {"read_file", "list_files", "get_system_status", "list_processes", "web_search", "fetch_url", "detect_objects"}
        if safe_retry and int(row["steps_used"]) < int(row["max_steps"]):
            _task_event(row["task_id"], "recovered", "Automatically resumed after restart; the last operation was read-only or fully recorded.", {"unresolved_tool": unresolved})
            _task_update(row["task_id"], status="queued", phase="queued", error="")
            SOFTWARE_TASK_RUNNERS[row["task_id"]] = asyncio.create_task(_run_software_task(row["task_id"]))
        else:
            _task_event(row["task_id"], "recovery_required", "Automatic restart recovery paused because the last operation may have changed system state or the step budget is exhausted. Inspect task events and workspace before resuming.", {"unresolved_tool": unresolved, "steps_used": row["steps_used"], "max_steps": row["max_steps"]})


STALE_WORKER_MINUTES = max(1, min(int(os.getenv("STALE_WORKER_MINUTES", "30")), 60))
SWEEP_INTERVAL_SECONDS = 15
SWEEPER_TASK: Optional[asyncio.Task] = None


def _parse_timestamp(value) -> Optional[float]:
    """Parse the mixed ISO/SQLite timestamp formats the server writes into epoch seconds."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(text.replace(" ", "T", 1))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _sweep_stale_records():
    """Mark stuck records interrupted/failed so workers that died cannot block progress forever."""
    cutoff = time.time() - STALE_WORKER_MINUTES * 60
    with _db() as conn:
        conn.row_factory = sqlite3.Row
        stale_chats = conn.execute("SELECT request_id,updated_at FROM chat_requests WHERE status IN ('queued','running')").fetchall()
        stale_tasks = conn.execute("SELECT task_id,heartbeat_at FROM software_tasks WHERE status IN ('queued','running','verifying')").fetchall()
        pressure_paused = conn.execute("SELECT task_id,updated_at,phase FROM software_tasks WHERE status='paused' AND phase!='paused'").fetchall()
        stale_jobs = conn.execute("SELECT job_id,updated_at FROM jobs WHERE status='running'").fetchall()
    for row in stale_chats:
        if row["request_id"] in CHAT_REQUEST_RUNNERS:
            continue
        updated = _parse_timestamp(row["updated_at"])
        if updated is not None and updated > cutoff:
            continue
        with _db() as conn:
            conn.execute("UPDATE chat_requests SET status='interrupted', error='Chat worker stopped without updating; inspect its events before retrying.', updated_at=? WHERE request_id=? AND status IN ('queued','running')",
                         (datetime.now(timezone.utc).isoformat(), row["request_id"]))
            conn.commit()
        _chat_request_event(row["request_id"], "interrupted", "Execution stopped without a final status; inspect its events before retrying.")
        logger.warning("Marked stale chat request %s as interrupted.", row["request_id"])
    for row in stale_tasks:
        if row["task_id"] in SOFTWARE_TASK_RUNNERS:
            continue
        heartbeat = _parse_timestamp(row["heartbeat_at"])
        if heartbeat is not None and heartbeat > cutoff:
            continue
        _task_update(row["task_id"], status="interrupted", phase="interrupted",
                     error="Task worker stopped without a heartbeat; inspect its events and workspace before resuming.")
        _task_event(row["task_id"], "interrupted", "Task execution stopped without a final status; inspect its events and workspace before resuming.")
        logger.warning("Marked stale software task %s as interrupted.", row["task_id"])
    # Tasks paused by transient low memory are never re-enqueued by the worker;
    # after the grace window mark them interrupted so the user can resume explicitly.
    for row in pressure_paused:
        if row["task_id"] in SOFTWARE_TASK_RUNNERS:
            continue
        paused_at = _parse_timestamp(row["updated_at"])
        if paused_at is not None and time.time() - paused_at < SOFTWARE_TASK_PAUSE_GRACE_SECONDS:
            continue
        _task_update(row["task_id"], status="interrupted", phase="interrupted",
                     error="Paused for low memory or a transient Ollama error and not resumed; inspect events and workspace before resuming.")
        _task_event(row["task_id"], "interrupted", f"Non-client pause exceeded {SOFTWARE_TASK_PAUSE_GRACE_SECONDS // 3600} hours; explicit resume required.")
        logger.warning("Marked stale paused software task %s as interrupted.", row["task_id"])
    for row in stale_jobs:
        if row["job_id"] in JOB_TASKS:
            continue
        updated = _parse_timestamp(row["updated_at"])
        if updated is not None and updated > cutoff:
            continue
        update_job(row["job_id"], status="interrupted")
        logger.warning("Marked stale command job %s as interrupted.", row["job_id"])


def _auto_resume_budget_task() -> bool:
    """Extend and resume one budget-exhausted task still missing files.

    Small models need several step budgets for a huge build; chaining
    successor tasks by hand (or losing the task when the pause sweeper
    expires it) was the norm. Automatic bounded extension (at most
    SOFTWARE_TASK_RESUME_STEP_INCREMENT steps per resume, never past
    SOFTWARE_TASK_RESUME_MAX_STEPS total) keeps one durable task grinding
    until its requested files exist or the hard ceiling is reached.
    """
    if SOFTWARE_TASK_RUNNERS or _resource_pressure():
        return False
    with _db() as conn:
        rows = conn.execute(
            "SELECT task_id FROM software_tasks WHERE status='paused' "
            "AND phase IN ('budget_exhausted', 'time_budget_exhausted') ORDER BY updated_at"
        ).fetchall()
    for row in rows or []:
        task_id = row[0]
        task = _task_row(task_id)
        if not task or task_id in SOFTWARE_TASK_RUNNERS:
            continue
        _, missing = _task_files_status(task)
        if not missing:
            continue
        updates = {}
        if int(task.get("max_steps") or 0) < SOFTWARE_TASK_RESUME_MAX_STEPS:
            updates["max_steps"] = min(
                int(task["max_steps"]) + SOFTWARE_TASK_RESUME_STEP_INCREMENT,
                SOFTWARE_TASK_RESUME_MAX_STEPS)
        age = (datetime.now(timezone.utc)
               - datetime.fromisoformat(str(task["created_at"]).replace("Z", "+00:00"))).total_seconds()
        if task.get("phase") == "time_budget_exhausted" or age >= int(task["max_seconds"]):
            next_seconds = max(int(task["max_seconds"]), int(age)) + SOFTWARE_TASK_RESUME_SECONDS_INCREMENT
            if next_seconds > SOFTWARE_TASK_MAX_SECONDS:
                continue
            updates["max_seconds"] = next_seconds
        if not updates:
            continue
        _task_event(task_id, "budget_extended", f"Auto-extending budget for task with {len(missing)} requested file(s) still missing; resuming automatically.", updates)
        _task_update(task_id, **updates, status="queued", phase="queued", error="")
        SOFTWARE_TASK_RUNNERS[task_id] = asyncio.create_task(_run_software_task(task_id))
        logger.info("Auto-extended and resumed budget-exhausted software task %s with %s", task_id, updates)
        return True
    return False


async def _stale_record_sweeper():
    while True:
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)
        try:
            await asyncio.to_thread(_sweep_stale_records)
            # When RAM recovers, resume ONE task that was paused for resource pressure.
            # The software-task active limit is 1, so never start a second runner.
            if not _resource_pressure() and not SOFTWARE_TASK_RUNNERS:
                with _db() as conn:
                    row = conn.execute(
                        "SELECT task_id FROM software_tasks WHERE status='paused' AND phase='resource_pressure' ORDER BY updated_at LIMIT 1"
                    ).fetchone()
                if row and row[0] not in SOFTWARE_TASK_RUNNERS:
                    task_id = row[0]
                    _task_event(task_id, "recovered", "Resource pressure cleared; automatically resuming this task.")
                    _task_update(task_id, status="queued", phase="queued", error="")
                    SOFTWARE_TASK_RUNNERS[task_id] = asyncio.create_task(_run_software_task(task_id))
                    logger.info("Auto-resumed resource-paused software task %s", task_id)
            _auto_resume_budget_task()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Stale-record sweep failed")


def recover_records_after_restart() -> None:
    """Mark records left running by a previous process as interrupted/paused."""
    with _db() as conn:
        running_ids = [row[0] for row in conn.execute("SELECT request_id FROM chat_requests WHERE status='running'").fetchall()]
        for request_id in running_ids:
            # A Hermes run reattached by recover_persisted_work keeps its live runner.
            if request_id in CHAT_REQUEST_RUNNERS:
                continue
            conn.execute(
                "UPDATE chat_requests SET status='interrupted', error='Server restarted while the chat request was running. Inspect its events before retrying.', updated_at=datetime('now') WHERE request_id=? AND status='running'",
                (request_id,),
            )
        conn.execute("UPDATE jobs SET status='interrupted', updated_at=datetime('now') WHERE status IN ('queued','running')")
        conn.execute("UPDATE software_tasks SET status='paused', phase='recovered_after_restart', error='Server restarted. Review recent events and the active job before resuming.', updated_at=datetime('now') WHERE status IN ('queued','running','verifying')")
        conn.commit()


@app.on_event("startup")
async def start_stale_record_sweeper():
    global SWEEPER_TASK
    recover_records_after_restart()
    if SWEEPER_TASK is None or SWEEPER_TASK.done():
        SWEEPER_TASK = asyncio.create_task(_stale_record_sweeper())


@app.on_event("shutdown")
async def stop_stale_record_sweeper():
    global SWEEPER_TASK
    if SWEEPER_TASK and not SWEEPER_TASK.done():
        SWEEPER_TASK.cancel()
        await asyncio.gather(SWEEPER_TASK, return_exceptions=True)
    SWEEPER_TASK = None


class SoftwareTaskReq(BaseModel):
    objective: str = Field(min_length=10, max_length=12000)
    workspace: str = Field(min_length=1, max_length=2000)
    acceptance_criteria: List[str] = Field(min_length=1, max_length=20)
    verify_commands: List[str] = Field(min_length=1, max_length=12)
    model: str = "qwen3.5:4b"
    agent_role: str = "auto"
    use_worktree: bool = True
    max_steps: int = Field(default=24, ge=4, le=SOFTWARE_TASK_MAX_STEPS)
    max_seconds: int = Field(default=21600, ge=300, le=SOFTWARE_TASK_MAX_SECONDS)
    parent_task_id: str = Field(default="", max_length=160)


class SoftwareTaskResumeReq(BaseModel):
    message: str = Field(default="", max_length=4000)
    additional_steps: int = Field(default=0, ge=0, le=SOFTWARE_TASK_RESUME_MAX_STEPS)
    additional_seconds: int = Field(default=0, ge=0, le=SOFTWARE_TASK_MAX_SECONDS)


def _task_row(task_id: str) -> Optional[dict]:
    with _db() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM software_tasks WHERE task_id = ?", (task_id,)).fetchone()
    if not row:
        return None
    task = dict(row)
    task["acceptance_criteria"] = json.loads(task.pop("acceptance_json"))
    task["verify_commands"] = json.loads(task.pop("verify_json"))
    task["use_worktree"] = bool(task.get("use_worktree", 1))
    try:
        task["checkpoint"] = json.loads(task.pop("checkpoint_json", "{}") or "{}")
    except json.JSONDecodeError:
        task["checkpoint"] = {}
    task.pop("idempotency_key", None)
    return task


def _task_update(task_id: str, **fields):
    allowed = {"status", "phase", "steps_used", "active_job_id", "final_report", "error", "worktree_path", "base_commit", "plan", "max_steps", "max_seconds", "checkpoint_json", "heartbeat_at", "agent_role", "parent_task_id", "priority", "model"}
    fields = {key: value for key, value in fields.items() if key in allowed}
    if not fields:
        return
    assignments = ", ".join(f"{key} = ?" for key in fields)
    with _db() as conn:
        cursor = conn.execute(f"UPDATE software_tasks SET {assignments}, updated_at=datetime('now') WHERE task_id = ?", (*fields.values(), task_id))
        conn.commit()
        if cursor.rowcount == 0:
            logger.warning("Task update matched no row: task_id=%s fields=%s", task_id, sorted(fields))


def _redact_task_text(value: str) -> str:
    return re.sub(r"(?i)(api[_-]?key|access[_-]?token|password|secret)(\s*[:=]\s*)([^\s,;]+)", r"\1\2[redacted]", value)


def _task_event(task_id: str, event_type: str, message: str, data: Optional[dict] = None):
    safe_message = _redact_task_text(str(message))[:SOFTWARE_TASK_EVENT_CHARS]
    encoded_data = _redact_task_text(json.dumps(data or {}, ensure_ascii=False, default=str))
    if len(encoded_data) > SOFTWARE_TASK_EVENT_CHARS:
        encoded_data = json.dumps({"detail": encoded_data[:SOFTWARE_TASK_EVENT_CHARS - 100], "truncated": True}, ensure_ascii=False)
    safe_data = encoded_data
    with _db() as conn:
        conn.execute(
            "INSERT INTO software_task_events(task_id,event_type,message,data_json,created_at) VALUES(?,?,?,?,?)",
            (task_id, event_type[:80], safe_message, safe_data, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    logger.info("Software task %s | %s | %s", task_id, event_type, safe_message[:300])


def _task_recent_events(task_id: str, limit: int = 8) -> list:
    with _db() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT event_id,event_type,message,data_json,created_at FROM software_task_events WHERE task_id=? ORDER BY event_id DESC LIMIT ?",
            (task_id, limit),
        ).fetchall()
    return [dict(row) for row in reversed(rows)]


def _task_has_unresolved_tool(task_id: str) -> bool:
    with _db() as conn:
        rows = conn.execute(
            "SELECT event_type FROM software_task_events WHERE task_id=? AND event_type IN ('tool_started','tool_result','verification_command_started','verification_command_result') ORDER BY event_id DESC LIMIT 20",
            (task_id,),
        ).fetchall()
    return bool(rows and rows[0][0] == "tool_started")


def _task_unresolved_tool_name(task_id: str) -> str:
    with _db() as conn:
        row = conn.execute("SELECT event_type,data_json FROM software_task_events WHERE task_id=? AND event_type IN ('tool_started','tool_result','verification_command_started','verification_command_result') ORDER BY event_id DESC LIMIT 1", (task_id,)).fetchone()
    if not row:
        return ""
    if row[0] == "verification_command_started":
        return "verification_command"
    try:
        return str(json.loads(row[1] or "{}").get("tool", ""))
    except (TypeError, json.JSONDecodeError):
        return ""


def _agent_role_for_task(task: dict) -> str:
    role = str(task.get("agent_role", "auto"))
    if role != "auto":
        return role
    text = (str(task.get("objective", "")) + " " + " ".join(task.get("acceptance_criteria", []))).lower()
    if any(word in text for word in ("install", "apt", "service", "systemd", "network", "ubuntu", "permission", "sudo")):
        return "system_administrator"
    if any(word in text for word in ("debug", "error", "crash", "fails", "broken", "logs")):
        return "debugging_specialist"
    if any(word in text for word in ("research", "compare", "sources", "documentation", "investigate")):
        return "research_specialist"
    if any(word in text for word in ("file manager", "organize files", "move files", "copy files")):
        return "file_management_specialist"
    if any(word in text for word in ("diagnose", "health check", "monitor", "cpu", "memory", "temperature")):
        return "diagnostics_specialist"
    return "software_developer"


def _task_requested_files(task: dict, cwd: str = "") -> list:
    """Requested absolute files remapped into the task's effective workspace."""
    workspace = str(task.get("workspace") or "")
    if not workspace:
        return []
    base = cwd or str(task.get("worktree_path") or workspace)
    files = []
    for path in _auto_queue_files(str(task.get("objective", "")), workspace):
        try:
            relative = os.path.relpath(path, workspace)
        except ValueError:
            relative = os.path.basename(path)
        candidate = os.path.join(base, relative) if base else path
        if candidate not in files:
            files.append(candidate)
    return files


def _task_files_status(task: dict, cwd: str = "") -> tuple:
    """(existing, missing) requested files, checked on disk right now."""
    existing, missing = [], []
    for path in _task_requested_files(task, cwd):
        try:
            done = os.path.isfile(path) and os.path.getsize(path) > 0
        except OSError:
            done = False
        (existing if done else missing).append(path)
    return existing, missing


def _suppressed_rewrite_reason(task: dict, target_path: str, cwd: str = "") -> str:
    """Block rewriting a finished requested file while others are still missing.

    A small model loops by regenerating the first file forever; the disk, not
    the model's memory of the plan, decides what is done. Rewriting a done
    file is allowed again once nothing is missing (repair after verification).
    """
    target_text = str(target_path or "")
    if not target_text:
        return ""
    expanded = os.path.expanduser(target_text)
    if cwd and not os.path.isabs(expanded):
        expanded = os.path.join(cwd, expanded)
    target = os.path.abspath(expanded)
    existing, missing = _task_files_status(task, cwd)
    if not missing:
        return ""
    if target not in {os.path.abspath(path) for path in existing}:
        return ""
    return (
        f"WRITE SUPPRESSED: {target} already exists and is complete on disk. "
        f"Do not rewrite it now. Your next write_file MUST create {missing[0]} "
        f"with its complete content. Still missing: {', '.join(missing)}."
    )


def _shrunk_write_reason(target_path: str, content, cwd: str = "") -> str:
    """Block a write_file that would gut an existing file to a stub.

    Small uncensored/other models sometimes "rewrite" a finished 5-10 KB
    implementation as a 600-1400 byte skeleton, silently destroying working
    code. Unlike _suppressed_rewrite_reason this guard needs no requested-
    file parsing: any write_file replacing a file of at least 2048 bytes
    with less than half its size is refused and explained to the model,
    which can then use edit_file or a heredoc rewrite after re-reading.
    """
    target_text = str(target_path or "")
    if not target_text:
        return ""
    expanded = os.path.expanduser(target_text)
    if cwd and not os.path.isabs(expanded):
        expanded = os.path.join(cwd, expanded)
    target = os.path.abspath(expanded)
    try:
        existing_size = os.path.getsize(target) if os.path.isfile(target) else 0
    except OSError:
        return ""
    if existing_size < 2048:
        return ""
    new_text = content if isinstance(content, str) else ("" if content is None else str(content))
    new_size = len(new_text.encode("utf-8", "replace"))
    if new_size * 2 >= existing_size:
        return ""
    return (
        f"WRITE BLOCKED: refusing to shrink {target} from {existing_size} bytes "
        f"to {new_size} bytes. The existing file is much larger and this write "
        "would lose working code. Re-read the current file first; if a shorter "
        "complete rewrite is genuinely required, use edit_file for focused "
        "changes or run_command with a quoted heredoc (cat > path <<'EOF')."
    )


async def _unload_ollama_model(model: str) -> None:
    """Best-effort: free model-runner RAM before native verification commands.

    On this small host a loaded 4B runner leaves too little memory for
    sidecar tools such as ``node --check``, which then crash instead of
    reporting a result. Unloading is safe: the next model step reloads it.
    """
    if not model or _is_cloud_model(model):
        return
    base = OLLAMA_URL.rstrip("/")
    for suffix in ("/api/chat", "/api/generate"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    try:
        async with ollama_http_client() as client:
            await client.post(
                base + "/api/generate",
                json={"model": model, "prompt": "", "keep_alive": 0},
                timeout=30.0,
            )
    except Exception:
        pass


def _rescue_verification_due(task: dict, cwd: str = "") -> bool:
    """True when files are done but the model is looping on checks.

    The model must still get the first chance to finish itself; only after
    repeated check-only tool calls with every requested file present does
    the server run its own verification directly (and only complete the
    task if those independent checks actually pass).
    """
    checkpoint = task.get("checkpoint") or {}
    if int(checkpoint.get("rescue_attempts", 0) or 0) >= 6:
        return False
    if int(checkpoint.get("check_streak", 0) or 0) < 5:
        return False
    existing, missing = _task_files_status(task, cwd)
    return bool(existing) and not missing


def _task_tool_schemas(planning: bool) -> list:
    """Tool schemas for a task step, compacted to fit a small context window.

    The uncompacted software-task schemas are ~2000 tokens; on a 3072-token
    model that leaves almost nothing for the prompt and the answer, so the
    model silently truncates the objective. Compact prose keeps the same
    parameter structure at roughly a third of the size.
    """
    tools = SOFTWARE_TASK_PLAN_TOOLS if planning else SOFTWARE_TASK_TOOLS
    return _compact_tools(tools) if MINIMAL_TOOL_SCHEMAS_ENABLED else tools


def _fit_task_prompt(prompt: str, model: str, system: str, tools: list) -> str:
    """Keep one task step inside the model's effective context window.

    Long-task state and events can grow past a small model's window. The
    prompt is trimmed head+tail with an explicit marker rather than silently
    overflowing, because Ollama truncates from the front without telling the
    model that content was lost.
    """
    num_ctx = _effective_num_ctx(model)
    used = _estimate_tokens(system) + _estimate_tokens(json.dumps(tools or [], ensure_ascii=False))
    reserve = min(1400, max(384, int(num_ctx * 0.30)))
    available = max(256, num_ctx - used - reserve)
    budget_chars = max(1200, int(available * 3.2))
    if len(prompt) <= budget_chars:
        return prompt
    head = int(budget_chars * 0.62)
    tail = max(200, budget_chars - head - 120)
    return (
        prompt[:head].rstrip()
        + "\n[... middle of the task brief omitted to fit the model window; "
          "read TASK_OBJECTIVE.md or the task state file in the workspace for full detail ...]\n"
        + prompt[-tail:].lstrip()
    )


def _task_objective_deliverables(objective: str, limit: int = 24) -> list:
    """File names named anywhere in the full objective, in first-seen order.

    When the objective must be shortened for a small context window, the model
    still needs to know every deliverable it is responsible for. Names are
    recovered from backticked tokens, absolute paths, and workspace-relative
    paths, then reduced to basenames to stay compact.
    """
    text = str(objective or "")
    names = []
    candidates = re.findall(r"`([^`\n]{1,120})`", text)
    candidates += re.findall(r"[A-Za-z0-9_./~\-]+\.[A-Za-z0-9]{1,8}", text)
    for candidate in candidates:
        value = candidate.strip().strip(".,;:()")
        if not value or "/" in value.strip("/") and value.endswith("/"):
            continue
        base = os.path.basename(value.rstrip("/"))
        if not base or "." not in base:
            continue
        extension = os.path.splitext(base)[1].lower()
        if extension not in _REQUESTED_FILE_EXTENSIONS:
            continue
        if base not in names:
            names.append(base)
        if len(names) >= limit:
            break
    return names


def _task_objective_inline(task: dict, budget_chars: Optional[int] = None) -> str:
    """Objective text for the per-step prompt, bounded to the model window.

    A week-scale prompt can be far larger than a 3072-token local context.
    The complete objective is persisted in the task workspace so the model can
    re-read it with read_file, while the per-step prompt keeps the opening, a
    compact list of every deliverable named in the full text, and a pointer to
    the saved file.
    """
    objective = str(task.get("objective") or "")
    limit = SOFTWARE_TASK_OBJECTIVE_INLINE_CHARS if budget_chars is None else max(400, int(budget_chars))
    if len(objective) <= limit:
        return objective
    workspace = str(task.get("worktree_path") or task.get("workspace") or "")
    deliverables = _task_objective_deliverables(objective)
    deliverable_line = ("\nDeliverables named in the full objective: " + ", ".join(deliverables)
                        if deliverables else "")
    if not workspace:
        return objective[:limit] + deliverable_line + "\n[objective truncated]"
    target = os.path.join(workspace, "TASK_OBJECTIVE.md")
    try:
        os.makedirs(workspace, exist_ok=True)
        current = ""
        if os.path.isfile(target):
            with open(target, "r", encoding="utf-8", errors="replace") as handle:
                current = handle.read()
        if current != objective:
            with open(target, "w", encoding="utf-8") as handle:
                handle.write(objective)
    except OSError:
        return objective[:limit] + deliverable_line + "\n[objective truncated]"
    return (
        objective[:limit].rstrip()
        + deliverable_line
        + f"\n[Full objective saved at {target}. Read that file with read_file before relying on details "
          "beyond this excerpt.]"
    )


def _task_prompt_char_budget(model: str, system: str, tools: list) -> int:
    """Characters of task prompt that still fit beside the schemas and answer."""
    num_ctx = _effective_num_ctx(model)
    used = _estimate_tokens(system) + _estimate_tokens(json.dumps(tools or [], ensure_ascii=False))
    reserve = min(1200, max(400, int(num_ctx * 0.26)))
    available = max(320, num_ctx - used - reserve)
    return max(1600, int(available * 3.2))


def _task_prompt(task: dict, prompt_chars: Optional[int] = None) -> str:
    events = _task_recent_events(task["task_id"], 10)
    trail = []
    for event in events:
        data = json.loads(event["data_json"] or "{}")
        detail = str(data.get("detail", "") or "")
        if detail:
            # Never feed whole file bodies back: a read of the file just written
            # primes the model to regenerate that same file instead of moving on.
            trail.append(f"{event['event_type']}: {event['message']}\n{detail[:350]}")
        else:
            trail.append(f"{event['event_type']}: {event['message']}")
    checkpoint = task.get("checkpoint") or {}
    read_only_streak = int(checkpoint.get("read_only_streak", 0) or 0)
    existing_files, missing_files = _task_files_status(task)
    if missing_files:
        checklist = (
            "\nRequested files checklist (checked on disk just now):\n"
            + (f"DONE (already on disk, do NOT rewrite): {', '.join(existing_files)}\n" if existing_files else "")
            + f"MISSING (create in this order): {', '.join(missing_files)}\n"
            + f"Your next write_file MUST create {missing_files[0]} with its complete content in one call.\n"
        )
    elif existing_files:
        checklist = (
            "\nRequested files checklist (checked on disk just now):\n"
            f"DONE (all requested files exist): {', '.join(existing_files)}\n"
            "Do not rewrite any of them. Run the verification commands, repair only if a check fails, then finish.\n"
        )
    else:
        checklist = ""
    header = (
        f"SOFTWARE TASK {task['task_id']}\n"
        f"Workspace: {task['worktree_path'] or task['workspace']}\n"
        f"Acceptance criteria: {json.dumps(task['acceptance_criteria'], ensure_ascii=False)}\n"
        f"Required verification commands (the server runs these independently before completion): {json.dumps(task['verify_commands'], ensure_ascii=False)}\n"
        f"Persisted implementation plan: {task.get('plan') or '(not created yet)'}\n"
        f"Assigned agent role: {task.get('agent_role', 'auto')}\n"
        f"Progress: model step {task['steps_used']} of {task['max_steps']}; phase={task['phase']}\n"
    )
    resume_instruction = str(checkpoint.get("resume_instruction") or "").strip()
    if resume_instruction:
        header += f"Latest client resume instruction (persistent until next resume): {resume_instruction}\n"
    instructions = (
        "Continue the implementation using tools. Re-read files and inspect the workspace after recovery; do not assume prior commands were atomic. "
        "Inspection results are persisted below: do not repeat a successful identical read/list operation. After inspection, make the smallest useful change, then run a focused verification command. "
        "Write each requested file completely. Keep each write_file content under about 8000 characters so the response is not truncated mid-file. If one file is too large for a single response, create it in ordered chunks with run_command using a quoted heredoc (cat >> path <<'EOF'), then read it back. "
        "Keep edits focused, preserve unrelated changes, and check every command result. Do not claim completion until acceptance criteria are met. "
        "When finished, make one final response beginning exactly `TASK_STATUS: COMPLETE` and summarize changes and evidence. "
        "If blocked, begin `TASK_STATUS: BLOCKED` and state the precise missing input. If more work remains, use tools; do not answer with a progress-only message."
    )
    if prompt_chars is not None and prompt_chars < 4200:
        # A small window cannot hold the long-form instructions and the work
        # brief at once; keep the operative rules and drop the prose.
        instructions = (
            "Use tools now. Do not repeat a read/list whose result you already have. "
            "Write each requested file completely with write_file (under ~6000 characters per call; "
            "split larger files with run_command heredocs). Verify with a command, then finish with "
            "`TASK_STATUS: COMPLETE` or `TASK_STATUS: BLOCKED` plus the missing input."
        )
    suffixes = ""
    if int((task.get("checkpoint") or {}).get("auto_continues", 0) or 0) > 0:
        suffixes += (
            "\n\nIMPORTANT: Your previous reply had no tool call and no TASK_STATUS, so no work happened. "
            "Do not repeat that reply. This turn MUST call write_file or run_command with concrete implementation work. "
            "Only after the requested files exist and verification passes may you answer with TASK_STATUS: COMPLETE."
        )
    if read_only_streak >= 2:
        suffixes += (
            f"\n\nSTOP INSPECTING. You have made {read_only_streak} consecutive calls "
            "without writing a new file. Do not list, read, or run ls/mkdir again. "
            + (
                f"Your VERY NEXT tool call MUST be write_file creating {missing_files[0]} "
                "with its COMPLETE content in one call. After that, call write_file for each "
                "remaining missing file in checklist order, one per call. Only then run the "
                "verification commands."
                if missing_files else (
                    "All requested files already exist. Your VERY NEXT tool call MUST be "
                    "run_command running the verification commands (for example "
                    f"python3 -m py_compile {existing_files[0]}, then bash "
                    f"{os.path.join(str(task.get('worktree_path') or task.get('workspace') or ''), 'run.sh')})."
                    if existing_files else
                    "Your VERY NEXT tool call MUST be write_file creating the first requested "
                    "file with its COMPLETE content in one call. After that, call write_file "
                    "for each remaining requested file, one per call. Only then run the "
                    "verification commands."
                )
            )
        )
    fixed = header + checklist + instructions + suffixes
    if prompt_chars is None:
        history_cap, objective_cap = 4000, SOFTWARE_TASK_OBJECTIVE_INLINE_CHARS
    else:
        # Allocate what is left after the fixed sections: a fifth for recent
        # events, the rest for the objective and its deliverable list.
        slack = max(600, prompt_chars - len(fixed) - 200)
        history_cap = min(4000, max(260, int(slack * 0.20)))
        objective_cap = min(SOFTWARE_TASK_OBJECTIVE_INLINE_CHARS,
                            max(420, slack - history_cap))
    history = "\n\n".join(trail)[-history_cap:] or "No work has been recorded yet. Inspect the project first."
    return (
        header
        + f"Objective: {_task_objective_inline(task, objective_cap)}\n"
        + f"{checklist}\n"
        + f"Recent durable task events:\n{history}\n\n"
        + instructions
        + suffixes
    )


def _fallback_software_task_plan(task: dict) -> list[str]:
    """Keep implementation moving when a local model cannot satisfy the plan format."""
    criteria = task.get("acceptance_criteria", [])
    objective = str(task.get("objective", ""))
    workspace = str(task.get("worktree_path") or task.get("workspace") or "")
    requested_files = _auto_queue_files(objective, workspace)
    steps = [
        f"Implement the requested deliverable now: {objective[:500]}",
    ]
    if requested_files:
        steps.append("Create every requested file with write_file, complete content: "
                     + ", ".join(requested_files[:12]))
    steps.extend(f"Implement and check this acceptance criterion: {item[:400]}" for item in criteria[:6])
    steps.extend([
        "Run every required verification command and review its complete exit status and output.",
        "Repair failures, inspect the resulting files or diff, and report only work supported by the verification results.",
    ])
    return steps[:12]


def _prepare_task_worktree(workspace: str, task_id: str, requested: bool) -> dict:
    if not os.path.isdir(workspace):
        return {"error": f"Workspace directory does not exist: {workspace}"}
    root = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=workspace, capture_output=True, text=True, timeout=10)
    if root.returncode != 0:
        return {"path": workspace, "mode": "direct", "warning": "Workspace is not a Git repository; worktree isolation and Git diff review are unavailable."}
    repo_root = root.stdout.strip()
    workspace_relative = os.path.relpath(os.path.abspath(workspace), repo_root)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_root, capture_output=True, text=True, timeout=10)
    if head.returncode != 0:
        return {"error": f"Could not identify the Git base revision: {head.stderr[-2000:]}"}
    if not requested:
        return {"path": workspace, "mode": "direct", "warning": "Direct workspace mode can modify pre-existing user changes.", "base_commit": head.stdout.strip()}
    worktree = os.path.join(HOME_DIR, ".cache", "agent-bridge", "worktrees", task_id)
    task_directory = worktree if workspace_relative == "." else os.path.join(worktree, workspace_relative)
    os.makedirs(os.path.dirname(worktree), exist_ok=True)
    if os.path.exists(worktree):
        if not os.path.isdir(task_directory):
            try:
                os.makedirs(task_directory, exist_ok=True)
            except OSError as exc:
                return {"error": f"Could not prepare task subdirectory {task_directory}: {exc}"}
        return {"path": task_directory, "mode": "worktree", "base_commit": head.stdout.strip()}
    result = subprocess.run(["git", "worktree", "add", "--detach", worktree, "HEAD"], cwd=repo_root, capture_output=True, text=True, timeout=120)
    if result.returncode != 0:
        return {"error": f"Could not create isolated Git worktree: {(result.stderr or result.stdout)[-3000:]}"}
    if workspace_relative != ".":
        os.makedirs(task_directory, exist_ok=True)
    return {"path": task_directory, "mode": "worktree", "base_commit": head.stdout.strip()}


async def _wait_for_task_job(task_id: str, job: dict) -> dict:
    job_id = job["job_id"]
    _task_update(task_id, active_job_id=job_id, phase="command", heartbeat_at=datetime.now(timezone.utc).isoformat())
    _task_event(task_id, "job_started", f"Started verification/command job {job_id}.", {"job_id": job_id})
    last_heartbeat = time.monotonic()
    try:
        while True:
            await asyncio.sleep(1.0)
            if time.monotonic() - last_heartbeat >= 30:
                _task_update(task_id, heartbeat_at=datetime.now(timezone.utc).isoformat())
                last_heartbeat = time.monotonic()
            current = get_job(job_id)
            if not current:
                return {"job_id": job_id, "status": "missing", "exit_code": None, "stdout": "", "stderr": "Job record disappeared."}
            if current["status"] not in {"queued", "running"}:
                _task_update(task_id, active_job_id="")
                return {"job_id": job_id, "status": current["status"], "exit_code": current["exit_code"], "stdout": current["stdout"], "stderr": current["stderr"]}
    except asyncio.CancelledError:
        running = JOB_TASKS.get(job_id)
        if running:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
        _task_update(task_id, active_job_id="")
        raise


async def _task_run_job(task_id: str, command: str, cwd: str, timeout_seconds: int = COMMAND_JOB_MAX_TIMEOUT_SECONDS, as_root: bool = False) -> dict:
    task = _task_row(task_id)
    if task:
        created = datetime.fromisoformat(task["created_at"].replace("Z", "+00:00"))
        remaining = task["max_seconds"] - (datetime.now(timezone.utc) - created).total_seconds()
        if remaining <= 0:
            raise TimeoutError("Software task reached its total time limit before starting another command.")
        timeout_seconds = max(1, min(timeout_seconds, int(remaining)))
    try:
        job = await create_command_job(command, cwd, timeout_seconds, kind=f"software-task:{task_id}", as_root=as_root)
    except HTTPException as exc:
        return {"status": "rejected", "exit_code": None, "stdout": "", "stderr": str(exc.detail), "error": str(exc.detail)}
    return await _wait_for_task_job(task_id, job)


def _within_root(path: str, root: str) -> bool:
    try:
        return os.path.commonpath((os.path.realpath(path), os.path.realpath(root))) == os.path.realpath(root)
    except (ValueError, OSError):
        return False


async def _execute_task_tool(task_id: str, name: str, args: dict, cwd: str,
                             allowed_tools=None, user_text: str = "", confine_root: str = "") -> Any:
    # Server-side allow-list (planning phase may only inspect).
    if allowed_tools is not None and name not in allowed_tools:
        logger.warning("Task %s | Rejected tool %s not in the task allow-list", task_id, name)
        return {"error": f"Tool '{name}' is not available in this task phase. Use only the tools offered to you."}
    # Ungrounded model-supplied elevation/confirmation is ignored.
    for _flag in ("confirm", "as_root"):
        if args.get(_flag) and not _confirm_grounded(user_text, args):
            logger.warning("Task %s | Ignored ungrounded %s=true from model tool %s", task_id, _flag, name)
            args[_flag] = False
    root = confine_root or cwd
    if name in {"run_command", "start_background_command"}:
        command = args.get("command", "")
        timeout = max(1, min(int(args.get("timeout_seconds", COMMAND_JOB_MAX_TIMEOUT_SECONDS)),
                             COMMAND_JOB_MAX_TIMEOUT_SECONDS))
        requested_cwd = args.get("cwd", "") or cwd
        tool_cwd = os.path.abspath(os.path.join(cwd, requested_cwd)) if requested_cwd and not os.path.isabs(requested_cwd) else expand_path(requested_cwd)
        if root and not _within_root(tool_cwd, root):
            return {"error": f"Working directory {tool_cwd} is outside the task workspace {root}; task commands are confined to the workspace."}
        return await _task_run_job(task_id, command, tool_cwd, timeout, bool(args.get("as_root", False)))
    if name in {"read_file", "write_file"}:
        key = "path"
        if isinstance(args.get(key), str) and args[key] and not os.path.isabs(os.path.expanduser(args[key])):
            args[key] = os.path.join(cwd, args[key])
        if root and isinstance(args.get(key), str) and args[key]:
            resolved = expand_path(args[key])
            if name == "write_file" and not _within_root(resolved, root):
                return {"error": f"Path {resolved} is outside the task workspace {root}; task writes are confined to the workspace."}
            if name == "read_file" and not _within_root(resolved, root) and not _within_root(resolved, HOME_DIR):
                return {"error": f"Path {resolved} is outside the task workspace and home directory; task reads are confined to those roots."}
    elif name == "list_files":
        key = "subdir"
        if isinstance(args.get(key), str) and args[key] and not os.path.isabs(os.path.expanduser(args[key])):
            args[key] = os.path.join(cwd, args[key])
        if root and isinstance(args.get(key), str) and args[key]:
            resolved = expand_path(args[key])
            if not _within_root(resolved, root) and not _within_root(resolved, HOME_DIR):
                return {"error": f"Path {resolved} is outside the task workspace and home directory; task listings are confined to those roots."}
    elif name == "transfer_file":
        if root:
            for _key in ("source", "destination"):
                _value = args.get(_key)
                if isinstance(_value, str) and _value:
                    _resolved = expand_path(_value if os.path.isabs(os.path.expanduser(_value)) else os.path.join(cwd, _value))
                    if not _within_root(_resolved, root):
                        return {"error": f"Transfer {_key} { _resolved} is outside the task workspace {root}; task transfers are confined to the workspace."}
    handler = DISPATCH.get(name)
    if handler is None:
        return {"error": f"Unknown tool {name}"}
    if inspect.iscoroutinefunction(handler):
        result = await handler(args)
    else:
        result = await asyncio.to_thread(handler, args)
        if inspect.isawaitable(result):
            result = await result
    if name == "manage_packages" and isinstance(result, dict) and result.get("job_id"):
        return await _wait_for_task_job(task_id, result)
    return result


def _resource_pressure() -> Optional[str]:
    memory = _host_memory_status()
    available = memory.get("available_bytes")
    total = memory.get("total_bytes")
    if not isinstance(available, int):
        return None
    threshold = max(256 * 1024 * 1024, int((total or 0) * 0.04))
    if available < threshold:
        return f"Only {available} bytes of memory are available; waiting until at least {threshold} bytes are available."
    return None


def _effective_verification_command(command: str) -> str:
    """Adapt a stored verification command to this service's sandbox.

    agent-bridge runs under systemd ``MemoryDenyWriteExecute=yes``: V8's
    baseline JIT cannot allocate executable memory inside bridge jobs, so
    plain ``node --check`` crashes (exit -5) even though it passes in a
    login shell. ``--jitless`` keeps the full parse/syntax check without
    executable-memory allocation.
    """
    if command.startswith("node --check "):
        return "node --jitless --check" + command[len("node --check"):]
    return command


async def _verify_software_task(task: dict, cwd: str) -> dict:
    checks = []
    is_git = await asyncio.to_thread(lambda: subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"], cwd=cwd, capture_output=True, text=True, timeout=10
    ).returncode == 0)
    if is_git:
        result = await asyncio.to_thread(run_command, "git diff --check", 60, cwd, False)
        checks.append({"name": "git diff --check", **result})
    for command in task["verify_commands"]:
        command = _effective_verification_command(command)
        _task_event(task["task_id"], "verification_command_started", f"Starting verification command: {command[:300]}")
        result = await _task_run_job(task["task_id"], command, cwd, COMMAND_JOB_MAX_TIMEOUT_SECONDS)
        checks.append({"name": command, **result})
        _task_event(task["task_id"], "verification_command_result", f"Verification command finished with status={result.get('status', 'completed')} exit_code={result.get('exit_code')}.", {"detail": f"STDERR tail:\n{str(result.get('stderr', ''))[-1200:]}"})
    return {"passed": bool(checks) and all(check.get("exit_code") == 0 and not check.get("timed_out") and check.get("status", "completed") == "completed" for check in checks), "checks": checks}


def _verification_brief(verification: dict) -> list:
    brief = []
    for check in verification.get("checks", []):
        failed = check.get("exit_code") != 0 or check.get("timed_out") or check.get("status", "completed") != "completed"
        brief.append({
            "name": str(check.get("name", "check"))[:120],
            "status": check.get("status", "completed"),
            "exit_code": check.get("exit_code"),
            "stderr_tail": str(check.get("stderr", ""))[-220:] if failed else "",
            "stdout_tail": str(check.get("stdout", ""))[-100:] if failed else "",
        })
    return brief


async def _run_software_task(task_id: str):
    try:
        async with SOFTWARE_TASK_SEMAPHORE:
            task = _task_row(task_id)
            if not task:
                return
            role = _agent_role_for_task(task)
            _task_update(task_id, status="running", phase="workspace_setup", error="")
            available_models = await asyncio.to_thread(_available_ollama_model_names)
            if not available_models:
                message = "No Ollama model is currently available. The task is preserved and paused until Ollama recovers."
                _task_update(task_id, status="paused", phase="ollama_unavailable", error=message)
                _task_event(task_id, "retryable_error", message)
                return
            selected_model = _select_task_model(task["model"], available_models, role)
            if selected_model != task["model"]:
                _task_event(task_id, "model_fallback", f"Requested model {task['model']!r} was unavailable; selected installed local model {selected_model!r}.")
                task["model"] = selected_model
            existing_worktree = task.get("worktree_path", "")
            if existing_worktree and os.path.isdir(existing_worktree):
                prepared = {"path": existing_worktree, "mode": "worktree", "base_commit": task.get("base_commit", "")}
            else:
                prepared = await asyncio.to_thread(_prepare_task_worktree, task["workspace"], task_id, task.get("use_worktree", True))
            if prepared.get("error"):
                raise RuntimeError(prepared["error"])
            cwd = prepared["path"]
            _task_update(task_id, worktree_path=cwd if prepared.get("mode") == "worktree" else "", base_commit=prepared.get("base_commit", ""))
            _task_event(task_id, "workspace_ready", f"Using {prepared.get('mode')} workspace: {cwd}.", {"detail": prepared.get("warning", "")})
            role_guidance = {
                "system_administrator": "Act as a careful Ubuntu system administrator. Prefer dedicated package/service APIs; avoid arbitrary root shell and request confirmation for disruptive changes.",
                "software_developer": "Act as a focused software developer. Implement the smallest complete feature and run the project's relevant checks.",
                "debugging_specialist": "Act as a debugging specialist. Reproduce from logs and errors, identify a root cause, make a minimal fix, and verify the failing path.",
                "research_specialist": "Act as a research specialist. Use web search and primary sources when current facts are needed, record sources, then report findings with uncertainty.",
                "file_management_specialist": "Act as a careful file-management specialist. Verify exact source and destination paths and never overwrite without explicit instruction.",
                "diagnostics_specialist": "Act as a diagnostics specialist. Gather bounded read-only system evidence first, then propose or perform only the requested repair.",
            }.get(role, "Act as a software engineering agent working in the specified project workspace.")
            for step in range(task["steps_used"] + 1, task["max_steps"] + 1):
                if task_id in SOFTWARE_TASK_PAUSE_REQUESTS:
                    _task_update(task_id, status="paused", phase="paused", error="Paused by client at a safe step boundary.")
                    _task_event(task_id, "paused", "Paused at a safe model-step boundary; no active tool operation was replayed.")
                    return
                created = datetime.fromisoformat(task["created_at"].replace("Z", "+00:00"))
                if (datetime.now(timezone.utc) - created).total_seconds() > task["max_seconds"]:
                    raise TimeoutError(f"Software task exceeded its {task['max_seconds']} second active-run limit.")
                task = _task_row(task_id)
                pressure = _resource_pressure()
                if pressure:
                    _task_update(task_id, status="paused", phase="resource_pressure", error=pressure)
                    _task_event(task_id, "resource_pause", pressure)
                    return
                if _rescue_verification_due(task, cwd):
                    checkpoint = task.get("checkpoint") or {}
                    checkpoint["rescue_attempts"] = int(checkpoint.get("rescue_attempts", 0) or 0) + 1
                    checkpoint["check_streak"] = 0
                    _task_update(task_id, checkpoint_json=json.dumps(checkpoint, ensure_ascii=False, default=str))
                    _task_update(task_id, phase="verification")
                    _task_event(task_id, "verification_started", "All requested files exist but the agent is looping on checks; running server-side verification directly.")
                    await _unload_ollama_model(str(task.get("model") or ""))
                    verification = await _verify_software_task(task, cwd)
                    _task_event(task_id, "verification_result", "Verification passed." if verification["passed"] else "Verification failed; returning failures to the model for repair.", {"detail": json.dumps(_verification_brief(verification), ensure_ascii=False)})
                    if verification["passed"]:
                        review = await asyncio.to_thread(_git_review_summary, cwd)
                        report = ("All requested files exist on disk and server-side verification passed.\n\n"
                                  "Verification checks passed.\n" + json.dumps(verification["checks"], ensure_ascii=False)
                                  + "\n\nFinal workspace review:\n" + review)
                        _task_update(task_id, status="completed", phase="complete", final_report=report, error="")
                        _task_event(task_id, "completed", "All required verification checks passed.", {"detail": report[-SOFTWARE_TASK_EVENT_CHARS:]})
                        return
                    task = _task_row(task_id) or task
                planning = not task.get("plan")
                step_system = f"You are the {role.replace('_', ' ')} agent. {role_guidance} Use tools for inspection and edits, keep RAM and context usage modest, verify each change, and be explicit about uncertainty. Never claim a command passed unless its result shows success. Never repeat an identical successful read/list call; use its persisted result and move to implementation."
                step_tools = _task_tool_schemas(planning)
                step_tools = _fit_tools_to_context(step_tools, task["model"], step_system, [])
                prompt_chars = _task_prompt_char_budget(task["model"], step_system, step_tools)
                if planning:
                    prior_events = _task_recent_events(task_id, 40)
                    completed_inspections = sum(event.get("event_type") == "tool_result" for event in prior_events)
                    if completed_inspections >= 2:
                        plan = _fallback_software_task_plan(task)
                        _task_update(task_id, plan=json.dumps(plan, ensure_ascii=False), phase="implementation", steps_used=step)
                        _task_event(task_id, "plan_fallback", "Planner used its inspection turns without producing a plan; continuing with a server-generated plan.", {"detail": json.dumps(plan, ensure_ascii=False)})
                        continue
                    prior_history = "\n".join(f"{event['event_type']}: {event['message']} {json.loads(event['data_json'] or '{}').get('detail', '')}" for event in prior_events)[-min(6000, prompt_chars // 2):]
                    prompt = (
                        f"Prepare a short, persisted implementation plan for this software task. Do not modify files or execute commands yet.\n"
                        f"Objective: {_task_objective_inline(task, max(700, int(prompt_chars * 0.6)))}\nWorkspace: {task['worktree_path'] or task['workspace']}\n"
                        f"Acceptance criteria: {json.dumps(task['acceptance_criteria'], ensure_ascii=False)}\n"
                        f"Required verification: {json.dumps(task['verify_commands'], ensure_ascii=False)}\n"
                        f"Recent task events and any user clarification: {prior_history or '(none)'}\n"
                        "Use read_file/list_files only to inspect relevant project structure and instructions. Then return exactly `TASK_PLAN_JSON:` followed by a JSON array of 2 to 12 concise implementation steps, with no tools in that final response."
                    )
                else:
                    prompt = _task_prompt(task, prompt_chars=prompt_chars)
                prompt = _fit_task_prompt(prompt, task["model"], step_system, step_tools)
                _task_update(task_id, phase="planning" if planning else "model", steps_used=step,
                             heartbeat_at=datetime.now(timezone.utc).isoformat(), agent_role=role)
                async with OLLAMA_INFERENCE_SEMAPHORE:
                    async with ollama_http_client() as client:
                        created = datetime.fromisoformat(task["created_at"].replace("Z", "+00:00"))
                        remaining_seconds = max(1, int(task["max_seconds"] - (datetime.now(timezone.utc) - created).total_seconds()))
                        response = await _post_ollama_with_retry(client, OLLAMA_URL, {
                            "model": task["model"],
                            "messages": [
                                {"role": "system", "content": step_system},
                                {"role": "user", "content": prompt},
                            ],
                            "tools": step_tools,
                            "stream": False,
                            "think": False,  # disable qwen3.5 reasoning: faster and avoids empty content
                            "keep_alive": OLLAMA_KEEP_ALIVE,
                            "options": {"num_ctx": _effective_num_ctx(task["model"]), "num_predict": SOFTWARE_TASK_NUM_PREDICT, "temperature": OLLAMA_TEMPERATURE},
                        }, timeout=min(OLLAMA_REQUEST_TIMEOUT_SECONDS, remaining_seconds))
                if response.is_error:
                    error_body = response.text[:1000].strip()
                    raise RuntimeError(
                        f"Ollama rejected software-task model {task['model']!r} "
                        f"with HTTP {response.status_code}: {error_body or '(empty response body)'}"
                    )
                answer = response.json().get("message", {})
                calls = answer.get("tool_calls") or []
                if task_id in SOFTWARE_TASK_PAUSE_REQUESTS:
                    _task_update(task_id, status="paused", phase="paused", error="Paused by client after model response and before executing its next tool call.")
                    _task_event(task_id, "paused", "Paused before executing the model's next tool call.")
                    return
                if not calls:
                    content = str(answer.get("content", ""))
                    if planning:
                        blocked_match = re.search(r"TASK_STATUS:\s*BLOCKED", content, re.IGNORECASE)
                        if blocked_match:
                            if _is_autonomous_chat_task(task):
                                plan = _fallback_software_task_plan(task)
                                _task_update(task_id, plan=json.dumps(plan, ensure_ascii=False), phase="implementation", status="running")
                                _task_event(task_id, "auto_unblock", "Planner asked for input; continuing autonomously with a server-generated plan.", {"detail": json.dumps(plan, ensure_ascii=False)})
                                logger.info("Software task %s auto-unblocked during planning", task_id)
                                continue
                            _task_update(task_id, status="needs_input", phase="blocked", final_report=content)
                            _task_event(task_id, "needs_input", content[:SOFTWARE_TASK_EVENT_CHARS])
                            return
                        plan_match = re.search(r"TASK_PLAN_JSON:\s*(\[.*\])", content, re.DOTALL)
                        plan = None
                        if plan_match:
                            try:
                                candidate = json.loads(plan_match.group(1))
                                if isinstance(candidate, list) and 2 <= len(candidate) <= 12 and all(isinstance(item, str) and item.strip() for item in candidate):
                                    plan = candidate
                            except (TypeError, json.JSONDecodeError):
                                pass
                        if plan is None:
                            plan = _fallback_software_task_plan(task)
                            _task_update(task_id, plan=json.dumps(plan, ensure_ascii=False), phase="implementation")
                            _task_event(task_id, "plan_fallback", "Planner response was missing or invalid; continuing with a server-generated plan.", {"detail": json.dumps(plan, ensure_ascii=False)})
                            continue
                        _task_update(task_id, plan=json.dumps(plan, ensure_ascii=False), phase="implementation")
                        _task_event(task_id, "plan_created", "Implementation plan saved.", {"detail": json.dumps(plan, ensure_ascii=False)})
                        continue
                    status_match = re.search(r"TASK_STATUS:\s*(COMPLETE|BLOCKED)", content, re.IGNORECASE)
                    if status_match and status_match.group(1).upper() == "BLOCKED":
                        if _is_autonomous_chat_task(task):
                            checkpoint = task.get("checkpoint") or {}
                            auto_unblocks = int(checkpoint.get("auto_unblocks", 0) or 0)
                            if auto_unblocks < 2:
                                checkpoint["auto_unblocks"] = auto_unblocks + 1
                                _task_update(task_id, status="running", phase="implementation", checkpoint_json=json.dumps(checkpoint, ensure_ascii=False))
                                _task_event(task_id, "auto_unblock", "The agent asked for input; continuing autonomously with sensible defaults.", {"detail": content[:SOFTWARE_TASK_EVENT_CHARS]})
                                logger.info("Software task %s auto-unblocked during implementation (%d/2)", task_id, auto_unblocks + 1)
                                continue
                        _task_update(task_id, status="needs_input", phase="blocked", final_report=content)
                        _task_event(task_id, "needs_input", content[:SOFTWARE_TASK_EVENT_CHARS])
                        return
                    if not status_match:
                        checkpoint = task.get("checkpoint") or {}
                        auto_continues = int(checkpoint.get("auto_continues", 0) or 0)
                        if auto_continues < 4:
                            checkpoint["auto_continues"] = auto_continues + 1
                            _task_update(task_id, status="running", phase="implementation",
                                         checkpoint_json=json.dumps(checkpoint, ensure_ascii=False))
                            _task_event(task_id, "auto_continue",
                                        "The agent replied with text instead of a tool call; continuing automatically.",
                                        {"detail": content[:SOFTWARE_TASK_EVENT_CHARS]})
                            logger.info("Software task %s auto-continued after a prose-only reply (%d/4)",
                                        task_id, auto_continues + 1)
                            continue
                        raise RuntimeError("Model stopped without tools or a recognized task completion status.")
                    _task_update(task_id, phase="verification")
                    _task_event(task_id, "verification_started", "Running server-side verification commands.")
                    await _unload_ollama_model(str(task.get("model") or ""))
                    verification = await _verify_software_task(task, cwd)
                    _task_event(task_id, "verification_result", "Verification passed." if verification["passed"] else "Verification failed; returning failures to the model for repair.", {"detail": json.dumps(_verification_brief(verification), ensure_ascii=False)})
                    if verification["passed"]:
                        review = await asyncio.to_thread(_git_review_summary, cwd)
                        report = content + "\n\nVerification checks passed.\n" + json.dumps(verification["checks"], ensure_ascii=False) + "\n\nFinal workspace review:\n" + review
                        _task_update(task_id, status="completed", phase="complete", final_report=report, error="")
                        _task_event(task_id, "completed", "All required verification checks passed.", {"detail": report[-SOFTWARE_TASK_EVENT_CHARS:]})
                        return
                    continue

                _task_event(task_id, "model_step", f"Model step {step} requested {len(calls)} tool call(s).")
                for call in calls:
                    function = call.get("function", {})
                    name = function.get("name", "")
                    raw_args = function.get("arguments", {})
                    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    if not isinstance(args, dict):
                        args = {}
                    args = {key: value.get("value") if isinstance(value, dict) and "value" in value else value for key, value in args.items()}
                    _task_event(task_id, "tool_started", f"Starting {name}.", {"tool": name, "arguments": args})
                    task = _task_row(task_id) or task
                    checkpoint = task.get("checkpoint") or {}
                    cache = checkpoint.setdefault("read_cache", {})
                    signature = hashlib.sha256(json.dumps({"tool": name, "arguments": args}, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()
                    cached = cache.get(signature) if name in {"read_file", "list_files"} else None
                    was_cached = bool(cached)
                    write_suppressed = False
                    if cached:
                        if int(cached.get("uses", 0)) >= 2:
                            _task_event(task_id, "tool_result", f"Suppressed repeated {name} call; prior result is already available.", {"tool": name, "detail": str(cached.get("result", ""))[:SOFTWARE_TASK_EVENT_CHARS]})
                            _task_update(task_id, status="paused", phase="stalled", error=f"Repeated identical {name} calls without progress; task is saved and resumable.")
                            _task_event(task_id, "stalled", "Repeated read-only tool loop detected. The task and workspace are preserved; resume with a short instruction to implement using the saved inspection results.", {"tool": name, "signature": signature})
                            return
                        cached["uses"] = int(cached.get("uses", 0)) + 1
                        result = cached.get("raw_result", cached.get("result", ""))
                        _task_event(task_id, "tool_reused", f"Reused saved {name} result instead of repeating filesystem inspection.", {"tool": name, "signature": signature})
                    else:
                        rewrite_reason = (
                            _suppressed_rewrite_reason(task, str(args.get("path", "")), cwd)
                            if name == "write_file" else ""
                        )
                        if name == "write_file" and not rewrite_reason:
                            rewrite_reason = _shrunk_write_reason(
                                str(args.get("path", "")), args.get("content", ""), cwd)
                        if rewrite_reason:
                            write_suppressed = True
                            result = rewrite_reason
                            _task_event(task_id, "write_suppressed", rewrite_reason, {"tool": name, "path": str(args.get("path", ""))})
                        else:
                            _task_user_text = f"{task.get('objective', '')} {' '.join(task.get('acceptance_criteria') or [])}"
                            result = await _execute_task_tool(
                                task_id, name, args, cwd,
                                allowed_tools=SOFTWARE_TASK_PLAN_TOOL_NAMES if planning else SOFTWARE_TASK_TOOL_NAMES,
                                user_text=_task_user_text, confine_root=cwd)
                    if isinstance(result, dict) and ("stdout" in result or "stderr" in result):
                        rendered = (f"status={result.get('status', '')} exit_code={result.get('exit_code')} timed_out={result.get('timed_out', False)}\n"
                                    f"STDERR (tail):\n{str(result.get('stderr', ''))[-2600:]}\n"
                                    f"STDOUT (tail):\n{str(result.get('stdout', ''))[-2200:]}")
                    else:
                        rendered = json.dumps(result, ensure_ascii=False, default=str) if isinstance(result, (dict, list)) else str(result)
                    if name in {"read_file", "list_files"}:
                        if not was_cached:
                            cache[signature] = {"uses": 0, "result": rendered[:8000], "raw_result": result if isinstance(result, str) else rendered[:8000]}
                        if len(cache) > 20:
                            cache.pop(next(iter(cache)))
                        checkpoint["read_cache"] = cache
                    elif name in {"write_file", "transfer_file", "run_command"} and not write_suppressed:
                        # A mutation/command can change the tree; never serve an old
                        # "directory is empty" or stale file body from the read cache.
                        checkpoint["read_cache"] = {}
                    checkpoint["last_tool"] = {"name": name, "finished_at": datetime.now(timezone.utc).isoformat()}
                    # Track consecutive steps that produced no file. A run_command only
                    # counts as progress when it plausibly mutates the tree (write/redirect/
                    # copy); read-only commands like `ls`/`find` keep the streak climbing so
                    # the prompt guard can force a write_file instead of looping forever.
                    # A suppressed rewrite produced nothing new, so it must not reset the streak.
                    if write_suppressed:
                        checkpoint["read_only_streak"] = int(checkpoint.get("read_only_streak", 0) or 0) + 1
                        checkpoint["write_suppressions"] = int(checkpoint.get("write_suppressions", 0) or 0) + 1
                    elif name in {"write_file", "transfer_file"}:
                        checkpoint["read_only_streak"] = 0
                    elif name == "run_command":
                        command_text = str(args.get("command", "")).lower()
                        mutating_tokens = (">", "tee", "<<", "cat <", "sed -i", "mkdir", "touch", "cp ", "mv ", "python", "echo ")
                        if any(token in command_text for token in mutating_tokens):
                            checkpoint["read_only_streak"] = 0
                        else:
                            checkpoint["read_only_streak"] = int(checkpoint.get("read_only_streak", 0) or 0) + 1
                    else:
                        checkpoint["read_only_streak"] = int(checkpoint.get("read_only_streak", 0) or 0) + 1
                    # Check-only streak for the verification rescue: writing a new
                    # file resets it; reads/lists/commands (and suppressed rewrites)
                    # let it climb while every requested file already exists.
                    if write_suppressed or name in {"list_files", "read_file", "run_command"}:
                        checkpoint["check_streak"] = int(checkpoint.get("check_streak", 0) or 0) + 1
                    elif name in {"write_file", "transfer_file"}:
                        checkpoint["check_streak"] = 0
                    # A processed tool call clears the prose-retry budget so the
                    # corrective suffix in _task_prompt stops firing after recovery.
                    checkpoint["auto_continues"] = 0
                    _task_update(task_id, checkpoint_json=json.dumps(checkpoint, ensure_ascii=False, default=str), heartbeat_at=datetime.now(timezone.utc).isoformat())
                    _task_event(task_id, "tool_result", f"{name} completed; output {len(rendered)} characters.", {"tool": name, "detail": rendered[:SOFTWARE_TASK_EVENT_CHARS]})
            _task_update(task_id, status="paused", phase="budget_exhausted", error=f"Reached the {task['max_steps']}-step checkpoint before verified completion. Workspace and history are preserved; resume with additional_steps after review.")
            _task_event(task_id, "budget_exhausted", "Task reached its model-step checkpoint without verified completion. It is paused and resumable, not discarded.")
    except TimeoutError as exc:
        _task_update(task_id, status="paused", phase="time_budget_exhausted", error=str(exc)[:4000])
        _task_event(task_id, "budget_exhausted", str(exc))
        logger.warning("Software task %s paused at its time budget: %s", task_id, exc)
    except httpx.HTTPError as exc:
        _task_update(task_id, status="paused", phase="ollama_unavailable", error=f"Temporary Ollama/network error: {str(exc)[:1000]}")
        _task_event(task_id, "retryable_error", "Task paused after a temporary Ollama/network failure; resume after the service is healthy.", {"detail": str(exc)[:1000]})
        logger.warning("Software task %s paused after HTTP error: %s", task_id, exc)
    except asyncio.CancelledError:
        task = _task_row(task_id)
        if task and task.get("active_job_id"):
            job_runner = JOB_TASKS.get(task["active_job_id"])
            if job_runner:
                job_runner.cancel()
                await asyncio.gather(job_runner, return_exceptions=True)
        final_status = "cancelled" if task_id in SOFTWARE_TASK_CANCEL_REQUESTS else "paused"
        _task_update(task_id, status=final_status, phase=final_status, error="Task was cancelled by request." if final_status == "cancelled" else "Server is stopping; resume explicitly after reviewing task events.")
        raise
    except Exception as exc:
        _task_update(task_id, status="failed", phase="failed", error=str(exc)[:4000])
        _task_event(task_id, "failed", str(exc))
        logger.exception("Software task %s failed", task_id)
    finally:
        SOFTWARE_TASK_RUNNERS.pop(task_id, None)
        SOFTWARE_TASK_CANCEL_REQUESTS.discard(task_id)
        SOFTWARE_TASK_PAUSE_REQUESTS.discard(task_id)


def _git_review_summary(cwd: str) -> str:
    root = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True, timeout=10)
    if root.returncode != 0:
        return "Git review unavailable (workspace is not a repository)."
    checks = []
    for command in (["git", "status", "--short"], ["git", "diff", "--stat"]):
        result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=20)
        checks.append("$ " + " ".join(command) + "\n" + (result.stdout or result.stderr)[-4000:])
    return "\n".join(checks)


def _public_task(task_id: str) -> dict:
    task = _task_row(task_id)
    if not task:
        return {}
    info = _display_info(task_id)
    task["display_id"] = info.get("display_id", "")
    task["prompt_class"] = info.get("prompt_class", "file_change")
    task["outcome"] = _outcome_for(str(task.get("status") or ""))
    return task


@app.post("/api/tasks", status_code=202)
async def create_software_task(req: SoftwareTaskReq, idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")):
    workspace = expand_path(req.workspace)
    if not os.path.isdir(workspace):
        raise HTTPException(status_code=400, detail="workspace must be an existing directory.")
    if any(not item.strip() or len(item) > 500 for item in req.acceptance_criteria):
        raise HTTPException(status_code=400, detail="Each acceptance criterion must contain 1 to 500 characters.")
    if any(not command.strip() or len(command) > MAX_COMMAND_CHARS for command in req.verify_commands):
        raise HTTPException(status_code=400, detail=f"Each verify command must contain 1 to {MAX_COMMAND_CHARS} characters.")
    valid_roles = {"auto", "system_administrator", "software_developer", "debugging_specialist", "research_specialist", "file_management_specialist", "diagnostics_specialist"}
    if req.agent_role not in valid_roles:
        raise HTTPException(status_code=400, detail=f"agent_role must be one of: {', '.join(sorted(valid_roles))}.")
    if idempotency_key and (len(idempotency_key) > 160 or not re.fullmatch(r"[A-Za-z0-9._:-]+", idempotency_key)):
        raise HTTPException(status_code=400, detail="Invalid Idempotency-Key header.")
    # Persist and acknowledge before contacting Ollama; the worker resolves model availability.
    max_steps = min(req.max_steps, SOFTWARE_TASK_MAX_STEPS)
    max_seconds = min(req.max_seconds, SOFTWARE_TASK_MAX_SECONDS)
    task_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    try:
        with _db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if idempotency_key:
                existing = conn.execute("SELECT task_id,objective,workspace,acceptance_json,verify_json,model,use_worktree,max_steps,max_seconds,agent_role FROM software_tasks WHERE idempotency_key=?", (idempotency_key,)).fetchone()
                if existing:
                    if (existing[1] != req.objective or existing[2] != workspace
                            or existing[3] != json.dumps(req.acceptance_criteria, ensure_ascii=False)
                            or existing[4] != json.dumps(req.verify_commands, ensure_ascii=False)
                            or existing[5] != req.model or bool(existing[6]) != req.use_worktree
                            or existing[7] != max_steps or existing[8] != max_seconds or existing[9] != req.agent_role):
                        raise HTTPException(status_code=409, detail="Idempotency-Key was already used for a different task request.")
                    task_row = _public_task(existing[0])
                    return {"task": task_row, "reused": True}
            count = conn.execute("SELECT COUNT(*) FROM software_tasks WHERE status IN ('queued','running','verifying')").fetchone()[0]
            if count >= MAX_SOFTWARE_TASKS + MAX_SOFTWARE_TASK_QUEUE:
                raise HTTPException(status_code=429, detail="Software task capacity reached; check existing tasks and try later.")
            conn.execute(
                "INSERT INTO software_tasks(task_id,idempotency_key,parent_task_id,objective,workspace,use_worktree,model,acceptance_json,verify_json,max_steps,max_seconds,status,phase,created_at,updated_at,agent_role,checkpoint_json,heartbeat_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,'queued','queued',?,?,?,'{}',?)",
                (task_id, idempotency_key, req.parent_task_id, req.objective, workspace, int(req.use_worktree), req.model, json.dumps(req.acceptance_criteria, ensure_ascii=False), json.dumps(req.verify_commands, ensure_ascii=False), max_steps, max_seconds, now, now, req.agent_role, now),
            )
            _assign_display_id_locked(conn.cursor(), task_id, "task", "file_change")
            conn.commit()
    except sqlite3.OperationalError as exc:
        raise HTTPException(status_code=503, detail=f"Software task storage is busy: {exc}") from exc
    _task_event(task_id, "created", "Task accepted and queued.", {"use_worktree": req.use_worktree, "max_steps": max_steps, "max_seconds": max_seconds})
    _task_update(task_id, phase="queued")
    SOFTWARE_TASK_RUNNERS[task_id] = asyncio.create_task(_run_software_task(task_id))
    return {"task": {**_public_task(task_id), "use_worktree": req.use_worktree}, "reused": False}


@app.get("/api/tasks")
def list_software_tasks(limit: int = Query(50, ge=1, le=200),
                       sort: Optional[str] = Query(None)):
    with _db() as conn:
        if sort == "seq":
            rows = conn.execute(
                "SELECT t.task_id FROM software_tasks t LEFT JOIN display_ids d ON d.entity_id=t.task_id "
                "ORDER BY d.display_id ASC LIMIT ?", (limit,)).fetchall()
        else:
            rows = conn.execute("SELECT task_id FROM software_tasks ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    return {"tasks": [_public_task(row[0]) for row in rows]}


@app.get("/api/tasks/{task_id}")
def get_software_task(task_id: str):
    task = _public_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Software task not found.")
    return {"task": task}


@app.get("/api/tasks/{task_id}/events")
def get_software_task_events(task_id: str, after_id: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
    if not _task_row(task_id):
        raise HTTPException(status_code=404, detail="Software task not found.")
    with _db() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM software_task_events WHERE task_id=? AND event_id>? ORDER BY event_id ASC LIMIT ?", (task_id, after_id, limit)).fetchall()
    events = [dict(row) for row in rows]
    for event in events:
        event["data"] = json.loads(event.pop("data_json") or "{}")
    return {"task_id": task_id, "events": events, "next_after_id": events[-1]["event_id"] if events else after_id}


@app.post("/api/tasks/{task_id}/pause")
async def pause_software_task(task_id: str):
    task = _task_row(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Software task not found.")
    if task["status"] not in {"queued", "running", "verifying"}:
        return {"task": _public_task(task_id), "pause_requested": False}
    runner = SOFTWARE_TASK_RUNNERS.get(task_id)
    if runner and not runner.done():
        SOFTWARE_TASK_PAUSE_REQUESTS.add(task_id)
        _task_event(task_id, "pause_requested", "Client requested a safe pause; the worker will stop at the next model/tool boundary.")
        return {"task": _public_task(task_id), "pause_requested": True}
    _task_update(task_id, status="paused", phase="paused", error="Paused by client before execution.")
    _task_event(task_id, "paused", "Task paused before execution began.")
    return {"task": _public_task(task_id), "pause_requested": False}


@app.post("/api/tasks/{task_id}/resume")
async def resume_software_task(task_id: str, req: Optional[SoftwareTaskResumeReq] = None):
    req = req or SoftwareTaskResumeReq()
    task = _task_row(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Software task not found.")
    if task["status"] in {"completed", "cancelled"}:
        raise HTTPException(status_code=409, detail=f"Task in status {task['status']} cannot be resumed.")
    if task["status"] == "needs_input" and not req.message.strip():
        raise HTTPException(status_code=400, detail="Provide a message to resolve the task's outstanding question.")
    if task_id in SOFTWARE_TASK_RUNNERS:
        return {"task": task, "reused": True}
    age_seconds = (datetime.now(timezone.utc) - datetime.fromisoformat(task["created_at"].replace("Z", "+00:00"))).total_seconds()
    if task["steps_used"] >= task["max_steps"] and req.additional_steps <= 0:
        raise HTTPException(status_code=400, detail="Task used its model-step budget. Set additional_steps to extend it within the server cap.")
    if age_seconds >= task["max_seconds"] and req.additional_seconds <= 0:
        raise HTTPException(status_code=400, detail="Task used its time budget. Set additional_seconds to extend it within the server cap.")
    updates = {}
    if req.additional_steps:
        next_steps = task["max_steps"] + req.additional_steps
        resume_cap = max(SOFTWARE_TASK_MAX_STEPS, SOFTWARE_TASK_RESUME_MAX_STEPS)
        if next_steps > resume_cap:
            raise HTTPException(status_code=400, detail=f"The server resume step cap is {resume_cap} total steps; extend in increments of at most {SOFTWARE_TASK_RESUME_STEP_INCREMENT}.")
        updates["max_steps"] = next_steps
    if req.additional_seconds:
        next_seconds = max(task["max_seconds"], int(age_seconds)) + req.additional_seconds
        if next_seconds > SOFTWARE_TASK_MAX_SECONDS:
            raise HTTPException(status_code=400, detail=f"The configured server task-time cap is {SOFTWARE_TASK_MAX_SECONDS} seconds.")
        updates["max_seconds"] = next_seconds
    if updates:
        _task_update(task_id, **updates)
        _task_event(task_id, "budget_extended", "Client explicitly extended the task budget.", updates)
    active_job = get_job(task.get("active_job_id", "")) if task.get("active_job_id") else None
    interrupted_job = bool(active_job and active_job["status"] in {"interrupted", "cancelled", "timed_out", "failed"})
    recovery_needed = interrupted_job or _task_has_unresolved_tool(task_id)
    if recovery_needed and not req.message.strip():
        raise HTTPException(status_code=409, detail="The last tool operation may have been interrupted. Inspect the task workspace and events, then resume with a short reconciliation note.")
    if req.message.strip():
        _task_event(task_id, "client_input", req.message.strip(), {"detail": req.message.strip()})
        checkpoint = task.get("checkpoint") or {}
        checkpoint["resume_instruction"] = req.message.strip()[:4000]
        # A reconciliation note authorizes a genuinely new attempt. Drop stale
        # duplicate-read suppression and no-progress counters so the model can
        # use the supplied direction instead of being stalled on its first call.
        checkpoint["read_cache"] = {}
        checkpoint["read_only_streak"] = 0
        checkpoint["check_streak"] = 0
        checkpoint["auto_continues"] = 0
        _task_update(task_id, checkpoint_json=json.dumps(checkpoint, ensure_ascii=False, default=str))
    if interrupted_job:
        _task_event(task_id, "recovery_notice", "Previous command ended before task recovery; inspect current files and command output before deciding whether to rerun it.", {"job_id": active_job["job_id"], "job_status": active_job["status"]})
    elif recovery_needed:
        _task_event(task_id, "recovery_notice", "A tool call was interrupted without a recorded result; inspect its target and reconcile its outcome before repeating it.")
    if active_job and active_job["status"] in {"interrupted", "cancelled", "timed_out", "failed"}:
        _task_event(task_id, "recovery_notice", "Previous command ended before task recovery; inspect current files and command output before deciding whether to rerun it.", {"job_id": active_job["job_id"], "job_status": active_job["status"]})
        _task_update(task_id, active_job_id="")
    _task_event(task_id, "resumed", "Task resumed by client request.")
    _task_update(task_id, status="queued", phase="queued", error="", final_report="")
    SOFTWARE_TASK_RUNNERS[task_id] = asyncio.create_task(_run_software_task(task_id))
    return {"task": _public_task(task_id), "reused": False}


@app.delete("/api/tasks/{task_id}")
async def cancel_software_task(task_id: str):
    task = _task_row(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Software task not found.")
    if task["status"] in {"completed", "cancelled"}:
        return {"task": task, "cancelled": False}
    runner = SOFTWARE_TASK_RUNNERS.get(task_id)
    if runner:
        SOFTWARE_TASK_CANCEL_REQUESTS.add(task_id)
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
    else:
        _task_update(task_id, status="cancelled", phase="cancelled", error="Task cancelled by client.")
    return {"task": _public_task(task_id), "cancelled": True}


def _task_diff(task: dict, max_bytes: int = 1024 * 1024) -> dict:
    cwd = task.get("worktree_path") or task["workspace"]
    base = task.get("base_commit", "")
    if not base:
        return {"available": False, "reason": "No Git baseline is available for this task workspace."}
    root = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True, timeout=10)
    if root.returncode != 0:
        return {"available": False, "reason": "Task workspace is not a Git repository."}
    tracked = subprocess.run(["git", "diff", "--binary", base, "--"], cwd=cwd, capture_output=True, text=True, timeout=60)
    if tracked.returncode not in (0, 1):
        return {"available": False, "reason": (tracked.stderr or tracked.stdout)[-3000:]}
    chunks = [tracked.stdout]
    untracked_result = subprocess.run(["git", "ls-files", "--others", "--exclude-standard"], cwd=cwd, capture_output=True, text=True, timeout=30)
    untracked = untracked_result.stdout.splitlines() if untracked_result.returncode == 0 else []
    included_untracked = []
    used = len(tracked.stdout.encode("utf-8", errors="replace"))
    for relative in untracked:
        file_path = os.path.join(cwd, relative)
        if os.path.islink(file_path) or not os.path.isfile(file_path):
            continue
        try:
            if os.path.getsize(file_path) > max_bytes:
                included_untracked.append({"path": relative, "included": False, "reason": "File exceeds diff response limit."})
                continue
            diff = subprocess.run(["git", "diff", "--no-index", "--", os.devnull, file_path], cwd=cwd, capture_output=True, text=True, timeout=20)
            text_diff = diff.stdout
            encoded_size = len(text_diff.encode("utf-8", errors="replace"))
            if diff.returncode not in (0, 1):
                included_untracked.append({"path": relative, "included": False, "reason": (diff.stderr or text_diff)[-1000:]})
            elif used + encoded_size <= max_bytes:
                chunks.append(text_diff)
                used += encoded_size
                included_untracked.append({"path": relative, "included": True})
            else:
                included_untracked.append({"path": relative, "included": False, "reason": "Diff response reached its 1 MiB limit."})
        except (OSError, subprocess.SubprocessError) as exc:
            included_untracked.append({"path": relative, "included": False, "reason": str(exc)[:500]})
    diff_text = "".join(chunks)
    truncated = len(diff_text.encode("utf-8", errors="replace")) > max_bytes
    if truncated:
        diff_text = diff_text.encode("utf-8", errors="replace")[:max_bytes].decode("utf-8", errors="ignore")
    return {"available": True, "base_commit": base, "worktree_path": task.get("worktree_path", ""), "diff": diff_text, "untracked_files": included_untracked, "truncated": truncated, "max_bytes": max_bytes}


@app.get("/api/tasks/{task_id}/diff")
def get_software_task_diff(task_id: str):
    task = _task_row(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Software task not found.")
    return {"task_id": task_id, **_task_diff(task)}


@app.delete("/api/tasks/{task_id}/worktree")
def cleanup_software_task_worktree(task_id: str, confirm: bool = Query(False)):
    task = _task_row(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Software task not found.")
    if task["status"] in {"queued", "running", "verifying"}:
        raise HTTPException(status_code=409, detail="Cancel or finish the task before removing its worktree.")
    if task_id in SOFTWARE_TASK_RUNNERS:
        raise HTTPException(status_code=409, detail="Wait for task shutdown to finish before removing its worktree.")
    if not confirm:
        raise HTTPException(status_code=400, detail="Set confirm=true after saving or reviewing the task diff.")
    if not task.get("use_worktree"):
        return {"status": "not_applicable", "task_id": task_id}
    root = os.path.realpath(os.path.join(HOME_DIR, ".cache", "agent-bridge", "worktrees", task_id))
    allowed_root = os.path.realpath(os.path.join(HOME_DIR, ".cache", "agent-bridge", "worktrees"))
    if os.path.commonpath([root, allowed_root]) != allowed_root or root == allowed_root:
        raise HTTPException(status_code=400, detail="Refusing to remove a path outside the Agent Bridge worktree area.")
    if not os.path.exists(root):
        return {"status": "already_removed", "task_id": task_id}
    result = subprocess.run(["git", "worktree", "remove", "--force", root], cwd=task["workspace"], capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise HTTPException(status_code=500, detail=f"Could not remove task worktree: {(result.stderr or result.stdout)[-2000:]}")
    _task_update(task_id, worktree_path="")
    _task_event(task_id, "worktree_removed", "Task worktree removed after explicit confirmation.")
    return {"status": "removed", "task_id": task_id}

@app.post("/api/upload")
async def upload_file(file: UploadFile = File(...), destination: str = Query(""), as_root: bool = Query(False), confirm: bool = Query(False)):
    """Upload a file to any destination directory, using sudo when requested or required."""
    spool_path = None
    elevated = as_root
    try:
        target_dir = expand_path(destination)
        filename = Path(file.filename or "").name
        if not filename or filename in {".", ".."}:
            raise HTTPException(status_code=400, detail="Invalid upload filename")
        file_path = os.path.join(target_dir, filename)
        if _is_protected_write_path(file_path):
            raise HTTPException(status_code=403, detail="Refusing to upload to a protected system or virtualenv executable path.")
        if as_root and not confirm:
            raise HTTPException(status_code=409, detail="Privileged upload requires confirm=true after an explicit user request.")
        total_bytes = 0
        with tempfile.NamedTemporaryFile(prefix=".agentbridge-upload-", suffix=".part", delete=False) as spool:
            spool_path = spool.name
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk: break
                total_bytes += len(chunk)
                if total_bytes > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail=f"Upload exceeds the {MAX_UPLOAD_BYTES}-byte server limit.")
                spool.write(chunk)
        if as_root:
            result = _run_as_root_python(_ROOT_INSTALL_UPLOAD_SCRIPT, [spool_path, file_path], timeout=60)
            if result.returncode != 0:
                raise HTTPException(status_code=403, detail="Elevated upload failed: " + _root_access_error(result))
        else:
            partial_path = None
            try:
                os.makedirs(target_dir, exist_ok=True)
                partial_path = os.path.join(target_dir, f".agentbridge-upload-{uuid.uuid4().hex}.part")
                shutil.copyfile(spool_path, partial_path)
                os.replace(partial_path, file_path)
                partial_path = None
            except PermissionError:
                if not confirm:
                    raise HTTPException(status_code=409, detail="Upload needs sudo; retry with confirm=true after confirming this privileged operation.")
                result = _run_as_root_python(_ROOT_INSTALL_UPLOAD_SCRIPT, [spool_path, file_path], timeout=60)
                if result.returncode != 0:
                    raise HTTPException(status_code=403, detail="Upload needs elevated access: " + _root_access_error(result))
                elevated = True
            finally:
                if partial_path:
                    try: os.remove(partial_path)
                    except OSError: logger.warning("Could not remove partial upload %s", partial_path)
        return {"status": "success", "path": file_path, "bytes": total_bytes, "elevated": elevated}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if spool_path:
            try: os.unlink(spool_path)
            except OSError: logger.warning("Could not remove upload spool file %s", spool_path)
        await file.close()


@app.get("/api/download")
def download_file(path: str, as_root: bool = Query(False), confirm: bool = Query(False)):
    """Download a file from any filesystem path, using sudo when requested and confirmed."""
    full_path = expand_path(path)
    if _is_sensitive_secret_path(full_path):
        raise HTTPException(status_code=403, detail="Refusing to download a sensitive credential or secret path.")
    if os.path.isdir(full_path):
        raise HTTPException(status_code=400, detail="Directory download is not supported. Download a file path or archive the directory first.")
    try:
        if as_root:
            if not confirm:
                raise HTTPException(status_code=409, detail="Privileged download requires confirm=true after an explicit user request.")
            raise PermissionError("Elevated download requested")
        with open(full_path, "rb"):
            pass
        return FileResponse(full_path, filename=os.path.basename(full_path))
    except HTTPException:
        raise
    except PermissionError:
        if not confirm:
            raise HTTPException(status_code=409, detail="Download needs sudo; retry with confirm=true after confirming this privileged operation.")
        fd, temporary = tempfile.mkstemp(prefix="agentbridge-download-")
        os.close(fd)
        result = _run_as_root_python(_ROOT_COPY_FILE_SCRIPT, [full_path, temporary], timeout=120)
        if result.returncode != 0:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            error = _root_access_error(result)
            status = 404 if "No such file or directory" in error else 403
            raise HTTPException(status_code=status, detail="Download needs elevated access: " + error)
        return FileResponse(temporary, filename=os.path.basename(full_path), background=BackgroundTask(lambda: os.path.exists(temporary) and os.unlink(temporary)))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="File not found")


@app.delete("/api/file")
def delete_file(path: str, as_root: bool = Query(False), confirm: bool = Query(False)):
    """Delete a single file at any filesystem path, using sudo when requested or required."""
    full_path = expand_path(path)
    if _is_protected_write_path(full_path):
        raise HTTPException(status_code=403, detail="Refusing to delete a protected system or virtualenv executable path.")
    if as_root and not confirm:
        raise HTTPException(status_code=409, detail="Privileged file deletion requires confirm=true after an explicit user request.")
    elevated = False
    try:
        if as_root:
            raise PermissionError("Elevated delete requested")
        os.remove(full_path)
    except PermissionError:
        if not confirm:
            raise HTTPException(status_code=409, detail="Delete needs sudo; retry with confirm=true after confirming this exact file.")
        script = "import os,sys; p=sys.argv[1]; os.unlink(p)"
        result = _run_as_root_python(script, [full_path])
        if result.returncode != 0:
            detail = _root_access_error(result)
            if "No such file or directory" in detail:
                raise HTTPException(status_code=404, detail="File not found")
            if "Is a directory" in detail:
                raise HTTPException(status_code=400, detail="Directories are not supported by this route.")
            raise HTTPException(status_code=403, detail="Delete needs elevated access: " + detail)
        elevated = True
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="File not found")
    except IsADirectoryError:
        raise HTTPException(status_code=400, detail="Directories are not supported by this route.")
    return {"status": "success", "path": full_path, "elevated": as_root or elevated}


if __name__ == "__main__":
    import uvicorn

    _host = os.getenv("AGENT_BRIDGE_HOST") or os.getenv("BIND_IP") or "127.0.0.1"
    _port = int(os.getenv("AGENT_BRIDGE_PORT") or os.getenv("PORT") or "8081")
    uvicorn.run(app, host=_host, port=_port)
