#!/usr/bin/env python3
"""生成 Windows 便携运行时 runtime\\（嵌入式 Python + paramiko），供 U 盘 / 无 Python 机器使用。

用法（在任意装有 Python 3.9+ 且联网的机器上执行一次）：
    python tools/build_portable_runtime.py            # 生成 <项目根>/runtime/
    python tools/build_portable_runtime.py --force    # 已存在时重建
    python tools/build_portable_runtime.py --python-version 3.12.10

生成后：
    runtime\\python.exe deploy.py ...        直接可用
    deploy_cli.bat / deploy_gui.bat          自动优先使用 runtime\\python.exe
整个项目目录（含 runtime\\）拷到 U 盘即可在没装 Python 的 Windows 机器上运行。
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RUNTIME_DIR = PROJECT_ROOT / "runtime"
DEFAULT_PY_VERSION = "3.12.10"
EMBED_URL = "https://www.python.org/ftp/python/{ver}/python-{ver}-embed-amd64.zip"


def _download(url: str, dest: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "DeployKit-portable-builder"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(dest, "wb") as f:
        shutil.copyfileobj(resp, f)


def _enable_site_packages(runtime: Path) -> None:
    """嵌入式发行版的 ._pth 默认关闭 site，需打开并加入 Lib\\site-packages。"""
    pths = list(runtime.glob("python*._pth"))
    if not pths:
        raise SystemExit("未找到 python*._pth，嵌入式发行版结构异常")
    for pth in pths:
        text = pth.read_text(encoding="utf-8")
        text = text.replace("#import site", "import site")
        if "Lib\\site-packages" not in text:
            text = text.rstrip() + "\nLib\\site-packages\n"
        pth.write_text(text, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成 DeployKit Windows 便携运行时（嵌入式 Python + paramiko）")
    parser.add_argument("--python-version", default=DEFAULT_PY_VERSION, help=f"嵌入式 Python 版本（默认 {DEFAULT_PY_VERSION}）")
    parser.add_argument("--force", action="store_true", help="runtime 已存在时强制重建")
    args = parser.parse_args(argv)

    if RUNTIME_DIR.exists():
        if not args.force:
            print(f"{RUNTIME_DIR} 已存在；如需重建请加 --force")
            return 0
        shutil.rmtree(RUNTIME_DIR)
    RUNTIME_DIR.mkdir(parents=True)

    url = EMBED_URL.format(ver=args.python_version)
    zip_path = RUNTIME_DIR / "python-embed.zip"
    print(f"[1/4] 下载嵌入式 Python: {url}")
    try:
        _download(url, zip_path)
    except Exception as e:
        print(f"下载失败: {e}\n请检查网络，或用 --python-version 指定其他版本（如 3.12.8）")
        shutil.rmtree(RUNTIME_DIR, ignore_errors=True)
        return 1

    print("[2/4] 解压并启用 site-packages")
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(RUNTIME_DIR)
    zip_path.unlink()
    _enable_site_packages(RUNTIME_DIR)

    site_packages = RUNTIME_DIR / "Lib" / "site-packages"
    site_packages.mkdir(parents=True, exist_ok=True)
    major_minor = ".".join(args.python_version.split(".")[:2])
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--upgrade",
        "--target",
        str(site_packages),
        "--python-version",
        major_minor,
        "--platform",
        "win_amd64",
        "--implementation",
        "cp",
        "--only-binary=:all:",
        "-r",
        str(PROJECT_ROOT / "requirements.txt"),
    ]
    print("[3/4] 安装依赖到 runtime\\Lib\\site-packages ...")
    rc = subprocess.call(cmd)
    if rc != 0:
        print("pip 安装失败。可手动执行上面的命令排查。")
        return rc

    print("[4/4] 验证运行时")
    test = subprocess.run(
        [str(RUNTIME_DIR / "python.exe"), "-c", "import paramiko, ssl, sys; print('python', sys.version.split()[0], '| paramiko', paramiko.__version__)"],
        capture_output=True,
        text=True,
    )
    out = (test.stdout or test.stderr).strip()
    print("   ", out)
    if test.returncode != 0:
        print("运行时验证失败")
        return 1
    size_mb = sum(f.stat().st_size for f in RUNTIME_DIR.rglob("*") if f.is_file()) / 1024 / 1024
    print(f"便携运行时已就绪: {RUNTIME_DIR}（约 {size_mb:.1f} MB）")
    print("之后可直接用 deploy_cli.bat / deploy_gui.bat，或 runtime\\python.exe deploy.py ...")
    return 0


if __name__ == "__main__":
    sys.exit(main())
