"""本机文件选择对话框（picker）的单元测试：不真正弹窗。"""

import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from deploykit import picker


class FakeProc:
    def __init__(self, rc=0, out=b"", err=b""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


class TestPicker(unittest.TestCase):
    def test_win_filter_encoding(self):
        self.assertEqual(picker._win_filter("A|*.pem|B|*.*"), "A\0*.pem\0B\0*.*\0\0")
        self.assertEqual(picker.OFN_FLAGS & picker.OFN_FILEMUSTEXIST, picker.OFN_FILEMUSTEXIST)
        self.assertEqual(picker.OFN_FLAGS & picker.OFN_EXPLORER, picker.OFN_EXPLORER)

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_windows_api_symbols_available(self):
        import ctypes

        dll = ctypes.WinDLL("comdlg32")
        self.assertTrue(hasattr(dll, "GetOpenFileNameW"))
        self.assertTrue(hasattr(dll, "CommDlgExtendedError"))
        ole = ctypes.WinDLL("ole32")
        self.assertTrue(hasattr(ole, "CoInitializeEx"))
        self.assertTrue(hasattr(ole, "CoUninitialize"))

    def test_linux_zenity(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(picker.shutil, "which", side_effect=lambda n: "/usr/bin/zenity" if n == "zenity" else None):
                with patch.object(picker.subprocess, "run", return_value=FakeProc(0, b"/home/u/.ssh/id_ed25519\n")) as m:
                    out = picker._linux_pick("选择", tmp)
            self.assertEqual(out, "/home/u/.ssh/id_ed25519")
            cmd = m.call_args[0][0]
            self.assertEqual(cmd[0], "zenity")
            self.assertIn("--file-selection", cmd)
            self.assertTrue(any(c.startswith("--filename=") and tmp.rstrip("/") in c for c in cmd))

    def test_linux_kdialog(self):
        with patch.object(picker.shutil, "which", side_effect=lambda n: "/usr/bin/kdialog" if n == "kdialog" else None):
            with patch.object(picker.subprocess, "run", return_value=FakeProc(0, b"/home/u/.ssh/id_rsa\n")) as m:
                out = picker._linux_pick("选择", "/tmp")
        self.assertEqual(out, "/home/u/.ssh/id_rsa")
        self.assertEqual(m.call_args[0][0][0], "kdialog")

    def test_linux_cancel(self):
        with patch.object(picker.shutil, "which", side_effect=lambda n: "/usr/bin/zenity" if n == "zenity" else None):
            with patch.object(picker.subprocess, "run", return_value=FakeProc(1)):
                self.assertIsNone(picker._linux_pick("选择", ""))

    def test_linux_no_dialog_tool(self):
        with patch.object(picker.shutil, "which", return_value=None):
            with self.assertRaises(RuntimeError) as cm:
                picker._linux_pick("选择", "")
        self.assertIn("zenity", str(cm.exception))

    def test_linux_error(self):
        with patch.object(picker.shutil, "which", side_effect=lambda n: "/usr/bin/zenity" if n == "zenity" else None):
            with patch.object(picker.subprocess, "run", return_value=FakeProc(2, b"", b"display error")):
                with self.assertRaises(RuntimeError) as cm:
                    picker._linux_pick("选择", "")
        self.assertIn("display error", str(cm.exception))

    def test_macos_pick_and_cancel(self):
        with patch.object(picker.subprocess, "run", return_value=FakeProc(0, b"/Users/u/.ssh/id_ed25519\n")):
            self.assertEqual(picker._macos_pick("选择", ""), "/Users/u/.ssh/id_ed25519")
        with patch.object(picker.subprocess, "run", return_value=FakeProc(1, b"", b"execution error: User canceled. (-128)")):
            self.assertIsNone(picker._macos_pick("选择", ""))

    def test_dispatch_by_platform(self):
        with patch.object(picker, "_PLATFORM", "linux"), patch.object(picker, "_linux_pick", return_value="/a"):
            self.assertEqual(picker.pick_file(), "/a")
        with patch.object(picker, "_PLATFORM", "win32"), patch.object(picker, "_windows_pick", return_value="C:\\a") as m:
            self.assertEqual(picker.pick_file(title="T", initial_dir="D"), "C:\\a")
            self.assertEqual(m.call_args[0][0], "T")
            self.assertEqual(m.call_args[0][1], "D")
        with patch.object(picker, "_PLATFORM", "darwin"), patch.object(picker, "_macos_pick", return_value="/m"):
            self.assertEqual(picker.pick_file(), "/m")

    def test_timeout_propagates(self):
        with patch.object(picker, "_PLATFORM", "linux"), patch.object(picker.shutil, "which", side_effect=lambda n: "/usr/bin/zenity" if n == "zenity" else None):
            with patch.object(picker.subprocess, "run", side_effect=subprocess.TimeoutExpired(["zenity"], 600)):
                with self.assertRaises(subprocess.TimeoutExpired):
                    picker.pick_file()


if __name__ == "__main__":
    unittest.main(verbosity=2)
