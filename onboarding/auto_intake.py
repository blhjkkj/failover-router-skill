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
    # 🔴 2026-12-13 补：这三家 key 早就躺在 secrets.env 里，但映射缺失 → 探测不到 → 从未抓取
    "dashscope": "DASHSCOPE_API_KEY",       # 阿里云百炼（新用户赠 1M/模型 · 90天 · 用完即停已开）
    "阿里云百炼": "DASHSCOPE_API_KEY",
    "volcengine ark": "ARK_API_KEY",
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
    # ==================================================================
    # 🔴 2026-12-13 补抓四家（萧康反馈「阿里的免费模型没抓取到」+ 顺查其他平台）
    #    根因：这三家 key 早就在 secrets.env，但 PROVIDERS 里根本没有它们
    #    → 目录从不拉取 → 无论 key 多好都抓不到。deepseek 官方纯付费，只登记不抓。
    #
    #    ★ free_tier 语义（这是防「误扣费」的核心分档）：
    #      "permanent" = 官方零定价，$0.00/M，调用多少次都不花钱 → 零风险，自动接
    #      "quota"     = 赠额度型（1M/50万 tokens，到期或用完转按量计费）
    #                    → 必须用户已在控制台开「用完即停/安心模式」才允许接入
    #                    → 开关由环境变量 ROUTER_ALLOW_QUOTA_FREE 控制（默认 1=允许，
    #                      因为萧康已确认百炼「use free tier only」已开启、火山方舟已开安心模式）
    #      "paid"      = 纯付费，永不接入（DeepSeek 官方属于此类，不放进 PROVIDERS）
    #
    #    ★ free_ids = 厂商专属免费白名单（精确 id / 前缀），彻底替代旧的全局面包屑
    #      原因：同一个模型名在不同厂商可能一个免费一个收费（如 qwen3-8b 在硅基流动
    #      永久免费、在百炼按量计费）。全局前缀匹配会串台 → 必须按厂商隔离。
    # ==================================================================
    {
        "tag": "siliconflow",
        "vendor_labels": ["SiliconFlow"],
        "catalog": "https://api.siliconflow.cn/v1/models",
        "chat": "https://api.siliconflow.cn/v1/chat/completions",
        "key_vendor": "SiliconFlow",
        "guide": "硅基流动 SiliconFlow",
        "id_prefix": ("Qwen/", "THUDM/", "deepseek-ai/", "zai-org/", "XingChenAGI/"),
        "free_tier": "permanent",   # ✅ 真·永久免费（$0.00/M，输入输出均 0 元）
        # 🔴 2026-12-13 17:20 停用闸门（萧康拍板「未找到正确不花钱方法前暂不再接入」）：
        #   硅基虽标 permanent，但账户有历史欠费记录（曾 402 余额不足，萧康已充值结清），
        #   且「永久免费」白名单可能过期/混入收费档（xing4.0-29b 已 403 下线为证）。
        #   11 条已实测 200 接入 models.json（保留可用），但加 disabled 闸门——
        #   每日 03:00 体检不再拉目录/不盲测，杜绝「实测=可能扣费」。
        #   将来确认账户彻底无欠费且白名单仍免费后，去掉 disabled 即可恢复。
        "disabled": True,
        "disabled_reason": "历史 402 欠费已结清 · 白名单可能混收费档 · 11条已接入保留 · 暂停体检盲测防扣费",
        "free_ids": (
            # 官方定价页标 ¥0 的对话模型（2026-09-26 口径，实测清单）
            "qwen/qwen3-8b", "qwen/qwen3.5-4b", "qwen/qwen2.5-7b-instruct",
            "qwen/qwen3-14b", "qwen/qwen3-32b", "qwen/qwen3-30b-a3b-instruct-2507",
            "thudm/glm-4-9b-0414", "thudm/glm-z1-9b-0414",
            "deepseek-ai/deepseek-r1-0528-qwen3-8b",
            "xingchenagi/xing4.0-29b", "xingchenagi/xing4.1-preview",
            "zai-org/glm-5.3-flash", "zai-org/glm-4.5-air",
        ),
    },
    {
        "tag": "dashscope",
        # 🔴 2026-12-13 16:45 停用：16:38 实测 25 个候选后 Arrearage 复发（账户级欠费检查，
        #   连不带 tools 的请求也 400）→ 证实「赠 1M/模型 · 90 天 · 用完即停」机制不可靠：
        #   ① 免费额度是模型级的，白名单里若混入无额度模型，实测那一刻就按量计费；
        #   ② 账户级欠费检查独立于模型级免费额度，余额归零即全池拒绝。
        #   萧康要求「绝不再付费」→ 整体停用，配置保留便于将来重启（去掉 disabled 即可）。
        "disabled": True,
        "disabled_reason": "Arrearage 复发 · 赠额度机制不可靠 · 实测即可能扣费",
        "vendor_labels": ["DashScope", "Alibaba Cloud", "阿里云百炼"],
        "catalog": "https://dashscope.aliyuncs.com/compatible-mode/v1/models",
        "chat": "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
        "key_vendor": "DashScope",
        "guide": "阿里云百炼 DashScope",
        "id_prefix": ("qwen", "deepseek-", "glm-", "kimi-", "ZHIPU/"),
        "free_tier": "quota",       # ⚠️ 停用前口径：赠 1M/模型 · 90 天 · 用完即停
        "free_ids": (
            # 只放 flash / 明确限免档（贵档 max/plus/pro 一律不碰）
            "qwen3.5-flash", "qwen3.6-flash", "qwen3.7-flash", "qwen3.8-flash",
            "qwen-flash", "qwen3-coder-flash", "qwen3.8-omni-flash", "qwen3.5-omni-flash",
            "deepseek-v4.1-flash", "deepseek-v4-flash", "deepseek-v4-flash-0731",
            "glm-5.2-fast-preview", "zhipu/glm-5.3-flash", "cmaas-qwen3.8-flash",
            "antdigital/ling-3.1-flash", "stepfun/step-3.7-flash",
        ),
    },
    {
        "tag": "volcengine",
        "vendor_labels": ["Volcengine", "Volcengine Ark", "火山方舟"],
        "catalog": "https://ark.cn-beijing.volces.com/api/v3/models",
        "chat": "https://ark.cn-beijing.volces.com/api/v3/chat/completions",
        "key_vendor": "Volcengine",
        "guide": "火山方舟 Ark（字节）",
        "id_prefix": ("doubao-seed", "deepseek-", "qwen", "glm-"),
        "free_tier": "quota",       # ⚠️ 赠 50万 token · 当月清零 · 安心体验模式（已开 → 超额暂停）
        "free_ids": (
            # doubao-seed 的 lite/mini/turbo 是低价档；pro 属收费档不接
            "doubao-seed-2-0-lite", "doubao-seed-2-0-mini",
            "doubao-seed-2-1-lite", "doubao-seed-2-1-turbo",
            "deepseek-v4-1-flash", "deepseek-v4-flash",
        ),
    },
]

# 🔴 2026-12-13 「额度型厂商」接入开关
#   quota 型（百炼/火山方舟）的免费是「赠额度」，到期或用完会转按量计费。
#   唯一可靠的防扣费手段 = 用户在控制台开「用完即停 / 安心体验模式」：
#     · 百炼：免费额度页面 → 「免费额度用完即停」（萧康已开启，实测 403 Free quota exhausted 佐证）
#     · 火山方舟：Ark 控制台 → 安心体验模式（超额自动暂停）
#   开启后，额度耗尽只返回 403/429（安全拒绝），不会产生账单。
#   此开关默认 1（允许接入），设为 0 则完全屏蔽 quota 型厂商，只留 permanent 型（硅基流动等）。
ROUTER_ALLOW_QUOTA_FREE = os.environ.get("ROUTER_ALLOW_QUOTA_FREE", "1") not in ("0", "false", "no")

# 🔴 2026-12-13 纯付费厂商黑名单（永不接入，哪怕目录里有、哪怕白名单误命中）
#   DeepSeek 官方 API 官方文档明确「no free tier」，deepseek-flash 按 $0.15/$0.60 per 1M 计费。
#   旧 FREE_PREFIXES 里误把 "deepseek-flash" 当免费档（那是官方付费档！）→ 定时炸弹，已拔除。
NEVER_INTAKE_TAGS = {"deepseek"}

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
    "sensenova-6.8-flash", "glm-5.2", "kimi-k3", "glm-5.3",
    # 智谱官方免费档（glm-4.x-flash 系列永久免费）
    "glm-4.7-flash", "glm-4.5-flash", "glm-4.6v-flash", "glm-4.5",
    # 腾讯 TokenHub hy4 系（限免，含 WorkBuddy 0.00x 免积分）
    "hy4", "hy4-flash",
    # 火山方舟 / 硅基流动 / NVIDIA 免费层（名字带 flash / 明确的限免 id）
    "minicpm5", "llama-3.1-8b", "llama-11b",
    "step-5", "ernie-4.5-turbo-32k", "ernie-5.5-flash",
    # Agnes 官方免费档
    "agnes-2.5-flash", "agnes-3.0-flash",
)
# 🔴 2026-12-13 修正（重要·防扣费）：
#   旧清单里有 "deepseek-flash" / "deepseek-v4-flash" / "deepseek-v4-flash" 三项 ——
#   **那是 DeepSeek 官方 API 的付费档**（官方文档明确 no free tier，$0.15/$0.60 per 1M）。
#   一旦把 DeepSeek 官方加进 PROVIDERS，这三条会让付费模型通过白名单闸门直接扣费。
#   已全部拔除。deepseek 系的免费档只存在于「厂商赠额度」场景（百炼/火山方舟），
#   故改为在各自 PROVIDERS 的 free_ids 里按厂商精确登记，绝不再用全局前缀。
#   同样移除 "qwen3-8b" / "qwen3.8-flash" 全局前缀 —— 这两个名字在硅基流动永久免费、
#   在百炼/火山方舟按量计费，全局匹配必然串台 → 改为厂商专属 free_ids。
PAID_PATTERNS = (
    "pro", "ultra", "max", "premium", "plus", "550b", "vl-",  # 通用收费/大参数档
    "deepseek-v4-pro", "glm-5.4", "glm-5-4", "kimi-k3.1-pro", "kimi-k3-1-pro",
    "minimax-m3.1", "minimax-m3", "gemma-4", "nemotron", "poolside", "laguna", "youtu",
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


# ============================================================ 🔴 2026-12-13 按厂商免费判定（核心）
def _match_free_id(mid, free_ids):
    """free_ids 精确/前缀匹配：完全相等 或 id 以 "白名单-xxx" / "白名单.xxx" 开头都算。
    例：白名单 "qwen3.5-flash" 命中 "qwen3.5-flash"、"qwen3.5-flash-2026-02-23"。"""
    m = mid.lower()
    for f in free_ids:
        fl = f.lower()
        if m == fl:
            return True
        # 快照版本：白名单 + "-" + 日期后缀（qwen3.5-flash-2026-02-23）
        if m.startswith(fl + "-") or m.startswith(fl + ".") or m.startswith(fl + "@"):
            return True
    return False


def is_free_for_vendor(model_id, pv):
    """🔴 2026-12-13 按厂商判定是否免费档——这是「绝不误扣费」的总闸门。

    为什么必须按厂商判定（历史教训）：
      全局前缀匹配会串台。`qwen3-8b` 在硅基流动是永久免费($0.00)，
      在百炼/火山方舟是按量计费(赠额度用完即扣费)。用全局 FREE_PREFIXES 判定，
      会把「硅基免费」的结论错误套到「百炼收费」上 → 直接扣钱。
      萧康 0.01 元欠费就是这么来的：实测了没免费额度的模型。

    判定顺序：
      1. 厂商声明纯付费（NEVER_INTAKE_TAGS）→ False（永不接入）
      2. quota 型厂商 + 开关关闭（ROUTER_ALLOW_QUOTA_FREE=0）→ None（不接，也不实测）
      3. 命中本厂商 free_ids 精确白名单 → True（放行实测）
      4. 命中全局 PAID_PATTERNS（收费档字样）→ False（硬拒）
      5. 其余 → None（未知，默认拒）
    """
    tag = str(pv.get("tag", "")).lower()
    mid = str(model_id).lower()

    # ① 纯付费厂商：无条件拒
    if tag in NEVER_INTAKE_TAGS:
        return False

    # ② 收费档字样优先（防止 free_ids 里手滑写了收费档）
    if any(p in mid for p in PAID_PATTERNS):
        # 但厂商白名单显式列出的仍然放行（白名单优先级最高，允许人工豁免）
        if not _match_free_id(mid, pv.get("free_ids", ())):
            return False

    # ③ 本厂商精确白名单
    if _match_free_id(mid, pv.get("free_ids", ())):
        # quota 型（赠额度）需开关允许；permanent 型（永久免费）无条件放行
        if pv.get("free_tier") == "quota" and not ROUTER_ALLOW_QUOTA_FREE:
            return None
        return True

    # ④ quota 型厂商开关关闭 → 整个厂商不接
    if pv.get("free_tier") == "quota" and not ROUTER_ALLOW_QUOTA_FREE:
        return None

    # ⑤ 无 free_ids 声明的老厂商（zhipu/sensenova/nvidia/...）→ 回退全局判定，保持原行为
    # 🔴 2026-12-13 17:25 收紧：回退全局判定 is_free_candidate 会误判（智谱 GLM 已知
    #   429 欠费、部分模型实际按量计费），导致默认不实测模式下把未验证模型盲接进池。
    #   现改为：无 free_ids 精确白名单的厂商，一律返回 None（未知，不接）——
    #   宁可少接，绝不凭全局前缀猜测免费。这类厂商若要接入，必须先在 free_ids 登记。
    if not pv.get("free_ids"):
        return None

    # ⑥ 有 free_ids 但没命中 → 未知，默认拒（宁可少接，不可误接收费）
    return None

# 🔴 2026-12-11 萧康拍板「收费的移出」：每日体检时对存量 models.json 做收费档清理。
#   判据与接入闸门同源（is_free_candidate is False = 命中 PAID_PATTERNS 的明确收费档）。
#   保守原则：只移"明确收费"，免费档(True)与未知档(None)一律保留——未知≠收费，
#   存量里大量历史限免档（deepseek-v4.1-flash / spark-x2.6 等）只是没进白名单，不可误删。
#   豁免：本地中继/本地模型必须保留，它们 id 可能碰巧含收费子串（如 550b 无关，但防御性保护）。
PROTECTED_IDS = {"failover-router", "qwen2.5:7b"}

# 🔴 2026-12-13 vendor 字段 → PROVIDERS 条目（供 prune 按厂商判定）
_VENDOR_TO_PV = {}
for _pv in PROVIDERS:
    for _vl in _pv.get("vendor_labels", []) + [_pv.get("key_vendor", "")]:
        if _vl:
            _VENDOR_TO_PV[str(_vl).lower()] = _pv

def prune_paid_models(models):
    """移出明确收费档，返回 (保留列表, 移出清单[(id,vendor,hit)])。不改入参。

    🔴 2026-12-13 升级：优先按「该条目所属厂商」判定（is_free_for_vendor），
       而不是全局 is_free_candidate —— 避免把「某厂商的免费档」误判成收费而误删。
       找不到对应厂商条目时回退全局判定（老厂商行为不变）。
    """
    kept, removed = [], []
    for m in models:
        mid = str(m.get("id", ""))
        if mid.lower() in PROTECTED_IDS:
            kept.append(m)
            continue
        vendor = str(m.get("vendor", ""))
        pv = _VENDOR_TO_PV.get(vendor.lower())
        if pv is not None and pv.get("free_ids"):
            # 新厂商（有精确白名单）→ 按厂商判定；只有明确 False 才移出
            verdict = is_free_for_vendor(mid, pv)
            if verdict is False:
                hit = [p for p in PAID_PATTERNS if p in mid.lower()] or ["never_intake"]
                removed.append((mid, vendor or "?", hit))
                continue
            kept.append(m)  # True 免费 / None 未知 均保留（保守）
            continue
        # 老厂商 → 原全局判定
        verdict = is_free_candidate(mid)
        if verdict is False:  # 明确命中 PAID_PATTERNS
            hit = [p for p in PAID_PATTERNS if p in mid.lower()]
            removed.append((mid, vendor or "?", hit))
        else:
            kept.append(m)  # True 免费 / None 未知 均保留
    return kept, removed

# ============================================================ 🔴 2026-12-13 17:00 实测前欠费探测闸门
# 背景（硅基流动 402 事故）：硅基流动 free_tier=permanent（$0.00/M），但账户此前调付费
#   模型欠费 → 账户级 402 挡住所有请求（含免费模型）。此时目录拉取就失败（跳过），
#   看似「安全」。但隐患是：一旦用户充值还欠费，脚本恢复实测 7 个「永久免费」模型——
#   若白名单混入「伪免费」模型（实际按量计费），实测那一刻就真扣费。
#   根治：实测前先探测该厂商账户是否欠费/是否真正可用。欠费 → 整家跳过实测（不发起
#   任何计费请求）；可用 → 才放行实测。探测本身只用 1 个白名单模型、max_tokens=1，
#   永久免费档不产生账单（$0.00/M），故探测零风险。
# 返回值：(proceed: bool, reason: str)
#   proceed=True  → 账户可用，放行实测
#   proceed=False → 账户欠费/不可用，整家跳过实测（杜绝盲测扣费）

# 账户级欠费特征词（402/403 错误体里常见的计费类提示）
_ARREARAGE_HINTS = ("arreage", "arrears", "arrear", "insufficient", "balance",
                    "quota", "billing", "payment", "paid", "充值", "余额", "欠费", "付费")


def _probe_account_health(chat_url, key, model_id, timeout=15):
    """实测前探测：发 1 个 max_tokens=1 的请求给白名单首模型，判账户是否欠费。

    设计原则：
      · 探测对象 = free_ids 白名单内第一个模型（已确认永久免费 → 不产生账单）。
      · HTTP 200 → 账户可用，放行。
      · HTTP 402/403 且错误体含欠费特征 → 账户欠费，跳过整家实测（安全）。
      · HTTP 401 → key 无效（也跳过，避免反复盲试）。
      · 其它 4xx/5xx → 保守跳过（宁可少实测，不误扣费）。
    永久免费档 $0.00/M，这个探测请求本身零成本；若账户欠费则直接被 402 挡住，
      连探测请求都不会真正调用模型 → 全程不扣费。
    """
    endpoint = chat_url if "chat/completions" in chat_url or chat_url.endswith("/chat") else chat_url.rstrip("/") + "/chat/completions"
    payload = {"model": model_id, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 1}
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(endpoint, data=body,
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            # 200 → 账户可用，永久免费模型不产生账单
            r.read()
            return True, "账户可用（%s 实测 200）" % model_id
    except urllib.error.HTTPError as e:
        try:
            err = e.read().decode("utf-8", "replace").lower()
        except Exception:
            err = ""
        # 401 key 无效
        if e.code == 401:
            return False, "key 无效（401）→ 整家跳过实测"
        # 402/403 欠费 → 账户级计费闸门，跳过
        if e.code in (402, 403):
            if any(h in err for h in _ARREARAGE_HINTS):
                return False, "账户欠费（HTTP %d · %s 特征）→ 整家跳过实测，不盲测" % (e.code, "欠费")
            # 402/403 但非欠费（如 403 Free quota exhausted）→ 也跳过，安全
            return False, "HTTP %d 拒绝（%s）→ 整家跳过实测" % (e.code, err[:40])
        # 其它 4xx/5xx → 保守跳过
        return False, "HTTP %d（%s）→ 保守跳过实测" % (e.code, err[:30])
    except Exception as ex:
        return False, "探测网络异常（%s）→ 保守跳过实测" % str(ex)[:40]


def gate_account_before_test(pv, key, free_ids):
    """🔴 实测前欠费闸门：仅对 free_tier=permanent 厂商启用（它们 $0.00/M，
    探测零风险且探测结果可靠反映账户是否欠费）。

    quota 型（百炼/火山方舟）已有 ROUTER_ALLOW_QUOTA_FREE 开关 + disabled 闸门，
    且其探测本身可能产生赠额度消耗，故不走此闸门（保持原行为）。

    返回 (proceed, reason, probe_model)。proceed=False 时主流程跳过该厂商全部实测。
    """
    # 只对「永久免费」型启用——这类厂商白名单模型 $0.00，探测不扣费
    if pv.get("free_tier") != "permanent":
        return True, "（非 permanent 型，走原逻辑）", None
    ids = list(pv.get("free_ids", ()))
    if not ids:
        return True, "（无 free_ids，走原逻辑）", None
    probe_model = ids[0]   # 用白名单首模型做探测（已确认永久免费，零成本）
    proceed, reason = _probe_account_health(pv["chat"], key, probe_model)
    return proceed, reason, probe_model


def http_test_chat(chat_url, key, model_id, timeout=20):
    """实测模型，返回 (ok: bool, is_reasoning: bool, supports_tools: bool)。

    🔴 2026-12-11：双返回值——推理型需登记 REASONING_MODELS 三处分档，
    老 automation 靠 reasoning_content 判定，新流水线必须继承这一步才能取代它。
    max_tokens=10 时推理模型 content 常空但 reasoning_content 有内容 → 据此判定。

    🔴 2026-12-13 16:50 三返回值 + 实测 tool call（根治「抓到却用不上」）：
      旧版 _base_entry 把 supportsToolCall 写死 False，而 router 的 candidates()
      在 need_tools=True 时执行 `if need_tools and not m.get("supportsToolCall"): continue`
      ——WorkBuddy 几乎每个请求都带 tools，导致新接入模型**全部被踢出候选池**，
      表现为「抓到了、写进 models.json、梯队也登记了，但永远轮不到」。
      现改为带一个最小 tools 定义探测：HTTP 200 即认定支持（模型忽略 tools 也不报错）；
      若 400 且错误文案指向 tools/function，则不带 tools 重试一次，确认模型本身可用后
      标记 supports_tools=False（这样它仍能服务纯文本请求，只是不进 need_tools 队列）。"""
    endpoint = chat_url if "chat/completions" in chat_url or chat_url.endswith("/chat") else chat_url.rstrip("/") + "/chat/completions"

    _probe_tools = [{"type": "function", "function": {
        "name": "probe_fn",
        "description": "capability probe",
        "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
    }}]
    _TOOL_ERR_HINTS = ("tool", "function", "unsupported", "not support", "invalid parameter",
                       "unrecognized", "unknown field")

    def _post(with_tools):
        """返回 (ok, is_reasoning, err_text)。err_text 仅 HTTP 错误时有值。"""
        payload = {"model": model_id,
                   "messages": [{"role": "user", "content": "ping"}],
                   "max_tokens": 10}
        if with_tools:
            payload["tools"] = _probe_tools
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(endpoint, data=body,
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
            method="POST")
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
            return True, is_reasoning, ""
        except urllib.error.HTTPError as e:
            try:
                err = e.read().decode("utf-8", "replace")
            except Exception:
                err = "HTTP %d" % e.code
            return False, False, err
        except Exception as e:
            return False, False, str(e)

    # ① 带 tools 探测（一步同时验可用性 + 工具能力）
    ok, is_reasoning, err = _post(True)
    if ok:
        return True, is_reasoning, True

    # ② 失败：判断是否 tools 相关 → 去掉 tools 重试，区分「模型不可用」与「不支持 tools」
    if err and any(h in err.lower() for h in _TOOL_ERR_HINTS):
        ok2, is_reasoning2, _ = _post(False)
        if ok2:
            return True, is_reasoning2, False

    return False, False, False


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
    # 🔴 2026-12-13 17:20 默认不实测（萧康拍板「彻底不实测，只凭白名单接入」）：
    #   旧默认 no_test=False（实测），实测=真实调用=可能扣费（硅基/百炼均已发生）。
    #   现默认 no_test=True：只按目录+免费白名单接入，不发起任何真实请求 → 零扣费。
    #   要实测必须显式 --test（且账户已确认无欠费），并提示风险。
    no_test = ("--test" not in sys.argv)      # 默认不实测
    if not no_test:
        print("  ⚠️  --test 已启用：将对白名单模型发真实请求（可能扣费，请确认账户无欠费）")
    if "--no-test" in sys.argv:
        print("  （--no-test 与默认行为一致，仅显式声明不实测）")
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
        # 🔴 2026-12-13 停用闸门：厂商若标注 disabled 则整体跳过（不拉目录/不实测）。
        #   用途：百炼这类「赠额度型」机制被证实不可靠（实测本身即可能按量计费），
        #   配置保留以便将来重启，但默认不参与每日体检，杜绝自动抓回。
        if pv.get("disabled"):
            print(f"  ⏸️  [{pv['tag']:10s}] 已停用：{pv.get('disabled_reason', '人工停用')}")
            continue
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
            # 🔴 2026-12-13 17:22 盲接根治：默认不实测模式下，只接「本厂商 free_ids
            #   精确白名单确认免费」的模型；其余一律不接（宁可少接，不误接收费档）。
            #   旧版用 is_excluded（只挡黑名单）→ 把 tokenhub/volcengine 等目录里的
            #   按量计费模型盲接进 models.json，哪天被路由到就扣费（比实测扣费更隐蔽）。
            kept = [i for i in new if is_free_for_vendor(i, pv) is True]
            not_verified = [i for i in new if is_free_for_vendor(i, pv) is not True]
            for i in not_verified:
                pending_unknown.append((pv.get("label") or pv.get("guide", pv["tag"]), i,
                                        "未验证免费（默认不实测，不接）"))
            excluded_n = len(not_verified)
            for i in kept:
                models.append({**_base_entry(pv, i), "id": i, "apiKey": key})
                existing_ids.add(i)
            added += kept
            print(f"  ⚡  [{pv['tag']:10s}] +{len(kept)}（默认不实测·仅接白名单确认免费），"
                  f"未验证拦 {excluded_n}" + (f" ✓ {kept}" if kept and len(kept) <= 6 else ""))
            continue
        # 先过排除名单（实测前拦，省调用）
        new = [i for i in new if not is_excluded(i)]
        # 🔴 2026-12-13 免费闸门升级为「按厂商判定」：
        #   旧全局前缀匹配会串台（qwen3-8b 硅基免费/百炼收费），新 is_free_for_vendor
        #   用本厂商 free_ids 精确白名单，杜绝跨厂商误判。
        free_new = [i for i in new if is_free_for_vendor(i, pv) is True]
        paid_rejected = [i for i in new if is_free_for_vendor(i, pv) is False]
        log_paid_rejected += paid_rejected
        for i in paid_rejected:
            pending_unknown.append((pv.get("label") or pv.get("guide", pv["tag"]), i, "付费档，不接入"))
        if not free_new:
            if new:
                print(f"  ⛔ [{pv['tag']:10s}] 新候选 {len(new)} 个全非已知免费档"
                      f"（收费/未知），按萧康『只加免费模型』全部拒绝，不实测")
            continue
        # 🔴 2026-12-13 17:00 实测前欠费闸门：permanent 型厂商先探测账户是否欠费，
        #   欠费则整家跳过实测（不发起任何计费请求）→ 杜绝「实测=盲测扣费」。
        _gate_ok, _gate_reason, _probe_model = gate_account_before_test(pv, key, pv.get("free_ids", ()))
        if not _gate_ok:
            print(f"  🚫 [{pv['tag']:10s}] 实测前欠费闸门拦下：{_gate_reason}")
            print(f"     → 该厂商 {len(free_new)} 个免费候选本轮不实测、不接入（账户欠费/不可用），")
            print(f"       待充值还欠费后次日体检自动恢复。已登记待申请队列。")
            pending_unknown.append((pv.get("label") or pv.get("guide", pv["tag"]),
                                    _probe_model or "（全厂商）", "账户欠费，实测闸门拦下"))
            skipped += len(free_new)
            continue
        # 串行实测（只测已知免费档）
        passed, hit_fail = [], 0
        added_tools = {}   # {model_id: supports_tools} — 🔴 2026-12-13 实测工具能力，勿再写死
        for i in free_new:
            ok, is_reasoning, supports_tools = http_test_chat(pv["chat"], key, i)
            time.sleep(0.3)
            if ok:
                passed.append(i)
                added_reasoning[i] = is_reasoning
                added_tools[i] = supports_tools
            else:
                hit_fail += 1
                log_failed.append(i)
        for i in passed:
            models.append({**_base_entry(pv, i,
                                        is_reasoning=added_reasoning.get(i, False),
                                        supports_tools=added_tools.get(i, True)),
                           "id": i, "apiKey": key})
            existing_ids.add(i)
        added += passed
        _notool = [i for i in passed if not added_tools.get(i, True)]
        if _notool:
            print(f"     ⚠️ 不支持 tool call（仍接入，仅服务纯文本请求）：{_notool}")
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

# 🔴 2026-12-13 16:50 视觉能力推断（无法靠一次 ping 探测判定，按命名惯例识别）
#   注意：宁可漏判（不标视觉）也不要误判——误标会让纯文本模型收到 image_url 后 400，
#   触发 router 的模态退化分支，反而浪费一轮调度。
#   两类命名都要覆盖：① 关键字命中（vl / vision / omni / 4o / multimodal）
#                    ② 版本号后接 v（glm-4.6v-flash、qwen2.5-vl 之外的 qwen2.5v-xxx）
_VISION_HINTS = ("-vl", "vl-", "vision", "-omni", "omni-", "4o", "multimodal", "-mm-")
# 版本号后紧跟 -v-（如 MiniCPM-V-4.7）或 数字v/数字.数字v（如 glm-4.6v-flash）→ 视觉；
# 大小写由 re.IGNORECASE 覆盖。误伤规避：MiMo-V2.6 / DeepSeek-V4 这类「大写字母 V + 纯版本号」
# 不会命中上面任何分支（-v- 需两侧都有非数字边界；4.6v 是数字 v），保持 False。
_VISION_VER_RE = re.compile(r"(?:[-_]v[-_]\d|[-_]\d+v[-_])|(?:\d+v[-_])|(?:\d+\.\d+v[-_])", re.IGNORECASE)


def _guess_supports_images(model_id):
    s = str(model_id)
    m = s.lower()
    if any(h in m for h in _VISION_HINTS):
        return True
    return bool(_VISION_VER_RE.search(s))


def _base_entry(pv, model_id, is_reasoning=False, supports_tools=True):
    """构造 models.json 条目。

    🔴 2026-12-13 16:50 修正：旧版把 supportsToolCall/supportsReasoning/capabilities
      全部写死 False，导致「抓到却用不上」——router candidates() 在 need_tools 时
      直接跳过 supportsToolCall=False 的模型，而 WorkBuddy 请求几乎都带 tools。
      现改为由实测结果传入（is_reasoning / supports_tools），默认值取宽松侧
      （supports_tools=True）——即便某模型确实不支持，撞一次 400 badreq 会被 classify
      归为 badreq 短暂冷却并换人，不扣费；反过来误标 False 则是永久用不上。
    """
    _vision = _guess_supports_images(model_id)
    return {
        "id": model_id,
        "name": model_id,
        "vendor": pv["key_vendor"],
        "url": pv["chat"],
        "maxInputTokens": 32768,
        "maxOutputTokens": 8192,
        "supportsToolCall": bool(supports_tools),
        "supportsImages": _vision,
        "supportsReasoning": bool(is_reasoning),
        "capabilities": {"reasoning": bool(is_reasoning), "multimodal": _vision,
                         "weak": False, "vendor_stable": False},
    }

if __name__ == "__main__":
    main()
