"""Pure validation and resource gate for opt-in live prompt evaluations.

This module performs no network calls and never submits or retries prompts.
"""
from __future__ import annotations


class LivePromptGateError(ValueError):
    """Raised when current health snapshot does not permit live inference."""


_REQUIRED_CASE_FIELDS = {
    "case_id", "prompt_class", "model_tier", "request", "expected_status",
    "verification", "max_seconds", "max_tool_calls",
}


def validate_cases(cases: object) -> None:
    """Validate deterministic evaluation case records without executing them."""
    if not isinstance(cases, list) or not cases:
        raise ValueError("cases must be a non-empty list")

    seen_ids: set[str] = set()
    for index, case in enumerate(cases):
        if not isinstance(case, dict):
            raise ValueError(f"case {index} must be an object")
        missing = _REQUIRED_CASE_FIELDS - case.keys()
        if missing:
            raise ValueError(f"case {index} missing fields: {', '.join(sorted(missing))}")
        case_id = case["case_id"]
        if not isinstance(case_id, str) or not case_id.strip():
            raise ValueError(f"case {index} case_id must be non-empty text")
        if case_id in seen_ids:
            raise ValueError(f"duplicate case_id: {case_id}")
        seen_ids.add(case_id)
        for field in ("prompt_class", "model_tier", "expected_status", "verification"):
            if not isinstance(case[field], str) or not case[field].strip():
                raise ValueError(f"case {case_id} {field} must be non-empty text")
        if not isinstance(case["request"], dict):
            raise ValueError(f"case {case_id} request must be an object")
        if isinstance(case["max_seconds"], bool) or not isinstance(case["max_seconds"], int) or case["max_seconds"] <= 0:
            raise ValueError(f"case {case_id} max_seconds must be a positive integer")
        if isinstance(case["max_tool_calls"], bool) or not isinstance(case["max_tool_calls"], int) or case["max_tool_calls"] < 0:
            raise ValueError(f"case {case_id} max_tool_calls must be a non-negative integer")


def require_live_prompt_ready(
    health: object,
    *,
    model_bytes: int = 0,
    transient_headroom_bytes: int = 0,
    reserve_bytes: int = 1536 * 1024 * 1024,
) -> None:
    """Reject live inference unless one fresh health snapshot meets strict gates.

    Caller must obtain the health snapshot separately and request user approval.
    This function does not infer freshness, call services, or grant approval.
    """
    gib = 1024 ** 3
    if not isinstance(health, dict) or health.get("status") != "ok":
        raise LivePromptGateError("Bridge health is missing or not healthy")
    memory = health.get("memory")
    if not isinstance(memory, dict):
        raise LivePromptGateError("host memory readings are missing")
    available = memory.get("available_bytes")
    if isinstance(available, bool) or not isinstance(available, int) or available <= 0:
        raise LivePromptGateError("available RAM is missing or invalid")
    for section in ("jobs", "software_tasks"):
        counts = health.get(section)
        if not isinstance(counts, dict):
            raise LivePromptGateError(f"{section} counts are missing")
        for key in ("running", "queued"):
            value = counts.get(key)
            if isinstance(value, bool) or not isinstance(value, int) or value != 0:
                raise LivePromptGateError(f"{section} is not idle")
    if (isinstance(model_bytes, bool) or not isinstance(model_bytes, int) or model_bytes < 0
            or isinstance(transient_headroom_bytes, bool)
            or not isinstance(transient_headroom_bytes, int) or transient_headroom_bytes < 0
            or isinstance(reserve_bytes, bool) or not isinstance(reserve_bytes, int)
            or reserve_bytes < gib):
        raise LivePromptGateError("model/headroom estimates must be non-negative integers and reserve must be at least 1 GiB")
    if available < model_bytes + transient_headroom_bytes + reserve_bytes:
        raise LivePromptGateError("available RAM does not cover measured model cost, transient headroom, and system reserve")
