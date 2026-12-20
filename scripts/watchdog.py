"""
failover 中继看门狗（Python 版，无窗口）
=========================================
Startup 里放 start_watchdog.pyw，双击或用 .vbs 拉 pythonw 都能常驻。

功能：
- 循环 10 秒检查一次 http://127.0.0.1:8788/health
- 掉线则通过 subprocess 拉起 failover_router.py
- 记录每次拉起事件到 watchdog.log

关键差异（对比 wscript vbs 版）：
- 不依赖 wscript.exe（wscript 静默启动常被 Windows 安全策略/杀软拦）
- Python 通过 pythonw.exe 双击 .pyw 就是无窗口模式，无需 wscript 中间层
- 逻辑透明、错误可捕获，比 VBS On Error 调试友好
"""

import os
import sys
import time
import socket
import json
import subprocess
import urllib.request
import urllib.error
from datetime import datetime

# 🔴 2026-12-20 无窗化补齐（切换模型/重启时黑框根治）：
#   父进程是 pythonw.exe（无控制台），但它 spawn 的 netstat/powershell/taskkill
#   都是 console 子系统程序——Windows 会为它们**新开一个黑色控制台窗口**并一闪而过。
#   12-19 只把父解释器换成 pythonw，没管这些子进程，故黑框依旧。
#   统一给所有同步子进程调用加 CREATE_NO_WINDOW，从根上不创建窗口。
#   注意：不能与 CREATE_NEW_CONSOLE 同用；这里全是 capture_output 的短命令，安全。
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

# 🔧 2026-12-08 skill 化改造：目录自动推导（本文件所在目录即脚本目录）。
#   原硬编码 r"D:\WorkBuddy\模型接入" 换机器/换目录即失效；
#   改为 __file__ 派生后，watchdog / router / 日志 / pid 全在同一目录下自动跟随，
#   当前机器行为完全一致，且支持任意位置部署（skill 化的可移植性前提）。
ROUTER_DIR = os.environ.get("ROUTER_DIR") or os.path.dirname(os.path.abspath(__file__))
ROUTER_PY = os.path.join(ROUTER_DIR, "failover_router.py")
LOG_FILE = os.path.join(ROUTER_DIR, "watchdog.log")
WATCHDOG_PID_FILE = os.path.join(ROUTER_DIR, "watchdog.pid")  # 互监凭据：路由侧每 60s 复核看门狗是否活着
# 🔴 2026-10-22 心跳文件：供第二层哨兵 sentry.py 判活。
#   哨兵不能用 PowerShell 读进程 CommandLine 判活——非管理员权限下
#   Win32_Process.CommandLine 读取会失败（错误写 stderr），导致误判"看门狗已死"
#   并去清理"残留"（实测误匹配到哨兵自己启动的查询进程）。
#   心跳由看门狗主循环每轮自写，mtime 新鲜即为存活铁证，零权限依赖。
WATCHDOG_HEARTBEAT = os.path.join(ROUTER_DIR, "watchdog.heartbeat")
HEALTH_URL = "http://127.0.0.1:8788/health"
BUSINESS_URL = "http://127.0.0.1:8788/v1/chat/completions"
# 🔴 2026-10-16 11:00 单实例锁（根治双 watchdog 抢端口）：
#   历史根因：HKCU\Run\FailoverWatchdog + Startup\start_watchdog.pyw 两条入口都拉
#   watchdog.py → 双 watchdog 各自 kill_by_port+launch_router → 抢 8788 无限 ping-pong，
#   导致改 failover_router.py 后新代码永远被旧 watchdog 抢回端口而不生效（429 反复根因）。
#   对策：启动即抢一个全局独占命名互斥锁（跨子进程共享），抢不到说明已有 watchdog
#   在跑 → 静默退出，从此任何入口（Run 键 / Startup / 双击）都只允许存留 1 个 watchdog。
WATCHDOG_LOCK_NAME = "Global\\WorkBuddyFailoverWatchdog_Single"
WATCHDOG_LOCK = None


def _acquire_watchdog_lock() -> bool:
    """跨进程单实例锁。Windows 上同名命名互斥体由内核保证全局唯一。

    关键：必须持有一个强引用（WATCHDOG_LOCK）到进程结束，否则 CPython GC
    会回收该对象 → 内核里句柄释放 → 锁失效 → 多实例又能同时通过检查。
    """
    global WATCHDOG_LOCK
    import ctypes
    try:
        kernel32 = ctypes.windll.kernel32
        # 返回 HANDLE；ERROR_ALREADY_EXISTS(183) 表示已存在 → 抢锁失败
        mutex = kernel32.CreateMutexW(None, False, WATCHDOG_LOCK_NAME)
        if not mutex:
            # 取不到句柄（权限/异常）就放行，别让 watchdog 因锁代码本身挂掉
            log("⚠️ 无法创建单实例锁，继续运行（锁功能降级）")
            return True
        last_err = kernel32.GetLastError()
        if last_err == 183:  # ERROR_ALREADY_EXISTS：已有 watchdog 持锁
            # 立即释放本进程刚拿到的引用，让新进程干净退出
            return False
        WATCHDOG_LOCK = mutex   # 🔴 必须强引用，防 GC 释放句柄导致锁失效
        return True
    except Exception as e:
        log("⚠️ 单实例锁异常（降级放行）: %s" % e)
        return True

# 🔴 2026-10-09 21:45 关键修复：托管 venv 的 python.exe/pythonw.exe 缺 stdlib（encodings.py 找不到），
#    在非 WorkBuddy 环境（如 HKCU\Run 拉起）下直接崩；子进程也是同一个错误 →
#    看门狗能启动但永远拉不起路由。改用系统 Python 3.14（C:\Python314），
#    curl_cffi 已 pip install 到 %APPDATA%\Python\Python314\site-packages。
PYPATHS = [
    r"C:\Python314\pythonw.exe",          # 首选：无窗口模式（Startup / .pyw 双击走这条）
    r"C:\Python314\python.exe",           # 有窗口模式（诊断用）
    r"C:\Users\lton4\.workbuddy\binaries\python\envs\default\Scripts\pythonw.exe",
    r"C:\Users\lton4\.workbuddy\binaries\python\envs\default\Scripts\python.exe",
    "python",
]
# 🔧 2026-12-08 skill 化改造：拉起路由的解释器支持环境变量覆盖。
#   默认仍固定 py314（托管 python 缺 stdlib 会崩，见上方注释），
#   用户可通过 ROUTER_PYTHON 指定（skill 化：不同机器 Python 路径不同）。
# 🔴 2026-12-19 无感化：默认解释器改 pythonw.exe（零窗口），根治切换模型/
#   自动重启时跳 PowerShell 控制台窗口的根源（旧默认 python.exe 带控制台）。
#   环境变量 ROUTER_PYTHON 仍可覆盖（高级用户诊断用）。
ROUTER_PYTHON = os.environ.get("ROUTER_PYTHON") or r"C:\Python314\pythonw.exe"

# 需要清空的代理变量（WorkBuddy 会注入 HTTP_PROXY=127.0.0.1:xxxx，
# 那个代理只服务 WorkBuddy 自己的隧道，外部请求会被塞进死胡同）
PROXY_VARS_TO_CLEAR = [
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
]


def pick_python():
    for p in PYPATHS:
        if os.path.exists(p) or (p == "python"):
            return p
    return "python"


def log(msg: str):
    try:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"{ts} - {msg}"
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def is_router_alive() -> bool:
    """通过 HTTP 健康接口判断；不做 socket 检查（避免误判）"""
    try:
        req = urllib.request.Request(HEALTH_URL, method="GET")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=2) as resp:
            return resp.status == 200
    except Exception:
        return False


def is_business_alive(timeout_s: int = 5) -> bool:
    """业务接口探针：发残缺 JSON 让路由立刻返回 4xx，验证业务线程是否响应。

    核心问题：ThreadingHTTPServer 每个请求一个线程，某个业务线程 hang 住
    （比如 SSE stream 卡死、curl_cffi 未回收）不会阻塞 /health，但会让
    后续业务请求堆积、客户端 socket hang up。此探针专门检测这种"活着但
    业务线程 hang"的僵尸状态。

    用残缺 JSON 而非完整请求：路由会立刻返回 400/4xx 而不真正调用模型，
    零额度消耗。
    """
    try:
        body = b'{"model":"__probe__","messages":'  # 残缺 JSON，故意不闭合
        req = urllib.request.Request(
            BUSINESS_URL,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout_s) as resp:
            # 任何响应都算业务线程活着（不管是 400 还是 500）
            return True
    except urllib.error.HTTPError:
        # 4xx/5xx 也算业务线程活着——至少业务线程能处理请求
        return True
    except Exception:
        # 超时、连接重置等 → 业务线程 hang
        return False


def launch_router():
    """通过 subprocess 拉起 failover_router.py，脱离当前进程独立存活。

    🔴 2026-10-09 21:45 关键修复：
    - 固定用 ROUTER_PYTHON=C:\\Python314\\python.exe（托管 python 缺 stdlib 会崩）
    - 加 stderr 重定向到文件，路由崩了能看到具体报错
    - 启动后轮询 3 秒看子进程是否已死，死了就把 exit code 和 stderr 写到 watchdog.log
    """
    py = ROUTER_PYTHON if os.path.exists(ROUTER_PYTHON) else pick_python()
    env = os.environ.copy()
    for k in PROXY_VARS_TO_CLEAR:
        env.pop(k, None)
    # 清空 PYTHONHOME/PYTHONPATH，避免继承的 shim 干扰标准库加载
    env.pop("PYTHONHOME", None)
    env.pop("PYTHONPATH", None)
    env["NO_PROXY"] = "*"
    env["ROUTER_PORT"] = "8788"
    env["PYTHONUNBUFFERED"] = "1"
    # 保证 UTF-8
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"

    DETACHED_PROCESS = 0x00000008
    CREATE_NEW_PROCESS_GROUP = 0x00000200
    flags = CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP

    stderr_file = os.path.join(ROUTER_DIR, "_router_child_err.log")
    try:
        # 先清空 stderr 文件，本轮覆盖
        open(stderr_file, "w", encoding="utf-8").close()
        proc = subprocess.Popen(
            [py, ROUTER_PY],
            cwd=ROUTER_DIR,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=open(stderr_file, "a", encoding="utf-8"),
            stdin=subprocess.DEVNULL,
            creationflags=flags,
        )
        # 轮询 3 秒：如果子进程提前死了，立即报出原因
        for _ in range(3):
            rc = proc.poll()
            if rc is not None:
                err_snippet = ""
                try:
                    with open(stderr_file, "r", encoding="utf-8", errors="replace") as f:
                        err_snippet = f.read()[-500:]
                except Exception:
                    pass
                log(f"⚠️ 路由子进程提前退出 exit_code={rc} PID={proc.pid} | python={py} | stderr_tail={err_snippet!r}")
                return None
            time.sleep(1)
        return proc.pid
    except Exception as e:
        log(f"拉起失败: {e}")
        return None


def _active_tasks() -> int:
    """读 /health 的在途任务数；读不到返回 -1（未知）。"""
    try:
        req = urllib.request.Request(HEALTH_URL, method="GET")
        opener = urllib.request.build_opener(urllib.ProxyHandler({}))
        with opener.open(req, timeout=2) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
            return int(data.get("router", {}).get("active_tasks", -1))
    except Exception:
        return -1


def _drain_inflight(max_wait_s: int = 25) -> bool:
    """重启前排空在途请求：轮询 /health 的 active_tasks 归零。

    🔴 2026-10-17：旧版重启不管在途请求，kill 的瞬间正在流式响应的客户端
       全部断流（用户可见"发送失败"）。最多等 max_wait_s 秒，超时则带疾重启
       （日志留痕），绝不无限期阻塞重启。
    """
    deadline = time.time() + max_wait_s
    while time.time() < deadline:
        n = _active_tasks()
        if n == 0:
            return True
        if n < 0:
            return True   # 读不到 health（可能已挂），别阻塞重启
        time.sleep(1.0)
    log(f"⚠️ 排空等待 {max_wait_s}s 超时，仍有在途请求，带疾重启（可能中断个别客户端）")
    return False


def restart_router(reason: str) -> bool:
    """安全重启中继：排空 → 杀光 → 验证端口空 → 拉起 → 验证新 PID 真的在服务。

    返回 True=重启成功且新代码已生效。三道验证防旧事故：
      ① kill 后端口必须真的空（防旧进程存活、新进程绑不上秒退→downtime）
      ② 新进程 /health 必须 200 且 health 里的 PID == 新 PID
         （旧故障：kill 静默失败→旧进程继续应答 200→误判"重启成功"其实跑老代码）
      ③ netstat 监听 PID == 新 PID（双保险）
    """
    log(f"🔁 重启中继（原因: {reason}）")
    _drain_inflight()
    old_pid = get_router_pid()
    if not kill_router_by_port():
        return False
    new_pid = launch_router()
    if new_pid is None:
        log("⚠️ 重启失败：新进程未起来（launch_router 返回 None）")
        return False
    # 等待新进程就绪并验证身份（最多 12s）
    deadline = time.time() + 12
    while time.time() < deadline:
        time.sleep(1.0)
        if not is_router_alive():
            continue
        hp = get_router_pid()
        if hp is not None and hp != new_pid:
            # 旧进程冒充：再杀一轮重来（整个 restart 由调用方决定是否重试）
            log(f"⚠️ 端口应答者 PID={hp} != 新进程 {new_pid}（旧进程未死透），再杀一轮")
            if not kill_router_by_port():
                return False
            new_pid = launch_router()
            if new_pid is None:
                return False
            continue
        listeners = _listening_pids_8788()
        if listeners and new_pid not in listeners:
            log(f"⚠️ 8788 监听者 {listeners} 不含新进程 {new_pid}，再杀一轮")
            if not kill_router_by_port():
                return False
            new_pid = launch_router()
            if new_pid is None:
                return False
            continue
        log(f"✅ 重启成功 PID={new_pid}（原 PID={old_pid}，原因: {reason}）")
        return True
    log(f"⚠️ 重启后 12s 内新进程 {new_pid} 未就绪")
    return False


def _listening_pids_8788():
    """返回所有在 8788 LISTENING 的 PID（排除自身）；netstat/PowerShell 双通道，全程防 None。

    🔴 2026-10-17 事故修复：旧版 `r.stdout.splitlines()` 在 netstat 子进程输出为
       None 时直接抛 'NoneType' object has no attribute 'splitlines'， kill 整个
       失败 → 旧进程存活 → 新进程绑不上端口秒退 → 用户侧 4-5 分钟"发送失败"硬 downtime。
    """
    pids = []
    try:
        import re
        r = subprocess.run(
            ["netstat", "-ano"],
            capture_output=True, text=True, timeout=8,
            creationflags=CREATE_NO_WINDOW,   # 🔴 2026-12-20 无窗化：父 pythonw 无控制台，子进程必加否则弹黑框
            encoding="utf-8", errors="replace",   # 🔴 2026-10-17 根治：netstat 输出含
            #   不可解码字节（实测 0xbb@position2）→ 读取线程 UnicodeDecodeError 崩溃 →
            #   r.stdout=None → 旧代码 'NoneType' splitlines 异常 → kill 从未成功 →
            #   重启全部变成"叠罗汉"（双/三实例同听 8788）。errors=replace 后永不崩。
        )
        out = r.stdout or ""   # 双保险：即使为 None 也不抛
        for line in out.splitlines():
            if ":8788" in line and "LISTENING" in line:
                parts = line.split()
                if len(parts) >= 5:
                    try:
                        pids.append(int(parts[-1]))
                    except ValueError:
                        pass
    except Exception as e:
        log(f"netstat 解析异常（不影响继续）: {e}")
    if not pids:
        # 兜底通道：PowerShell Get-NetTCPConnection（netstat 被安全软件拦时）
        try:
            ps = ("(Get-NetTCPConnection -LocalPort 8788 -State Listen "
                  "-ErrorAction SilentlyContinue).OwningProcess")
            r = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True, text=True, timeout=10,
                creationflags=CREATE_NO_WINDOW,   # 🔴 2026-12-20 无窗化：powershell 是 console 程序，无此标志必弹窗
                encoding="utf-8", errors="replace",
            )
            for line in (r.stdout or "").splitlines():
                line = line.strip()
                if line.isdigit():
                    pids.append(int(line))
        except Exception as e:
            log(f"PS Get-NetTCPConnection 兜底异常: {e}")
    return sorted({p for p in pids if p and p != os.getpid()})


def kill_router_by_port() -> bool:
    """杀光 8788 监听者并验证端口真的释放，返回 True=端口已空。

    🔴 2026-10-17 重写：旧版只杀找到的第一个 PID 且从不验证，taskkill 失败
       （进程句柄被占/拒绝访问）时静默返回 False，调用方却以为杀成功。
       新版：双通道发现 → /T 整树杀 → 每轮后复检 → 3 轮后仍占用则大声报警。
    """
    for attempt in range(3):
        pids = _listening_pids_8788()
        if not pids:
            return True
        for pid in pids:
            try:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                               capture_output=True, timeout=6,
                               creationflags=CREATE_NO_WINDOW)  # 🔴 2026-12-20 无窗化：防 taskkill 弹黑框
                log(f"kill_router_by_port: 杀掉 PID {pid}（第 {attempt + 1} 轮）")
            except Exception as e:
                log(f"taskkill PID {pid} 异常: {e}")
        time.sleep(1.0)
    leftover = _listening_pids_8788()
    if leftover:
        log(f"⚠️⚠️ kill 3 轮后 8788 仍被占用: {leftover}——放弃本次重启，避免叠罗汉")
        return False
    return True


def get_router_pid() -> int | None:
    """从健康接口读路由真实 PID（进程内 os.getpid() 的值）"""
    try:
        req = urllib.request.Request(HEALTH_URL, method="GET")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=2) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
            return data.get("router", {}).get("pid")
    except Exception:
        return None


def get_router_code_mtime() -> float:
    """返回 failover_router.py 的修改时间，用于检测代码变更。"""
    try:
        return os.path.getmtime(ROUTER_PY)
    except Exception:
        return 0.0


def touch_heartbeat():
    """每轮主循环写一次心跳文件，供 sentry.py（第二层哨兵）判活。

    🔴 2026-10-22：哨兵判活的唯一可靠依据。写失败绝不抛出——
       心跳只是旁路观测信号，不能拖垮看门狗主循环。
    """
    try:
        with open(WATCHDOG_HEARTBEAT, "w", encoding="utf-8") as f:
            f.write("%d %.3f\n" % (os.getpid(), time.time()))
    except Exception:
        pass


def main():
    # 🔴 2026-10-16 11:00 单实例门禁：抢不到全局锁说明已有 watchdog 在跑 → 静默退出
    if not _acquire_watchdog_lock():
        print("看门狗已在运行（PID 占锁），本实例静默退出。", file=sys.stderr)
        log(f"ℹ️ 单实例锁已被占用（PID={os.getpid()}），静默退出避免双 watchdog 抢端口")
        sys.exit(0)
    log("=" * 60)
    log(f"看门狗启动 PID={os.getpid()}")
    log(f"Python={pick_python()} | Router={ROUTER_PY}")
    log("健康检查间隔=10s | 业务探针间隔=60s | 探针超时=5s | 代码变更检测=60s")
    log("=" * 60)
    # 互监凭据：路由维护线程每 60s 读此文件，看门狗死了由路由负责重新拉起
    # （2026-10-17 事故：看门狗自身静默死亡 → 中继无人监护 → 用户发送失败无人修复）
    try:
        with open(WATCHDOG_PID_FILE, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except Exception as e:
        log(f"⚠️ 写 watchdog.pid 失败（互监将降级）: {e}")
    touch_heartbeat()   # 🔴 2026-10-22：启动即写一次，避免哨兵在首轮判定前误判看门狗缺失

    restart_count = 0
    check_interval = 10  # 秒
    business_probe_every = 6  # 每 6 次循环（60s）做一次业务探针
    code_check_every = 6  # 每 6 次循环（60s）检查一次代码变更
    loop_count = 0
    consecutive_probe_fail = 0  # 业务探针连续失败计数（防抖）
    # 🔴 2026-12-20 误杀根治：/health 单次 2s 超时在并发高峰（4 路 SSE 流式）时会
    #   偶发拿不到 ThreadingHTTPServer 调度，旧版一次失败就强杀健康进程 →
    #   今天实测 9 次假重启、每次 10-15s 中断（stderr 无异常、重启后立刻 200 为铁证）。
    #   对策：/health 失败先用业务探针二次确认，且连续 2 轮均失败才重启（20s 容忍窗）。
    consecutive_health_fail = 0
    HEALTH_FAIL_THRESHOLD = 2

    # 🔴 2026-10-10 20:35 代码变更检测：
    #   症状：改 failover_router.py 但忘重启 → 跑的还是老代码 → 修复无效
    #   对策：Watchdog 每 60s 检查文件 mtime，如果变过且距上次启动 >5 分钟 → 自动重启
    #   防抖：距上次重启必须 >5 分钟，避免保存文件立刻重启（编辑过程误伤）
    router_code_mtime = get_router_code_mtime()
    router_start_time = time.time()

    while True:
        try:
            loop_count += 1
            touch_heartbeat()   # 🔴 2026-10-22：主循环存活的实时铁证（哨兵据此判活，180s 超时）

            # 🔴 代码变更检测（每 60s）
            if loop_count % code_check_every == 0:
                current_mtime = get_router_code_mtime()
                if current_mtime != 0 and current_mtime > router_code_mtime:
                    # 距上次路由启动超过 5 分钟才允许重启（防抖）
                    if time.time() - router_start_time > 300:
                        log(f"📝 检测到代码变更 (mtime: {router_code_mtime:.0f} -> {current_mtime:.0f})，"
                            f"距启动 {time.time() - router_start_time:.0f}s >300s，自动重启")
                        if restart_router(f"代码变更 mtime {router_code_mtime:.0f}->{current_mtime:.0f}"):
                            restart_count += 1
                            router_code_mtime = current_mtime
                            router_start_time = time.time()
                            log(f"✅ 代码变更已自动重启（累计 {restart_count} 次）")
                        else:
                            log("⚠️ 代码变更后重启失败，等下一轮")
                    else:
                        log(f"📝 检测到代码变更，但距启动仅 {time.time() - router_start_time:.0f}s <300s，等待稳定后再重启")
                # 🔴 2026-11-14 修复：旧版在此无条件刷新 mtime 基线，会把
                #   「防抖窗口内的代码变更」永久吞掉：补丁落盘 -> 判定等稳定
                #   -> 基线被刷成最新 -> 之后再也检测不到变化 -> 新代码永不上线。
                #   成功重启时 450 行、其他重启路径 480/491 行都会刷新基线，
                #   此处不再覆盖；待处理变更留到下一轮（防抖过后）继续判定。

            alive = is_router_alive()
            # 心跳：每 30 分钟一条（静默死亡无日志是 2026-10-17 事故盲区）
            if loop_count % 180 == 0 and loop_count > 0:
                log(f"💓 看门狗心跳 PID={os.getpid()} 路由PID={get_router_pid()} 重启累计={restart_count} 次")
            if alive:
                # 定期做业务探针，检测"活着但业务线程 hang"的僵尸状态
                if loop_count % business_probe_every == 0:
                    biz_ok = is_business_alive(timeout_s=5)
                    if biz_ok:
                        if consecutive_probe_fail > 0:
                            log(f"业务探针恢复正常（曾连续失败 {consecutive_probe_fail} 次）")
                            consecutive_probe_fail = 0
                    else:
                        consecutive_probe_fail += 1
                        log(f"⚠️ 业务探针超时（连续 {consecutive_probe_fail} 次）——路由活着但业务线程 hang")
                        # 连续 2 次失败 = 强杀重启（防误判）
                        if consecutive_probe_fail >= 2:
                            old_pid = get_router_pid()
                            log(f"🔪 强杀 hang 路由（原 PID={old_pid}）")
                            if restart_router("业务探针连续失败（路由 hang）"):
                                restart_count += 1
                                router_code_mtime = get_router_code_mtime()
                                router_start_time = time.time()
                                log(f"✅ hang 路由已重启（累计 {restart_count} 次）")
                                consecutive_probe_fail = 0
                            else:
                                log("⚠️ hang 重启后仍未响应，等下一轮")
                time.sleep(check_interval)
            else:
                # 🔴 2026-12-20 误杀根治：/health 失败 ≠ 路由真死（并发高峰 2s 拿不到调度常见）。
                #   先用业务探针二次确认：残缺 JSON 会让路由立刻回 4xx，零额度消耗，
                #   走的是独立业务线程——它若活着，证明 /health 只是瞬时调度延迟。
                biz_ok = is_business_alive(timeout_s=5)
                if biz_ok:
                    consecutive_health_fail = 0
                    log(f"🩺 /health 未响应但业务探针正常 → 判定瞬时抖动，不重启（避免误杀健康路由）")
                    time.sleep(check_interval)
                    continue
                consecutive_health_fail += 1
                log(f"⚠️ /health + 业务探针均失败（连续 {consecutive_health_fail}/{HEALTH_FAIL_THRESHOLD} 轮）")
                if consecutive_health_fail >= HEALTH_FAIL_THRESHOLD:
                    # 双通道连续确认离线：走统一重启（含新 PID 身份验证，防"拉起但没绑上"假成功）
                    if restart_router("健康检查+业务探针连续失败（确认离线）"):
                        restart_count += 1
                        router_code_mtime = get_router_code_mtime()
                        router_start_time = time.time()
                        consecutive_health_fail = 0
                        log(f"✅ 中继重新上线（累计 {restart_count} 次）")
                    else:
                        log("⚠️ 重启未成功，10 秒后再试")
        except KeyboardInterrupt:
            log("看门狗被手动停止")
            break
        except Exception as e:
            log(f"主循环异常: {e}")
            time.sleep(check_interval)


if __name__ == "__main__":
    main()
