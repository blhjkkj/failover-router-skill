"""
第二层哨兵 sentry.py（watchdog 的看门狗）
=================================================
背景 —— 2026-10-22 13:15 事故：
    watchdog.py 与 failover_router.py 被外部一起终止，8788 拒绝连接，无人自愈。
    根因：唯一会自愈的进程（watchdog）本身也死了，而没有任何更外层的东西
    会去看它一眼。此前一小时的所有代码改动都没加载，因为看门狗无人检测 mtime。

三层守护结构（每层只管上一层活着，绝不越级）：
    L1  Startup 入口 / Windows 计划任务        —— 保证 sentry 活着
    L2  sentry.py（本文件，60s 粒度）          —— 保证 watchdog 活着
    L3  watchdog.py（10s 粒度）                —— 保证 router 活着 + 代码变更热更
    L4  failover_router.py                    —— 实际对外服务

sentry 只做一件事：保证 watchdog 进程存在。
绝不碰 router —— router 的生死完全交给 L3，避免两层看门狗抢端口互相打架。

判定逻辑（刻意保守，避免误杀正在工作的看门狗）：
    router 在线 + watchdog 在线   → 全健康，下个周期再看
    router 在线 + watchdog 缺失   → 隐性降级（mtime 热更失效、挂死无法自愈），
                                     补回 watchdog；不动 router，避免打断在途请求
    router 离线 + watchdog 在线   → watchdog 在处理，放手；连续 5 分钟未恢复
                                     才判定僵死强杀重拉（给足正常重启的窗口）
    router 离线 + watchdog 缺失   → 双死（10-22 事故场景），立刻拉回 watchdog

两个客观信号，不猜不假设：
    ① HTTP GET http://127.0.0.1:8788/health 是否 200
    ② watchdog.pid 里的进程是否还活着且命令行确实含 watchdog.py

🔴 为什么不按 watchdog.log 的 mtime 判活：
    watchdog 的心跳是每 180 循环 = 30 分钟一条，且 mtime 热更检查有 300s 稳定期。
    一个健康的 watchdog 完全可能连续半小时不写日志。按 mtime 判会误杀，
    误杀正在重启路由的看门狗 = 制造一次新的 downtime。

🔴 与 watchdog 的竞争边界：
    拉起 watchdog 走 watchdog 自己的全局单例锁
    （Global\\WorkBuddyFailoverWatchdog_Single），即使 sentry 误判多拉一次，
    内核锁也只允许一个真正存活 —— 双看门狗抢 8788 的老事故无法复现。

用法：
    pythonw sentry.py              # 常驻（Startup 入口走这条）
    pythonw sentry.py --bootstrap  # 计划任务入口：拉一次就退出，可高频触发
    SENTRY_INTERVAL_S=15 pythonw sentry.py   # 覆盖探测周期（调试用）
"""

import os
import sys
import time
import json
import ctypes
import subprocess
import http.client
from datetime import datetime

# ---------------------------------------------------------------- 常量
SENTRY_DIR = os.path.dirname(os.path.abspath(__file__))
WATCHDOG_PY = os.path.join(SENTRY_DIR, "watchdog.py")
WATCHDOG_PID_FILE = os.path.join(SENTRY_DIR, "watchdog.pid")
# 🔴 2026-10-22 15:00 事故：watchdog.py 主循环每 10s 写一次此文件，
#   mtime 是哨兵判活的唯一主判据（零权限依赖，见 watchdog_alive 注释）
WATCHDOG_HEARTBEAT = os.path.join(SENTRY_DIR, "watchdog.heartbeat")
LOG_FILE = os.path.join(SENTRY_DIR, "sentry.log")
SENTRY_LOCK_NAME = "Global\\RouterSentrySecondLayer"

ROUTER_HOST = "127.0.0.1"
ROUTER_PORT = 8788

# 探测周期：比 watchdog 的 10s 慢一个数量级，形成层级而非并联
INTERVAL_S = int(os.environ.get("SENTRY_INTERVAL_S", "60"))
# watchdog 存活但路由迟迟不恢复时，判僵死的容忍窗口
WATCHDOG_STALL_S = int(os.environ.get("SENTRY_STALL_S", "300"))
# watchdog 正常重启路由最坏耗时：排空 25s + 三道身份验证 12s + 重试
WATCHDOG_RESTART_SLO = 90
# 🔴 心跳判活的超时阈值。必须同时满足两条：
#   ① 远大于 watchdog 主循环周期（10s），容忍 IO/磁盘抖动与重启空窗
#      （重启最坏 ~80s：排空 25s + 三轮身份验证 36s）
#   ② 足够小，让"僵死/被杀"尽早被发现
#   取 120s。另配 _pid_alive 进程交叉验证：进程已死时不必等心跳过期，
#   立刻判死 —— 这是 2026-10-22 15:28 实测补的盲区（心跳还新鲜但进程已没）。
HEARTBEAT_TIMEOUT_S = int(os.environ.get("SENTRY_HEARTBEAT_TIMEOUT_S", "120"))

LOG_MAX_BYTES = 2 * 1024 * 1024   # 2MB 轮转

# 拉起 watchdog 用的解释器（与 watchdog.py 内 ROUTER_PYTHON 同一支系）
PY_CANDIDATES = [
    r"C:\Python314\pythonw.exe",
    r"C:\Python314\python.exe",
    os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "pythonw.exe"),
    "pythonw",
]

CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_FLAGS = CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP

MUTEX_SYNCHRONIZE = 0x00100000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

_LOCK = None          # 🔴 必须强引用，防 GC 释放句柄导致锁失效（同 watchdog 的教训）


# ---------------------------------------------------------------- 日志
def log(msg):
    """带轮转的追加日志。失败静默 —— 日志系统绝不能拖死哨兵本身。"""
    now = datetime.now()
    ts = now.strftime("%Y-%m-%dT%H:%M:%S") + ".%06d" % now.microsecond
    line = "%s %s\n" % (ts, msg)
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > LOG_MAX_BYTES:
            os.replace(LOG_FILE, LOG_FILE + ".1")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass
    try:
        print(line, end="")
    except Exception:
        pass


# ---------------------------------------------------------------- 单例锁
_KERNEL32 = None


def _k32():
    """取到「句柄类型正确 + 保留 last error」的 kernel32。

    🔴 2026-10-22 15:21 修复单例锁失效（实测双哨兵同时写日志）：
      ctypes 默认 restype=c_int，把 64 位句柄截断成 32 位；更致命的是默认
      **不保留 last error** —— GetLastError() 取到的是上一次 ctypes 调用的
      错误码（通常为 0），导致 ERROR_ALREADY_EXISTS(183) 永远判不出，
      每个新哨兵都误以为抢到了锁 → 哨兵无上限增殖。
      必须 use_last_error=True + ctypes.get_last_error()，并显式声明 restype。
    """
    global _KERNEL32
    if _KERNEL32 is None:
        k = ctypes.CDLL("kernel32.dll", use_last_error=True)
        for name in ("CreateMutexW", "OpenMutexW", "OpenProcess"):
            getattr(k, name).restype = ctypes.c_void_p
        k.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        k.OpenMutexW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
        k.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        _KERNEL32 = k
    return _KERNEL32


def acquire_lock():
    """跨进程单实例锁。抢不到 = 已有常驻 sentry → 静默退出。"""
    global _LOCK
    try:
        k = _k32()
        m = k.CreateMutexW(None, False, SENTRY_LOCK_NAME)
        if not m:
            log("⚠️ 无法创建单例锁，降级放行（可能产生双哨兵，内核锁兜不住看门狗那一层）")
            return True
        if ctypes.get_last_error() == 183:      # ERROR_ALREADY_EXISTS
            k.CloseHandle(m)                    # 不是自己的锁，立即释放引用
            return False
        _LOCK = m                        # 🔴 强引用防 GC
        return True
    except Exception as e:
        log("⚠️ 单例锁异常（降级放行）: %s" % e)
        return True


def sentry_already_running():
    """只读探测锁是否被持有 —— bootstrap 模式用，不产生任何副作用。"""
    try:
        k = _k32()
        h = k.OpenMutexW(MUTEX_SYNCHRONIZE, False, SENTRY_LOCK_NAME)
        if not h:
            return False
        k.CloseHandle(h)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- 两个客观信号
def router_up(timeout=5):
    """探 8788 /health。用 http.client 而非 urllib —— http.client 不读 HTTP_PROXY
    环境变量，天然避开 WorkBuddy 注入的死胡同代理（铁律 1）。"""
    try:
        conn = http.client.HTTPConnection(ROUTER_HOST, ROUTER_PORT, timeout=timeout)
        try:
            conn.request("GET", "/health")
            resp = conn.getresponse()
            body = resp.read()
            if resp.status != 200:
                return False
            # 额外确认不是旧进程冒充：health 里带 router.pid
            try:
                d = json.loads(body.decode("utf-8", "replace"))
                return bool(d.get("router", {}).get("pid"))
            except Exception:
                return False
        finally:
            try:
                conn.close()
            except Exception:
                pass
    except Exception:
        return False


def _read_watchdog_pid():
    try:
        with open(WATCHDOG_PID_FILE, "r", encoding="utf-8") as f:
            s = f.read().strip()
        return int(s) if s.isdigit() else None
    except Exception:
        return None


def _pid_alive(pid):
    try:
        k = _k32()
        h = k.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return False
        k.CloseHandle(h)
        return True
    except Exception:
        return False


def _pid_is_watchdog(pid):
    """校验 pid 的命令行确实含 watchdog.py（仅作交叉验证，不影响存活判定）。

    🔴 2026-10-22 15:00 修复两点：
      ① Filter 限定 Name='python.exe'/'pythonw.exe' —— 否则这个查询自身
         的 PowerShell 进程命令行里也含字符串 'watchdog.py'，会自我匹配。
      ② 只取 stdout 判定，不再把 stderr 拼进来。旧实现把「权限不足」的
         错误文本当成输出，判出「读到了但不含 watchdog」→ 误报看门狗已死。
    保守原则不变：读不到一律返回 True（宁放过，不误杀正在重启路由的看门狗）。
    """
    ps = ("(Get-CimInstance Win32_Process "
          "-Filter \"ProcessId=%d AND (Name='python.exe' OR Name='pythonw.exe')\" "
          "| Select-Object -ExpandProperty CommandLine)" % pid)
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=15,
            creationflags=CREATE_NO_WINDOW,   # 🔴 2026-12-20 无窗化：父 pythonw 无控制台，防 powershell 弹黑框
            encoding="utf-8", errors="replace",
        )
        out = (r.stdout or "").strip()
        if not out:
            return True          # 进程在但读不到命令行 → 保守当活着
        return "watchdog.py" in out.lower()
    except Exception:
        return True              # 任何异常 → 保守当活着


def _stray_watchdog_pids():
    """扫描命令行含 watchdog.py 的 Python 进程 PID（pid 文件失效但进程还在的情况）。

    🔴 2026-10-22 15:00 修复：必须先按 Name 过滤到 Python 解释器。
       旧实现全表扫 Win32_Process，而本查询的 PowerShell 命令行里也含
       'watchdog.py' 这个字符串 → 把自己匹配成「残留看门狗」并 taskkill，
       实测误杀了自己刚派生的子进程。
    """
    ps = ("(Get-CimInstance Win32_Process -Filter "
          "\"Name='python.exe' OR Name='pythonw.exe'\" | "
          "Where-Object { $_.CommandLine -like '*watchdog.py*' } | "
          "Select-Object -ExpandProperty ProcessId)")
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=20,
            creationflags=CREATE_NO_WINDOW,   # 🔴 2026-12-20 无窗化：防 powershell 弹黑框
            encoding="utf-8", errors="replace",
        )
        out = r.stdout or ""
        pids = []
        for tok in out.split():
            tok = tok.strip()
            if tok.isdigit():
                p = int(tok)
                if p and p != os.getpid():
                    pids.append(p)
        return pids
    except Exception as e:
        log("⚠️ 扫描残留看门狗异常: %s" % e)
        return []


def _heartbeat_age():
    """心跳文件年龄（秒）；不存在或读不到返回 None。"""
    try:
        return time.time() - os.path.getmtime(WATCHDOG_HEARTBEAT)
    except Exception:
        return None


def watchdog_alive():
    """判断看门狗是否存活。

    🔴 主判据 = 心跳文件 mtime（watchdog.py 主循环每 10s 自写一次）。
       不用 PowerShell 读进程命令行判活，原因见 _pid_is_watchdog 注释。
       心跳的优势是同时抓住两种死亡：
         进程被杀      → 心跳停止 → 超时判死 ✓
         主循环僵死    → 心跳停止 → 超时判死 ✓   ← 纯进程存活检查抓不到的盲区
    返回：PID（>0）| 0（心跳新鲜但 pid 文件损坏，存活但不可定位）| None（不在）
    """
    age = _heartbeat_age()
    if age is None or age >= HEARTBEAT_TIMEOUT_S:
        return None
    pid = _read_watchdog_pid()
    if not pid:
        return 0                 # 存活但 PID 未知 → 上层不得对它执行 taskkill
    # 🔴 2026-10-22 15:28 补交叉验证：心跳有超时窗口，看门狗刚死的那段时间
    #    心跳 mtime 仍显"新鲜"，哨兵会误判"存活、放手"而路由掉线无人处理。
    #    直接验进程句柄即可立刻抓住这种刚死状态。
    if not _pid_alive(pid):
        log("⚠️ 心跳未过期（%.0fs）但看门狗进程 %d 已不存在 → 判定看门狗刚死"
            % (age, pid))
        return None
    return pid


# ---------------------------------------------------------------- 动作
def _pick_python():
    for p in PY_CANDIDATES:
        if not os.sep in p or os.path.exists(p):
            return p
    return "pythonw"


def launch_watchdog(reason):
    """DETACHED_PROCESS 派生，脱离当前进程树（铁律 4：常驻进程只认这种派生方式）。"""
    if not os.path.exists(WATCHDOG_PY):
        log("❌ 找不到 watchdog.py: %s" % WATCHDOG_PY)
        return None
    py = _pick_python()
    log("🚀 拉起 watchdog（%s | 解释器=%s）" % (reason, py))
    try:
        proc = subprocess.Popen(
            [py, WATCHDOG_PY], cwd=SENTRY_DIR,
            creationflags=CREATE_FLAGS,
        )
        log("✅ watchdog 已派生 PID=%s" % proc.pid)
        return proc.pid
    except Exception as e:
        log("❌ 拉起 watchdog 失败: %s" % e)
        return None


def kill_pid(pid, tag):
    try:
        r = subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           capture_output=True, text=True, timeout=10,
                           creationflags=CREATE_NO_WINDOW,   # 🔴 2026-12-20 无窗化：防 taskkill 弹黑框
                           encoding="utf-8", errors="replace")
        log("🔪 %s taskkill /F /PID %s → rc=%s %s"
            % (tag, pid, r.returncode, (r.stdout or "").strip()))
        return r.returncode == 0
    except Exception as e:
        log("⚠️ %s taskkill 异常: %s" % (tag, e))
        return False


# ---------------------------------------------------------------- 主逻辑
_stall_streak = 0     # 跨调用持有：watchdog 存活但路由未恢复的连续周期数


def reconcile():
    """一轮判定与处置。绝不碰 router，只保证 watchdog 存在。"""
    global _stall_streak

    up = router_up()
    wpid = watchdog_alive()

    # ---- 分支 A：全健康
    if up and wpid is not None:
        if _stall_streak:
            log("💓 恢复健康（此前连续 %d 轮路由离线，现已正常）" % _stall_streak)
        _stall_streak = 0
        return

    # ---- 分支 B：watchdog 活着 → 它是 router 的直属负责人，sentry 只观察
    if wpid is not None:
        _stall_streak += 1
        log("⏳ 路由离线（第 %d 轮，watchdog PID=%s 存活，放手让它处理）"
            % (_stall_streak, wpid))
        if _stall_streak * INTERVAL_S >= WATCHDOG_STALL_S:
            # watchdog 活着但不干活 = 僵死（业务线程 hang 或死锁）
            log("⚠️ watchdog 存活 %ds 但路由未恢复，判定僵死，强杀重拉"
                % (_stall_streak * INTERVAL_S))
            if wpid and wpid > 0:
                kill_pid(wpid, "僵死看门狗")
            else:
                log("⚠️ 看门狗 PID 未知（pid 文件损坏），跳过强杀直接补拉新实例"
                    "（内核单例锁 Global\\WorkBuddyFailoverWatchdog_Single 兜底防双开）")
            _stall_streak = 0
            time.sleep(2)
            launch_watchdog("watchdog 僵死兜底")
        return

    # ---- 分支 C：watchdog 不在 → 清残留 + 补回
    _stall_streak = 0
    strays = _stray_watchdog_pids()
    for sp in strays:
        log("🧹 清掉残留 watchdog PID=%s（pid 文件已失效但进程还在）" % sp)
        kill_pid(sp, "残留看门狗")

    if up:
        # 隐性降级：路由在跑，但失去了 mtime 热更与挂死自愈能力
        launch_watchdog("隐性降级：路由在线但看门狗缺失（mtime 热更/自愈失效）")
    else:
        # 双死 = 10-22 事故场景
        launch_watchdog("双死恢复：路由与看门狗均离线")


# ---------------------------------------------------------------- bootstrap
def bootstrap():
    """计划任务入口 —— 整个守护体系的**唯一真正兜底层**。

    为什么这一层最关键（2026-10-22 全天实测）：
        从 WorkBuddy 会话内派生的 pythonw 常驻进程会被反复回收，实测存活
        20s ~ 30min 不等（15:00 / 15:17 / 15:26 / 15:33 / 16:35 五次双死）。
        Startup 入口和常驻哨兵都只是**加速器**（把恢复延迟从分钟级压到 60s）；
        计划任务由 svchost.exe 持有，不受任何会话回收影响，是**唯一不会丢**的层。

    因此 bootstrap 的职责比常驻哨兵更宽 —— 它每次触发都要独立保证看门狗在：
        1) 先自己跑一轮 reconcile()：常驻哨兵被杀时由它直接补位拉看门狗
        2) 常驻哨兵不在 → 派生一个（拿不到单例锁则退出）
    单次开销：一次 /health 探测 + 一次进程存活查询 + 一次 OpenMutexW，可 3 分钟触发一次。

    注意：reconcile() 里的僵死判断依赖 _stall_streak 跨周期累积，而 bootstrap
    每次都是新进程（_stall_streak 恒为 0），所以单次 bootstrap 永远触不到
    WATCHDOG_STALL_S 阈值 —— 这是对的，僵死判定只能由常驻哨兵长期观察得出。
    """
    try:
        reconcile()
    except Exception as e:
        log("⚠️ bootstrap reconcile 异常: %s" % e)
    if sentry_already_running():
        return
    py = _pick_python()
    proc = subprocess.Popen(
        [py, os.path.abspath(__file__)], cwd=SENTRY_DIR,
        creationflags=CREATE_FLAGS,
    )
    with open(LOG_FILE + ".boot", "a", encoding="utf-8") as f:
        f.write("%s 📌 bootstrap 派生哨兵 PID=%s\n"
                % (datetime.now().strftime("%Y-%m-%dT%H:%M:%S"), proc.pid))


# ---------------------------------------------------------------- 入口
def main():
    if "--bootstrap" in sys.argv:
        bootstrap()
        return
    if not acquire_lock():
        return                          # 已有常驻哨兵，静默退出
    log("🛡️ 第二层哨兵上线 PID=%d 周期=%ds 心跳超时=%ds 僵死容忍=%ds（watchdog=%s）"
        % (os.getpid(), INTERVAL_S, HEARTBEAT_TIMEOUT_S, WATCHDOG_STALL_S, WATCHDOG_PY))
    # 上线即做一次即时判定，别等第一个周期（双死恢复场景要抢时间）
    try:
        reconcile()
    except Exception as e:
        log("❌ 首次 reconcile 异常: %s" % e)
    while True:
        time.sleep(INTERVAL_S)      # 🔴 sleep 在前：否则上线后会 2 秒内重复判定两次
        try:
            reconcile()
        except Exception as e:
            log("❌ reconcile 异常: %s" % e)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        try:
            log("哨兵被手动停止")
        except Exception:
            pass
