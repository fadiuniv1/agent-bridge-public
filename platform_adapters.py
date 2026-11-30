"""Cross-platform helpers for Agent Bridge.

The runtime host is Ubuntu, but the server is installable on macOS and Windows.
Every OS-specific decision lives here so the rest of the codebase stays readable.
Linux behavior is intentionally identical to the original bash/sudo/systemd path.
"""
from __future__ import annotations

import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
from pathlib import Path
from typing import Any, Optional

SYSTEM = platform.system()
OS_FAMILY = "windows" if os.name == "nt" else ("macos" if SYSTEM == "Darwin" else "linux")
IS_WINDOWS = OS_FAMILY == "windows"
IS_MACOS = OS_FAMILY == "macos"
IS_LINUX = OS_FAMILY == "linux"


class PlatformError(RuntimeError):
    """Raised when an operation is not supported on the current OS."""


def home_dir() -> str:
    return str(Path.home())


def agent_bridge_dir() -> Path:
    return Path.home() / ".agent-bridge"


def shell_executable() -> str:
    """Executable passed to subprocess when running a shell command."""
    if IS_WINDOWS:
        # Let subprocess use its default cmd.exe; commands are PowerShell-friendly
        # through wrap_shell_command(), and PowerShell is discovered on demand.
        return ""
    if os.path.isfile("/bin/bash"):
        return "/bin/bash"
    return shutil.which("bash") or shutil.which("sh") or ""


def shell_popen_kwargs() -> dict:
    """Keyword arguments for Popen/create_subprocess_shell on this OS."""
    if IS_WINDOWS:
        # CREATE_NEW_PROCESS_GROUP lets terminate_process_tree() send CTRL_BREAK_EVENT.
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        return {"creationflags": flags} if flags else {}
    kwargs = {"start_new_session": True}
    if shell_executable():
        kwargs["executable"] = shell_executable()
    return kwargs


def powershell_executable() -> Optional[str]:
    if not IS_WINDOWS:
        return None
    return shutil.which("powershell") or shutil.which("powershell.exe")


def wrap_shell_command(command: str) -> str:
    """Make a command PowerShell-friendly on Windows; POSIX is unchanged."""
    if not IS_WINDOWS:
        return command
    ps = powershell_executable()
    if not ps:
        raise PlatformError("PowerShell is required to run shell commands on Windows.")
    return f'"{ps}" -NoProfile -NonInteractive -Command {_ps_quote(command)}'


def _ps_quote(value: str) -> str:
    return '"' + value.replace('"', '`"').replace("$", "`$") + '"'


def wrap_privileged_shell(command: str) -> str:
    """Wrap an allowlisted administrative command for noninteractive elevation."""
    if IS_WINDOWS:
        raise PlatformError(
            "Elevated shell commands are not available on Windows. "
            "Run the bridge elevated or use a dedicated administrative tool."
        )
    return "sudo -n -- " + shell_executable() + " -lc " + shlex.quote(command)


def is_root() -> bool:
    if IS_WINDOWS:
        try:
            import ctypes
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False
    try:
        return os.geteuid() == 0
    except AttributeError:
        return False


def termination_signals() -> tuple[Any, Any]:
    if IS_WINDOWS:
        return getattr(signal, "CTRL_BREAK_EVENT", None), None
    return signal.SIGTERM, getattr(signal, "SIGKILL", signal.SIGTERM)


def terminate_process_tree(proc: Any, graceful: bool = True) -> None:
    """Terminate a process and its children without killing the bridge itself."""
    if proc is None:
        return
    soft, hard = termination_signals()
    if IS_WINDOWS:
        if graceful and soft is not None:
            try:
                proc.send_signal(soft)
            except (AttributeError, OSError, ValueError):
                pass
        if not graceful:
            try:
                proc.kill()
            except (OSError, ValueError):
                pass
        return
    for sig in ((soft,) if graceful else (soft, hard)):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, AttributeError, OSError):
            try:
                proc.send_signal(sig)
            except (OSError, ValueError):
                pass


def package_manager() -> str:
    if IS_MACOS:
        return "brew"
    if IS_WINDOWS:
        return "winget"
    return "apt"


def package_search_argv(term: str) -> list:
    if IS_MACOS:
        return ["brew", "search", term]
    if IS_WINDOWS:
        return ["winget", "search", "--", term]
    return ["apt-cache", "search", "--", term]


def package_show_argv(package: str) -> list:
    if IS_MACOS:
        return ["brew", "info", package]
    if IS_WINDOWS:
        return ["winget", "show", "--", package]
    return ["apt-cache", "show", package]


def package_list_argv() -> list:
    if IS_MACOS:
        return ["brew", "outdated"]
    if IS_WINDOWS:
        return ["winget", "upgrade", "--available"]
    return ["apt", "list", "--upgradable"]


def package_mutate_argv(action: str, package: str, elevated: bool = False) -> list:
    """argv for an install/remove/upgrade/index operation."""
    if IS_MACOS:
        mapping = {
            "install": ["install"],
            "remove": ["uninstall"],
            "upgrade": ["upgrade"],
            "update-index": ["update"],
        }
        return ["brew", *mapping.get(action, [action]), *([package] if package else [])]
    if IS_WINDOWS:
        mapping = {
            "install": ["install", "--accept-package-agreements", "--accept-source-agreements"],
            "remove": ["uninstall", "--accept-source-agreements"],
            "upgrade": ["upgrade", "--accept-package-agreements", "--accept-source-agreements"],
            "update-index": ["upgrade", "--available"],
        }
        return ["winget", *mapping.get(action, [action]), *([package] if package else [])]
    base = ["apt-get"]
    if elevated:
        base = ["sudo", "-n", *base]
    if action in {"install", "remove"}:
        return [*base, action, "-y", "--", package]
    if action == "upgrade":
        return [*base, "upgrade", "-y"]
    return [*base, "update"]


def service_argv(name: str, action: str, elevated: bool = False) -> list:
    """argv for a status/start/stop/restart operation."""
    if IS_MACOS:
        domain = "system"
        if action == "status":
            return ["launchctl", "print", f"{domain}/{name}"]
        if action == "stop":
            return ["launchctl", "bootout", f"{domain}/{name}"]
        if action == "start":
            return ["launchctl", "bootstrap", f"{domain}/{name}"]
        return ["launchctl", "kickstart", "-k", f"{domain}/{name}"]
    if IS_WINDOWS:
        mapping = {"status": "query", "start": "start", "stop": "stop", "restart": "stop"}
        if action == "restart":
            raise PlatformError("Restart is issued as a stop followed by a start on Windows.")
        return ["sc.exe", mapping.get(action, "query"), name]
    argv = ["systemctl", action, "--no-pager", "--full", name] if action == "status" else ["systemctl", action, name]
    if elevated and action != "status":
        argv = ["sudo", "-n", *argv]
    return argv


def schedule_list_argv() -> list:
    if IS_MACOS:
        return ["launchctl", "list"]
    if IS_WINDOWS:
        return ["schtasks", "/query", "/fo", "LIST"]
    return ["systemctl", "list-timers", "--all", "--no-pager"]


def schedule_create_argv(unit: str, command: str) -> list:
    if IS_LINUX:
        return ["systemd-run", "--user", "--on-calendar", "daily", "--unit", unit, "--collect", "/bin/sh", "-lc", command]
    if IS_MACOS:
        raise PlatformError("Schedule creation uses launchd plists on macOS; install one via the installer.")
    raise PlatformError("Schedule creation uses Task Scheduler on Windows; install one via install.ps1.")


def schedule_cancel_argv(unit: str) -> list:
    if IS_MACOS:
        return ["launchctl", "bootout", f"gui/{unit}"]
    if IS_WINDOWS:
        return ["schtasks", "/delete", "/tn", unit, "/f"]
    return ["systemctl", "--user", "stop", unit + ".timer"]


def desktop_backend() -> str:
    if IS_WINDOWS:
        return "powershell"
    if IS_MACOS:
        return "osascript"
    return "xdotool"


def desktop_binary() -> Optional[str]:
    backend = desktop_backend()
    if backend == "powershell":
        return powershell_executable()
    if backend == "osascript":
        return shutil.which("osascript")
    return shutil.which("xdotool")


def desktop_unavailable_message() -> str:
    backend = desktop_backend()
    if IS_WINDOWS:
        return "Desktop control requires PowerShell and an interactive Windows session; it is off by default."
    if IS_MACOS:
        return "Desktop control requires macOS accessibility permission for osascript; it is off by default."
    return "Desktop input unavailable: xdotool is not installed. xdotool requires an X11/XWayland session."


# Generic home-path pattern for history compaction and redaction.
USER_PATH_PATTERN = re.compile(
    r"(?:(?:/home|/Users)/[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+){1,3}"
    r"|[A-Za-z]:\\Users\\[a-zA-Z0-9_.-]+(?:\\[a-zA-Z0-9_.-]+){1,3}"
    r"|\b[a-zA-Z0-9_-]+\.(?:html|css|js|py|txt|json|sh|md)\b)"
)


def redact_user_paths(text: str) -> str:
    """Mask home-directory prefixes from user-visible strings."""
    value = str(text or "")
    value = re.sub(r"(?:/home|/Users)/[a-zA-Z0-9_.-]+", "~", value)
    value = re.sub(r"[A-Za-z]:\\Users\\[a-zA-Z0-9_.-]+", "~", value, flags=re.IGNORECASE)
    return value


def platform_info() -> dict:
    shell = powershell_executable() if IS_WINDOWS else shell_executable()
    return {
        "os_family": OS_FAMILY,
        "system": SYSTEM,
        "shell": shell or "cmd.exe",
        "package_manager": package_manager(),
        "service_manager": "launchd" if IS_MACOS else ("windows-service" if IS_WINDOWS else "systemd"),
        "desktop_backend": desktop_backend(),
        "desktop_available": bool(desktop_binary()),
    }
