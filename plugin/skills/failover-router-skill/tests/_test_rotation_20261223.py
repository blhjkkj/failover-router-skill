# -*- coding: utf-8 -*-
"""回归：2026-12-23 额度轮换降权（_promo_quota_factor）

背景：12-23 17:00-17:19 七连全灭。排序只按 health_weight（成功率），
不看「今天还剩多少额度」→ T0 主力 sensenova-6.8-flash-lite 永远第一、
一路吃到底，150 次/日额度 17:00 前打光 → 摘除后无人接棒 → 全灭入队。

修复：candidates() 排序键乘入 _promo_quota_factor（已用比例阶梯降权）。
预期：快用完的自动让位，额度充足的接棒，全天均匀消耗。

跑法：python 过程/_test_rotation_20261223.py
"""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import failover_router as R  # noqa: E402

PASS, FAIL = [], []
MID = "sensenova-6.8-flash-lite"      # 已登记 OFFICIAL_FREE_QUOTA=150
LIMIT = R._daily_quota_limit(MID)
TODAY = dt.date.today().isoformat()


def case(name, fn, expect):
    try:
        got = fn()
    except Exception as e:                                    # noqa: BLE001
        FAIL.append((name, "异常 %r" % (e,), expect))
        return
    ok = (abs(got - expect) < 1e-9) if isinstance(expect, float) else (got == expect)
    if ok:
        PASS.append(name)
    else:
        FAIL.append((name, got, expect))


def set_used(n, day=None):
    """直接写 _PROMO_DAILY 计数，模拟今日已用 n 次。"""
    with R._PROMO_DAILY_LOCK:
        R._PROMO_DAILY[("official_free", MID)] = {
            "date": day or TODAY, "count": n, "logged": False}


def clear():
    with R._PROMO_DAILY_LOCK:
        R._PROMO_DAILY.pop(("official_free", MID), None)


# ── 1. 未登记额度的模型不参与轮换降权（交给厂商软护栏） ──────────────
case("未登记额度模型 -> 1.0",
     lambda: R._promo_quota_factor("glm-4.7-flash"), 1.0)

# ── 2. 已登记但今日无调用记录 -> 1.0（新的一天从满额开始） ──────────
clear()
case("今日无记录 -> 1.0", lambda: R._promo_quota_factor(MID), 1.0)

# ── 3~6. 阶梯降权（阈值 50% / 70% / 90%） ────────────────────────
set_used(int(LIMIT * 0.30))
case("用 30%% -> 1.00", lambda: R._promo_quota_factor(MID), 1.00)

set_used(int(LIMIT * 0.50))
case("用 50%% -> 0.85", lambda: R._promo_quota_factor(MID), 0.85)

set_used(int(LIMIT * 0.70))
case("用 70%% -> 0.50", lambda: R._promo_quota_factor(MID), 0.50)

set_used(int(LIMIT * 0.90))
case("用 90%% -> 0.20", lambda: R._promo_quota_factor(MID), 0.20)

set_used(LIMIT - 1)
case("用满-1 -> 0.20（未摘除仍保底可试）",
     lambda: R._promo_quota_factor(MID), 0.20)

# ── 7. 跨日复位：昨天的记录不算今天的额度 ────────────────────────
set_used(LIMIT, day=(dt.date.today() - dt.timedelta(days=1)).isoformat())
case("昨日记录 -> 1.0（跨日复位）", lambda: R._promo_quota_factor(MID), 1.0)

# ── 8. 端到端：额度将尽的好模型必须让位给额度充足的 ──────────────
clear()
set_used(int(LIMIT * 0.95))        # sensenova lite 快用完
pool = [m["id"] for m in R.candidates(2048, False, skip_weak=False)]
try:
    i_sn = pool.index(MID)
    i_lc = pool.index("LongCat-2.6-Flash-Preview")
    ok = i_lc < i_sn
    (PASS if ok else FAIL.append(("额度将尽须让位", "LongCat@%d 未超过 sensenova@%d" % (i_lc, i_sn), "LongCat 更前")))
except ValueError as e:
    FAIL.append(("额度将尽须让位", "候选池缺条目 %s" % (e,), "两者都在池"))

# ── 9. 满额时不应压制（避免新的一天把主力压到后面） ───────────────
clear()
pool2 = [m["id"] for m in R.candidates(2048, False, skip_weak=False)]
case("满额时 sensenova 仍在前 5",
     lambda: pool2.index(MID) < 5, True)

clear()

print("=" * 60)
print("PASS %d / FAIL %d" % (len(PASS), len(FAIL)))
for f in FAIL:
    print("  ❌", f)
print("=" * 60)
sys.exit(0 if not FAIL else 1)
