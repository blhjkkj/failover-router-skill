# -*- coding: utf-8 -*-
"""probe_tier_health.py —— 给中继梯队里的模型做一次集体体检。

用法：python probe_tier_health.py [并发数]
输出：每个模型 -> 状态 / 耗时 / 正文前 40 字 / 故障类别
只探 Tier 0/1/2（Tier 3/4 是压舱与本地兜底，单独验）。
"""
import json
import os
import sys
import time
import threading
import urllib.request
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
SP = os.path.expanduser("~/.workbuddy/binaries/python/envs/default/Lib/site-packages")
if os.path.isdir(SP) and SP not in sys.path:
    sys.path.append(SP)

MODELS_FILE = os.path.expanduser("~/.workbuddy/models.json")
TIMEOUT = 12

# 体检名单：Tier0 + Tier1 + Tier2 头部
TARGETS = [
    "kimi-k2.8-preview", "step-5-preview", "sensenova-6.8-flash-lite",
    "hy4-preview", "minimax-m2.7", "glm-5.3-flashx",
    "DeepSeek-V4.1-Flash", "MiMo-V2.6-Flash", "GLM-5.3-Flash",
    "Qwen3.8-Flash-Next", "MiniCPM5-2B", "Qwen3.8-27B",
    "nvidia/nemotron-3-ultra-550b-a55b", "glm-4.7-flash", "glm-4.5-flash",
    "poolside/laguna-xs-2.1",
    "agnes-3.0-flash", "agnes-2.5-flash",
]

_lock = threading.Lock()
_rows = []


def load_models():
    d = json.load(open(MODELS_FILE, encoding="utf-8"))
    ms = d.get("models", d) if isinstance(d, dict) else d
    out = {}
    for m in (ms if isinstance(ms, list) else ms.values()):
        if isinstance(m, dict) and m.get("id"):
            out[m["id"]] = m
    return out


def probe(mid, m):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    pay = {"model": mid, "messages": [{"role": "user", "content": "回复两个字：好"}],
           "max_tokens": 400, "stream": False}
    url = m.get("url") or ""
    t0 = time.time()
    row = {"id": mid, "status": "-", "sec": 0, "kind": "-", "text": ""}
    try:
        req = urllib.request.Request(
            url, data=json.dumps(pay).encode(),
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer " + (m.get("apiKey") or "")},
            method="POST")
        r = opener.open(req, timeout=TIMEOUT)
        body = r.read(6000).decode("utf-8", "replace")
        row["status"] = r.status
        row["sec"] = round(time.time() - t0, 2)
        try:
            obj = json.loads(body)
            ch = (obj.get("choices") or [{}])[0]
            msg = ch.get("message") or {}
            txt = (msg.get("content") or msg.get("reasoning") or "").strip()
            row["text"] = txt[:40]
            row["kind"] = "OK" if txt else "空正文"
        except Exception:
            row["kind"] = "非JSON"
            row["text"] = body[:40]
    except urllib.error.HTTPError as e:
        b = ""
        try:
            b = e.read(400).decode("utf-8", "replace")
        except Exception:
            pass
        row["status"] = e.code
        row["sec"] = round(time.time() - t0, 2)
        bl = b.lower()
        if "quota" in bl or "insufficient" in bl or "401008" in b:
            row["kind"] = "quota欠费"
        elif e.code == 429:
            row["kind"] = "rate限流"
        elif e.code in (401, 403):
            row["kind"] = "auth"
        else:
            row["kind"] = "http%d" % e.code
        row["text"] = b.replace("\n", " ")[:60]
    except Exception as e:
        row["kind"] = "net/异常"
        row["sec"] = round(time.time() - t0, 2)
        row["text"] = str(e)[:60]

    with _lock:
        _rows.append(row)


def main():
    models = load_models()
    todo = [(mid, models[mid]) for mid in TARGETS if mid in models]
    miss = [mid for mid in TARGETS if mid not in models]
    if miss:
        print("⚠️ models.json 里查无此 id：%s" % ", ".join(miss))

    ts = []
    for mid, m in todo:
        t = threading.Thread(target=probe, args=(mid, m), daemon=True)
        t.start()
        ts.append(t)
    for t in ts:
        t.join(TIMEOUT + 8)

    order = {mid: i for i, mid in enumerate(TARGETS)}
    _rows.sort(key=lambda r: order.get(r["id"], 999))

    print("\n%-42s %-6s %-7s %-12s %s" % ("模型", "HTTP", "耗时s", "判定", "摘要"))
    print("-" * 108)
    ok = []
    for r in _rows:
        print("%-42s %-6s %-7s %-12s %s"
              % (r["id"][:42], r["status"], r["sec"], r["kind"], r["text"][:38]))
        if r["kind"] == "OK":
            ok.append((r["id"], r["sec"]))
    print("-" * 108)
    if ok:
        ok.sort(key=lambda x: x[1])
        print("\n✅ 可用（按耗时升序）：")
        for i, s in ok:
            print("   %-42s %.2fs" % (i, s))
        print("\n建议 Tier0 顺序：%s" % " > ".join(i for i, _ in ok[:6]))
    else:
        print("\n❌ 全灭：所有体检模型均不可用")


if __name__ == "__main__":
    main()
