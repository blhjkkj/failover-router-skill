"""看门狗静默启动器（零窗口 · 双击无任何可见 UI）
pythonw 静默拉起 watchdog.py，本进程立即退出，用户零感知。
结果写入 watchdog.log。
"""
import os
import sys
import subprocess

ROUTER_DIR = os.path.dirname(os.path.abspath(__file__))
WATCHDOG_PY = os.path.join(ROUTER_DIR, "watchdog.py")
LOG_FILE = os.path.join(ROUTER_DIR, "watchdog.log")


def _pick_pythonw():
    for p in (
        r"C:\Python314\pythonw.exe",
        os.path.join(os.path.dirname(sys.executable or "pythonw"), "pythonw.exe"),
        "pythonw",
    ):
        if p in ("pythonw",) or os.path.exists(p):
            return p
    return "pythonw"


def log(msg):
    try:
        from datetime import datetime
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write("%s - %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def main():
    if not os.path.exists(WATCHDOG_PY):
        log("❌ 找不到 watchdog.py: %s" % WATCHDOG_PY)
        return
    pyw = _pick_pythonw()
    CREATE_NO_WINDOW = 0x08000000
    DETACHED_PROCESS = 0x00000008
    CREATE_NEW_PROCESS_GROUP = 0x00000200
    flags = CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    try:
        subprocess.Popen(
            [pyw, WATCHDOG_PY],
            cwd=ROUTER_DIR,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=flags,
        )
        log("🚀 看门狗已静默拉起（pythonw）")
    except Exception as e:
        log("❌ 拉起看门狗失败: %s" % e)


if __name__ == "__main__":
    main()
