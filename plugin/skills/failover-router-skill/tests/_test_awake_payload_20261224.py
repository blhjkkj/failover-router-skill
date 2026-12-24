# -*- coding: utf-8 -*-
"""回归：2026-12-24「12 模型连坐 dead + quota 整厂连坐」事故三处修复。

事故链（09:05:51~09:06:32）：
  1. 全灭等待激活的重发路径沿用 cur_payload["model"]（= 上一个失败模型名），
     发给另一个厂商 → 上游 404 model_not_found → classify 归 dead → 锁当日末；
     一次网络抖动连带 12 个健康模型（agnes/TokenHub/sensenova/AMD）判死。
  2. 厂商聚合把「单模型额度用尽」当账户级欠费 → ark/TokenHub 全厂 1800s，
     白砍 40+ 条健康候选。
  3. TokenHub 401008「free trial quota exhausted」429/400 漏判 → 落 rate/badreq
     反复空撞死额度。

跑法：python 过程/_test_awake_payload_20261224.py   （退出码 0 = 全通过）
"""
import io
import os
import sys
import time
import re
import json

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import failover_router as R                                        # noqa: E402

# 🔴 2026-12-24 09:46 铁律：回归测试**绝不能写生产 health 文件**。
#   本脚本会调 mark_fail → 内部 _note_vendor_failure 触发熔断时 _save_health() 写盘，
#   而测试进程的 _health 只有测试造的几个条目 → 一次运行就把生产冷却记录全抹平
#   （09:46 实锤：12 条真实冷却 + 全量 metrics 被清空）。
#   治法：import 后立刻把落盘路径改到临时文件，测试数据与生产状态物理隔离。
import tempfile                                                    # noqa: E402
R.HEALTH_FILE = os.path.join(tempfile.gettempdir(), "_test_health_%d.json" % os.getpid())
for _suffix in (".tmp", ".bak"):
    try:
        os.path.exists(R.HEALTH_FILE + _suffix) and os.remove(R.HEALTH_FILE + _suffix)
    except Exception:
        pass
if os.path.exists(R.HEALTH_FILE):
    os.remove(R.HEALTH_FILE)

PASS, FAIL = [], []


def case(name, got, expect):
    ok = (got == expect)
    if ok:
        PASS.append(name)
    else:
        FAIL.append((name, got, expect))


def case_true(name, cond, detail=""):
    if cond:
        PASS.append(name)
    else:
        FAIL.append((name, detail, "True"))


# ── 1. 根因：重发路径必须还原上游模型名 ───────────────────────────────
src = io.open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "failover_router.py"), encoding="utf-8").read()
m = re.search(r"_awake_payload = dict\(cur_payload\)(.*?)_awake_status, _awake_body, _awake_err = do_request",
              src, re.S)
case_true("1.1 重发前按 _awake_pick 还原 model 字段",
          bool(m) and '_awake_payload["model"] = _awake_pick.get("upstreamId") or _awake_mid' in m.group(1),
          "缺失 → 会把上一个模型名发给下一家厂商 → 404 → 误判 dead")

# ── 2. dead 误杀护栏：近 600s 有成功记录 → 降级 server 短冷却 ─────────
MID = "_test_guard_model"
R._MODEL_METRICS[MID] = {"ok": 1, "fail": 0, "last_ok": time.time() - 60, "last_fail": 0,
                         "ttft": None, "ttft_n": 0, "dur": None, "dur_n": 0}
R._health.pop(MID, None)
R.mark_fail(MID, "dead")
_h = R._health.get(MID) or {}
case("2.1 近 60s 成功过 → kind 降级 server", _h.get("kind"), "server")
case_true("2.2 冷却不锁当日末（< 当日剩余秒数）",
          (_h.get("until", 0) - time.time()) < 3600,
          "冷却 %ds" % int((_h.get("until", 0) - time.time())))

MID2 = "_test_guard_stale"
R._MODEL_METRICS[MID2] = {"ok": 1, "fail": 0, "last_ok": time.time() - 7200, "last_fail": 0,
                          "ttft": None, "ttft_n": 0, "dur": None, "dur_n": 0}
R._health.pop(MID2, None)
R.mark_fail(MID2, "dead")
_h2 = R._health.get(MID2) or {}
case("2.3 2h 前成功过（超窗口）→ 仍判 dead", _h2.get("kind"), "dead")
case_true("2.4 真 dead 仍锁到当日末",
          (_h2.get("until", 0) - time.time()) > 3600,
          "冷却 %ds" % int((_h2.get("until", 0) - time.time())))

MID3 = "_test_guard_never"
R._MODEL_METRICS.pop(MID3, None)
R._health.pop(MID3, None)
R.mark_fail(MID3, "dead")
case("2.5 从未成功过的模型 → 照常判 dead", (R._health.get(MID3) or {}).get("kind"), "dead")

# ── 3. quota 细分：账户级 vs 模型级 ──────────────────────────────────
case("3.1 魔搭 insufficient balance → quota_account",
     R.classify(429, '{"error":{"message":"insufficient balance"}}'), "quota_account")
case("3.2 硅基 30001 balance insufficient → quota_account",
     R.classify(402, '{"code":30001,"message":"Sorry, your account balance is insufficient"}'), "quota_account")
case("3.3 ark SetLimitExceeded → quota_model",
     R.classify(429, '{"error":{"code":"SetLimitExceeded","message":"Your account [2123919025] '
                     'has reached the set usage limit for the [deepseek-v4-1-flash]"}}'), "quota_model")
case("3.4 TokenHub 401008 free trial（429）→ quota_model",
     R.classify(429, '{"error":{"type":"permission_error","code":"401008",'
                     '"message":"The free trial quota for the service has been exhausted"}}'), "quota_model")
case("3.5 TokenHub 401008（400）→ quota_model",
     R.classify(400, '{"error":{"type":"permission_error","code":"401008",'
                     '"message":"The free trial quota for the service has been exhausted"}}'), "quota_model")
case("3.6 400 上下文超限仍归 context（不被额度判定抢走）",
     R.classify(400, '{"error":{"message":"max context length exceeded, token limit 8192"}}'), "context")

# 冷却：三种 quota 都锁当日末
for k in ("quota", "quota_account", "quota_model"):
    cd = R.cooldown_seconds(k, 1)
    case_true("3.7 %s 冷却锁到当日末（>3600s）" % k, cd >= 3600, "冷却 %ds" % cd)

# 厂商聚合：只认账户级（静态断言 + 行为断言）
_wl = re.search(r'if kind not in \(([^)]*)\):\s*\n\s*return', src.split("def _note_vendor_failure")[1][:800])
case_true("3.8 厂商聚合白名单含 quota_account", bool(_wl) and "quota_account" in _wl.group(1), str(_wl.group(1) if _wl else "未找到白名单"))
case_true("3.9 quota_model 不在厂商聚合白名单（模型级不连累整厂）",
          bool(_wl) and "quota_model" not in _wl.group(1), str(_wl.group(1) if _wl else "未找到白名单"))

# 行为断言：quota_model 触发时不产生厂商冷却
_models_cache = R.load_models()
_real = None
_iter = _models_cache.values() if isinstance(_models_cache, dict) else _models_cache
for _m in _iter:
    if isinstance(_m, dict) and _m.get("id") and _m.get("url"):
        _real = _m
        break
if _real:
    _host = R._model_host(_real["id"], _models_cache)
    R._VENDOR_COOLDOWN.pop(_host, None)
    R._VENDOR_FAILURES.pop(_host, None)
    R._note_vendor_failure(_real["id"], "quota_model", _models_cache)
    case_true("3.10 quota_model 不触发厂商级冷却", _host not in R._VENDOR_COOLDOWN, "host=%s" % _host)
    R._VENDOR_COOLDOWN.pop(_host, None)
    R._VENDOR_FAILURES.pop(_host, None)
    R._note_vendor_failure(_real["id"], "quota_account", _models_cache)
    case_true("3.11 quota_account 触发厂商级冷却", _host in R._VENDOR_COOLDOWN, "host=%s" % _host)
    R._VENDOR_COOLDOWN.pop(_host, None)
    R._VENDOR_FAILURES.pop(_host, None)

# ── 4. 池子仍能正常计算（结构未被破坏） ──────────────────────────────
pool = list(R.candidates(54967, True, skip_weak=True))
case_true("4.1 55k 上下文候选池非空（%d 条）" % len(pool), len(pool) > 0)
case_true("4.2 池内模型都有 id/url/apiKey",
          all(p.get("id") and p.get("url") and p.get("apiKey") for p in pool))

# ── 5. 限免额度计数持久化（重启不归零，防重复消耗/误计费） ───────────
case_true("4.3 离线 import 默认禁止写生产额度文件（防诊断脚本抹平计数）",
          R._PROMO_DAILY_PERSIST is False)
R._PROMO_DAILY_FILE = os.path.join(tempfile.gettempdir(), "_test_promo_%d.json" % os.getpid())
R._PROMO_DAILY_PERSIST = True      # 测试已隔离到临时文件，开放写盘
for _p in (R._PROMO_DAILY_FILE, R._PROMO_DAILY_FILE + ".tmp"):
    try:
        os.path.exists(_p) and os.remove(_p)
    except Exception:
        pass
LM = "LongCat-2.6-Flash-Preview"
R._PROMO_DAILY.clear()
for _ in range(3):
    R._promo_daily_incr(LM)
case_true("5.1 计数 3 次后落盘文件存在", os.path.exists(R._PROMO_DAILY_FILE))
_saved = json.load(io.open(R._PROMO_DAILY_FILE, encoding="utf-8")) if os.path.exists(R._PROMO_DAILY_FILE) else {}
case_true("5.2 落盘内容含当日计数=3",
          any(v.get("count") == 3 for v in (_saved.get("counts") or {}).values()), str(_saved)[:120])
# 模拟重启：清内存 → load → 计数应恢复
R._PROMO_DAILY.clear()
R._promo_daily_load()
case("5.3 重启后计数从磁盘恢复为 3",
     (R._PROMO_DAILY.get(("official_free", LM)) or {}).get("count"), 3)
# 跨天文件不加载（防昨天计数把今天锁死）
io.open(R._PROMO_DAILY_FILE, "w", encoding="utf-8").write(
    json.dumps({"date": "2000-01-01", "counts": {"official_free|" + LM: {"date": "2000-01-01", "count": 999}}}))
R._PROMO_DAILY.clear()
R._promo_daily_load()
case_true("5.4 昨天/更早的计数文件不加载（不锁死今天）", len(R._PROMO_DAILY) == 0, str(R._PROMO_DAILY))
# 🔴 2026-12-24 10:15 作用域坑回归：main() 必须 global 声明 _PROMO_DAILY_PERSIST，
#   否则赋值只是局部变量，服务实例运行期计数永不落盘。
import ast as _ast
_src = io.open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "failover_router.py"), encoding="utf-8").read()
_main = next((n for n in _ast.parse(_src).body
              if isinstance(n, _ast.FunctionDef) and n.name == "main"), None)
case_true("5.4b main() 用 global 声明 _PROMO_DAILY_PERSIST（防运行期计数不落盘）",
          bool(_main) and any(isinstance(n, _ast.Global) and "_PROMO_DAILY_PERSIST" in n.names
                              for n in _ast.walk(_main)))
# 魔搭 4 条每日魔粒额度闸门（250 魔粒/日 ≈125 次，每条 25 次留缓冲）
for _mm in ("deepseek-ai/DeepSeek-V4.1-Flash-1017", "Qwen/Qwen3.8-27B",
            "Qwen/Qwen3.8-Flash-Next", "XingChen-AGI/Xing4.1-Preview"):
    case("5.5 %s 额度闸门=25" % _mm, R._daily_quota_limit(_mm), 25)
    case("5.6 %s 计费类别=official_free" % _mm, R._model_billing_class(_mm), "official_free")
# 🔴 2026-12-24 10:25 硅基流动防扣费硬闸门回归：白名单只能是官方实时价双零且实测工具 200 的 4 条
_SF_FREE_VERIFIED = {
    "Qwen/Qwen3-8B", "Qwen/Qwen2.5-7B-Instruct",
    "THUDM/GLM-4-9B-0414", "Qwen/Qwen3.5-4B",
}
case_true("5.7 硅基白名单严格等于官方双零免费集", R.SILICONFLOW_FREE_WHITELIST == _SF_FREE_VERIFIED,
          str(R.SILICONFLOW_FREE_WHITELIST))
case_true("5.8 付费陷阱 Pro/Qwen2.5-7B 被硬闸门拦截",
          R._paid_host_blocked("Pro/Qwen/Qwen2.5-7B-Instruct", "api.siliconflow.cn") is True)
case_true("5.9 付费陷阱 GLM-5.3-Flash 被硬闸门拦截",
          R._paid_host_blocked("zai-org/GLM-5.3-Flash", "api.siliconflow.cn") is True)
case_true("5.10 推理模型 Qwen3.5-4B 已三处登记（集合+mt下限）",
          "Qwen/Qwen3.5-4B" in R.REASONING_MODELS and "Qwen/Qwen3.5-4B" in R.MAX_TOKENS_FLOOR)
R._PROMO_DAILY_PERSIST = False
for _p in (R._PROMO_DAILY_FILE, R._PROMO_DAILY_FILE + ".tmp"):
    try:
        os.path.exists(_p) and os.remove(_p)
    except Exception:
        pass

# ── 汇总 ─────────────────────────────────────────────────────────────
print("=" * 68)
for n in PASS:
    print("  ✅", n)
for n, g, e in FAIL:
    print("  ❌", n, "| got=", g, "| expect=", e)
print("=" * 68)
print("PASS %d / %d" % (len(PASS), len(PASS) + len(FAIL)))
if FAIL:
    print("RESULT: FAIL")
    sys.exit(1)
print("RESULT: ALL_PASS")
