"""远端输出流适配：按行写入 AppState 日志（单机 / 批量带前缀）。"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .state import AppState


class _LogStream:
    """把远端流式输出按行写入 AppState 日志。"""

    def __init__(self, state: "AppState"):
        self.state = state
        self.buf = ""

    def __call__(self, text: str) -> None:
        self.buf += text
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            line = line.rstrip("\r")
            if line.strip():
                self.state.log("remote", line)

    def flush(self) -> None:
        if self.buf.strip():
            self.state.log("remote", self.buf.strip())
        self.buf = ""


class _PrefixedStream:
    """批量模式下把远端流式输出按行写入日志，并带上主机前缀。"""

    def __init__(self, state: "AppState", prefix: str):
        self.state = state
        self.prefix = prefix
        self.buf = ""

    def __call__(self, text: str) -> None:
        self.buf += text
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            line = line.rstrip("\r")
            if line.strip():
                self.state.log("remote", f"[{self.prefix}] {line}")

    def flush(self) -> None:
        if self.buf.strip():
            self.state.log("remote", f"[{self.prefix}] {self.buf.strip()}")
        self.buf = ""
