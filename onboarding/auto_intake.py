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
    """从 models.json 找某厂商第一条带真实 key 的条目（跳过 local 占位）。"""
    for m in models:
        if m.get("vendor") == vendor_label:
            k = str(m.get("apiKey", ""))
            if k and k not in ("local", ""):
                return k
    return None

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

def http_test_chat(chat_url, key, model_id, timeout=20):
    endpoint = chat_url if "chat/completions" in chat_url or chat_url.endswith("/chat") else chat_url.rstrip("/") + "/chat/completions"
    body = json.dumps({"model": model_id,
                      "messages": [{"role": "user", "content": "ping"}],
                      "max_tokens": 10}).encode("utf-8")
    req = urllib.request.Request(endpoint, data=body,
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read()
            return True
    except urllib.error.HTTPError as e:
        return False
    except Exception:
        return False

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

    if "--list" in sys.argv:
        import collections
        c = collections.Counter(m.get("vendor", "?") for m in models)
        print("\n  厂商分布:")
        for v, n in c.most_common():
            print(f"    - {v:24s} {n}")
        return

    added, skipped, missing_key, catalog_fail = [], 0, [], []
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
        # 串行实测
        passed, hit_fail = [], 0
        for i in new:
            ok = http_test_chat(pv["chat"], key, i)
            time.sleep(0.3)
            if ok:
                passed.append(i)
            else:
                hit_fail += 1
        for i in passed:
            models.append({**_base_entry(pv, i), "id": i, "apiKey": key})
            existing_ids.add(i)
        added += passed
        skipped += hit_fail
        print(f"  ✅  [{pv['tag']:10s}] 新候选 {len(new)} → 实测通过 {len(passed)}，"
              f"拒绝 {hit_fail}（429/403/402 等，不接）" + (f"  ✓ {passed}" if len(passed) <= 6 else ""))

    # 汇总
    print("-" * 60)
    print(f"  本次接入 {len(added)} 条，拒绝 {skipped} 条，目录故障 {len(catalog_fail)} 家。")
    if added:
        if dry:
            print(f"  [DRY-RUN] 未写回。去掉 --dry-run 即写入 {len(added)} 条。")
        else:
            save_models(path, models)
            print(f"  ✅ 已写入 {path}（现 {len(models)} 条）。watchdog 会检测 mtime 变更并热重启。")

    # 缺 key 厂商 → 申请指引（不阻塞）
    if missing_key:
        print("\n  💡 以下厂商尚无 key，需你申请后自动接入（不申请则按既有模型照常工作）：")
        for pv in missing_key:
            print(f"     - {pv['guide']:24s} → 见 onboarding/PROVIDERS.md「{pv['guide']}」")
        print("     申请到 key 后跑 onboarding/key_setup.py 填入，下次调用即自动扫描接入。")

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
