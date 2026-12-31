"""Outcome classification helpers shared by chat, jobs and tasks.

These are pure functions (only the standard library) so they can be tested and
reused without importing the FastAPI application.
"""
import re
from typing import Optional


def _claims_work_without_tools(text: str, tool_results: list, user_prompt: str = "") -> bool:
    """Detect the model narrating success when no change tool actually ran."""
    if tool_results:
        return False
    t = str(text or "").lower()
    if "remote execution summary" in t:
        return True
    if re.search(r"(?m)^\s*-\s*`?(?:write_file|read_file|list_files|run_command|transfer_file|delete_file)\s*\(", t):
        return True
    user_mentions_saved = bool(re.search(r"(?<![a-z0-9])saved\s+(?:on\s+the\s+pc|at)\b", str(user_prompt or ""), re.I))
    claims_other_mutation = bool(re.search(r"\b(?:created|wrote|written|updated|added|generated)\b", t))
    if user_mentions_saved and not claims_other_mutation:
        return False
    patterns = (
        r"successfully\s+(?:created|wrote|written|saved|updated|added|generated)",
        r"has\s+been\s+(?:created|written|saved|updated|added|generated)",
        r"\b(?:created|wrote|written|saved|updated|added|generated)\b[^.]{0,90}\b(?:file|folder|directory|readme|script|index\.html)\b",
        r"\bfile\b[^.]{0,50}\b(?:created|ready|done)\b",
    )
    return any(re.search(p, t) for p in patterns)


def _has_mutating_tool_attempt(tool_results: list) -> bool:
    mutating_tools = {"write_file", "transfer_file", "run_command", "start_background_command", "start_software_task", "manage_packages", "manage_service", "manage_schedule", "launch_application", "desktop_control"}
    for item in tool_results:
        tool = item.get("tool")
        if tool in mutating_tools:
            if tool == "run_command":
                cmd = str(item.get("arguments", {}).get("command", "")).strip()
                if cmd.startswith("mkdir") and len(tool_results) == 1:
                    continue
            return True
    return False

def _is_command_action_prompt(prompt: str) -> bool:
    """True when the requested action is a shell/system command rather than a file edit."""
    text = str(prompt or "").strip().lower()
    if not text:
        return False
    if re.search(r"\b(run_command|shell command|terminal command|execute (?:a )?command|run (?:a )?command)\b", text):
        return True
    if re.search(r"\bwhoami\b", text):
        return True
    if re.search(r"\b(?:run|execute)\s+[`'\"]?(?:id|whoami|ls|cat|df|free|ps|uptime|uname|hostname|systemctl|journalctl|apt-get|apt)\b", text):
        if not re.search(r"\b(file|files|folder|directory|website|web app|project|script|readme)\b", text):
            return True
    if re.search(
        r"\b(?:sudo|as_root|as root)\s+(?:-[A-Za-z]+\s+)?(?:id|whoami|ls|cat|df|free|ps|uptime|uname|hostname|systemctl|journalctl|apt-get|apt)\b",
        text,
    ):
        return True
    return False


def _prompt_mentions_elevation(prompt: str) -> bool:
    text = str(prompt or "").strip().lower()
    return bool(re.search(
        r"\b(as_root|as root|sudo|root (?:access|privilege|privileges|user|permission|permissions)|administrator|admin privilege|elevat\w*)\b",
        text,
    ))


def _command_recovery_hint(prompt: str) -> str:
    hint = (
        " This is a shell-command request: call run_command with the exact requested command and "
        "report its stdout/stderr; do not create files unless the user asked for file changes."
    )
    if _prompt_mentions_elevation(prompt):
        hint += (
            " The user asked for root/elevated access: set as_root=true and confirm=true on run_command; "
            "privileged commands are restricted to the safe allowlist."
        )
    return hint


def _mutation_recovery_message(turn: int, tool_mode: str, prompt: str = "") -> str:
    """Prompt text for the first/second forced mutation-recovery turn."""
    command_hint = _command_recovery_hint(prompt) if _is_command_action_prompt(prompt) else ""
    if turn <= 1:
        return (
            "Execution check: your response only described or inspected the work; no change tool has been called. "
            + ("Make the change now with write_file/run_command. " if tool_mode == "direct"
               else "For multi-step software work call start_software_task with the existing workspace, acceptance criteria, and verification commands; for a small change use write_file/run_command. ")
            + command_hint
            + "If an essential detail blocks the work, ask one short question and do not claim the change was made."
        )
    return (
        "Final execution check: the previous turn still made no change. You must call a change tool now. "
        + ("Call write_file with the exact absolute path and full content, then run_command to verify. " if tool_mode == "direct"
           else "Call start_software_task with the existing workspace, concrete acceptance criteria and verification commands, or call write_file/run_command for a small change. ")
        + command_hint
        + "Do not reply with text, a plan, or another inspection. If a detail truly blocks the work, state exactly what is missing."
    )


def _empty_action_recovery_message(tool_mode: str = "direct", prompt: str = "") -> str:
    """Prompt text after an empty model turn on an action request."""
    if _is_command_action_prompt(prompt):
        message = (
            "Your previous response was empty and nothing was changed. Do the requested work now: "
            "call run_command with the exact requested command and report stdout/stderr. "
            "Do not reply with text or a plan only."
        )
        if _prompt_mentions_elevation(prompt):
            message += (
                " For the requested root/elevated access, set as_root=true and confirm=true on run_command; "
                "privileged commands are restricted to the safe allowlist."
            )
        return message
    return (
        "Your previous response was empty and nothing was changed. Do the requested work now: "
        "call write_file for every file with its exact absolute path and complete content, "
        "then verify with read_file. Do not reply with text or a plan only."
    )


def _should_auto_queue_website(action_required: bool, mutation_recovery_turns: int,
                               has_software_task: bool, has_mutating_tool: bool,
                               is_website: bool) -> bool:
    """True when an explicit website build produced no durable task/change; queue early to avoid wasted turns."""
    return bool(
        action_required and mutation_recovery_turns >= 0
        and not has_software_task and not has_mutating_tool and is_website
    )

def _chat_software_tasks(tool_results: list) -> list:
    tasks = []
    for item in tool_results:
        if item.get("tool") != "start_software_task":
            continue
        result = item.get("data") or {}
        task = result.get("task") if isinstance(result, dict) else None
        if not isinstance(task, dict) or not task.get("task_id"):
            continue
        task_id = task["task_id"]
        tasks.append({
            "task_id": task_id,
            "status": task.get("status", "queued"),
            "phase": task.get("phase", "queued"),
            "reused": bool(result.get("reused", False)),
            "status_url": f"/api/tasks/{task_id}",
            "events_url": f"/api/tasks/{task_id}/events?after_id=0&limit=100",
            "diff_url": f"/api/tasks/{task_id}/diff",
        })
    return tasks


def _chat_software_task_error(tool_results: list) -> Optional[str]:
    # A later successful tool call means the task was queued; don't let an
    # earlier failed attempt make the Android client present the whole request
    # as failed.
    if _chat_software_tasks(tool_results):
        return None
    for item in tool_results:
        if item.get("tool") != "start_software_task":
            continue
        data = item.get("data") or {}
        if isinstance(data, dict) and data.get("error"):
            return str(data["error"])[:1000]
    return None

def _clean_noop_answer(text: str) -> str:
    """Keep a short clarifying question but drop narrated work the model never did."""
    candidate = str(text or "").strip()
    if not candidate:
        return ""
    if (candidate.endswith("?") and len(candidate) < 600
            and not re.search(r"\b(updated|created|wrote|written|enhanced|added|modified)\b", candidate, re.I)):
        return candidate
    return ""


def _not_executed_content(answer: str, notice: str) -> str:
    """Prefix the not-executed notice while keeping the answer the user already saw stream."""
    text = str(answer or "").strip()
    notice = str(notice or "").strip()
    if not text:
        return notice
    if not notice or notice in text:
        return text
    return notice + "\n\n" + text

_OUTCOMES = {
    "not_needed": "chat_ok",
    "tools_invoked": "work_done",
    "not_executed": "no_change",
    "task_queued": "delegated",
    "task_failed": "failed",
}


def _outcome_for(status: str, response: Optional[dict] = None) -> str:
    if status in ("failed", "cancelled", "interrupted"):
        return status
    execution = str((response or {}).get("execution_status") or "")
    return _OUTCOMES.get(execution, "unknown")
