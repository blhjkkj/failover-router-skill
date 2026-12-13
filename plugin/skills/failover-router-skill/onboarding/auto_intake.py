#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
auto_intake.py —— 调用即扫描：自动跟进「当下可用」的免费模型并接入
====================================================================
设计目标（对应 skill 的「调用即扫描接入」）：

    1. 读 models.json，识别哪些厂商已有可用 key（复用你已申请的 key，不重复要）。
    2. 对有 key 的厂商 → 拉厂商模型目录 → 过滤 chat 类 → 去重已有模型
       → 串行实测（打一次 /chat/completions）→ 只接入实测 200 通过的新模型。
    3. 对没有 key 的厂商 → 打印申请指引（指向 onboarding/PROVIDERS.md 对应章节），
       并明确「不申请则按既有模型继续工作」——**全程不阻塞、不卡死**。
    4. 最后无论接没接到新模型，都保证既有模型池可用（中继照常工作）。

用法：
    python auto_intake.py              # 扫描 + 实测 + 接入（自动写回）
    python auto_intake.py --dry-run     # 只扫描/实测/汇报，不写回（安全）
    python auto_intake.py --list        # 只列出当前 models.json 现状
    python auto_intake.py --no-test     # 只按目录接入（跳过实测，慎用：可能接进会 429 的）

安全铁律（与 TROUBLESHOOTING.md 一致）：
    - 只写你指定的 models.json，保持原顶层格式（数组 或 {"models":[...]}）。
    - 串行实测、间隔 0.3s，避免触发限流（探测类铁律）。
    - 目录拉取失败 / 厂商整线故障（402/403/429）→ 记日志跳过该厂商，不崩、不阻塞。
    - 实测 200 才接入；目录层 200 但实测 429/403/402 的（历史高发）一律不接。
"""
import json
import os
import re
import sys
import time
import urllib.request
import urllib.error

# ============================================================ 路径
def default_models_file():
    env = os.environ.get("ROUTER_MODELS_FILE")
    if env:
        return env
    home = os.path.expanduser("~")
    p = os.path.join(home, ".workbuddy", "models.json")
    if not os.path.exists(p):
        p = os.path.join(home, ".codebuddy", "models.json")
    return p

def load_models(path):
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict) and "models" in raw:
        return raw["models"]
    raise ValueError("无法识别的 models.json 顶层结构（应为数组或 {\"models\":[...]}）")

def save_models(path, models):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                orig = json.load(f)
            if isinstance(orig, dict) and "models" in orig:
                orig["models"] = models
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(orig, f, ensure_ascii=False, indent=2)
                return
        except Exception:
            pass
    with open(path, "w", encoding="utf-8") as f:
        json.dump(models, f, ensure_ascii=False, indent=2)


# 🔴 2026-12-11 待申请队列：免费但缺 key 的厂商 → 写盘供 router 在对话里提醒用户申请。
#    用户未申请 → 该厂商当日不再尝试（router 侧软黑名单），次日 0 点重置再提醒。
def pending_file():
    return os.path.join(os.path.dirname(default_models_file()), "pending_key_models.json")


def load_pending():
    try:
        with open(pending_file(), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"date": "", "items": []}


def save_pending(items):
    today = time.strftime("%Y-%m-%d")
    data = {"date": today, "items": items}
    try:
        with open(pending_file(), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        return True
    except Exception as e:
        print(f"  ⚠️ 待申请队列写入失败: {e}")
        return False


# PROVIDERS.md 里列出、当前 models.json 未接入 key 的免费厂商 → 触发「提醒申请」。
# 只有当用户申请到 key（写入 models.json）后，下一轮体检才会真正拉目录实测接入。
CANDIDATE_FREE_VENDORS = [
    {"tag": "siliconflow", "label": "硅基流动 SiliconFlow",
     "free": "Qwen/Qwen3-8B 等（注册送额度+部分永久免费）",
     "signup": "https://cloud.siliconflow.cn", "key_vendor": "SiliconFlow"},
    {"tag": "volcengine", "label": "火山方舟（字节）",
     "free": "Doubao-seed 系、DeepSeek 系（注册送免费额度）",
     "signup": "https://console.volcengine.com/ark", "key_vendor": "Volcengine"},
    {"tag": "deepseek", "label": "DeepSeek 官方",
     "free": "以官方当期公告为准",
     "signup": "https://platform.deepseek.com", "key_vendor": "DeepSeek"},
    {"tag": "bigmodel", "label": "智谱 GLM 国内站",
     "free": "glm-4.7-flash（永久免费 200K）",
     "signup": "https://open.bigmodel.cn", "key_vendor": "BigModel"},
]

# ============================================================ 🔴 2026-12-11 教训修复：key 探测必须认 secrets.env
# 根因：用户把 key 集中存在 ~/.workbuddy/secrets.env，但旧 has_key_for_label/find_key_for_vendor
#   只翻 models.json 的 vendor 字段 → 火山方舟(ARK_API_KEY)/智谱(ZAI_API_KEY)明明给过 key，却被误报
#   「缺 key · 请申请」，生成了错误的待申请提醒。修复：双源探测，两处任一有 key 即算有。
# 映射：厂商标签(key_vendor) → secrets.env 变量名。未列出的厂商只认 models.json（保守）。
SECRET_ENV_BY_VENDOR = {
    "volcengine": "ARK_API_KEY",       # 火山方舟
    "ark": "ARK_API_KEY",
    "火山方舟（字节）": "ARK_API_KEY",
    "bigmodel": "ZAI_API_KEY",         # 智谱国内站（实测 ZAI key 国内站/国际站通用）
    "z.ai": "ZAI_API_KEY",
    "openai": "ZAI_API_KEY",           # models.json 里 vendor=OpenAI 的 GLM 条目
    "智谱 GLM 国内站": "ZAI_API_KEY",
    "agnes": "AGNES_API_KEY",
    "custom": "AGNES_API_KEY",
    "qianfan": "QIANFAN_API_KEY",
    "baidu qianfan": "QIANFAN_API_KEY",
    "siliconflow": "SILICONFLOW_API_KEY",   # 本机暂无（实测缺失 → 仍报待申请）
    "deepseek": "DEEPSEEK_API_KEY",         # 本机暂无
}

def load_secret_keys():
    """读 ~/.workbuddy/secrets.env → {环境变量名: key}。仅内存，不打印明文。"""
    out = {}
    p = os.path.join(os.path.dirname(default_models_file()), "secrets.env")
    if not os.path.exists(p):
        return out
    try:
        for line in open(p, "r", encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip().strip('"').strip("'")
            if k.strip() and v:
                out[k.strip()] = v
    except Exception:
        pass
    return out

def secret_key_for_label(label):
    """按厂商标签找 secrets.env 里的 key；未映射或无值返回 None。"""
    env_name = SECRET_ENV_BY_VENDOR.get(str(label).strip().lower())
    if not env_name:
        return None
    return load_secret_keys().get(env_name)

def has_key_for_label(models, label):
    """双源探测：models.json 的 vendor 字段 或 secrets.env 环境变量，任一有真实 key 即算有。"""
    if any(m.get("vendor") == label and str(m.get("apiKey", "")) not in ("", "local")
           for m in models):
        return True
    return secret_key_for_label(label) is not None

# ============================================================ 厂商目录表
# 每个厂商：tag / 匹配 vendor 字段 / 目录 GET 地址 / chat 端点 / 取 key 的 vendor 标签 / 指引章节
# 说明：catalog 失败会自动跳过该厂商（不崩）。key 从 models.json 里该厂商已有条目复用。
PROVIDERS = [
    {
        "tag": "zhipu_glm",
        "vendor_labels": ["OpenAI", "Z.ai"],           # 你的 models.json 里 GLM 走这两类标签
        "catalog": "https://api.z.ai/api/paas/v4/models",
        "chat": "https://api.z.ai/api/paas/v4/chat/completions",
        "key_vendor": "OpenAI",
        "guide": "智谱 AI / Z.ai（GLM 系列）",
        "id_prefix": ("glm",),
    },
    {
        "tag": "sensenova",
        "vendor_labels": ["SenseNova"],
        "catalog": "https://token.sensenova.cn/v1/models",
        "chat": "https://token.sensenova.cn/v1/chat/completions",
        "key_vendor": "SenseNova",
        "guide": "商汤 SenseNova",
        "id_prefix": ("sensenova", "glm-", "kimi-"),
    },
    {
        "tag": "nvidia",
        "vendor_labels": ["NVIDIA"],
        "catalog": "https://integrate.api.nvidia.com/v1/models",
        "chat": "https://integrate.api.nvidia.com/v1/chat/completions",
        "key_vendor": "NVIDIA",
        "guide": "NVIDIA NIM",
        "id_prefix": (),
    },
    {
        "tag": "amd",
        "vendor_labels": ["AMD Radeon Cloud", "AMD"],
        "catalog": "https://developer.amd.com.cn/radeon/api/v1/models",
        "chat": "https://developer.amd.com.cn/radeon/api/v1/chat/completions",
        "key_vendor": "AMD Radeon Cloud",
        "guide": "AMD Radeon Cloud",
        "id_prefix": (),
    },
    {
        "tag": "tokenhub",
        "vendor_labels": ["Tencent"],
        "catalog": "https://tokenhub.tencentmaas.com/v1/models",
        "chat": "https://tokenhub.tencentmaas.com/v1/chat/completions",
        "key_vendor": "Tencent",
        "guide": "腾讯 TokenHub",
        "id_prefix": (),
    },
    {
        "tag": "qianfan",
        "vendor_labels": ["Baidu Qianfan"],
        "catalog": "https://qianfan.baidubce.com/v2/models",
        "chat": "https://qianfan.baidubce.com/v2/chat",
        "key_vendor": "Baidu Qianfan",
        "guide": "百度千帆",
        "id_prefix": (),
    },
    {
        "tag": "agnes",
        "vendor_labels": ["Custom"],
        "catalog": "https://apihub.agnes-ai.cn/v1/models",
        "chat": "https://apihub.agnes-ai.cn/v1/chat/completions",
        "key_vendor": "Custom",
        "guide": "Agnes",
        "id_prefix": ("agnes",),
    },
]

def find_key_for_vendor(models, vendor_label):
    """找某厂商真实 key：先 models.json（跳过 local 占位），再 secrets.env 兜底。"""
    for m in models:
        if m.get("vendor") == vendor_label:
            k = str(m.get("apiKey", ""))
            if k and k not in ("local", ""):
                return k
    # 🔴 2026-12-11 教训修复：models.json 没找到 → 回退 secrets.env
    return secret_key_for_label(vendor_label)

def http_get_models(url, key, timeout=15):
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + key})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))

# ============================================================ 排除名单
# 「实测 200」≠「能进池」。下列模型历史上实测虽 200，但会拖垮中继（复读/不稳定/非通用 chat），
# 与 TROUBLESHOOTING.md 铁律 13/梯队策略一致——命中即拒，不进池。可按需扩充。
EXCLUDE_PATTERNS = [
    "hy-mt2",             # 翻译模型=复读元凶（铁律13：翻译模型不进通用池）
    "riva-translate",     # 纯翻译模型，不进通用池
    "safety-guard",       # 安全分类器，非通用对话模型
    "kimi-k3.1-pro",      # 连续多日 503 不稳定（T2 观察员，实测 200 也不接）
]

def is_excluded(model_id):
    mid = model_id.lower()
    return any(p in mid for p in EXCLUDE_PATTERNS)


# ============================================================ 🔴 2026-12-11 免费白名单闸门
# 背景（萧康拍板）：「我需要加入的是免费模型」。实测 200 只证明 key 有效 + 模型能调，
#   不证明免费——收费档 key 一样返回 200，历史已把 deepseek-v4-pro/glm-5.4/kimi-k3.1-pro/
#   minimax-m3.1/Gemma-4 等收费档自动补进池（76→82）。此闸门=在实测之外再校验「是否已知免费档」。
# 判据：命中 FREE_PREFIXES（已知免费档前缀）= 免费候选，放行进入实测；
#       命中 PAID_PATTERNS（已知收费/欠费档）= 硬拒，实测也不接；
#       两者都不命中 = 未知模型，默认拒（保守：宁可少接，不可误接收费）。
# 维护点：官方公告新增限免档 → 加进 FREE_PREFIXES；发现新收费档 → 加进 PAID_PATTERNS。
FREE_PREFIXES = (
    # 商汤官方限免（token.sensenova.cn）
    "sensenova-6.8-flash", "glm-5.2", "kimi-k3", "deepseek-v4-flash",
    "deepseek-flash", "glm-5.3",
    # 智谱官方免费档（glm-4.x-flash 系列永久免费）
    "glm-4.7-flash", "glm-4.5-flash", "glm-4.6v-flash", "glm-4.5",
    # 腾讯 TokenHub hy4 系（限免，含 WorkBuddy 0.00x 免积分）
    "hy4", "hy4-flash",
    # 火山方舟 / 硅基流动 / NVIDIA 免费层（名字带 flash / 明确的限免 id）
    "qwen3-8b", "qwen3.8-flash", "minicpm5", "llama-3.1-8b", "llama-11b",
    "step-5", "ernie-4.5-turbo-32k", "ernie-5.5-flash",
    # Agnes 官方免费档
    "agnes-2.5-flash", "agnes-3.0-flash",
)
PAID_PATTERNS = (
    "pro", "ultra", "max", "premium", "plus", "550b", "vl-",  # 通用收费/大参数档
    "deepseek-v4-pro", "glm-5.4", "kimi-k3.1-pro", "minimax-m3.1",
    "minimax-m3", "gemma-4", "nemotron", "poolside", "laguna", "youtu",
)
# 免费档白名单的显式豁免（前缀里含 pro/vl 等字样但实际免费）——保留为空，按需加。
FREE_OVERRIDES = ()


def is_free_candidate(model_id):
    """三态判定：True=已知免费档(放行实测) / False=已知收费(硬拒) / None=未知(默认拒)。"""
    mid = model_id.lower()
    if any(mid == o.lower() or mid.startswith(o.lower()) for o in FREE_OVERRIDES):
        return True
    if any(p in mid for p in PAID_PATTERNS):
        return False
    if any(mid.startswith(f) for f in FREE_PREFIXES):
        return True
    return None  # 未知：默认拒，登记待确认（不自动接收费档）

# 🔴 2026-12-11 萧康拍板「收费的移出」：每日体检时对存量 models.json 做收费档清理。
#   判据与接入闸门同源（is_free_candidate is False = 命中 PAID_PATTERNS 的明确收费档）。
#   保守原则：只移"明确收费"，免费档(True)与未知档(None)一律保留——未知≠收费，
#   存量里大量历史限免档（deepseek-v4.1-flash / spark-x2.6 等）只是没进白名单，不可误删。
#   豁免：本地中继/本地模型必须保留，它们 id 可能碰巧含收费子串（如 550b 无关，但防御性保护）。
PROTECTED_IDS = {"failover-router", "qwen2.5:7b"}

def prune_paid_models(models):
    """移出明确收费档，返回 (保留列表, 移出清单[(id,vendor,hit)])。不改入参。"""
    kept, removed = [], []
    for m in models:
        mid = str(m.get("id", ""))
        if mid.lower() in PROTECTED_IDS:
            kept.append(m)
            continue
        verdict = is_free_candidate(mid)
        if verdict is False:  # 明确命中 PAID_PATTERNS
            hit = [p for p in PAID_PATTERNS if p in mid.lower()]
            removed.append((mid, m.get("vendor", "?"), hit))
        else:
            kept.append(m)  # True 免费 / None 未知 均保留
    return kept, removed

def http_test_chat(chat_url, key, model_id, timeout=20):
    """实测模型，返回 (ok: bool, is_reasoning: bool)。
    🔴 2026-12-11：升级为双返回值——推理型需登记 REASONING_MODELS 三处分档，
    老 automation 靠 reasoning_content 判定，新流水线必须继承这一步才能取代它。
    max_tokens=10 时推理模型 content 常空但 reasoning_content 有内容 → 据此判定。"""
    endpoint = chat_url if "chat/completions" in chat_url or chat_url.endswith("/chat") else chat_url.rstrip("/") + "/chat/completions"
    body = json.dumps({"model": model_id,
                      "messages": [{"role": "user", "content": "ping"}],
                      "max_tokens": 10}).encode("utf-8")
    req = urllib.request.Request(endpoint, data=body,
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
        is_reasoning = False
        try:
            j = json.loads(raw)
            ch = (j.get("choices") or [{}])[0]
            msg = ch.get("message") or {}
            rc = msg.get("reasoning_content") or msg.get("reasoning") or ""
            if rc and not (msg.get("content") or "").strip():
                is_reasoning = True
        except Exception:
            pass
        return True, is_reasoning
    except urllib.error.HTTPError:
        return False, False
    except Exception:
        return False, False


# ============================================================ 🔴 2026-12-11 梯队补充文件
# 新模型写进 models.json 后必须进 TIER_TEMPLATE 才会被 candidates() 调度。
# 老 automation 直接改 router 源码登记梯队（改代码=重启+不可撤回）；改为写这份数据文件，
# router 的 load_tiers() 每次热读追加，删文件即回退。与 models.json 相邻，同一目录。
TIER_ADDITIONS_FILE = os.path.join(os.path.dirname(default_models_file()), "router_tier_additions.json")

def load_tier_additions():
    if not os.path.exists(TIER_ADDITIONS_FILE):
        return {"tiers": {"T1": [], "T2": [], "T3": []}, "reasoning": []}
    try:
        with open(TIER_ADDITIONS_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return {
            "tiers": {k: list(v) for k, v in d.get("tiers", {}).items() if isinstance(v, list)},
            "reasoning": [x for x in d.get("reasoning", []) if isinstance(x, str)],
        }
    except Exception:
        return {"tiers": {"T1": [], "T2": [], "T3": []}, "reasoning": []}

def save_tier_additions(entries):
    """把新接入模型登记进补充梯队：普通文本→T1末位，推理/慢→T2末位，视觉→T1末位。
    entries: [(model_id, is_reasoning, supports_images)]。幂等去重，跨层只登记一次。"""
    add = load_tier_additions()
    tiers, reasoning = add["tiers"], add["reasoning"]
    for k in ("T1", "T2", "T3"):
        tiers.setdefault(k, [])
    registered = {m for v in tiers.values() for m in v}
    newly = []
    for mid, is_reasoning, supports_images in entries:
        if mid in registered:
            continue
        tier = "T2" if is_reasoning else "T1"   # 推理/慢档沉 T2 观察，普通/视觉进 T1 末位
        tiers[tier].append(mid)
        registered.add(mid)
        if is_reasoning and mid not in reasoning:
            reasoning.append(mid)
        newly.append((mid, tier, is_reasoning))
    with open(TIER_ADDITIONS_FILE, "w", encoding="utf-8") as f:
        json.dump({"_note": "auto_intake 生成；新模型梯队/推理登记，删此文件即回退到 TIER_TEMPLATE 基线",
                   "tiers": tiers, "reasoning": reasoning}, f, ensure_ascii=False, indent=2)
    return newly

# ============================================================ 🔴 2026-12-11 每日模型变更日志
# 用户诉求：每日模型变更情况建立日志。落盘 ~/.workbuddy/模型变更日志/YYYY-MM.md（按月分文件，
# 避免无限增长），每次体检追加一条结构化记录（零变更也记，证明体检跑过、可追溯）。
CHANGE_LOG_DIR = os.path.join(os.path.dirname(default_models_file()), "模型变更日志")

def save_change_log(stats):
    """追加一条变更记录到当月日志。stats: dict（见 main 汇总处）。dry-run 不调用。"""
    try:
        os.makedirs(CHANGE_LOG_DIR, exist_ok=True)
        today = time.strftime("%Y-%m-%d")
        month = today[:7]
        log_path = os.path.join(CHANGE_LOG_DIR, "%s.md" % month)
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        added = stats.get("added", [])
        removed = stats.get("removed", [])
        tier_added = stats.get("tier_added", [])
        failed = stats.get("failed", [])
        paid_rejected = stats.get("paid_rejected", [])
        catalog_fail = stats.get("catalog_fail", [])
        has_change = bool(added or removed or tier_added)
        flag = "有变更" if has_change else "零变更"
        lines = [
            "",
            "## %s（%s）" % (ts, flag),
            "",
            "- 池子总数：**%s** 条（+接入 %d / -移出 %d）" % (stats.get("total", "?"), len(added), len(removed)),
        ]
        if added:
            lines.append("- ✅ 新增接入（%d）：%s" % (len(added), "、".join("`%s`" % x for x in added)))
        if removed:
            lines.append("- 🧹 收费移出（%d）：%s" % (len(removed), "、".join("`%s`(@%s)" % (x[0], x[1]) for x in removed[:20])))
            if len(removed) > 20:
                lines.append("  - …另有 %d 条" % (len(removed) - 20))
        if tier_added:
            lines.append("- 📋 梯队登记（%d）：%s" % (len(tier_added), "、".join("`%s`→%s%s" % (x[0], x[1], "(推理)" if x[2] else "") for x in tier_added)))
        if failed:
            lines.append("- ⛔ 实测拒绝（%d）：%s" % (len(failed), "、".join("`%s`" % x for x in failed[:15])))
        if paid_rejected:
            lines.append("- 💰 收费/未知拦截（%d）：样例 %s" % (len(paid_rejected), "、".join("`%s`" % x for x in paid_rejected[:5])))
        if catalog_fail:
            lines.append("- ⚠️ 目录故障（%d 家）：%s" % (len(catalog_fail), "、".join("%s(%s)" % (x[0], x[1]) for x in catalog_fail)))
        if not has_change:
            lines.append("- （本轮无新增/移出；体检正常运行，既有池保持不变）")
        lines.append("")
        header = ""
        if not os.path.exists(log_path):
            header = "# 模型变更日志 %s\n\n> 由 auto_intake 每日体检自动追加。每条形如「时间（有变更/零变更）」，记录新增/移出/拒绝/梯队登记。\n" % month
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(header + "\n".join(lines))
        print("  📋 变更日志已追加 → %s（%s）" % (log_path, flag))
        return log_path
    except Exception as e:
        print("  ⚠️ 变更日志写入失败（不阻断）: %s" % e)
        return None

# ============================================================ 主流程
def main():
    dry = "--dry-run" in sys.argv
    no_test = "--no-test" in sys.argv
    path = default_models_file()
    models = load_models(path)
    existing_ids = {m.get("id") for m in models}

    print("=" * 60)
    print("  免费模型自动跟进（failover-router · 调用即扫描）")
    print("=" * 60)
    print(f"  目标: {path}")
    print(f"  现有模型: {len(models)} 条" + ("  [DRY-RUN 不写回]" if dry else ""))

    # 🔴 2026-12-11 每日必做③「收费的移出」：先清存量收费档，再扫描接入。
    #   --list 模式跳过清理（纯查询）；其余模式都执行，dry-run 只报告不写回。
    removed = []
    if "--list" not in sys.argv:
        models, removed = prune_paid_models(models)
        existing_ids = {m.get("id") for m in models}   # 清理后重算，避免已被移除的 id 挡住同名免费档
        if removed:
            print(f"  🧹 收费移出: {len(removed)} 条" + ("（DRY-RUN 仅报告）" if dry else ""))
            for mid, vendor, hit in removed[:30]:
                print(f"     - {mid}  @{vendor}  命中={hit}")
            if len(removed) > 30:
                print(f"     ...另有 {len(removed)-30} 条")

    if "--list" in sys.argv:
        import collections
        c = collections.Counter(m.get("vendor", "?") for m in models)
        print("\n  厂商分布:")
        for v, n in c.most_common():
            print(f"    - {v:24s} {n}")
        return

    added, skipped, missing_key, catalog_fail = [], 0, [], []
    added_reasoning = {}   # {model_id: is_reasoning} — 🔴 2026-12-11 供梯队/推理登记
    pending_unknown = []   # (厂商label, 模型id, 原因) — 收费/未知档，登记供查阅
    log_failed = []        # 实测拒绝的模型 id（供变更日志）
    log_paid_rejected = [] # 收费/未知拦截的模型 id（供变更日志）
    for pv in PROVIDERS:
        key = find_key_for_vendor(models, pv["key_vendor"])
        if not key:
            missing_key.append(pv)
            continue
        # 拉目录
        try:
            data = http_get_models(pv["catalog"], key)
        except urllib.error.HTTPError as e:
            catalog_fail.append((pv["tag"], f"HTTP {e.code}"))
            print(f"  ⚠️  [{pv['tag']}] 目录拉取 HTTP {e.code}（整线故障/欠费），跳过——按既有模型继续")
            continue
        except Exception as e:
            catalog_fail.append((pv["tag"], str(e)[:60]))
            print(f"  ⚠️  [{pv['tag']}] 目录拉取失败: {str(e)[:50]}，跳过——按既有模型继续")
            continue
        ids = [m.get("id") for m in data.get("data", data) if isinstance(m, dict) and m.get("id")]
        new = [i for i in ids if i not in existing_ids]
        if not new:
            print(f"  ·   [{pv['tag']:10s}] 目录 {len(ids)} 个，无新增")
            continue
        if no_test:
            kept = [i for i in new if not is_excluded(i)]
            excluded_n = len(new) - len(kept)
            for i in kept:
                models.append({**_base_entry(pv, i), "id": i, "apiKey": key})
                existing_ids.add(i)
            added += kept
            print(f"  ⚡  [{pv['tag']:10s}] +{len(kept)}（--no-test 跳过实测），"
                  f"排除名单拦截 {excluded_n}" + (f" ✓ {kept}" if kept and len(kept) <= 6 else ""))
            continue
        # 先过排除名单（实测前拦，省调用）
        new = [i for i in new if not is_excluded(i)]
        # 🔴 2026-12-11 免费闸门：收费/未知档实测也不接（收费模型 key 有效也返 200，
        #   过去就是这样被自动补进池的）。只放行 is_free_candidate=True 的已知免费档。
        free_new = [i for i in new if is_free_candidate(i) is True]
        paid_rejected = [i for i in new if is_free_candidate(i) is False]
        log_paid_rejected += paid_rejected
        for i in paid_rejected:
            pending_unknown.append((pv.get("label") or pv.get("guide", pv["tag"]), i, "付费档，不接入"))
        if not free_new:
            if new:
                print(f"  ⛔ [{pv['tag']:10s}] 新候选 {len(new)} 个全非已知免费档"
                      f"（收费/未知），按萧康『只加免费模型』全部拒绝，不实测")
            continue
        # 串行实测（只测已知免费档）
        passed, hit_fail = [], 0
        for i in free_new:
            ok, is_reasoning = http_test_chat(pv["chat"], key, i)
            time.sleep(0.3)
            if ok:
                passed.append(i)
                added_reasoning[i] = is_reasoning
            else:
                hit_fail += 1
                log_failed.append(i)
        for i in passed:
            models.append({**_base_entry(pv, i), "id": i, "apiKey": key})
            existing_ids.add(i)
        added += passed
        skipped += hit_fail
        print(f"  ✅  [{pv['tag']:10s}] 免费候选 {len(free_new)} → 实测通过 {len(passed)}，"
              f"拒绝 {hit_fail}（429/403/402 等，不接）；收费/未知拦 {len(paid_rejected)}"
              + (f"  ✓ {passed}" if len(passed) <= 6 else ""))

    # 汇总
    print("-" * 60)
    print(f"  本次接入 {len(added)} 条，移出收费 {len(removed)} 条，拒绝 {skipped} 条，目录故障 {len(catalog_fail)} 家。")
    tier_added = []   # [(mid, tier, is_reasoning)] — 供变更日志
    # 🔴 写回条件：有新接入 OR 有收费移出——两者任一发生都要持久化（否则移出只停留在内存）。
    if added or removed:
        if dry:
            print(f"  [DRY-RUN] 未写回。去掉 --dry-run 即写入：+{len(added)} / -{len(removed)}。")
        else:
            if removed:
                # 移出前留一份即时备份（覆盖式 .prune_bak），保证可回退。
                try:
                    import shutil
                    shutil.copy2(path, path + ".prune_bak")
                except Exception as _e:
                    print(f"  ⚠️ 移出前备份失败（不阻断）: {_e}")
            save_models(path, models)
            print(f"  ✅ 已写入 {path}（现 {len(models)} 条）+{len(added)}/-{len(removed)}。models.json 走 mtime 缓存，router 下次调度自动生效（无需重启）。")
            # 🔴 2026-12-11 梯队登记：光写 models.json 不够——模型不在 TIER_TEMPLATE 里
            #   candidates() 永远选不中（=进档案不上花名册）。写补充文件，router load_tiers() 热读追加。
            if added:
                try:
                    _entries = [(mid, added_reasoning.get(mid, False), False) for mid in added]
                    newly = save_tier_additions(_entries)
                    tier_added = newly
                    print(f"  ✅ 梯队登记 {len(newly)} 条 → {TIER_ADDITIONS_FILE}")
                    for mid, tier, is_r in newly:
                        print(f"     · {mid} → {tier}" + ("（推理，已登记 REASONING_MODELS）" if is_r else ""))
                except Exception as _e:
                    print(f"  ⚠️ 梯队登记失败（不阻断，可下次补登）: {_e}")

    # 🔴 2026-12-11 待申请队列汇总：候选免费厂商缺 key + 被拦的收费/未知档
    #   写盘供 router 在当天首次对话时提醒用户申请（附注册链接 + 免费模型）；
    #   用户不申请 → router 当日不再提醒/不再尝试该厂商，次日 0 点重置。
    pending_items = []
    all_pv = PROVIDERS + CANDIDATE_FREE_VENDORS
    seen_labels = set()
    for pv in all_pv:
        label = pv.get("label") or pv.get("guide", "")
        # key_vendor 是匹配 models.json vendor 的字段；PROVIDERS 用它，候选厂商也用它
        kv = pv.get("key_vendor", "")
        if label in seen_labels:
            continue
        seen_labels.add(label)
        if not kv:
            continue
        if not has_key_for_label(models, kv):
            pending_items.append({
                "vendor": label,
                "reason": "missing_key",
                "free": pv.get("free", "见 PROVIDERS.md"),
                "signup": pv.get("signup", "见 onboarding/PROVIDERS.md"),
                "key_vendor": kv,
            })
    if pending_unknown:
        # 收费/未知档只汇总数量 + 样例，不逐条刷屏（可能几十个）
        sample = pending_unknown[:5]
        pending_items.append({
            "vendor": "（已拦截的收费/未知档）",
            "reason": "paid_rejected",
            "count": len(pending_unknown),
            "sample": [x[1] for x in sample],
            "signup": "",
        })
    save_pending(pending_items)
    if pending_items:
        print(f"\n  📝 待申请队列已写入 {pending_file()}（{len(pending_items)} 项）：")
        for it in pending_items[:8]:
            if it["reason"] == "missing_key":
                print(f"     - {it['vendor']}: {it['free']} | 申请 {it['signup']}")
            else:
                print(f"     - {it['vendor']}: {it.get('count')} 个，样例 {it.get('sample')}")

    # 缺 key 厂商 → 申请指引（不阻塞）
    if missing_key:
        print("\n  💡 以下厂商尚无 key，需你申请后自动接入（不申请则按既有模型照常工作）：")
        for pv in missing_key:
            print(f"     - {pv['guide']:24s} → 见 onboarding/PROVIDERS.md「{pv['guide']}」")
        print("     申请到 key 后跑 onboarding/key_setup.py 填入，下次调用即自动扫描接入。")

    # 🔴 2026-12-11 每日模型变更日志：dry-run/--list 不写；其余每次体检都追加一条。
    if not dry and "--list" not in sys.argv:
        save_change_log({
            "total": len(models), "added": added, "removed": removed,
            "tier_added": tier_added, "failed": log_failed,
            "paid_rejected": log_paid_rejected, "catalog_fail": catalog_fail,
        })

    print("\n  🏁 完成：既有模型池保持可用，中继照常服务 127.0.0.1:8788。")

def _base_entry(pv, model_id):
    return {
        "id": model_id,
        "name": model_id,
        "vendor": pv["key_vendor"],
        "url": pv["chat"],
        "maxInputTokens": 32768,
        "maxOutputTokens": 8192,
        "supportsToolCall": False,
        "supportsImages": False,
        "supportsReasoning": False,
        "capabilities": {"reasoning": False, "multimodal": False, "weak": False, "vendor_stable": False},
    }

if __name__ == "__main__":
    main()
