"""静态资源与版本标识：页面拼装（内联 CSS / JS）、服务端构建时间。"""

from __future__ import annotations

from pathlib import Path

_PKG_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = _PKG_DIR / "gui_static"
HTML_FILE = STATIC_DIR / "index.html"
CSS_FILE = STATIC_DIR / "style.css"
JS_DIR = STATIC_DIR / "js"
JS_FILES = ("core.js", "render.js", "actions.js", "app.js")
_SERVER_FILE = _PKG_DIR / "gui_server.py"


def _compute_build() -> int:
    """服务端相关源码（门面 + gui 子包）中最新的修改时间。"""
    latest = 0
    files = [_SERVER_FILE, *sorted((_PKG_DIR / "gui").glob("*.py"))]
    for p in files:
        try:
            latest = max(latest, int(p.stat().st_mtime))
        except OSError:
            pass
    return latest


# 本进程启动时加载的代码版本；页面据此判断磁盘上的代码是否已更新但进程未重启
SERVER_BUILD = _compute_build()


def _source_build() -> int:
    try:
        return _compute_build() or SERVER_BUILD
    except OSError:
        return SERVER_BUILD


def render_page(token: str) -> str:
    """读取 index.html 骨架，把 style.css 与 js/*.js 内联进页面并替换令牌/构建号。"""
    html = HTML_FILE.read_text(encoding="utf-8")
    css = CSS_FILE.read_text(encoding="utf-8")
    scripts = "\n".join((JS_DIR / name).read_text(encoding="utf-8") for name in JS_FILES)
    html = html.replace("/*__STYLE__*/", css).replace("/*__SCRIPTS__*/", scripts)
    return html.replace("__TOKEN__", token).replace("__BUILD__", str(SERVER_BUILD))
