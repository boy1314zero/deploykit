#!/usr/bin/env python3
"""DeployKit 入口脚本。

用法:
    python deploy.py                # 交互式向导
    python deploy.py --help         # 查看全部子命令
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from deploykit.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
