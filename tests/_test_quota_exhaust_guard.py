# -*- coding: utf-8 -*-
"""回归：_pool_exhausted_by_quota 熔断判据（2026-12-19 重开轮空转根治）。
不启动服务，仅 importlib 加载模块后注入模拟 _health 验证判据 + 语法。
"""
import importlib.util
import os
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location("fr", os.path.join(ROOT, "failover_router.py"))
fr = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fr)

now = time.time()
EOD = now + 3600  # 当日末锁定模拟

def H(kind, until):
    return {"until": until, "fails": 1, "kind": kind}

results = []

# 场景1：真·额度耗尽型全灭——12 个冷却全是当日末锁(3600s)，无任何短冷却 → True（应熔断）
fr._health = {
    "m%d" % i: H("quota" if i % 2 == 0 else "dead", now + 3600) for i in range(12)
}
fr._VENDOR_COOLDOWN = {}
fr._VENDOR_AUTH_COOLDOWN = {}
qd, diag = fr._pool_exhausted_by_quota()
results.append(("场景1 真额度耗尽全锁当日末->熔断", qd is True, diag))

# 场景2：视觉静默型——12 个冷却，多为 net/empty/stream_idle → False（保留3轮重开）
fr._health = {
    "m%d" % i: H("net" if i % 3 == 0 else ("empty" if i % 3 == 1 else "stream_idle"), now + 25)
    for i in range(12)
}
qd, diag = fr._pool_exhausted_by_quota()
results.append(("场景2 视觉静默型->不熔断", qd is False, diag))

# 场景3：冷却数不足 8 —— 不熔断
fr._health = {"m%d" % i: H("quota", EOD) for i in range(5)}
qd, diag = fr._pool_exhausted_by_quota()
results.append(("场景3 冷却<8->不熔断", qd is False, diag))

# 场景4：全健康（无冷却）—— 不熔断
fr._health = {"m%d" % i: H("quota", 0) for i in range(20)}
qd, diag = fr._pool_exhausted_by_quota()
results.append(("场景4 全健康->不熔断", qd is False, diag))

# 场景5：混合但 quota 占比 78%（<80%）—— 不熔断（阈值边界）
fr._health = {"q%d" % i: H("quota", EOD) for i in range(7)}
fr._health.update({"n%d" % i: H("net", now + 20) for i in range(2)})
qd, diag = fr._pool_exhausted_by_quota()
results.append(("场景5 quota78%<80%->不熔断", qd is False, diag))

# 场景6（2026-12-22 15:15 事故复现）：84% quota/dead 锁当日末，但 sensenova
#   只是 empty 74s（5 分钟内必回）+ 厂商熔断 1400s → 旧判据误判「额度型」跳过
#   等待、任务卡死；新判据应判「短暂全灭」走等待激活 → False。
fr._health = {"q%d" % i: H("quota", now + 31458) for i in range(9)}
fr._health.update({"d%d" % i: H("dead", now + 31458) for i in range(7)})
fr._health["sensenova"] = H("empty", now + 74)
fr._VENDOR_COOLDOWN = {"api.siliconflow.cn": now + 1492,
                       "tokenhub.tencentmaas.com": now + 1419}
fr._VENDOR_AUTH_COOLDOWN = {}
qd, diag = fr._pool_exhausted_by_quota()
results.append(("场景6 15:15事故(短冷却可恢复)->不熔断走等待", qd is False, diag))

# 场景7：厂商熔断是唯一短恢复来源（单模型全锁当日末，但厂商 60s 后回）→ False
fr._health = {"q%d" % i: H("quota", now + 31458) for i in range(12)}
fr._VENDOR_COOLDOWN = {"apihub.agnes-ai.cn": now + 60}
fr._VENDOR_AUTH_COOLDOWN = {}
qd, diag = fr._pool_exhausted_by_quota()
results.append(("场景7 厂商60s可回->不熔断走等待", qd is False, diag))

ok = True
for name, passed, diag in results:
    print(("PASS" if passed else "FAIL"), name, "|", diag)
    ok = ok and passed
print("RESULT:", "ALL_PASS" if ok else "HAS_FAIL")
raise SystemExit(0 if ok else 1)
