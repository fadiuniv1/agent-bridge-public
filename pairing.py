"""Short-lived, secret-free pairing codes for MYlocalAI QR onboarding.

The QR carries only endpoint URLs and a one-time 8-character code. No
BRIDGE_TOKEN or other credential is ever placed in a QR or on screen.
"""
import ipaddress
import json
import re
import secrets
import threading
import time
from urllib.parse import urlsplit

PAIR_TTL_SECONDS = 300
CODE_RE = re.compile(r"^[A-HJ-NP-Z2-9]{8}$")
_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_TAILNET = ipaddress.ip_network("100.64.0.0/10")

_lock = threading.Lock()
_codes = {}       # code -> (expires_at, created_at)
_attempts = {}    # client_ip -> (window_start, count)


def is_allowed_pair_url(url: str) -> bool:
    """Only http(s) private/Tailscale/LAN/localhost endpoints are accepted."""
    try:
        parsed = urlsplit(str(url or "").strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        if parsed.username or parsed.password:
            return False
        host = parsed.hostname.lower().strip("[]")
        if host in ("localhost", "127.0.0.1", "::1"):
            return True
        ip = ipaddress.ip_address(host)
        return ip.is_private or ip.is_loopback or ip in _TAILNET
    except (ValueError, TypeError):
        return False


def _purge(now: float) -> None:
    for code, (expires, _) in list(_codes.items()):
        if expires <= now:
            _codes.pop(code, None)
    for ip, (start, _) in list(_attempts.items()):
        if now - start > 60:
            _attempts.pop(ip, None)


def create_pair_code(now: float = None) -> str:
    now = time.time() if now is None else float(now)
    with _lock:
        _purge(now)
        for _ in range(16):
            code = "".join(secrets.choice(_ALPHABET) for _ in range(8))
            if code not in _codes:
                _codes[code] = (now + PAIR_TTL_SECONDS, now)
                return code
    raise RuntimeError("Could not allocate pairing code")


def verify_pair_code(code: str, client_ip: str = "", now: float = None) -> tuple[bool, str]:
    now = time.time() if now is None else float(now)
    clean = str(code or "").strip().upper()
    with _lock:
        _purge(now)
        start, count = _attempts.get(client_ip or "unknown", (now, 0))
        if count >= 10:
            return False, "Too many pairing attempts; generate a new QR."
        _attempts[client_ip or "unknown"] = (start, count + 1)
        if not CODE_RE.fullmatch(clean):
            return False, "Invalid pairing code."
        entry = _codes.get(clean)
        if entry is None:
            return False, "Pairing code expired or already used."
        _codes.pop(clean, None)
        return True, "ok"


def build_pair_payload(bridge_url: str, portal_url: str, code: str) -> dict:
    return {
        "v": 1,
        "bridge": str(bridge_url or "").rstrip("/"),
        "portal": str(portal_url or "").rstrip("/"),
        "pair": str(code or "").strip().upper(),
    }


def parse_pair_payload(raw: str) -> dict | None:
    try:
        data = json.loads(str(raw or ""))
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or data.get("v") != 1:
        return None
    bridge = str(data.get("bridge") or "").rstrip("/")
    portal = str(data.get("portal") or "").rstrip("/")
    pair = str(data.get("pair") or "").strip().upper()
    if not (is_allowed_pair_url(bridge) and is_allowed_pair_url(portal) and CODE_RE.fullmatch(pair)):
        return None
    return {"v": 1, "bridge": bridge, "portal": portal, "pair": pair}


def active_code_count() -> int:
    with _lock:
        _purge(time.time())
        return len(_codes)
