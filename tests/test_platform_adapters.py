"""OS-independent tests for platform_adapters using patched platform flags."""
import os
import signal
import unittest
from unittest.mock import patch

import platform_adapters as pa


class PlatformAdapterTests(unittest.TestCase):
    def test_linux_defaults(self):
        with patch.multiple(pa, OS_FAMILY="linux", IS_LINUX=True, IS_WINDOWS=False, IS_MACOS=False):
            self.assertEqual(pa.package_manager(), "apt")
            self.assertEqual(pa.service_argv("nginx", "status"),
                             ["systemctl", "status", "--no-pager", "--full", "nginx"])
            self.assertEqual(pa.service_argv("nginx", "restart", elevated=True),
                             ["sudo", "-n", "systemctl", "restart", "nginx"])
            self.assertEqual(pa.package_mutate_argv("install", "curl", elevated=True),
                             ["sudo", "-n", "apt-get", "install", "-y", "--", "curl"])
            self.assertEqual(pa.desktop_backend(), "xdotool")

    def test_linux_shell_kwargs_unchanged(self):
        with patch.multiple(pa, OS_FAMILY="linux", IS_LINUX=True, IS_WINDOWS=False):
            with patch.object(pa, "shell_executable", return_value="/bin/bash"):
                kwargs = pa.shell_popen_kwargs()
        self.assertEqual(kwargs, {"start_new_session": True, "executable": "/bin/bash"})

    def test_windows_platform_choices(self):
        with patch.multiple(pa, OS_FAMILY="windows", IS_WINDOWS=True, IS_LINUX=False, IS_MACOS=False):
            self.assertEqual(pa.package_manager(), "winget")
            self.assertEqual(pa.package_search_argv("vim")[0], "winget")
            self.assertEqual(pa.service_argv("AgentBridge", "status"),
                             ["sc.exe", "query", "AgentBridge"])
            self.assertEqual(pa.desktop_backend(), "powershell")
            with patch.object(pa.subprocess, "CREATE_NEW_PROCESS_GROUP", 512, create=True):
                self.assertEqual(pa.shell_popen_kwargs(), {"creationflags": 512})
            with self.assertRaises(pa.PlatformError):
                pa.wrap_privileged_shell("whoami")
            with self.assertRaises(pa.PlatformError):
                pa.schedule_create_argv("unit", "echo hi")

    def test_macos_platform_choices(self):
        with patch.multiple(pa, OS_FAMILY="macos", IS_MACOS=True, IS_LINUX=False, IS_WINDOWS=False):
            self.assertEqual(pa.package_manager(), "brew")
            self.assertEqual(pa.package_mutate_argv("remove", "wget"),
                             ["brew", "uninstall", "wget"])
            self.assertEqual(pa.service_argv("com.example.bridge", "restart"),
                             ["launchctl", "kickstart", "-k", "system/com.example.bridge"])
            self.assertEqual(pa.desktop_backend(), "osascript")
            self.assertEqual(pa.schedule_list_argv(), ["launchctl", "list"])

    def test_windows_powershell_quoting(self):
        with patch.object(pa, "powershell_executable", return_value="powershell.exe"):
            with patch.multiple(pa, OS_FAMILY="windows", IS_WINDOWS=True, IS_LINUX=False):
                wrapped = pa.wrap_shell_command('Write-Output "$env:TEMP"')
        self.assertIn("powershell.exe", wrapped)
        self.assertIn("-NoProfile", wrapped)
        self.assertIn("`$env:TEMP", wrapped)

    def test_redaction_of_all_home_formats(self):
        text = "wrote /home/snow/project/index.html and /Users/alice/app.py and C:\\Users\\Bob\\site.css"
        cleaned = pa.redact_user_paths(text)
        self.assertNotIn("snow", cleaned)
        self.assertNotIn("alice", cleaned)
        self.assertNotIn("Bob", cleaned)
        self.assertIn("~", cleaned)

    def test_history_path_pattern_is_generic(self):
        found = pa.USER_PATH_PATTERN.findall(
            "files /home/snow/site/index.html and /Users/alice/app/server.py and /tmp/x.py")
        self.assertIn("/home/snow/site/index.html", found)
        self.assertIn("/Users/alice/app/server.py", found)

    def test_terminate_process_tree_posix(self):
        class FakeProc:
            pid = 4242
            def send_signal(self, sig):
                raise AssertionError("should use process group")
        with patch.multiple(pa, OS_FAMILY="linux", IS_LINUX=True, IS_WINDOWS=False):
            with patch.object(pa.os, "killpg", create=True) as killpg:
                pa.terminate_process_tree(FakeProc(), graceful=True)
                killpg.assert_called_once_with(4242, signal.SIGTERM)
            with patch.object(pa.os, "killpg", create=True) as killpg:
                pa.terminate_process_tree(FakeProc(), graceful=False)
                self.assertEqual(killpg.call_count, 2)

    def test_terminate_process_tree_windows(self):
        class FakeProc:
            def send_signal(self, sig):
                self.last = sig
            def kill(self):
                self.killed = True
        proc = FakeProc()
        with patch.multiple(pa, OS_FAMILY="windows", IS_WINDOWS=True, IS_LINUX=False):
            with patch.object(pa, "termination_signals", return_value=("CTRL_BREAK_EVENT", None)):
                pa.terminate_process_tree(proc, graceful=True)
                self.assertEqual(proc.last, "CTRL_BREAK_EVENT")
            pa.terminate_process_tree(proc, graceful=False)
            self.assertTrue(proc.killed)


if __name__ == "__main__":
    unittest.main()
