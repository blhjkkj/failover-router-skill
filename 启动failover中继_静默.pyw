"""静默中继启动器（零窗口 · 与 启动failover中继.pyw 等价，兼容 venv 入口）
pythonw 静默拉起 failover_router.py，本进程立即退出，用户零感知。
结果写入 failover_router.log / _router_child_err.log。
"""
import os
import sys
import subprocess

ROUTER_DIR = os.path.dirname(os.path.abspath(__file__))
ROUTER_PY = os.path.join(ROUTER_DIR, "failover_router.py")
PORT = os.environ.get("ROUTER_PORT", "8788")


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
    candidates = [
        r"C:\Python314\pythonw.exe",
        os.path.join(os.path.dirname(sys.executable or "pythonw"), "pythonw.exe"),
        # 托管 venv 的 pythonw（装有 curl_cffi，可用浏览器指纹过 WAF）
        r"C:\Users\lton4\.workbuddy\binaries\python\envs\default\Scripts\pythonw.exe",
        "pythonw",
    ]
    for p in candidates:
        if p == "pythonw" or os.path.exists(p):
            return p
    return "pythonw"


def main():
    if _router_up():
        return  # 已有实例，静默退出

    env = os.environ.copy()
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
              "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        env.pop(k, None)
    env["NO_PROXY"] = "*"
    env["ROUTER_PORT"] = PORT
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"

    pyw = _pick_pythonw()
    CREATE_NO_WINDOW = 0x08000000
    DETACHED_PROCESS = 0x00000008
    CREATE_NEW_PROCESS_GROUP = 0x00000200
    flags = CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP

    stderr_file = os.path.join(ROUTER_DIR, "_router_child_err.log")
    try:
        open(stderr_file, "w", encoding="utf-8").close()
        subprocess.Popen(
            [pyw, ROUTER_PY],
            cwd=ROUTER_DIR,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=open(stderr_file, "a", encoding="utf-8"),
            stdin=subprocess.DEVNULL,
            creationflags=flags,
        )
    except Exception:
        pass


if __name__ == "__main__":
    main()
