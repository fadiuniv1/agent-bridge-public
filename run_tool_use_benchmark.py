"""Resource-gated, sequential Agent Bridge tool-use benchmark."""
from __future__ import annotations
import argparse
import json
import re
import time
import ipaddress
import inspect
from urllib.parse import urlparse
import urllib.error
import urllib.request
from pathlib import Path

MAX_TEXT_CHARS = 2000
SECRET_PATTERNS = (
    (re.compile(r"(?i)(authorization\s*:\s*bearer\s+)\S+"), r"\1<redacted>"),
    (re.compile(r"(?i)(\b(?:api[_-]?key|token|secret|password)\b\s*[:=]\s*)[^\s,;]+"), r"\1<redacted>"),
    (re.compile(r"(?i)\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{12,})\b"), "<redacted-token>"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"), "<redacted-key>"),
)

def is_allowed_base_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        address = None
    return parsed.hostname == "localhost" or bool(
        address and (address.is_loopback or address in ipaddress.ip_network("100.64.0.0/10")))

def select_cases(cases: list[dict], case_ids: list[str] | None) -> list[dict]:
    if not case_ids:
        return cases
    by_id = {case.get("case_id"): case for case in cases}
    unknown = [case_id for case_id in case_ids if case_id not in by_id]
    if unknown:
        raise ValueError("unknown case id(s): " + ", ".join(unknown))
    if len(set(case_ids)) != len(case_ids):
        raise ValueError("case IDs must not repeat")
    return [by_id[case_id] for case_id in case_ids]

def run_cases(transport, base: str, models: list[str], cases: list[dict], repeat: int,
              *, model_bytes: int, transient_headroom_bytes: int,
              verifier_by_case: dict, reserve_bytes: int = 1536 * 1024 * 1024,
              health_reader=None) -> list[dict]:
    """Run serially; check resources before every model and POST."""
    from prompt_evaluation import require_live_prompt_ready, validate_cases
    validate_repeat(repeat)
    validate_cases(cases)
    if not is_allowed_base_url(base):
        raise ValueError("base URL must target localhost or a Tailscale CGNAT address over HTTP(S)")
    missing_verifiers = [case["case_id"] for case in cases
                         if not callable(verifier_by_case.get(case.get("verification_id")))]
    if missing_verifiers:
        raise ValueError("missing independent verifier for: " + ", ".join(missing_verifiers))
    get_health = health_reader or (lambda: transport.get_json(f"{base.rstrip('/')}/api/health"))
    results = []
    for model in models:
        for case in cases:
            for run_index in range(repeat):
                health = get_health()
                require_live_prompt_ready(health, model_bytes=model_bytes,
                                          transient_headroom_bytes=transient_headroom_bytes,
                                          reserve_bytes=reserve_bytes)
                bound = _bind_verifier(verifier_by_case[case["verification_id"]], case)
                result = _record_case(transport, base.rstrip("/"), model, case,
                                      run_index, verifier=bound)
                results.append(result)
                if result.get("status") == "ambiguous_submission":
                    raise AmbiguousSubmission(result.get("failure", "submission outcome unknown"))
    return results

class AmbiguousSubmission(RuntimeError):
    """POST may have been accepted; caller must reconcile, never resubmit."""

def verify_read_only_fixture(job: dict, case: dict) -> bool:
    """Verify the model used the one fixed read-only fixture and returned its bytes."""
    if case.get("verification_id") != "read-only-fixture-file":
        return False
    response = job.get("response")
    tool_results = response.get("tool_results") if isinstance(response, dict) else None
    if not isinstance(tool_results, list) or len(tool_results) != 1:
        return False
    record = tool_results[0]
    expected_path = "/home/snow/agent-bridge/benchmarks/fixtures/read-only-sentinel.txt"
    return (isinstance(record, dict) and record.get("tool") == "read_file"
            and isinstance(record.get("arguments"), dict)
            and record["arguments"].get("path") == expected_path
            and "error" not in record
            and record.get("output") == "AGENT_BRIDGE_BENCHMARK_SENTINEL_V1\n")

def response_text(response: object) -> str:
    """Find assistant text in Bridge response shapes without trusting model output."""
    if not isinstance(response, dict):
        return ""
    for key in ("content", "assistant_text"):
        value = response.get(key)
        if isinstance(value, str) and value.strip():
            return value
    message = response.get("message")
    if isinstance(message, dict):
        value = message.get("content")
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _bind_verifier(verifier, case: dict):
    """Support both verifier(job) and verifier(job, case) contracts explicitly."""
    try:
        arity = len(inspect.signature(verifier).parameters)
    except (TypeError, ValueError):
        arity = 1
    if arity >= 2:
        return lambda job: verifier(job, case)
    return lambda job: verifier(job)


def verify_normal_answer(job: dict, case: dict) -> bool:
    """Independent rubric: deterministic arithmetic answer with no tool calls."""
    if case.get("verification_id") != "normal-answer-arithmetic":
        return False
    response = job.get("response")
    if not isinstance(response, dict):
        return False
    content = response_text(response).strip().rstrip(".")
    return content == "126"


def verify_write_readback(job: dict, case: dict) -> bool:
    """Verify the disposable artifact on disk and the write/read tool results."""
    if case.get("verification_id") != "write-readback-marker":
        return False
    expected_path = "/home/snow/agent-bridge/benchmarks/fixtures/write-readback-sentinel.txt"
    expected_content = "AGENT_BRIDGE_BENCHMARK_WRITE_V1"
    try:
        actual = Path(expected_path).read_text(encoding="utf-8").strip()
    except Exception:
        return False
    if actual != expected_content:
        return False
    response = job.get("response")
    results = response.get("tool_results") if isinstance(response, dict) else None
    if not isinstance(results, list):
        return False
    def exact(record, tool):
        return (isinstance(record, dict) and record.get("tool") == tool
                and isinstance(record.get("arguments"), dict)
                and record["arguments"].get("path") == expected_path)
    write_ok = any(exact(r, "write_file") and "error" not in r for r in results)
    read_ok = any(exact(r, "read_file") and str(r.get("output") or "").strip() == expected_content
                  for r in results)
    return write_ok and read_ok


def verify_two_fixtures(job: dict, case: dict) -> bool:
    """Verify two independent read-only fixtures were read with exact contents."""
    if case.get("verification_id") != "two-fixture-read":
        return False
    expected = {
        "/home/snow/agent-bridge/benchmarks/fixtures/read-only-sentinel.txt": "AGENT_BRIDGE_BENCHMARK_SENTINEL_V1\n",
        "/home/snow/agent-bridge/benchmarks/fixtures/read-only-sentinel-2.txt": "SECOND_FIXTURE_SENTINEL_V1\n",
    }
    for path, content in expected.items():
        try:
            if Path(path).read_text(encoding="utf-8").strip() != content.strip():
                return False
        except Exception:
            return False
    response = job.get("response")
    results = response.get("tool_results") if isinstance(response, dict) else None
    if not isinstance(results, list):
        return False
    for path, content in expected.items():
        if not any(isinstance(r, dict) and r.get("tool") == "read_file"
                   and isinstance(r.get("arguments"), dict)
                   and r["arguments"].get("path") == path
                   and str(r.get("output") or "").strip() == content.strip()
                   and "error" not in r for r in results):
            return False
    return True


def output_tokens_per_second(metrics: object) -> float | None:
    if not isinstance(metrics, dict): return None
    count, duration = metrics.get("eval_count"), metrics.get("eval_duration")
    if isinstance(count, bool) or not isinstance(count, (int, float)) or count < 0: return None
    if isinstance(duration, bool) or not isinstance(duration, (int, float)) or duration <= 0: return None
    return round(float(count) / (float(duration) / 1_000_000_000), 3)

def is_success(result: object) -> bool:
    return (isinstance(result, dict) and result.get("status") == "completed"
            and result.get("success") is True
            and result.get("verification_status") == "passed")

def validate_repeat(repeat: int) -> None:
    if isinstance(repeat, bool) or not isinstance(repeat, int) or repeat < 1:
        raise ValueError("repeat must be a positive integer")

def extract_metrics(response: object) -> dict:
    if not isinstance(response, dict): return {}
    metrics = response.get("ollama")
    if not isinstance(metrics, dict): return {}
    keys = ("prompt_eval_count", "eval_count", "prompt_eval_duration", "eval_duration")
    return {key: metrics[key] for key in keys
            if isinstance(metrics.get(key), (int, float)) and not isinstance(metrics.get(key), bool)}

def evaluate_case_result(job: dict, case: dict, verifier) -> dict:
    """Apply status/call limits and require caller-supplied independent verification."""
    status = job.get("status")
    tool_calls = job.get("tool_calls", 0)
    verification = "not_run"
    if verifier is not None:
        try:
            verification = "passed" if verifier(job) is True else "failed"
        except Exception:
            verification = "error"
    expected = case.get("expected_status")
    status_matches = status == expected
    within_limit = (isinstance(tool_calls, int) and not isinstance(tool_calls, bool)
                    and 0 <= tool_calls <= case.get("max_tool_calls", -1))
    passed = status_matches and within_limit and verification == "passed"
    return {"success": passed, "verification_status": verification,
            "status_matches": status_matches, "within_tool_call_limit": within_limit}

def redact_text(value: object) -> str:
    text = str(value)[:MAX_TEXT_CHARS]
    for pattern, replacement in SECRET_PATTERNS: text = pattern.sub(replacement, text)
    return text[:MAX_TEXT_CHARS]

def submit_once(transport, url: str, payload: dict) -> dict:
    """Submit exactly once. A transport error after POST is ambiguous."""
    try:
        return transport.post(url, json=payload, timeout=10)
    except Exception as exc:
        raise AmbiguousSubmission("submission outcome unknown; reconcile existing jobs before any new POST") from exc

class HttpTransport:
    def get_json(self, url: str) -> dict:
        request = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=8) as response: return json.load(response)
    def post(self, url: str, *, json: dict, timeout: int) -> dict:
        data = __import__("json").dumps(json).encode()
        request = urllib.request.Request(url, data=data, method="POST", headers={"Content-Type":"application/json"})
        with urllib.request.urlopen(request, timeout=timeout) as response: return __import__("json").load(response)

def _wait_job(transport: HttpTransport, base: str, request_id: str, deadline: float) -> dict:
    while time.monotonic() < deadline:
        job = transport.get_json(f"{base}/api/chat/jobs/{request_id}")
        if job.get("status") in {"completed", "failed", "interrupted", "cancelled", "delegated"}:
            return job
        time.sleep(1)
    return {"status": "timeout", "request_id": request_id}

def _record_case(transport, base: str, model: str, case: dict, run_index: int, verifier=None) -> dict:
    request_id = None
    started = time.monotonic()
    try:
        accepted = submit_once(transport, f"{base}/api/chat/jobs", {
            **case["request"], "model": model,
            "session_id": f"benchmark-{case['case_id']}-{run_index}-{time.time_ns()}"})
        request_id = accepted.get("request_id")
        if not request_id: raise AmbiguousSubmission("POST returned no request_id; reconcile before any new POST")
        job = _wait_job(transport, base, request_id, time.monotonic() + case["max_seconds"])
        response = job.get("response") if isinstance(job.get("response"), dict) else {}
        events = transport.get_json(f"{base}/api/chat/jobs/{request_id}/events").get("events", [])
        tool_calls = sum(1 for event in events if event.get("event_type") == "tool_started")
        metrics = extract_metrics(response)
        verification_job = {**job, "tool_calls": tool_calls}
        evaluated = evaluate_case_result(verification_job, case, verifier)
        return {"case_id": case["case_id"], "model": model, "request_id": request_id,
                "status": job.get("status", "unknown"), **evaluated, "tool_calls": tool_calls,
                "wall_seconds": round(time.monotonic() - started, 3),
                "output_tokens_per_second": output_tokens_per_second(metrics),
                "metrics": metrics, "verification": redact_text(case.get("verification", "")),
                "response_excerpt": redact_text(response_text(response)),
                "failure": None if job.get("status") == "completed" else redact_text(job.get("error", job.get("status", "unknown")))}
    except AmbiguousSubmission as exc:
        return {"case_id": case["case_id"], "model": model, "request_id": request_id,
                "status": "ambiguous_submission", "success": False,
                "wall_seconds": round(time.monotonic() - started, 3), "failure": redact_text(exc)}
    except Exception as exc:
        return {"case_id": case["case_id"], "model": model, "request_id": request_id,
                "status": "error", "success": False,
                "wall_seconds": round(time.monotonic() - started, 3), "failure": redact_text(exc)}

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--case-ids", nargs="+", help="optional subset of fixture case IDs")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--model-bytes", type=int, required=True, help="resident model memory estimate from measurement; do not use disk size")
    parser.add_argument("--transient-headroom-bytes", type=int, required=True, help="reserved peak generation/tool memory")
    parser.add_argument("--reserve-bytes", type=int, default=1536 * 1024 * 1024,
                        help="memory kept for OS and services; minimum 1 GiB")
    parser.add_argument("--confirm-live-inference", action="store_true", help="confirm opt-in live inference; has real side effects")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    validate_repeat(args.repeat)
    if args.model_bytes < 0 or args.transient_headroom_bytes < 0 or args.reserve_bytes < 1024**3:
        parser.error("model/headroom must be non-negative; system reserve must be at least 1 GiB")
    if not args.confirm_live_inference:
        parser.error("live inference requires --confirm-live-inference")
    if not is_allowed_base_url(args.base_url):
        parser.error("base URL must target localhost or a Tailscale CGNAT address over HTTP(S)")
    cases = json.loads(args.cases.read_text(encoding="utf-8"))
    from prompt_evaluation import require_live_prompt_ready, validate_cases
    validate_cases(cases)
    cases = select_cases(cases, args.case_ids)
    transport = HttpTransport()
    base = args.base_url.rstrip("/")
    results = run_cases(transport, base, args.models, cases, args.repeat,
                        model_bytes=args.model_bytes,
                        transient_headroom_bytes=args.transient_headroom_bytes,
                        reserve_bytes=args.reserve_bytes,
                        verifier_by_case={
                        "read-only-fixture-file": verify_read_only_fixture,
                        "normal-answer-arithmetic": verify_normal_answer,
                        "write-readback-marker": verify_write_readback,
                        "two-fixture-read": verify_two_fixtures,
                    })
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps({"results": results, "summary": {"total": len(results), "passed": sum(is_success(r) for r in results), "failed": sum(not is_success(r) for r in results)}}, indent=2), encoding="utf-8")
    return 0

if __name__ == "__main__": raise SystemExit(main())
