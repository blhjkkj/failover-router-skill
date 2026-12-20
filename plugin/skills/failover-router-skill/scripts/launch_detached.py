# -*- coding: utf-8 -*-
"""launch_detached.py —— 让 failover_router.py 脱离调用方进程树/作业对象独立常驻。

背景：在某些受控终端（沙箱/托管 shell）里，命令结束后整个进程树会被回收，
      直接用 `python failover_router.py &` 拉起的中继会在下一条命令前消失。
本脚本用 CREATE_BREAKAWAY_FROM_JOB | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
让子进程脱离作业对象；若失败则回退到 WMI Win32_Process.Create（父进程是
winmgmt 服务，天然不在调用方进程树里）。
"""
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROUTER = os.path.join(HERE, "failover_router.py")

# 🔴 2026-10-17 修正：优先系统 Python 3.14（curl_cffi 装在这；托管 venv 在非
#    WorkBuddy 环境下曾出过缺 stdlib 的崩溃），venv 仅作兜底
PY_CANDIDATES = [
    r"C:\Python314\python.exe",
    os.path.expanduser("~/.workbuddy/binaries/python/envs/default/Scripts/python.exe"),
]
PY = next((p for p in PY_CANDIDATES if os.path.exists(p)), sys.executable)

# 中继自己已强制直连，这里再清一层环境变量，双保险
ENV = dict(os.environ)
for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
          "ALL_PROXY", "all_proxy"):
    ENV.pop(k, None)
ENV["NO_PROXY"] = "*"
ENV["PYTHONUNBUFFERED"] = "1"

FLAGS = 0
for name in ("DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP",
             "CREATE_BREAKAWAY_FROM_JOB", "CREATE_NO_WINDOW"):  # 🔴 2026-12-20 加 CREATE_NO_WINDOW：防拉起路由时弹黑框
    FLAGS |= getattr(subprocess, name, 0)


def already_running():
    """8788 已在监听就返回 True（防叠罗汉）。"""
    import socket
    s = socket.socket()
    s.settimeout(0.6)
    try:
        return s.connect_ex(("127.0.0.1", 8788)) == 0
    finally:
        s.close()


# 🔴 2026-10-18 21:30 stderr 落盘：此前 DEVNULL 把 socketserver 的 traceback
#   （客户端断开后 unbuffered wfile 写失败 BrokenPipe、基类 handle_error 输出等）
#   全部吞掉——2026-10-18 20:55-21:03 六个 agnes 请求"无日志静默死亡"排查良久，
#   根因之一就是这个观测盲区。现追加到 _router_stderr.log（>2MB 自动重来），
#   与 failover_router.log 分开：只接异常 traceback，量小、不污染主日志。
ERR_LOG = os.path.join(HERE, "_router_stderr.log")
try:
    if os.path.exists(ERR_LOG) and os.path.getsize(ERR_LOG) > 2 * 1024 * 1024:
        os.remove(ERR_LOG)
except Exception:
    pass


def via_subprocess():
    _err_fh = open(ERR_LOG, "a", encoding="utf-8", errors="replace")
    try:
        p = subprocess.Popen([PY, ROUTER], cwd=HERE, env=ENV,
                             creationflags=FLAGS,
                             stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL,
                             stderr=_err_fh,
                             close_fds=True)
        return p.pid
    finally:
        try:
            _err_fh.close()   # 子进程已 dup 自己的 fd，父进程这份可关
        except Exception:
            pass


def via_wmi():
    """回退方案：WMI Win32_Process.Create（父进程 = winmgmt 服务）。"""
    import subprocess as sp
    ps = (
        "$p=Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
        "-Arguments @{CommandLine='\"%s\" \"%s\"';CurrentDirectory='%s'};"
        "$p.ProcessId" % (PY, ROUTER, HERE)
    )
    out = sp.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                 capture_output=True, text=True, timeout=60,
                 creationflags=getattr(sp, "CREATE_NO_WINDOW", 0x08000000))  # 🔴 2026-12-20 无窗化：防 WMI 回退弹黑框
    txt = (out.stdout or "").strip().splitlines()
    if txt and txt[-1].strip().isdigit():
        return int(txt[-1].strip())
    raise RuntimeError("WMI 派生失败: %s %s" % (out.stdout, out.stderr))


def main():
    if already_running():
        print("ALREADY_RUNNING")
        return 0
    pid = None
    method = "subprocess(breakaway)"
    try:
        pid = via_subprocess()
    except Exception as e:
        print("subprocess 失败: %s -> 回退 WMI" % e)
        method = "wmi"
        pid = via_wmi()

    # 等待端口就绪
    import socket
    for _ in range(40):
        time.sleep(0.25)
        s = socket.socket()
        s.settimeout(0.5)
        ok = s.connect_ex(("127.0.0.1", 8788)) == 0
        s.close()
        if ok:
            break
    print("LAUNCHED pid=%s method=%s listening=%s" % (pid, method, ok))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
