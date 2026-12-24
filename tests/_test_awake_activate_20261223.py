# -*- coding: utf-8 -*-
"""回归：2026-12-23 11:32 全灭自动激活失效 + 429 insufficient balance 误分类。

不启动服务；importlib 加载 failover_router.py，验证 classify()，并抽取
dispatch 里的「全灭等待激活」循环源码切片，注入模拟时钟/候选/请求做单元级验证。
"""
import importlib.util
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "failover_router.py")
SPEC = importlib.util.spec_from_file_location("fr", SRC)
fr = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fr)

results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))


# ---------- A. classify 429 判定 ----------
check("A1 429 insufficient balance -> quota_account",
      fr.classify(429, '{"error":{"message":"insufficient balance","request_id":"x"}}') == "quota_account")
check("A2 429 1305 限流 -> rate",
      fr.classify(429, '{"error":{"code":"1305","message":"该模型当前访问量过大，请您稍后再试"}}') == "rate")
check("A3 429 6004 频率 -> rate_6004",
      fr.classify(429, '{"code":6004,"msg":"usage exceeds frequency limit, reset at 12:00:00"}') == "rate_6004")
check("A4 402 overdue -> quota_account", fr.classify(402, '{"error":"overdue"}') == "quota_account")
check("A5 422 -> safety", fr.classify(422, '{"error":"input rejected by content safety screening"}') == "safety")

# ---------- B. 全灭等待激活循环切片 ----------
text = open(SRC, encoding="utf-8").read()
start = text.index("        _awake_deadline = time.time() + _window")
end = text.index("    elif _quota_exhausted:", start)
snippet = text[start:end]
assert "while time.time() < _awake_deadline:" in snippet, "循环出口未修复"
assert "_wake_attempted = True" not in snippet, "残留旧的一次性退出标志"
code = compile("def _run():\n" + snippet, "<awake-slice>", "exec")


class FakeTime:
    def __init__(self, t=100000.0):
        self.t = t

    def time(self):
        return self.t

    def sleep(self, s):
        self.t += s


def run_case(signal_age, cands_fn, req_fn, window=90):
    ft = FakeTime()
    logs = []

    def log(msg):
        logs.append(msg)

    g = {
        "time": ft, "os": os, "json": json, "log": log,
        "candidates": cands_fn, "do_request": req_fn,
        "mark_ok": lambda mid, elapsed=0: None,
        "mark_fail": lambda mid, kind: None,
        "classify": fr.classify,
        "ROUTER_AWAKE_PROBE_S": 15,
        "ROUTER_AWAKE_SIGNAL_MAX_AGE_S": fr.ROUTER_AWAKE_SIGNAL_MAX_AGE_S,
        "ROUTER_AWAKE_PROBE_MAX_CANDS": fr.ROUTER_AWAKE_PROBE_MAX_CANDS,
        "_AWAKE_SIGNAL": [True, ft.t - signal_age],
        "_window": window,
        "need_tokens": 0, "need_tools": True, "skip_weak": True,
        "needs_multimodal": False, "capability": "",
        "tried": ["prev1", "prev2"],
        "cur_payload": {"messages": [{"role": "user", "content": "hi"}], "stream": True},
        "forced": None,
        "_stats": {"switches": 0},
        "_fail_kinds": [],
    }
    exec(code, g)
    return g["_run"](), logs, g


# B1：11:32 事故复现 —— 755s 陈旧信号 + 首轮 qiniu badreq + 次轮 m2 成功
probe_n = [0]


def cands_b1(*a, **kw):
    probe_n[0] += 1
    return [{"id": "qiniu/conatus-free"}, {"id": "m2"}] if probe_n[0] == 1 else [{"id": "m2"}, {"id": "m3"}]


def req_b1(cand, payload, stream, timeout, precheck, force_cffi):
    if cand["id"] == "qiniu/conatus-free":
        return 400, '{"error":{"message":"bad request"}}', None
    return 200, '{"choices":[{"message":{"content":"recovered"}}]}', None


ret, logs, g = run_case(755, cands_b1, req_b1)
check("B1 陈旧信号忽略+首轮失败不放弃+次轮激活成功",
      ret is not None and ret[0] == 200 and ret[2] == "m2"
      and any("忽略陈旧唤醒信号" in x for x in logs)
      and any("自动激活重发失败：模型=qiniu/conatus-free" in x for x in logs),
      "ret=%s sends=%d" % (ret, logs.count("就地重发激活任务")))

# B2：所有候选持续失败 —— 窗口内多次重发，耗尽后返回 None（正常入队）
sends = [0]


def cands_b2(*a, **kw):
    return [{"id": "x1"}, {"id": "x2"}]


def req_b2(cand, payload, stream, timeout, precheck, force_cffi):
    sends[0] += 1
    return 429, '{"error":{"code":"1305","message":"overloaded"}}', None


ret, logs, g = run_case(10, cands_b2, req_b2, window=45)
check("B2 全失败时窗口内多次重发后才入队",
      ret is None and sends[0] >= 2
      and any("全灭等待窗口耗尽" in x for x in logs),
      "sends=%d probes=%d" % (sends[0], sum("探活命中" in x for x in logs)))

# B3：新鲜信号（10s 前）正常消费
ret, logs, g = run_case(10, cands_b2, req_b2, window=20)
check("B3 新鲜唤醒信号正常消费", any("收到唤醒信号" in x for x in logs))

ok = True
for name, passed, detail in results:
    print(("PASS" if passed else "FAIL"), name, ("| " + detail) if detail else "")
    ok = ok and passed
print("RESULT:", "ALL_PASS" if ok else "HAS_FAIL")
raise SystemExit(0 if ok else 1)
