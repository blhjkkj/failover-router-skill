#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
local_model_scout.py —— 本机本地模型侦察（2026-12-18 萧康拍板新增）
====================================================================
背景：之前装过 qwen2.5:7b（ollama），但 Quadro P620 只有 2GB VRAM、
  实测 3.2 t/s，小到没法用 → 2026-12-18 萧康决定删除。
  但「本机到底适合跑什么本地模型」这个问题没答案。
  本脚本补上这个环节：每天 03:00 自检时探测本机硬件 → 对照模型库
  → 产出「本机本地模型可行性情报」markdown。

设计边界（与 web_intel_scan.py 一致）：
    - 只探测硬件 + 只写情报 md，**绝不**自动安装 ollama / 下载模型 /
      改 models.json。是否装 = 萧康看情报后拍板。
    - 单步失败（WMI 查不到 / 磁盘读不到）只记跳过，不崩整条链。
    - 直连不走系统代理；Python 标准库（psutil 可选、无则降级）。

用法：
    python local_model_scout.py             # 探测 + 产情报 md
    python local_model_scout.py --dry-run   # 只打印，不落盘
"""
import json
import os
import re
import subprocess
import sys
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# ---- 硬件探测 ----

def _run_powershell(cmd, timeout=10):
    """跑 PowerShell 取硬件信息，返回 stdout.strip()；失败返回 None。"""
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
            capture_output=True, text=True, timeout=timeout,
        )
        out = (r.stdout or "").strip()
        return out if out else None
    except Exception:
        return None


def probe_hardware():
    """探测 CPU / RAM / GPU / 磁盘空间。返回 dict。"""
    hw = {"cpu": "", "ram_gb": 0, "gpu": "", "vram_mb": 0,
          "disk_free_gb": 0, "disk_total_gb": 0, "probe_errors": []}

    # CPU
    name = _run_powershell("(Get-CimInstance Win32_Processor).Name")
    if name:
        hw["cpu"] = name.split("\n")[0].strip()
    else:
        hw["probe_errors"].append("CPU 探测失败")

    # RAM
    ram = _run_powershell("[math]::Round((Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory/1GB,1)")
    if ram:
        try:
            hw["ram_gb"] = float(ram)
        except Exception:
            hw["probe_errors"].append("RAM 值解析失败: %s" % ram)

    # GPU（多卡取 VRAM 最大的）
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=8,
        )
        if r.returncode == 0 and r.stdout.strip():
            gpus = []
            for line in r.stdout.strip().split("\n"):
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 2:
                    gpus.append((parts[0], int(parts[1])))
            if gpus:
                # 取 VRAM 最大的
                best = max(gpus, key=lambda x: x[1])
                hw["gpu"] = best[0]
                hw["vram_mb"] = best[1]
    except Exception:
        hw["probe_errors"].append("GPU nvidia-smi 不可用，降级 WMI")
        # 降级：WMI 查显卡名
        name = _run_powershell("(Get-CimInstance Win32_VideoController).Name -join ','")
        if name:
            hw["gpu"] = name.split("\n")[0].strip()

    # 磁盘
    try:
        import shutil
        # 找最大可用盘的 D 盘
        for drive in ["D:\\", "C:\\", "E:\\"]:
            if os.path.exists(drive):
                total, used, free = shutil.disk_usage(drive)
                if free > hw["disk_free_gb"]:
                    hw["disk_free_gb"] = round(free / 1024**3, 1)
                    hw["disk_total_gb"] = round(total / 1024**3, 1)
    except Exception:
        hw["probe_errors"].append("磁盘探测失败")

    return hw


# ---- 模型库：按 VRAM + RAM 判断可行性 ----
# 数据来自公开基准测试（ollama 官方、LM Studio、各模型 README）
# 口径：量化模型（Q4_K_M）、纯文本推理、不计算工具调用延迟

LOCAL_MODEL_DB = [
    # (model_id, params, quant_vram_mb, min_ram_gb, tps_range, notes)
    # tps_range 基于 Quadro P620 级别 GPU 或纯 CPU 推理的实测参考值
    ("qwen2.5:0.5b", "0.5B", 512, 2, "15-25 t/s (GPU) / 8-12 t/s (CPU)",
     "极小·仅适合简单问答/文本补全，中文能力弱"),
    ("qwen2.5:1.5b", "1.5B", 1200, 4, "8-15 t/s (GPU) / 5-8 t/s (CPU)",
     "小·基础对话可用，推理能力有限"),
    ("qwen2.5:3b", "3B", 2200, 6, "5-10 t/s (GPU) / 3-5 t/s (CPU)",
     "中小·中文日常可用，但 P620 2GB VRAM 跑不动"),
    ("qwen2.5:7b", "7B", 4400, 8, "3-5 t/s (GPU 2GB) / 1-2 t/s (CPU)",
     "中·P620 2GB VRAM 实测 3.2 t/s（太慢），需 CPU 推理才可用"),
    ("llama3.2:1b", "1B", 800, 2, "12-20 t/s (GPU) / 6-10 t/s (CPU)",
     "极小·英文为主，中文弱"),
    ("llama3.2:3b", "3B", 2000, 6, "4-8 t/s (GPU) / 2-4 t/s (CPU)",
     "中小·英文可用，中文有限"),
    ("gemma2:2b", "2B", 1600, 4, "6-12 t/s (GPU) / 4-6 t/s (CPU)",
     "小·谷歌轻量，中英混合可用"),
    ("phi3:mini", "3.8B", 2400, 6, "4-8 t/s (GPU) / 2-4 t/s (CPU)",
     "中小·微软轻量，推理能力较好"),
    ("mistral:7b", "7B", 4100, 8, "3-5 t/s (GPU 2GB) / 1-2 t/s (CPU)",
     "中·Mistral 经典，P620 跑不动"),
    ("tinyllama:1.1b", "1.1B", 700, 2, "15-25 t/s (GPU) / 8-12 t/s (CPU)",
     "极小·超快但能力极弱"),
    ("stablelm2:1.6b", "1.6B", 1100, 2, "10-18 t/s (GPU) / 5-8 t/s (CPU)",
     "小·稳定性好但能力有限"),
]


def assess_models(hw):
    """根据硬件判断哪些模型可行。返回 (recommended, marginal, impossible)。"""
    rec = []  # 推荐（VRAM 够 或 CPU 推理可接受）
    mar = []  # 勉强（VRAM 不够但 RAM 够、CPU 推理慢）
    imp = []  # 不可行（硬件不够）

    for model_id, params, quant_vram, min_ram, tps_range, notes in LOCAL_MODEL_DB:
        # 判断 VRAM 是否够跑量化模型
        vram_ok = hw["vram_mb"] >= quant_vram
        # 判断 RAM 是否够
        ram_ok = hw["ram_gb"] >= min_ram
        # 纯 CPU 推理：RAM 够就行，但慢

        entry = {
            "id": model_id, "params": params,
            "quant_vram_mb": quant_vram, "min_ram_gb": min_ram,
            "tps_range": tps_range, "notes": notes,
        }

        if vram_ok and ram_ok:
            # GPU 能跑
            entry["verdict"] = "✅ GPU 可跑"
            rec.append(entry)
        elif ram_ok:
            # GPU 不行但 CPU 能跑
            entry["verdict"] = "⚠️ 仅 CPU（慢）"
            mar.append(entry)
        else:
            # 硬件不够
            entry["verdict"] = "❌ 硬件不足"
            imp.append(entry)

    return rec, mar, imp


# ---- 报告生成 ----

def known_out_dir():
    try:
        mf = os.environ.get("ROUTER_MODELS_FILE") or os.path.join(
            os.path.expanduser("~"), ".workbuddy", "models.json")
        return os.path.dirname(mf)
    except Exception:
        return os.path.expanduser("~")


def build_report(hw, rec, mar, imp):
    """产 markdown 情报报告。"""
    today = time.strftime("%Y-%m-%d")
    lines = [
        "# 本机本地模型可行性情报（%s）" % today,
        "",
        "> 每天 03:00 自检时自动探测本机硬件 → 对照模型库 → 判断适合跑什么本地模型。",
        "> **绝不**自动安装 ollama / 下载模型 / 改 models.json——是否装 = 萧康看情报后拍板。",
        "",
        "## 本机硬件",
        "",
        "| 项目 | 值 |",
        "|---|---|",
        "| CPU | %s |" % (hw["cpu"] or "未知"),
        "| RAM | %.1f GB |" % hw["ram_gb"],
        "| GPU | %s |" % (hw["gpu"] or "无独显"),
        "| VRAM | %d MB |" % hw["vram_mb"],
        "| 磁盘可用 | %.1f GB / %.1f GB |" % (hw["disk_free_gb"], hw["disk_total_gb"]),
    ]

    if hw["probe_errors"]:
        lines += ["", "### 探测异常", ""]
        for e in hw["probe_errors"]:
            lines.append("- ⚠️ %s" % e)

    lines += [
        "",
        "## 推荐模型（GPU 可跑）",
        "",
    ]

    if rec:
        lines += ["| 模型 | 参数 | 量化 VRAM | 最低 RAM | 速度参考 | 说明 |",
                  "|---|---|---|---|---|---|"]
        for e in rec:
            lines.append("| %s | %s | %d MB | %d GB | %s | %s |" % (
                e["id"], e["params"], e["quant_vram_mb"], e["min_ram_gb"],
                e["tps_range"], e["notes"]))
    else:
        lines.append("_无 GPU 可跑的模型（VRAM 不足）_")

    lines += [
        "",
        "## 勉强可跑（仅 CPU，慢）",
        "",
    ]

    if mar:
        lines += ["| 模型 | 参数 | 量化 VRAM | 最低 RAM | 速度参考 | 说明 |",
                  "|---|---|---|---|---|---|"]
        for e in mar:
            lines.append("| %s | %s | %d MB | %d GB | %s | %s |" % (
                e["id"], e["params"], e["quant_vram_mb"], e["min_ram_gb"],
                e["tps_range"], e["notes"]))
    else:
        lines.append("_无 CPU 可跑的模型（RAM 不足）_")

    lines += [
        "",
        "## 不可行（硬件不足）",
        "",
    ]

    if imp:
        lines += ["| 模型 | 参数 | 量化 VRAM | 最低 RAM | 速度参考 | 说明 |",
                  "|---|---|---|---|---|---|"]
        for e in imp:
            lines.append("| %s | %s | %d MB | %d GB | %s | %s |" % (
                e["id"], e["params"], e["quant_vram_mb"], e["min_ram_gb"],
                e["tps_range"], e["notes"]))

    lines += [
        "",
        "## 行动建议",
        "",
    ]

    # 根据硬件给建议
    if hw["vram_mb"] >= 6000:
        lines.append("- ✅ 你的 GPU VRAM 充足，可跑 7B-13B 级量化模型，建议 ollama + qwen2.5:7b")
    elif hw["vram_mb"] >= 4000:
        lines.append("- ⚠️ GPU VRAM 勉强够 7B 量化，但 P620 级别实测 3.2 t/s 太慢，建议 1.5B-3B 级或纯 CPU")
    elif hw["vram_mb"] >= 2000:
        lines.append("- ⚠️ GPU VRAM 仅 2GB，7B 级跑不动（需 4.4GB+）。可选：1B-1.5B 级 GPU 跑（快但弱），"
                     "或 3B-7B 级纯 CPU 推理（32GB RAM 够，但慢 3-8 t/s）")
    else:
        lines.append("- ❌ 无独显或 VRAM < 2GB，建议纯 CPU 推理（1B-3B 级）或直接用云端免费 API")

    lines += [
        "",
        "## 安装 ollama（如需）",
        "",
        "```powershell",
        "# 1. 下载 ollama for Windows",
        "winget install Ollama.Ollama",
        "# 或手动下载 https://ollama.com/download",
        "",
        "# 2. 安装后启动服务",
        "ollama serve",
        "",
        "# 3. 拉取模型（以 qwen2.5:1.5b 为例）",
        "ollama pull qwen2.5:1.5b",
        "",
        "# 4. 测试",
        "curl http://127.0.0.1:11434/api/generate -d '{\"model\":\"qwen2.5:1.5b\",\"prompt\":\"你好\"}'",
        "```",
        "",
        "---",
        "_情报由 local_model_scout.py 自动生成 · 绝不自动安装/改 models.json_",
        "",
    ]

    return "\n".join(lines)


# ---- 主流程 ----

def run(dry_run=False):
    print("=== 本机本地模型侦察 ===")

    # 探测硬件
    print("[1/3] 探测本机硬件…")
    hw = probe_hardware()
    print("  CPU: %s" % (hw["cpu"] or "未知"))
    print("  RAM: %.1f GB" % hw["ram_gb"])
    print("  GPU: %s (%d MB VRAM)" % (hw["gpu"] or "无独显", hw["vram_mb"]))
    print("  磁盘: %.1f GB 可用 / %.1f GB 总" % (hw["disk_free_gb"], hw["disk_total_gb"]))
    if hw["probe_errors"]:
        for e in hw["probe_errors"]:
            print("  ⚠️ %s" % e)

    # 评估模型
    print("[2/3] 对照模型库评估…")
    rec, mar, imp = assess_models(hw)
    print("  ✅ GPU 可跑: %d 个" % len(rec))
    print("  ⚠️ 仅 CPU: %d 个" % len(mar))
    print("  ❌ 不可行: %d 个" % len(imp))

    # 产报告
    print("[3/3] 生成情报报告…")
    report = build_report(hw, rec, mar, imp)

    if dry_run:
        print("\n--- DRY RUN（不落盘）---")
        print(report)
        return

    out_dir = known_out_dir()
    # 输出到模型变更日志目录（与 web_intel_scan 一致）
    log_dir = os.path.join(out_dir, "模型变更日志")
    os.makedirs(log_dir, exist_ok=True)
    today = time.strftime("%Y-%m-%d")
    out_file = os.path.join(log_dir, "local_model_scout_%s.md" % today)
    with open(out_file, "w", encoding="utf-8") as f:
        f.write(report)
    print("  ✅ 情报已落盘: %s" % out_file)


if __name__ == "__main__":
    dry = "--dry-run" in sys.argv
    run(dry_run=dry)