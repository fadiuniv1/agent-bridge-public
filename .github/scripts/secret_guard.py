#!/usr/bin/env python3
"""Redacted secret, device-ID, and host-IP guard for public repositories.

Scans the checked-out tree using pattern classes only. No real identifier,
IP address, or credential value appears in this file or its output: findings
print only the rule name, relative path, and line number.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

MAX_FILE_BYTES = 2 * 1024 * 1024
SKIP_DIRS = {
    ".git", ".gradle", "build", "node_modules", "__pycache__",
    ".venv", "venv", ".idea", ".android", ".kotlin",
}
SKIP_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".jar", ".zip",
    ".gz", ".apk", ".aar", ".woff", ".woff2", ".ttf", ".otf", ".pdf",
    ".so", ".dll", ".exe", ".pyc", ".class", ".bin", ".mp4", ".sqlite",
}

# Patterns describe classes only; no concrete secret or serial is embedded.
PATTERNS = [
    ("device-serial", re.compile(r"\b(?=[A-Z0-9]*[A-Z])(?=[A-Z0-9]*[0-9])[A-Z0-9]{16}\b")),
    ("tailscale-ip", re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[0-2]\d)\.\d{1,3}\.\d{1,3}\b")),
    ("private-key", re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")),
    ("provider-key", re.compile(r"\b(?:sk|gsk|pk|rk|sk-ant|sk-proj)[-_][A-Za-z0-9_-]{20,}\b")),
    ("github-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("mcp-download-artifact", re.compile(r"(?i)\bsuccessfully\s+downloaded\b.{0,40}\(SHA:\s*[0-9a-f]{7,40}\)")),
    ("assigned-secret", re.compile(
        r"(?i)\b(?:api[_-]?key|api[_-]?token|access[_-]?token|secret[_-]?key|"
        r"auth[_-]?token|password)\b\s*[:=]\s*[\"']?[A-Za-z0-9_\-./+]{24,}"
    )),
]

BLOCKED_FILENAMES = re.compile(
    r"(?i)^(?:id_rsa|id_ed25519|id_ecdsa|\.env|.*\.(?:pem|key|p12|pfx))$"
)

# Approved documentation/test placeholders in the 100.64.0.0/10 CGNAT range.
# Every other address in that range is treated as a real tailnet host IP.
ALLOWED_CGNAT_PLACEHOLDERS = {"100.64.0.0", "100.64.0.1", "100.67.1.2"}


def scan(root: Path) -> list[str]:
    findings: list[str] = []
    files_scanned = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            path = Path(dirpath) / name
            rel = path.relative_to(root).as_posix()
            if BLOCKED_FILENAMES.match(name):
                findings.append(f"{rel}:0 [blocked-filename]")
                continue
            if path.suffix.lower() in SKIP_SUFFIXES:
                continue
            try:
                if path.stat().st_size > MAX_FILE_BYTES:
                    continue
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue  # binary or unreadable
            files_scanned += 1
            for lineno, line in enumerate(text.splitlines(), 1):
                for rule, pattern in PATTERNS:
                    for match in pattern.finditer(line):
                        if rule == "tailscale-ip" and match.group(0) in ALLOWED_CGNAT_PLACEHOLDERS:
                            continue
                        findings.append(f"{rel}:{lineno} [{rule}]")
                        break
    print(f"secret_guard: scanned {files_scanned} text files; {len(findings)} finding(s)")
    for item in findings[:50]:
        print("  " + item)
    if len(findings) > 50:
        print(f"  ... {len(findings) - 50} more (redacted)")
    return findings


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".")
    sys.exit(1 if scan(target) else 0)
