"""Low-budget context policy: compaction first, chunking only when truly oversized."""

PROTECTED_MARKERS = ("[Self-check", "[Verification ", "[Unverified]")


def is_protected_tool_message(message: dict) -> bool:
    """Never compact repair guidance or verification outcomes."""
    if not isinstance(message, dict) or message.get("role") != "tool":
        return False
    text = str(message.get("content") or "")
    return any(marker in text for marker in PROTECTED_MARKERS)


def compact_tool_history(messages: list, keep_recent: int = 2, limit: int = 200) -> tuple[list, int]:
    """Return (messages, compacted_count); protects self-check/verification tool outputs."""
    msgs = list(messages or [])
    tool_indices = [i for i, m in enumerate(msgs)
                    if isinstance(m, dict) and m.get("role") == "tool"]
    older = set(tool_indices[:-keep_recent]) if keep_recent > 0 else set(tool_indices)
    out, compacted = [], 0
    for i, message in enumerate(msgs):
        if i not in older or is_protected_tool_message(message):
            out.append(message)
            continue
        clone = dict(message)
        text = str(clone.get("content") or "").strip()
        first = text.splitlines()[0] if text else ""
        clone["content"] = (first[:limit].rstrip() + " [tool output compacted]") if first else "[tool output compacted]"
        out.append(clone)
        compacted += 1
    return out, compacted


def digest_chunk_size(effective_ctx: int) -> int:
    """Adaptive digest section size: fewer Ollama calls at 12k ctx, safe at 4k ctx."""
    ctx = max(1024, int(effective_ctx or 8192))
    return min(12000, max(5000, int(ctx * 1.8)))


def carry_forward(notes: list[str], max_chars: int = 500) -> str:
    """Short rolling fact carry-over between digest sections (newest notes first)."""
    out = []
    used = 0
    for note in reversed(list(notes or [])):
        line = " ".join(str(note or "").split())[:240]
        if not line:
            continue
        if used + len(line) + 1 > max_chars:
            break
        out.append(line)
        used += len(line) + 1
    return "\n".join(reversed(out))
