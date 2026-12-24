"""本机文件选择对话框（供本地 Web GUI 选择私钥路径使用）。

- Windows：ctypes 直接调用系统 comdlg32.GetOpenFileNameW（原生资源管理器风格对话框，
  不依赖 tkinter / PowerShell，便携运行时同样可用）
- macOS：osascript choose file
- Linux：zenity 或 kdialog
- 无图形环境时抛出 RuntimeError，由前端提示手动填写路径
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

DEFAULT_KEY_FILTER = "私钥文件 (*.pem; id_*; *.key)|*.pem;id_*;*.key|所有文件 (*.*)|*.*"

_PLATFORM = sys.platform

# Windows OPENFILENAMEW 标志
OFN_HIDEREADONLY = 0x00000004
OFN_NOCHANGEDIR = 0x00000008
OFN_PATHMUSTEXIST = 0x00000800
OFN_FILEMUSTEXIST = 0x00001000
OFN_EXPLORER = 0x00080000
OFN_FLAGS = OFN_EXPLORER | OFN_FILEMUSTEXIST | OFN_PATHMUSTEXIST | OFN_NOCHANGEDIR | OFN_HIDEREADONLY


def _decode(data: bytes | None) -> str:
    return (data or b"").decode("utf-8", "replace").strip()


def _win_filter(file_filter: str) -> str:
    """把 "标题|通配符|标题2|通配符2" 转成 Win32 要求的双 NUL 结尾过滤器字符串。"""
    return file_filter.replace("|", "\0") + "\0\0"


def _windows_pick(title: str, initial_dir: str, file_filter: str) -> Optional[str]:
    import ctypes
    from ctypes import wintypes

    class OPENFILENAMEW(ctypes.Structure):
        _fields_ = [
            ("lStructSize", wintypes.DWORD),
            ("hwndOwner", wintypes.HWND),
            ("hInstance", wintypes.HINSTANCE),
            ("lpstrFilter", wintypes.LPCWSTR),
            ("lpstrCustomFilter", wintypes.LPWSTR),
            ("nMaxCustFilter", wintypes.DWORD),
            ("nFilterIndex", wintypes.DWORD),
            ("lpstrFile", wintypes.LPWSTR),
            ("nMaxFile", wintypes.DWORD),
            ("lpstrFileTitle", wintypes.LPWSTR),
            ("nMaxFileTitle", wintypes.DWORD),
            ("lpstrInitialDir", wintypes.LPCWSTR),
            ("lpstrTitle", wintypes.LPCWSTR),
            ("Flags", wintypes.DWORD),
            ("nFileOffset", wintypes.WORD),
            ("nFileExtension", wintypes.WORD),
            ("lpstrDefExt", wintypes.LPCWSTR),
            ("lCustData", wintypes.LPARAM),
            ("lpfnHook", ctypes.c_void_p),
            ("lpTemplateName", wintypes.LPCWSTR),
            ("pvReserved", ctypes.c_void_p),
            ("dwReserved", wintypes.DWORD),
            ("FlagsEx", wintypes.DWORD),
        ]

    buf = ctypes.create_unicode_buffer(32768)
    ofn = OPENFILENAMEW()
    ofn.lStructSize = ctypes.sizeof(OPENFILENAMEW)
    ofn.hwndOwner = None
    ofn.lpstrFilter = _win_filter(file_filter)
    ofn.nFilterIndex = 1
    ofn.lpstrFile = ctypes.cast(buf, wintypes.LPWSTR)
    ofn.nMaxFile = len(buf)
    ofn.lpstrInitialDir = initial_dir or None
    ofn.lpstrTitle = title
    ofn.Flags = OFN_FLAGS
    ofn.FlagsEx = 0

    comdlg32 = ctypes.WinDLL("comdlg32", use_last_error=True)
    comdlg32.GetOpenFileNameW.argtypes = [ctypes.POINTER(OPENFILENAMEW)]
    comdlg32.GetOpenFileNameW.restype = wintypes.BOOL
    comdlg32.CommDlgExtendedError.restype = wintypes.DWORD

    ole32 = None
    initialized = False
    try:
        ole32 = ctypes.WinDLL("ole32")
        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        ole32.CoInitializeEx.restype = ctypes.c_long
        hr = ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
        initialized = hr >= 0
    except Exception:
        ole32 = None
        initialized = False
    try:
        ok = comdlg32.GetOpenFileNameW(ctypes.byref(ofn))
        if ok:
            return buf.value or None
        err = comdlg32.CommDlgExtendedError()
        if err:
            raise RuntimeError(f"打开文件选择窗口失败（错误码 0x{err:X}）")
        return None
    finally:
        if initialized and ole32 is not None:
            try:
                ole32.CoUninitialize()
            except Exception:
                pass


def _linux_pick(title: str, initial_dir: str) -> Optional[str]:
    if shutil.which("zenity"):
        cmd = ["zenity", "--file-selection", f"--title={title}"]
        if initial_dir and Path(initial_dir).is_dir():
            cmd.append(f"--filename={initial_dir.rstrip('/')}/")
        proc = subprocess.run(cmd, capture_output=True, timeout=600)
        out = _decode(proc.stdout)
        if proc.returncode == 0:
            return out or None
        if proc.returncode == 1:
            return None
        raise RuntimeError("打开文件选择窗口失败: " + (_decode(proc.stderr)[:200] or f"rc={proc.returncode}"))
    if shutil.which("kdialog"):
        cmd = ["kdialog", "--getopenfilename", initial_dir or ".", "*", title]
        proc = subprocess.run(cmd, capture_output=True, timeout=600)
        out = _decode(proc.stdout)
        if proc.returncode == 0:
            return out or None
        if proc.returncode == 1:
            return None
        raise RuntimeError("打开文件选择窗口失败: " + (_decode(proc.stderr)[:200] or f"rc={proc.returncode}"))
    raise RuntimeError("当前系统没有可用的图形文件选择器（缺少 zenity / kdialog），请手动填写私钥路径")


def _macos_pick(title: str, initial_dir: str) -> Optional[str]:
    prompt = title.replace("\\", "\\\\").replace('"', '\\"')
    script = f'POSIX path of (choose file with prompt "{prompt}")'
    proc = subprocess.run(["osascript", "-e", script], capture_output=True, timeout=600)
    out = _decode(proc.stdout)
    if proc.returncode == 0:
        return out or None
    err = _decode(proc.stderr)
    if "User canceled" in err or "-128" in err:
        return None
    raise RuntimeError("打开文件选择窗口失败" + (f": {err[:200]}" if err else ""))


def pick_file(title: str = "选择 SSH 私钥", initial_dir: str = "", file_filter: str = DEFAULT_KEY_FILTER) -> Optional[str]:
    """弹出本机文件选择对话框，返回所选文件绝对路径；取消返回 None。"""
    if _PLATFORM == "win32":
        return _windows_pick(title, initial_dir, file_filter)
    if _PLATFORM == "darwin":
        return _macos_pick(title, initial_dir)
    return _linux_pick(title, initial_dir)
