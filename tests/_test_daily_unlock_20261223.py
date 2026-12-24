# -*- coding: utf-8 -*-
"""回归：2026-12-23 11:38 重启误触发「每日解锁」清当日额度锁根治。

不启动服务；抽取 _start_maintenance_daemon 内 _daily_unlock 的源码切片，
注入临时解锁日期文件 + 模拟时钟，验证「重启不误解锁 / 真跨天正常解锁」。
"""
import datetime
import importlib.util
import os
import tempfile
import textwrap
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "failover_router.py")
SPEC = importlib.util.spec_from_file_location("fr", SRC)
fr = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fr)

text = open(SRC, encoding="utf-8").read()
start = text.index("    def _daily_unlock():")
end = text.index("    def _loop():", start)
snippet = text[start:end]
assert "_DAILY_UNLOCK_FILE" in snippet, "磁盘持久化未生效"
code = compile(textwrap.dedent(snippet), "<daily-unlock-slice>", "exec")

results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))


class FakeDT:
    def __init__(self, day):
        self.day = day

    def now(self):
        return datetime.datetime.strptime(self.day, "%Y-%m-%d") + datetime.timedelta(hours=0, minutes=1)


def run_once(day, file_date, seed_lock=True):
    """模拟一次进程启动后的首个 tick；file_date=None 表示磁盘文件不存在。"""
    fd, path = tempfile.mkstemp(prefix="daily_unlock_test_")
    os.close(fd)
    if file_date is None:
        os.remove(path)
    else:
        open(path, "w", encoding="utf-8").write(file_date)
    logs = []
    now = time.time()
    g = {
        "os": os, "time": time, "datetime": FakeDT(day),
        "log": logs.append,
        "_DAILY_UNLOCK_FILE": path,
        "_DAILY_UNLOCK_DATE": [""],   # 每次模拟全新进程，内存必空
        "_health": {"m_quota": {"until": now + 43200, "fails": 1, "kind": "quota"}} if seed_lock else {},
        "_VENDOR_COOLDOWN": {"api.example.com": now + 1800},
        "_VENDOR_AUTH_COOLDOWN": {"auth.example.com": now + 1800},
        "_state_lock": threading.Lock(),
        "_save_health": lambda: None,
    }
    try:
        exec(code, g)
        g["_daily_unlock"]()
        date_after = open(path, encoding="utf-8").read().strip() if os.path.isfile(path) else ""
        return {
            "locked": g["_health"].get("m_quota", {}).get("until", 0) > now,
            "vendor": len(g["_VENDOR_COOLDOWN"]),
            "date": date_after,
            "logs": logs,
        }
    finally:
        if os.path.isfile(path):
            os.remove(path)


# 场景1：11:38 事故复现——路由重启，磁盘无解锁日期文件 → 必须保护当日额度锁
r1 = run_once("2026-12-23", None)
check("S1 重启且无日期文件->不误解锁+初始化今天",
      r1["locked"] and r1["vendor"] == 1 and r1["date"] == "2026-12-23"
      and any("跳过解锁" in x for x in r1["logs"]), str(r1["logs"]))

# 场景2：同日再次重启（文件=今天）→ 不解锁
r2 = run_once("2026-12-23", "2026-12-23")
check("S2 同日重启->不解锁", r2["locked"] and r2["vendor"] == 1, str(r2["logs"]))

# 场景3：真跨天 0 点（文件=昨天）→ 正常解锁并写盘
r3 = run_once("2026-12-24", "2026-12-23")
check("S3 真跨天->解锁当日锁+厂商熔断+写盘",
      (not r3["locked"]) and r3["vendor"] == 0 and r3["date"] == "2026-12-24"
      and any("每日解锁：清" in x for x in r3["logs"]), str(r3["logs"]))

# 场景4：跨天解锁后同日重启 → 不重复解锁
r4 = run_once("2026-12-24", "2026-12-24")
check("S4 跨天后同日重启->不重复解锁", r4["locked"], str(r4["logs"]))

ok = True
for name, passed, detail in results:
    print(("PASS" if passed else "FAIL"), name, ("| " + detail) if detail else "")
    ok = ok and passed
print("RESULT:", "ALL_PASS" if ok else "HAS_FAIL")
raise SystemExit(0 if ok else 1)
