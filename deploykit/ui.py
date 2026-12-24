"""终端输出与交互小工具（不依赖第三方库）。"""

from __future__ import annotations

import os
import sys

_COLORS = {
    "reset": "\033[0m",
    "bold": "\033[1m",
    "dim": "\033[2m",
    "red": "\033[31m",
    "green": "\033[32m",
    "yellow": "\033[33m",
    "blue": "\033[34m",
    "magenta": "\033[35m",
    "cyan": "\033[36m",
    "gray": "\033[90m",
}


def _enable_vt() -> None:
    if os.name == "nt":
        try:
            import ctypes

            k = ctypes.windll.kernel32
            h = k.GetStdHandle(-11)
            mode = ctypes.c_uint32()
            if k.GetConsoleMode(h, ctypes.byref(mode)):
                k.SetConsoleMode(h, mode.value | 0x0004)
        except Exception:
            pass


_enable_vt()
_NO_COLOR = bool(os.environ.get("NO_COLOR")) or not sys.stdout.isatty()


def c(text: str, *names: str) -> str:
    if _NO_COLOR or not names:
        return text
    return "".join(_COLORS.get(n, "") for n in names) + text + _COLORS["reset"]


def banner() -> None:
    print(c("=" * 62, "cyan"))
    print(c("  DeployKit", "bold", "cyan") + c("  ·  服务器快速部署与端口防护复查", "cyan"))
    print(c("=" * 62, "cyan"))


def step(title: str) -> None:
    print()
    print(c(f"━━ {title} " + "━" * max(0, 58 - len(title) * 2), "bold", "cyan"))


def hr() -> None:
    print(c("─" * 62, "gray"))


def info(msg: str) -> None:
    print(f"{c('[*]', 'cyan')} {msg}", flush=True)


def ok(msg: str) -> None:
    print(f"{c('[+]', 'green')} {msg}", flush=True)


def warn(msg: str) -> None:
    print(f"{c('[!]', 'yellow')} {msg}", flush=True)


def err(msg: str) -> None:
    print(f"{c('[x]', 'red')} {msg}", flush=True)


def ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        val = input(c(f"{prompt}{suffix}: ", "bold")).strip()
    except EOFError:
        return default
    return val or default


def ask_yes_no(prompt: str, default: bool = False) -> bool:
    hint = "Y/n" if default else "y/N"
    while True:
        try:
            val = input(c(f"{prompt} [{hint}]: ", "bold")).strip().lower()
        except EOFError:
            return default
        if not val:
            return default
        if val in ("y", "yes"):
            return True
        if val in ("n", "no"):
            return False
        print("请输入 y 或 n")


class StreamPrinter:
    """把远端命令输出按行加前缀打印，避免半行粘连。"""

    def __init__(self, prefix: str = "    ", enabled: bool = True):
        self.prefix = prefix
        self.enabled = enabled
        self.buf = ""

    def __call__(self, text: str) -> None:
        self.buf += text
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            self._emit(line)

    def _emit(self, line: str) -> None:
        line = line.rstrip("\r")
        if not line.strip():
            return
        if self.enabled:
            print(c(self.prefix + "│ ", "gray") + line, flush=True)

    def flush(self) -> None:
        if self.buf.strip():
            self._emit(self.buf)
        self.buf = ""
