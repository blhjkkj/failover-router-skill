#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
key_setup.py —— 申请向导：交互式把免费模型 + API Key 写入 models.json
===========================================================
用法：
    python key_setup.py              # 交互式添加一个模型
    python key_setup.py --test       # 添加后立刻自测（打一次 chat/completions）
    python key_setup.py --list       # 列出当前 models.json 已有模型

安全：本脚本只写你指定的 models.json，不写任何 key 到日志/屏幕之外的持久位置。
      中继条目（failover-router）自动保留，不会被覆盖。

🔴 三个 models.json 并存（见 SKILL.md）：
    C:\\Users\\<你>\\.workbuddy\\models.json    ← 桌面端读这个（顶层【数组】）
    C:\\Users\\<你>\\.codebuddy\\models.json    ← CLI 读这个（顶层 {"models":[...]}）
    改错文件=白干！本脚本默认操作桌面端那份。
"""
import json
import os
import sys
import urllib.request
import urllib.error

# ---------------------------------------------------------------- 路径
def default_models_file():
    """默认桌面端 models.json（顶层数组）。可用 ROUTER_MODELS_FILE 覆盖。"""
    env = os.environ.get("ROUTER_MODELS_FILE")
    if env:
        return env
    home = os.path.expanduser("~")
    p = os.path.join(home, ".workbuddy", "models.json")
    if not os.path.exists(p):
        # 兜底：老路径
        p = os.path.join(home, ".codebuddy", "models.json")
    return p

# ---------------------------------------------------------------- 读写
def load_models(path):
    """读取并归一化为 list。兼容顶层 list 与 {"models":[...]}。"""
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
    """写回。保持原顶层格式（list 或 {"models":[...]}）。"""
    # 若原文件是 dict 格式，恢复 dict 包装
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

# ---------------------------------------------------------------- 自测
def test_key(url, api_key, model_id):
    """直连打一次，确认 key 有效。返回 (ok, status, msg)。"""
    endpoint = url.rstrip("/") + "/chat/completions"
    body = json.dumps({
        "model": model_id,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 8,
    }).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return (True, resp.status, "200 OK，key 有效：" + str(data.get("model", model_id)))
    except urllib.error.HTTPError as e:
        err = e.read().decode("utf-8", errors="replace")[:200]
        return (False, e.code, f"HTTP {e.code}: {err}")
    except Exception as e:
        return (False, 0, f"网络错误: {e}")

# ---------------------------------------------------------------- 主流程
def main():
    if "--list" in sys.argv:
        path = default_models_file()
        models = load_models(path)
        print(f"\n📄 {path} 共 {len(models)} 条模型：")
        for m in models:
            print(f"  - {m.get('id','?'):40s} {m.get('vendor','?'):20s} {str(m.get('url',''))[:50]}")
        return

    path = default_models_file()
    models = load_models(path)
    print("=" * 56)
    print("  免费模型接入向导（failover-router-skill）")
    print("=" * 56)
    print(f"  目标文件: {path}")
    print(f"  现有模型: {len(models)} 条")
    print()

    # 中继条目保障
    relay_ids = [m.get("id") for m in models if "8788" in str(m.get("url", ""))]
    if not relay_ids:
        print("  ⚠️ 未发现中继条目（failover-router）。请先按 SKILL.md 第 3 步加入。")
    print()

    model_id = input("① 模型 id（真实模型名，如 glm-4.7-flash）: ").strip()
    if not model_id:
        print("  ❌ 模型 id 必填"); return
    name = input("② 显示名（如 智谱GLM-4.7-Flash）: ").strip() or model_id
    vendor = input("③ 厂商（如 zhipu/siliconflow/qianfan）: ").strip() or "custom"
    url = input("④ OpenAI 兼容端点（如 https://api.z.ai/api/paas/v4）: ").strip()
    if not url:
        print("  ❌ 端点必填"); return
    api_key = input("⑤ API Key: ").strip()
    if not api_key:
        print("  ❌ API Key 必填"); return
    max_in = input(f"⑥ maxInputTokens [32768]: ").strip() or "32768"
    tool = input("⑦ 支持工具调用? [y/N]: ").strip().lower() == "y"
    img = input("⑧ 支持图像? [y/N]: ").strip().lower() == "y"

    entry = {
        "id": model_id,
        "name": name,
        "vendor": vendor,
        "url": url,
        "apiKey": api_key,
        "maxInputTokens": int(max_in),
        "maxOutputTokens": 8192,
        "supportsToolCall": tool,
        "supportsImages": img,
        "supportsReasoning": False,
        "capabilities": {"reasoning": False, "multimodal": img, "weak": False, "vendor_stable": False},
    }

    # 去重：同 id 覆盖
    new_models = [m for m in models if m.get("id") != model_id]
    new_models.append(entry)
    save_models(path, new_models)
    print(f"\n  ✅ 已写入 {path}（{len(new_models)} 条）")

    # 可选自测
    if "--test" in sys.argv:
        print("\n  🔍 自测中（打一次 /chat/completions）...")
        ok, status, msg = test_key(url, api_key, model_id)
        print(f"  {'✅' if ok else '❌'} {msg}")
        if not ok:
            print("  💡 401/403=key错或类型错；400=模型名错；429=限流/额度（查 PROVIDERS.md）")

    print("\n  下一步：在 WorkBuddy 聊天模型下拉框选「自愈中继(8788)」即可使用。")

if __name__ == "__main__":
    main()
