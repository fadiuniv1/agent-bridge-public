"""Deterministic, bounded read-only tools for the agent bridge.

No eval/exec, no shell=True, no writes, no sensitive files.
"""
import ast
import json
import os
import re
import subprocess
from pathlib import Path

HOME = Path(os.path.expanduser("~")).resolve()
EXCLUDE_DIRS = {".git", "venv", ".venv", "__pycache__", "node_modules", ".cache", ".mypy_cache"}
SECRET_NAMES = {
    "shadow", "gshadow", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
    ".env", ".env.local", "hermes.env", "agent-bridge.env", "keystore.properties",
}


def _is_secret_path(path: Path) -> bool:
    name = path.name.lower()
    return (name in SECRET_NAMES or name.endswith((".pem", ".key", ".p12", ".pfx", ".jks", ".keystore"))
            or name.startswith(("id_rsa", "id_ed25519", "id_ecdsa")))


def _safe_path(raw: str, allow_root: bool = False) -> Path:
    text = str(raw or ".").strip()
    p = Path(os.path.expanduser(text))
    if not p.is_absolute():
        p = HOME / p
    resolved = p.resolve()
    if not allow_root:
        import tempfile
        roots = (HOME, Path(tempfile.gettempdir()).resolve())
        if not any(_within(resolved, r) for r in roots):
            raise ValueError("Path must stay inside the home or temp directory")
    return resolved


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def search_files(args: dict) -> dict:
    """Bounded literal/regex text search under HOME (excludes secrets and build dirs)."""
    args = args or {}
    pattern = str(args.get("pattern") or "").strip()
    if not pattern:
        return {"matches": [], "error": "pattern is required"}
    pattern = pattern[:200]
    use_regex = bool(args.get("regex", False))
    try:
        rx = re.compile(pattern, re.IGNORECASE if not use_regex else 0)
    except re.error as exc:
        return {"matches": [], "error": f"invalid regex: {exc}"}
    try:
        root = _safe_path(args.get("path") or ".")
    except (ValueError, OSError) as exc:
        return {"matches": [], "error": str(exc)}
    if root.is_file():
        files = [root] if not _is_secret_path(root) else []
    else:
        files = []
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDE_DIRS)
            for name in sorted(filenames):
                fp = Path(dirpath) / name
                if not _is_secret_path(fp):
                    files.append(fp)
                if len(files) >= 4000:
                    break
            if len(files) >= 4000:
                break
    max_matches = min(40, max(1, int(args.get("max_matches") or 40)))
    matches, scanned = [], 0
    for fp in files:
        try:
            if fp.stat().st_size > 200_000:
                continue
            text = fp.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        scanned += 1
        for line_no, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                matches.append({
                    "path": str(fp),
                    "line": line_no,
                    "text": line.strip()[:200],
                })
                if len(matches) >= max_matches:
                    return {"matches": matches, "searched_files": scanned, "truncated": True}
    return {"matches": matches, "searched_files": scanned, "truncated": len(files) > scanned}


def git_inspect(args: dict) -> dict:
    """Fixed, read-only git inspection commands; no arbitrary subcommands."""
    args = args or {}
    action = str(args.get("action") or "status").strip().lower()
    commands = {
        "status": ["status", "--short", "-b"],
        "diff-stat": ["diff", "--stat"],
        "log": ["log", "-n", "8", "--oneline"],
        "show": ["show", "--stat", "HEAD"],
    }
    if action not in commands:
        return {"error": "action must be one of status, diff-stat, log, show"}
    try:
        root = _safe_path(args.get("path") or ".")
    except (ValueError, OSError) as exc:
        return {"error": str(exc)}
    if not (root / ".git").exists():
        return {"error": f"Not a git repository: {root}"}
    try:
        proc = subprocess.run(
            ["git", "-C", str(root)] + commands[action],
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"error": str(exc)}
    return {"action": action, "path": str(root), "exit_code": proc.returncode,
            "output": (proc.stdout or proc.stderr)[:12000]}


def json_query(args: dict) -> dict:
    """Dotted-key lookup inside a JSON file or inline JSON string (no eval)."""
    args = args or {}
    try:
        raw = args.get("text")
        if raw is None:
            path = _safe_path(args.get("path") or "")
            if _is_secret_path(path) or not path.is_file() or path.stat().st_size > 1_000_000:
                return {"error": "JSON file not readable or too large"}
            raw = path.read_text(encoding="utf-8", errors="replace")
        data = json.loads(str(raw))
        key_path = str(args.get("key_path") or "").strip()
        for key in ([k for k in key_path.split(".") if k] if key_path else []):
            if isinstance(data, dict):
                data = data.get(key)
            elif isinstance(data, list) and key.isdigit():
                idx = int(key)
                data = data[idx] if idx < len(data) else None
            else:
                data = None
                break
        return {"found": data is not None, "value": json.dumps(data, ensure_ascii=False, default=str)[:12000]}
    except (ValueError, TypeError, OSError) as exc:
        return {"error": str(exc)}


_BINOPS = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b,
    ast.FloorDiv: lambda a, b: a // b,
    ast.Mod: lambda a, b: a % b,
    ast.Pow: lambda a, b: a ** b,
}


def calculate(args: dict) -> dict:
    """Exact arithmetic via AST whitelist (no eval/exec)."""
    expr = str((args or {}).get("expression") or "").strip()[:300]
    if not expr:
        return {"error": "expression is required"}
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        return {"error": f"invalid expression: {exc.msg}"}

    def _eval(node):
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            val = _eval(node.operand)
            return val if isinstance(node.op, ast.UAdd) else -val
        if isinstance(node, ast.BinOp) and type(node.op) in _BINOPS:
            if isinstance(node.op, ast.Pow) and abs(_eval(node.right)) > 100:
                raise ValueError("exponent too large")
            return _BINOPS[type(node.op)](_eval(node.left), _eval(node.right))
        raise ValueError("unsupported expression element")

    try:
        value = _eval(tree)
        if isinstance(value, float) and not (abs(value) < 1e15):
            return {"error": "result out of range"}
        return {"expression": expr, "result": value}
    except (ValueError, ZeroDivisionError, OverflowError, TypeError) as exc:
        return {"error": str(exc)}


def model_stats(args: dict) -> dict:
    """Context, memory and loaded-model facts to help the agent self-regulate."""
    import server
    ram = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith(("MemTotal:", "MemAvailable:")):
                key, val = line.split(":", 1)
                ram[key.strip().lower()] = int(val.strip().split()[0]) * 1024
    except OSError:
        pass
    loaded = []
    try:
        import httpx
        resp = httpx.get(server.OLLAMA_API_BASE + "/api/ps", timeout=3)
        if resp.status_code == 200:
            loaded = [{"name": m.get("name"), "size": m.get("size"),
                       "context_length": m.get("context_length")}
                      for m in resp.json().get("models", [])]
    except Exception:
        pass
    model = str((args or {}).get("model") or "")
    return {
        "effective_ctx": server._effective_num_ctx(model) if model else None,
        "configured_num_ctx": server.OLLAMA_NUM_CTX,
        "num_predict": server.OLLAMA_NUM_PREDICT,
        "num_predict_action": server.OLLAMA_NUM_PREDICT_ACTION,
        "ram": ram,
        "loaded_models": loaded,
    }
