"""一键启动/恢复模型接入中继（零窗口 · 双击无任何可见 UI）
pythonw 静默拉起看门狗 + 哨兵，本进程立即退出，用户零感知。
结果写入 watchdog.log / sentry.log。
"""
import os
import sys
import subprocess

ROUTER_DIR = os.path.dirname(os.path.abspath(__file__))
STARTUP = os.path.join(os.environ.get("APPDATA", ""),
                       "Microsoft", "Windows", "Start Menu", "Programs", "Startup")


def _pick_pythonw():
    for p in (
        r"C:\Python314\pythonw.exe",
        os.path.join(os.path.dirname(sys.executable or "pythonw"), "pythonw.exe"),
        "pythonw",
    ):
        if p in ("pythonw",) or os.path.exists(p):
            return p
    return "pythonw"


def main():
    pyw = _pick_pythonw()
    CREATE_NO_WINDOW = 0x08000000
    DETACHED_PROCESS = 0x00000008
    CREATE_NEW_PROCESS_GROUP = 0x00000200
    flags = CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP

    # [1] 静默拉起看门狗（Startup 里的 .pyw 入口）
    wd = os.path.join(STARTUP, "start_watchdog.pyw")
    if os.path.exists(wd):
        try:
            subprocess.Popen(
                [pyw, wd], cwd=STARTUP,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL, creationflags=flags,
            )
        except Exception:
            pass

    # [2] 静默拉起第二层哨兵
    st = os.path.join(STARTUP, "start_sentry.pyw")
    if os.path.exists(st):
        try:
            subprocess.Popen(
                [pyw, st], cwd=STARTUP,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL, creationflags=flags,
            )
        except Exception:
            pass


if __name__ == "__main__":
    main()
