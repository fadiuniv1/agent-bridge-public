#!/usr/bin/env python3
"""A/B benchmark for the Ponytail action-guide prompt. Stdlib only.

Usage: python3 ab_ponytail.py <base_url> <results_json>
Pins every job to qwen3.5:4b and uses a fresh session per sample.
"""
import json, shutil, sys, time, urllib.request
from pathlib import Path
from uuid import uuid4

BASE = sys.argv[1].rstrip("/")
OUT = Path(sys.argv[2])
SCRATCH = Path("/home/snow/Desktop/ab-bench")
shutil.rmtree(SCRATCH, ignore_errors=True)
SCRATCH.mkdir(parents=True, exist_ok=True)

# 'auto' and the literal 'qwen3.5:4b' are treated as auto-routing by select_chat_model,
# so the chat case is padded past 400 chars to force the strong path without the API pin.
CHAT_PROMPT = ("In one sentence, what is Tailscale? " +
               "Context padding for controlled routing: " + "neutral " * 60)

CASES = [
    ("chat", CHAT_PROMPT, "direct"),
    ("file_write", "Write the text 'hello' to /home/snow/Desktop/ab-bench/note.txt and verify it", "direct"),
    ("website", "Create a tiny static HTML page with a heading in /home/snow/Desktop/ab-bench/site and verify it", "direct"),
    ("full_mode", "Write a short README to /home/snow/Desktop/ab-bench/README.md and verify it", "full"),
]
SAMPLES_BY_CASE = {"chat": 3, "file_write": 3, "website": 3, "full_mode": 1}
MODEL = "qwen3.5:4b"

def post(path, body):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)

def get(path):
    with urllib.request.urlopen(BASE + path, timeout=30) as r:
        return json.load(r)

version = get("/api/version")
mode = "on" if version.get("ponytail_guide_enabled") else "off"
rows = []
for case, prompt, tool_mode in CASES:
    for sample in range(1, SAMPLES_BY_CASE[case] + 1):
        started = time.time()
        ack = post("/api/chat/jobs", {
            "session_id": "ab-%s-%s-%s" % (mode, case, uuid4().hex[:8]),
            "prompt": prompt, "tool_mode": tool_mode, "model": MODEL,
        })
        rid = ack["request_id"]
        status = {}
        for _ in range(900):
            status = get("/api/chat/jobs/" + rid)
            if status.get("status") in {"completed", "failed", "cancelled", "interrupted"}:
                break
            time.sleep(1)
        elapsed = round(time.time() - started, 1)
        resp = status.get("response") or {}
        answer = str(resp.get("assistant_text") or "")
        ollama = resp.get("ollama") or {}
        footer_pos = answer.rfind("Skipped:")
        rows.append({
            "mode": mode, "case": case, "sample": sample, "request_id": rid,
            "status": status.get("status"), "model": resp.get("model_used"),
            "prompt_tokens": ollama.get("prompt_eval_count"),
            "output_tokens": ollama.get("eval_count"),
            "wall_seconds": elapsed, "answer_chars": len(answer),
            "tools": len(resp.get("tool_results") or []),
            "has_footer": footer_pos >= 0,
            "footer_is_last_block": footer_pos >= 0 and "Risk:" in answer[footer_pos:],
        })
        print(json.dumps(rows[-1], ensure_ascii=False), flush=True)

OUT.parent.mkdir(parents=True, exist_ok=True)
OUT.write_text(json.dumps({"mode": mode, "version": version, "rows": rows}, indent=2), encoding="utf-8")
shutil.rmtree(SCRATCH, ignore_errors=True)
print("DONE", mode, len(rows), "samples", flush=True)
