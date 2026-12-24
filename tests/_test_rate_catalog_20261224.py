# -*- coding: utf-8 -*-
"""回归：2026-12-24 通道一（限流型厂商差异化）+ 通道二（动态目录漂移）。

覆盖：
  1. 429 限流分类不误判 quota；Retry-After / reset 精确冷却解析
  2. 限流厂商档案聚合（agnes/amd/nvidia 阈值与冷却分级）
  3. 厂商限流半开探路（冷却到期每 host 只放 1 个；成功复位 / 失败续冷）
  4. 404/410 目录墓碑跨天不复活；近 600s 成功过的 dead 误杀护栏不写墓碑
  5. /v1/models 漂移报告 + 墓碑回归自动销碑；绝不自动增删 models.json

跑法：python 过程/_test_rate_catalog_20261224.py   （退出码 0 = 全通过）
"""
import io
import os
import sys
import time
import json
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import failover_router as R  # noqa: E402

# 物理隔离一切生产落盘文件
_TMP = tempfile.gettempdir()
_PID = os.getpid()
R.HEALTH_FILE = os.path.join(_TMP, "_test_rc_health_%d.json" % _PID)
R.DEAD_CATALOG_FILE = os.path.join(_TMP, "_test_rc_deadcat_%d.json" % _PID)
R.CATALOG_FILE = os.path.join(_TMP, "_test_rc_drift_%d.json" % _PID)
for _p in (R.HEALTH_FILE, R.DEAD_CATALOG_FILE, R.CATALOG_FILE):
    for _s in ("", ".tmp", ".bak"):
        try:
            if os.path.exists(_p + _s):
                os.remove(_p + _s)
        except Exception:
            pass
R._health.clear()
R._MODEL_METRICS.clear()
R._dead_catalog.clear()
R._VENDOR_FAILURES.clear()
R._VENDOR_COOLDOWN.clear()
R._VENDOR_AUTH_COOLDOWN.clear()
R._VENDOR_HALFOPEN.clear()
R._LAST_CATALOG_REPORT.clear()
R._PROMO_DAILY_PERSIST = True

PASS, FAIL = [], []


def case(name, got, expect):
    if got == expect:
        PASS.append(name)
    else:
        FAIL.append((name, got, expect))


def case_true(name, cond, detail=""):
    if cond:
        PASS.append(name)
    else:
        FAIL.append((name, detail, "True"))


def _reset_state():
    R._health.clear()
    R._MODEL_METRICS.clear()
    R._dead_catalog.clear()
    R._VENDOR_FAILURES.clear()
    R._VENDOR_COOLDOWN.clear()
    R._VENDOR_AUTH_COOLDOWN.clear()
    R._VENDOR_HALFOPEN.clear()
    R._RATE_RESET_UNTIL["_last"] = None
    R._RATE6004_UNTIL.clear()


# ── 1. 429 分类：纯限流不误判额度/欠费 ──────────────────────────────
case("1.1 纯限流 429 → rate",
     R.classify(429, '{"error":{"message":"Rate limit reached for requests per minute"}}'), "rate")
case("1.2 厂商并发限流 429 → rate",
     R.classify(429, '{"error":"tpm quota exceeded, please slow down"}'), "rate")
case("1.3 OnClick 日额度 429 → quota_model（非账户欠费）",
     R.classify(429, '{"message":"Daily usage limit exceeded: maximum $1 per period"}'), "quota_model")
case("1.4 账户魔粒不足 429 → quota_account",
     R.classify(429, '{"message":"insufficient balance"}'), "quota_account")
case("1.5 6004 限频 → rate_6004",
     R.classify(429, '{"code":6004,"msg":"usage exceeds frequency limit, reset at 2026-12-24 12:00:00"}'),
     "rate_6004")

# ── 2. Retry-After / reset 精确冷却解析 ────────────────────────────
now = time.time()
case_true("2.1 header Retry-After 秒数",
          abs((R._parse_rate_reset("", {"Retry-After": "12"}, now=now) or 0) - (now + 12)) < 0.5)
case_true("2.2 body retry_after 字段",
          abs((R._parse_rate_reset('{"retry_after":9}', now=now) or 0) - (now + 9)) < 0.5)
case_true("2.3 body retry_after_ms 毫秒",
          abs((R._parse_rate_reset('{"retry_after_ms":7500}', now=now) or 0) - (now + 7.5)) < 0.5)
_reset_txt = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now + 600))
case_true("2.4 文本 reset at 时刻",
          abs((R._parse_rate_reset("rate limit, reset at " + _reset_txt, now=now) or 0)
              - (now + 600)) < 2)
case("2.5 超长/非法 Retry-After 忽略", R._parse_rate_reset("", {"Retry-After": "99999"}, now=now), None)

# 精确冷却贯通 classify → mark_fail
_reset_state()
R.classify(429, '{"error":{"message":"too many requests","retry_after":15}}')
R.mark_fail("agnes-test-1", "rate")
_left = R._health["agnes-test-1"]["until"] - time.time()
case_true("2.6 classify→mark_fail 精确冷却 15s（%0.1fs）" % _left, 12 <= _left <= 17)
case("2.7 精确冷却消费后不残留", R._RATE_RESET_UNTIL["_last"], None)

# ── 3. 限流厂商档案聚合 ────────────────────────────────────────────
case("3.1 agnes 档案 threshold=3", R._rate_profile("apihub.agnes-ai.cn")["threshold"], 3)
case("3.2 AMD 档案 cooldown=45", R._rate_profile("developer.amd.com.cn")["cooldown"], 45)
case("3.3 NVIDIA 档案 threshold=2", R._rate_profile("integrate.api.nvidia.com")["threshold"], 2)
case_true("3.4 三大限流厂商均已登记", all(
    h in R.VENDOR_RATE_PROFILES for h in
    ("apihub.agnes-ai.cn", "developer.amd.com.cn", "integrate.api.nvidia.com")))

_reset_state()
_models = {
    "agnes-a": {"id": "agnes-a", "apiKey": "k", "url": "https://apihub.agnes-ai.cn/v1/chat/completions"},
    "agnes-b": {"id": "agnes-b", "apiKey": "k", "url": "https://apihub.agnes-ai.cn/v1/chat/completions"},
    "agnes-c": {"id": "agnes-c", "apiKey": "k", "url": "https://apihub.agnes-ai.cn/v1/chat/completions"},
}
_orig_load_models, _orig_load_tiers = R.load_models, R.load_tiers
R.load_models = lambda: _models
R.load_tiers = lambda: [["agnes-a", "agnes-b", "agnes-c"]]
for mid in ("agnes-a", "agnes-b"):
    R.mark_fail(mid, "rate")
case_true("3.5 2 次 rate 不触发 agnes 厂商熔断（阈值3）",
          not R._vendor_breaker_on("apihub.agnes-ai.cn"))
R.mark_fail("agnes-c", "rate")
case_true("3.6 3 次 rate 触发 agnes 厂商限流熔断 45s",
          R._vendor_breaker_on("apihub.agnes-ai.cn")
          and 40 <= R._VENDOR_COOLDOWN["apihub.agnes-ai.cn"] - time.time() <= 47)
case_true("3.7 熔断同时建立半开窗口",
          "apihub.agnes-ai.cn" in R._VENDOR_HALFOPEN)

# ── 4. 半开探路：每厂商只放 1 个 / 成功复位 / 失败续冷 ─────────────
R._VENDOR_COOLDOWN["apihub.agnes-ai.cn"] = time.time() - 1  # 模拟冷却已到期
for _m in ("agnes-a", "agnes-b", "agnes-c"):
    R._health[_m]["until"] = 0  # 单模型 30s 冷却同步到期
_ho = R._VENDOR_HALFOPEN["apihub.agnes-ai.cn"]
_ho["until"] = time.time() + 60
_ho["probe"] = None
R._MODEL_METRICS["agnes-a"] = {"ok": 10, "fail": 0, "last_ok": time.time(), "last_fail": 0,
                               "ttft": None, "ttft_n": 0, "dur": None, "dur_n": 0}
_cands = list(R.candidates(0, False))
_agnes = [m["id"] for m in _cands if m["id"].startswith("agnes-")]
case("4.1 半开期同厂商只放行 1 个探路模型", len(_agnes), 1)
case("4.2 半开记录探路模型 id", _ho["probe"], _agnes[0])

_probe_mid = _ho["probe"]
R.mark_ok(_probe_mid)
case_true("4.3 探路成功 → 厂商熔断/半开全复位",
          "apihub.agnes-ai.cn" not in R._VENDOR_HALFOPEN
          and not R._vendor_breaker_on("apihub.agnes-ai.cn"))

# 半开失败续冷
R._VENDOR_COOLDOWN["apihub.agnes-ai.cn"] = time.time() - 1
R._VENDOR_HALFOPEN["apihub.agnes-ai.cn"] = {"until": time.time() + 60, "probe": "agnes-a"}
R._note_vendor_failure("agnes-a", "rate", _models)
case_true("4.4 半开探路失败 → 续冷 90s（不空等阈值）",
          R._vendor_breaker_on("apihub.agnes-ai.cn")
          and 85 <= R._VENDOR_COOLDOWN["apihub.agnes-ai.cn"] - time.time() <= 92)

R.load_models, R.load_tiers = _orig_load_models, _orig_load_tiers

# ── 5. 目录墓碑：404/410 跨天不复活 + dead 误杀护栏 ───────────────
_reset_state()
R.mark_fail("nvidia/eol-model", "dead")
case_true("5.1 404/410 写入持久墓碑", "nvidia/eol-model" in R._dead_catalog)
case("5.2 墓碑模型 health_ok=False（跨天不复活）", R.health_ok("nvidia/eol-model"), False)
case_true("5.3 墓碑落盘文件存在", os.path.isfile(R.DEAD_CATALOG_FILE))

# 近 600s 成功过的模型 404 → 降级 server，不写墓碑
_reset_state()
R.mark_ok("agnes-recent-ok")
R.mark_fail("agnes-recent-ok", "dead")
case("5.4 dead 误杀护栏降级为 server", R._health["agnes-recent-ok"]["kind"], "server")
case("5.5 护栏生效不写墓碑", "agnes-recent-ok" in R._dead_catalog, False)
case_true("5.6 护栏后只是普通短冷却（非墓碑当日末锁）",
          0 < R._health["agnes-recent-ok"]["until"] - time.time() <= 300)

# 实测成功销碑
_reset_state()
R.mark_fail("amd/delisted", "dead")
case_true("5.7 前置：已写墓碑", not R.health_ok("amd/delisted"))
R.mark_ok("amd/delisted")
case("5.8 实测 200 自动销碑", "amd/delisted" in R._dead_catalog, False)

# ── 6. 目录漂移报告 + 墓碑回归复活 + 绝不改 models.json ───────────
_reset_state()
_cat_models = {
    "apihub/gone-model": {"id": "apihub/gone-model", "apiKey": "k",
                          "url": "https://apihub.agnes-ai.cn/v1/chat/completions"},
    "apihub/old-still": {"id": "apihub/old-still", "apiKey": "k",
                         "url": "https://apihub.agnes-ai.cn/v1/chat/completions"},
}
R.load_models = lambda: _cat_models
R.mark_fail("apihub/gone-model", "dead")
# 开源检出可能尚无 ~/.workbuddy/models.json：不存在时以 None 快照，照样证明零写盘
def _models_snapshot():
    _p = os.path.expanduser(os.path.join("~", ".workbuddy", "models.json"))
    return io.open(_p, encoding="utf-8").read() if os.path.isfile(_p) else None
_snap_before = _models_snapshot()

class _FakeResp:
    def __init__(self, data):
        self._data = data
    def read(self):
        return json.dumps(self._data).encode("utf-8")
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False

_orig_opener = R.NO_PROXY_OPENER
_orig_needs_cffi = R._host_needs_cffi
_orig_cffi = R.HAS_CFFI
_probe_urls = []

class _FakeOpener:
    def open(self, req, timeout=5):
        _probe_urls.append(req.full_url)
        return _FakeResp({"data": [{"id": "apihub/gone-model"}, {"id": "apihub/brand-new"}]})

R.NO_PROXY_OPENER = _FakeOpener()
R._host_needs_cffi = lambda h: False
R.HAS_CFFI = False
try:
    _rep = R.catalog_probe(models=_cat_models, persist=True)
finally:
    R.NO_PROXY_OPENER = _orig_opener
    R._host_needs_cffi = _orig_needs_cffi
    R.HAS_CFFI = _orig_cffi
    R.load_models = _orig_load_models

_agnes_rep = _rep["hosts"]["apihub.agnes-ai.cn"]
case("6.1 探测 /v1/models URL 正确", _probe_urls[0], "https://apihub.agnes-ai.cn/v1/models")
case("6.2 报告 status=ok", _agnes_rep["status"], "ok")
case("6.3 下架候选识别（本地有/上游无）", _agnes_rep["missing_upstream"], ["apihub/old-still"])
case("6.4 新上架候选识别（上游有/本地无）", _agnes_rep["new_upstream"], ["apihub/brand-new"])
case("6.5 回归模型自动销碑", _agnes_rep["revived"], ["apihub/gone-model"])
case("6.6 销碑后模型可回池", "apihub/gone-model" in R._dead_catalog, False)
case_true("6.7 漂移报告已落盘", os.path.isfile(R.CATALOG_FILE))
_snap_after = _models_snapshot()
case("6.8 绝不自动增删 models.json", _snap_before == _snap_after, True)

# ── 7. health 面板可见性 ──────────────────────────────────────────
_src = io.open(os.path.join(ROOT, "failover_router.py"), encoding="utf-8").read()
case_true("7.1 /health 暴露 rate_profiles", '"rate_profiles": VENDOR_RATE_PROFILES' in _src)
case_true("7.2 /health 暴露 vendor_halfopen", '"vendor_halfopen"' in _src)
case_true("7.3 /health 暴露 dead_catalog_size", '"dead_catalog_size"' in _src)

# 清理测试产物
for _p in (R.HEALTH_FILE, R.DEAD_CATALOG_FILE, R.CATALOG_FILE):
    try:
        os.path.exists(_p) and os.remove(_p)
    except Exception:
        pass

print("=" * 60)
print("限流分型 + 目录漂移回归：PASS %d / FAIL %d" % (len(PASS), len(FAIL)))
if FAIL:
    for n, g, e in FAIL:
        print("  ❌ %s: got=%r expect=%r" % (n, g, e))
    sys.exit(1)
print("✅ ALL_PASS")
