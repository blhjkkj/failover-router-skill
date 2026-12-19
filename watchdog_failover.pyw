"""双死兜底看门狗（零窗口 · 由 Startup 或 wscript 拉起，常驻无感）
10 秒一次健康检查 → 端口不在监听就自动用 pythonw 拉起 failover_router.py。
特性：无窗口、不叠罗汉、代理全清、日志留档。
"""
import os
import sys
import subprocess
import time
from datetime import datetime

ROUTER_DIR = os.path.dirname(os.path.abspath(__file__))
ROUTER_PY = os.path.join(ROUTER_DIR, "failover_router.py")
LOG_FILE = os.path.join(ROUTER_DIR, "watchdog.log")
PORT = os.environ.get("ROUTER_PORT", "8788")

# 清空一切代理环境变量：中继必须直连外网，不能被本机代理/隧道劫持
for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
          "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
    os.environ.pop(k, None)
os.environ["NO_PROXY"] = "*"
os.environ["ROUTER_PORT"] = PORT
os.environ["PYTHONIOENCODING"] = "utf-8"
os.environ["PYTHONUTF8"] = "1"


def log(msg):
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write("%s - %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def _router_up():
    import urllib.request
    try:
        req = urllib.request.Request("http://127.0.0.1:%s/health" % PORT)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=2) as resp:
            return resp.status == 200
    except Exception:
        return False


def _pick_pythonw():
    for p in (
        r"C:\Python314\pythonw.exe",
        os.path.join(os.path.dirname(sys.executable or "pythonw"), "pythonw.exe"),
        "pythonw",
    ):
        if p in ("pythonw",) or os.path.exists(p):
            return p
    return "pythonw"


def start_router(reason):
    """用 pythonw（无控制台）静默拉起 router，回退才 /MIN。"""
    pyw = _pick_pythonw()
    if os.path.exists(pyw):
        CREATE_NO_WINDOW = 0x08000000
        DETACHED_PROCESS = 0x00000008
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        flags = CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        try:
            proc = subprocess.Popen(
                [pyw, ROUTER_PY],
                cwd=ROUTER_DIR,
                env=os.environ.copy(),
                stdout=subprocess.DEVNULL,
                stderr=open(os.path.join(ROUTER_DIR, "_router_child_err.log"), "a", encoding="utf-8"),
                stdin=subprocess.DEVNULL,
                creationflags=flags,
            )
            log("🚀 %s 成功（pythonw PID=%s）" % (reason, proc.pid))
            return
        except Exception as e:
            log("⚠️ pythonw 拉起异常: %s" % e)
    # 回退：python.exe + start /MIN
    py = _pick_pythonw().replace("pythonw", "python")
    try:
        subprocess.Popen(
            ["cmd", "/c", "start", "FailoverRouter-8788", "/MIN", py, "failover_router.py"],
            cwd=ROUTER_DIR,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=0x08000000,
        )
        log("🚀 %s 成功（python /MIN 回退）" % reason)
    except Exception as e:
        log("❌ %s 失败: %s" % (reason, e))


def main():
    log("看门狗启动 pid=%d" % os.getpid())
    start_router("首次拉起")
    restart_count = 0
    while True:
        time.sleep(10)
        if _router_up():
            continue
        log("⚠️ %s 未监听，拉起中继（累计重启=%d 次）" % (PORT, restart_count))
        start_router("自动复活")
        restart_count += 1
        if restart_count > 3:
            log("❌ 连续拉起失败，退让 30 秒后再试")
            time.sleep(30)
            restart_count = 0


if __name__ == "__main__":
    main()
