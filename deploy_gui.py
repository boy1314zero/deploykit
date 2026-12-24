#!/usr/bin/env python3
"""DeployKit 图形界面入口：启动本地 Web UI 并自动打开浏览器。

用法:
    python deploy_gui.py                 # 默认 http://127.0.0.1:8765/
    python deploy_gui.py --port 9000 --no-browser
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from deploykit.gui_server import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
