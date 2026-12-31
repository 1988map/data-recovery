"""PyInstaller 打包入口（GUI）。

打包时由 build_exe.bat 调用：
    pyinstaller --onefile --windowed --paths src packaging/gui_entry.py

运行时 GUI 通过 ``sys.executable --cli <子命令> ...`` 复用同一个 exe 充当 CLI，
因此不需要在打包产物里再塞一份 Python 解释器。
"""
from __future__ import annotations

import os
import sys


def _ensure_std_streams() -> None:
    """windowed 模式下 sys.stdout/stderr 可能为 None，--cli 子进程需要写管道。

    统一用 UTF-8 写管道，避免父进程按本地代码页（GBK）解码导致中文乱码。
    """
    for name, fd in (("stdout", 1), ("stderr", 2)):
        stream = getattr(sys, name, None)
        if stream is None:
            try:
                setattr(
                    sys,
                    name,
                    open(fd, "w", encoding="utf-8", errors="replace", buffering=1, closefd=False),
                )
            except OSError:
                pass
            continue
        enc = (getattr(stream, "encoding", "") or "").lower()
        if enc not in ("utf-8", "utf8"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                try:
                    raw = stream.buffer
                    setattr(sys, name,
                            open(raw.fileno(), "w", encoding="utf-8", errors="replace",
                                 buffering=1, closefd=False))
                except Exception:
                    pass


def _bootstrap_path() -> None:
    """源码运行时把 src 加入 sys.path（PyInstaller 下由 --paths 处理，无需此步）。"""
    if getattr(sys, "frozen", False):
        return
    here = os.path.dirname(os.path.abspath(__file__))
    src = os.path.join(os.path.dirname(here), "src")
    if os.path.isdir(src) and src not in sys.path:
        sys.path.insert(0, src)


if __name__ == "__main__":
    _bootstrap_path()
    if len(sys.argv) > 1 and sys.argv[1] in ("--cli", "--selftest", "-h", "--help"):
        _ensure_std_streams()
    from data_recovery.gui import main

    raise SystemExit(main())
