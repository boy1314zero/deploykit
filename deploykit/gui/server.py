"""GUI HTTP 服务与启动入口。"""

from __future__ import annotations

import secrets
import threading
import webbrowser
from http.server import ThreadingHTTPServer

from .assets import SERVER_BUILD, _source_build
from .routes import Handler
from .state import AppState


class GUIServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    bind_host: str = ""  # 启动时记录的 --host（未设置时路由层回退到 server_address[0]）


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="deploykit-gui", description="DeployKit 图形界面（本地 Web UI）")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认仅本机 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765，被占用时自动换空闲端口）")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    args = parser.parse_args(argv)

    state = AppState()
    try:
        httpd = GUIServer((args.host, args.port), Handler)
    except OSError:
        httpd = GUIServer((args.host, 0), Handler)
    httpd.state = state  # type: ignore[attr-defined]
    httpd.token = secrets.token_hex(16)  # type: ignore[attr-defined]
    httpd.bind_host = args.host  # type: ignore[attr-defined]
    port = httpd.server_address[1]
    url = f"http://{args.host}:{port}/"
    print(f"DeployKit GUI 已启动: {url}", flush=True)
    print("按 Ctrl+C 退出", flush=True)
    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")
    finally:
        state.disconnect()
        httpd.server_close()
    return 0
