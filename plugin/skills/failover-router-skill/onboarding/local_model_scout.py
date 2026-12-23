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

# 🔴 2026-12-23 无窗化补漏（萧康报「工作中一闪即逝的 PowerShell 黑框」根因）：
#   本脚本由 RouterAutoHeal 计划任务（pythonw，无控制台）后台拉起，
#   但它 spawn 的 powershell/nvidia-smi 是 console 程序——不带 CREATE_NO_WINDOW
#   时 Windows 会为子进程自动分配一个新控制台，即用户看到的那一瞬黑框。
#   跨平台兜底：非 Windows 上 CREATE_NO_WINDOW 不存在，getattr 取 0 不影响行为。
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# ---- 硬件探测 ----

def _run_powershell(cmd, timeout=10):
    """跑 PowerShell 取硬件信息，返回 stdout.strip()；失败返回 None。"""
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
            capture_output=True, text=True, timeout=timeout,
            creationflags=CREATE_NO_WINDOW,  # 🔴 无窗化：父 pythonw 无控制台，防 powershell 弹黑框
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
            creationflags=CREATE_NO_WINDOW,  # 🔴 无窗化：nvidia-smi 是 console 程序，防弹黑框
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
    # (model_id, params, quant_vram_mb, min_ram_gb, tps_range, notes, release_year, accel_hint)
    # accel_hint: 加速说明（CPU 指令集 / GPU 后端）
    # release_year: 2025 年及以后 = 持续有优化版推出，自检重点盯
    ("qwen2.5:0.5b", "0.5B", 512, 2, "15-25 t/s (GPU) / 8-12 t/s (CPU)",
     "极小·仅适合简单问答/文本补全，中文能力弱", 2024, "AVX2/AVX512"),
    ("qwen2.5:1.5b", "1.5B", 1200, 4, "8-15 t/s (GPU) / 5-8 t/s (CPU)",
     "小·基础对话可用，推理能力有限", 2024, "AVX2/AVX512"),
    ("qwen2.5:3b", "3B", 2200, 6, "5-10 t/s (GPU) / 3-5 t/s (CPU)",
     "中小·中文日常可用，但 P620 2GB VRAM 跑不动", 2024, "AVX2/AVX512"),
    ("qwen2.5:7b", "7B", 4400, 8, "3-5 t/s (GPU 2GB) / 1-2 t/s (CPU)",
     "中·P620 2GB VRAM 实测 3.2 t/s（太慢），需 CPU 推理才可用", 2024, "AVX512(快)/AVX2(中)"),
    ("llama3.2:1b", "1B", 800, 2, "12-20 t/s (GPU) / 6-10 t/s (CPU)",
     "极小·英文为主，中文弱", 2024, "AVX2/AVX512"),
    ("llama3.2:3b", "3B", 2000, 6, "4-8 t/s (GPU) / 2-4 t/s (CPU)",
     "中小·英文可用，中文有限", 2024, "AVX2/AVX512"),
    ("gemma2:2b", "2B", 1600, 4, "6-12 t/s (GPU) / 4-6 t/s (CPU)",
     "小·谷歌轻量，中英混合可用", 2024, "AVX2/AVX512"),
    ("phi3:mini", "3.8B", 2400, 6, "4-8 t/s (GPU) / 2-4 t/s (CPU)",
     "中小·微软轻量，推理能力较好", 2024, "AVX2/AVX512"),
    ("mistral:7b", "7B", 4100, 8, "3-5 t/s (GPU 2GB) / 1-2 t/s (CPU)",
     "中·Mistral 经典，P620 跑不动", 2023, "AVX512(快)/AVX2(中)"),
    ("tinyllama:1.1b", "1.1B", 700, 2, "15-25 t/s (GPU) / 8-12 t/s (CPU)",
     "极小·超快但能力极弱", 2023, "AVX2/AVX512"),
    ("stablelm2:1.6b", "1.6B", 1100, 2, "10-18 t/s (GPU) / 5-8 t/s (CPU)",
     "小·稳定性好但能力有限", 2023, "AVX2/AVX512"),
    # ---- 2025 年及以后：持续有优化版推出，自检重点盯 ----
    ("qwen3:4b", "4B", 2600, 6, "6-10 t/s (GPU) / 4-6 t/s (CPU)",
     "中小·Qwen3 新一代，推理增强（思考模式），中文优秀", 2025, "AVX512(快)/AVX2(中)"),
    ("qwen3:1.7b", "1.7B", 1050, 4, "10-15 t/s (GPU) / 6-10 t/s (CPU)",
     "小·Qwen3 轻量版，性价比最高（中文+推理）", 2025, "AVX512(快)/AVX2(中)"),
    ("gemma3:4b-it", "4B", 2400, 6, "5-8 t/s (GPU) / 3-5 t/s (CPU)",
     "中小·谷歌 Gemma3 新一代，多模态（文本+图像），中文可用", 2025, "AVX2/AVX512"),
    ("llama4:scout-17b", "17B MoE", 8500, 16, "2-4 t/s (GPU 2GB 需量化) / 1-2 t/s (CPU)",
     "大·Meta Llama4 Scout MoE，激活仅 3B 实际推理快，中文一般", 2025, "需 16GB+ RAM 或 8GB VRAM"),
]


def assess_models(hw, cpu_accel=""):
    """根据硬件判断哪些模型可行。返回 (recommended, marginal, impossible)。"""
    rec = []  # 推荐（VRAM 够 或 CPU 推理可接受）
    mar = []  # 勉强（VRAM 不够但 RAM 够、CPU 推理慢）
    imp = []  # 不可行（硬件不够）

    for model_id, params, quant_vram, min_ram, tps_range, notes, release_year, accel_hint in LOCAL_MODEL_DB:
        # 判断 VRAM 是否够跑量化模型
        vram_ok = hw["vram_mb"] >= quant_vram
        # 判断 RAM 是否够
        ram_ok = hw["ram_gb"] >= min_ram
        # 纯 CPU 推理：RAM 够就行，但慢

        # CPU 加速判定：根据本机指令集和模型需要的加速类型
        cpu_accel_tag = ""
        if "AVX512(快)" in accel_hint and "AVX512" in cpu_accel:
            cpu_accel_tag = "CPU 加速: AVX512 ✓"
        elif "AVX2(中)" in accel_hint and "AVX2" in cpu_accel:
            cpu_accel_tag = "CPU 加速: AVX2 ✓"
        elif "AVX2" in accel_hint and "AVX2" in cpu_accel:
            cpu_accel_tag = "CPU 加速: AVX2 ✓"
        elif "AVX512" in accel_hint and "AVX512" in cpu_accel:
            cpu_accel_tag = "CPU 加速: AVX512 ✓"
        elif ram_ok and not vram_ok:
            cpu_accel_tag = "CPU: 仅 SSE4.2（较慢）"
        # 2025 年及以后的模型重点标注
        new_tag = " 🆕" if release_year >= 2025 else ""

        entry = {
            "id": model_id, "params": params,
            "quant_vram_mb": quant_vram, "min_ram_gb": min_ram,
            "tps_range": tps_range, "notes": notes,
            "release_year": release_year, "accel_hint": accel_hint,
            "cpu_accel_tag": cpu_accel_tag, "new_tag": new_tag,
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


def probe_cpu_accel(cpu_name=""):
    """探测 CPU 支持的 SIMD 指令集（决定纯 CPU 推理速度）。

    返回字符串，如 "AVX2,AVX,SSE4.2"。
    路径 1：pwsh(.NET Core) 的 System.Runtime.Intrinsics（最准）
    路径 2：按 CPU 型号名启发式推断（兜底，保守）
    """
    # ---- 路径 1：.NET intrinsics ----
    ps = (
        "try {"
        " $f=@();"
        " if([System.Runtime.Intrinsics.X86.Avx512F]::IsSupported){$f+='AVX512'};"
        " if([System.Runtime.Intrinsics.X86.Avx2]::IsSupported){$f+='AVX2'};"
        " if([System.Runtime.Intrinsics.X86.Avx]::IsSupported){$f+='AVX'};"
        " if([System.Runtime.Intrinsics.X86.Sse42]::IsSupported){$f+='SSE4.2'};"
        " $f -join ','"
        "} catch { '' }"
    )
    for exe in ("pwsh", "powershell"):
        out = _run_powershell(ps, timeout=12)
        if out and ("AVX" in out or "SSE" in out):
            return out.strip()
        if exe == "powershell":
            break

    # ---- 路径 2：型号名启发式 ----
    name = (cpu_name or "").upper()
    flags = ["SSE4.2"]
    # Zen 2 及以后 / Intel Haswell 及以后 都有 AVX2
    zen2_plus = re.search(r"RYZEN\s*(?:[3579]\s*)?([2-9])\d{3}", name)  # Ryzen 2000+
    intel_haswell_plus = re.search(r"I[3579]-?\s*([4-9])\d{3}", name)
    if zen2_plus or intel_haswell_plus:
        flags.append("AVX2")
        flags.append("AVX")
    # AVX512：Zen4/Zen5(7000/9000 系)、Intel Skylake-SP 及以上部分型号
    if re.search(r"RYZEN\s*(?:[3579]\s*)?[789]\d{3}", name) or "AVX512" in name:
        flags.append("AVX512")
    return ",".join(flags)


# ---- 线上盯梢：ollama.com（2026-12-18 新增·萧康要求「每次自检及时关注优化版」）----
# 背景：静态模型库会过时，而 ollama 上持续有优化版/新量化/新尺寸推出。
# 数据源（实测可用）：
#   https://ollama.com/search?o=newest      → 最新发布的模型家族列表
#   https://ollama.com/library/<name>/tags  → 某家族的全部 tag（=各尺寸+量化版本）
# 铁律：只读页面产情报，绝不 ollama pull / 绝不改 models.json。

WATCH_FAMILIES = [
    # 本机可能跑得动、且社区迭代活跃的家族（按重要性排序）
    "qwen3", "qwen3-coder", "qwen2.5", "gemma3", "gemma3n",
    "llama3.2", "llama4", "phi4", "phi4-mini", "deepseek-r1",
    "smollm2", "granite3.3", "granite4", "mistral", "ministral-3",
    "glm-4.6v", "lfm3", "nemotron-mini", "exaone-deep",
]

_HTTP_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def _http_get(url, timeout=10):
    """直连抓页面（不走系统代理），失败返回 None。"""
    try:
        import urllib.request
        req = urllib.request.Request(url, headers={"User-Agent": _HTTP_UA})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode("utf-8", errors="replace")
    except Exception:
        return None


def fetch_newest_families(limit=40):
    """抓 ollama 最新发布模型家族列表。返回 [name, ...]；失败返回 []。"""
    html = _http_get("https://ollama.com/search?o=newest")
    if not html:
        return []
    names = re.findall(r'href="/library/([a-zA-Z0-9._-]+)"', html)
    out, seen = [], set()
    for n in names:
        if n not in seen:
            seen.add(n)
            out.append(n)
    return out[:limit]


def fetch_family_tags(name):
    """抓某家族的全部 tag（= 尺寸 + 量化版本）。失败返回 []。"""
    html = _http_get("https://ollama.com/library/%s/tags" % name)
    if not html:
        return []
    tags = re.findall(r'/library/%s:([a-zA-Z0-9._-]+)' % re.escape(name), html)
    return sorted(set(tags))


# tag → 参数规模（GB 级粗估），用于判断本机跑不跑得动
_TAG_SIZE_RE = re.compile(r"^(\d+(?:\.\d+)?)b$", re.I)


def tag_param_size(tag):
    """从 tag 解析参数量（B）。如 '1.7b'→1.7，'7b'→7，'latest'→None。"""
    m = _TAG_SIZE_RE.match(tag.split("-")[0] if "-" in tag else tag)
    if m:
        try:
            return float(m.group(1))
        except Exception:
            return None
    return None


def online_watch(state, budget_s=45):
    """线上盯梢：找新模型家族 + 已知家族的新版本/新尺寸。

    返回 dict:
      {new_families: [(name, [tags...], fits)],  # 首次出现、且本机跑得动
       new_tags: {family: [new tag...]},         # 已知家族的新版本
       errors: [...]}
    首次运行只播种，不报新。
    """
    t0 = time.time()
    res = {"new_families": [], "new_tags": {}, "errors": []}

    seen_fam = state.get("seen_families", [])
    seen_tags = state.get("seen_tags", {})
    first_run = not seen_fam

    # --- 1) 最新家族 ---
    newest = fetch_newest_families()
    if not newest:
        res["errors"].append("最新模型列表抓取失败（ollama.com/search 不可达）")
    else:
        new_fam = [n for n in newest if n not in seen_fam]
        # 首次运行只播种
        if not first_run:
            # 只报「本机跑得动」的新家族（最多探 6 个，控时间）
            for n in new_fam[:6]:
                if time.time() - t0 > budget_s:
                    res["errors"].append("线上盯梢超时，剩余新家族未探")
                    break
                tags = fetch_family_tags(n)
                sizes = [s for s in (tag_param_size(t) for t in tags) if s]
                if not sizes:
                    continue
                if min(sizes) <= 8.0:  # 有 ≤8B 的尺寸才值得报
                    res["new_families"].append((n, tags[:12], min(sizes)))
        state["seen_families"] = sorted(set(seen_fam) | set(newest))

    # --- 2) 已知家族的新版本（优化版/新量化）---
    if not first_run:
        for fam in WATCH_FAMILIES:
            if time.time() - t0 > budget_s:
                res["errors"].append("线上盯梢超时，剩余家族未探")
                break
            tags = fetch_family_tags(fam)
            if not tags:
                continue
            old = set(seen_tags.get(fam, []))
            fresh = [t for t in tags if t not in old]
            if old and fresh:
                res["new_tags"][fam] = fresh[:12]
            seen_tags[fam] = sorted(old | set(tags))
    else:
        # 首次播种：只记 watch 家族的现有 tag
        for fam in WATCH_FAMILIES:
            if time.time() - t0 > budget_s:
                break
            tags = fetch_family_tags(fam)
            if tags:
                seen_tags[fam] = tags
    state["seen_tags"] = seen_tags

    return res


# ---- 模型库滚动状态（用于「本次新入库」diff）----

def _state_path():
    return os.path.join(known_out_dir(), "模型变更日志", ".local_model_db_state.json")


def load_db_state():
    try:
        with open(_state_path(), "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_db_state(state):
    try:
        p = _state_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def diff_new_models(state):
    """对比当前模型库与上次状态，返回 (new_ids, state_updated)。

    首次运行（state 为空）只播种、不报「新入库」——避免把整个库当成新货。
    """
    known = state.get("known_ids", [])
    cur_ids = [row[0] for row in LOCAL_MODEL_DB]

    if not known:
        # 首次播种
        state["known_ids"] = sorted(set(cur_ids))
        state["last_scan"] = time.strftime("%Y-%m-%d %H:%M:%S")
        state.setdefault("first_seen", {})
        today = time.strftime("%Y-%m-%d")
        for i in cur_ids:
            state["first_seen"][i] = today
        return [], state

    new_ids = [i for i in cur_ids if i not in known]
    if new_ids:
        state["known_ids"] = sorted(set(known) | set(cur_ids))
        state["last_scan"] = time.strftime("%Y-%m-%d %H:%M:%S")
        state.setdefault("first_seen", {})
        for i in new_ids:
            state["first_seen"][i] = time.strftime("%Y-%m-%d")
    else:
        state["last_scan"] = time.strftime("%Y-%m-%d %H:%M:%S")
    return new_ids, state


# ---- 报告生成 ----

def known_out_dir():
    try:
        mf = os.environ.get("ROUTER_MODELS_FILE") or os.path.join(
            os.path.expanduser("~"), ".workbuddy", "models.json")
        return os.path.dirname(mf)
    except Exception:
        return os.path.expanduser("~")


def build_report(hw, rec, mar, imp, cpu_accel="", new_ids=None, online=None):
    """产 markdown 情报报告。"""
    today = time.strftime("%Y-%m-%d")
    new_ids = new_ids or []
    online = online or {"new_families": [], "new_tags": {}, "errors": []}
    lines = [
        "# 本机本地模型可行性情报（%s）" % today,
        "",
        "> 每天 03:00 自检时自动探测本机硬件 → 线上盯梢 ollama.com → 判断适合跑什么本地模型。",
        "> 模型库持续滚动更新（重点盯 2025 年后有优化版/CPU+内存加速的模型）。",
        "> **绝不**自动安装 ollama / 下载模型 / 改 models.json——是否装 = 萧康看情报后拍板。",
        "",
        "## 本机硬件",
        "",
        "| 项目 | 值 |",
        "|---|---|",
        "| CPU | %s |" % (hw["cpu"] or "未知"),
        "| CPU 指令集 | %s |" % (cpu_accel or "未探明"),
        "| RAM | %.1f GB |" % hw["ram_gb"],
        "| GPU | %s |" % (hw["gpu"] or "无独显"),
        "| VRAM | %d MB |" % hw["vram_mb"],
        "| 磁盘可用 | %.1f GB / %.1f GB |" % (hw["disk_free_gb"], hw["disk_total_gb"]),
    ]

    if hw["probe_errors"]:
        lines += ["", "### 探测异常", ""]
        for e in hw["probe_errors"]:
            lines.append("- ⚠️ %s" % e)

    # ---- 线上盯梢结果（最靠前，因为这是「及时性」核心）----
    lines += ["", "## 📡 线上盯梢（ollama.com）", ""]

    nf = online.get("new_families") or []
    nt = online.get("new_tags") or {}

    if not nf and not nt:
        lines.append("_本轮无新增模型/无新版本（与上次盯梢一致）。_")
    else:
        if nf:
            lines += ["### 🆕 新出现的模型家族（本机跑得动）", "",
                      "| 家族 | 最小尺寸 | 可选 tag | 拉取命令 |",
                      "|---|---|---|---|"]
            for name, tags, minsize in nf:
                best = [t for t in tags if tag_param_size(t)][:6]
                lines.append("| %s | %.1fB | %s | `ollama pull %s:%s` |" % (
                    name, minsize, ", ".join(best) or "-",
                    name, best[0] if best else "latest"))
        if nt:
            lines += ["", "### 🔄 已知家族的新版本/新量化", "",
                      "| 家族 | 新增 tag | 拉取命令 |", "|---|---|---|"]
            for fam, tags in nt.items():
                lines.append("| %s | %s | `ollama pull %s:%s` |" % (
                    fam, ", ".join(tags), fam, tags[0] if tags else "latest"))

    if online.get("errors"):
        lines += ["", "### 盯梢异常", ""]
        for e in online["errors"]:
            lines.append("- ⚠️ %s" % e)

    # ---- 本次新入库（本地静态库）----
    if new_ids:
        lines += ["", "## 🆕 本地模型库新入库", ""]
        for mid in new_ids:
            hit = [r for r in LOCAL_MODEL_DB if r[0] == mid]
            if hit:
                r = hit[0]
                lines.append("- **%s**（%s，%d 年）— %s" % (r[0], r[1], r[6], r[5]))

    lines += [
        "",
        "## 推荐模型（GPU 可跑）",
        "",
    ]

    hdr = ["| 模型 | 参数 | 量化 VRAM | 最低 RAM | 速度参考 | CPU 加速 | 说明 |",
           "|---|---|---|---|---|---|---|"]

    if rec:
        lines += hdr
        for e in rec:
            lines.append("| %s%s | %s | %d MB | %d GB | %s | %s | %s |" % (
                e["id"], e["new_tag"], e["params"], e["quant_vram_mb"], e["min_ram_gb"],
                e["tps_range"], e.get("cpu_accel_tag", "-"), e["notes"]))
    else:
        lines.append("_无 GPU 可跑的模型（VRAM 不足）_")

    lines += [
        "",
        "## 勉强可跑（仅 CPU，慢）",
        "",
    ]

    if mar:
        lines += hdr
        for e in mar:
            lines.append("| %s%s | %s | %d MB | %d GB | %s | %s | %s |" % (
                e["id"], e["new_tag"], e["params"], e["quant_vram_mb"], e["min_ram_gb"],
                e["tps_range"], e.get("cpu_accel_tag", "-"), e["notes"]))
    else:
        lines.append("_无 CPU 可跑的模型（RAM 不足）_")

    lines += [
        "",
        "## 不可行（硬件不足）",
        "",
    ]

    if imp:
        lines += hdr
        for e in imp:
            lines.append("| %s%s | %s | %d MB | %d GB | %s | %s | %s |" % (
                e["id"], e["new_tag"], e["params"], e["quant_vram_mb"], e["min_ram_gb"],
                e["tps_range"], e.get("cpu_accel_tag", "-"), e["notes"]))
    else:
        lines.append("_无_")

    # ---- 重点盯：2025 年后有优化版推出的 ----
    hot = [r for r in LOCAL_MODEL_DB if r[6] >= 2025]
    lines += [
        "",
        "## 🔥 重点跟踪（2025 年后持续迭代，有优化版就推）",
        "",
        "| 模型 | 参数 | 关键卖点 | 加速支持 |",
        "|---|---|---|---|",
    ]
    for r in hot:
        lines.append("| %s | %s | %s | %s |" % (r[0], r[1], r[5], r[7]))

    lines += [
        "",
        "## 行动建议",
        "",
    ]

    # 根据硬件给建议
    if hw["vram_mb"] >= 6000:
        lines.append("- ✅ 你的 GPU VRAM 充足，可跑 7B-13B 级量化模型，建议 ollama + qwen3:4b")
    elif hw["vram_mb"] >= 4000:
        lines.append("- ⚠️ GPU VRAM 勉强够 7B 量化，但实测偏慢，建议 qwen3:1.7b / qwen3:4b（GPU）+ 纯 CPU 兜底")
    elif hw["vram_mb"] >= 2000:
        lines.append("- ⚠️ GPU VRAM 仅 2GB，7B 级跑不动（需 4.4GB+）。可选：1B-2B 级 GPU 跑（快但弱），"
                     "或 3B-4B 级纯 CPU 推理（32GB RAM 够，但慢 3-8 t/s）")
    else:
        lines.append("- ❌ 无独显或 VRAM < 2GB，建议纯 CPU 推理（1B-3B 级）或直接用云端免费 API")

    if "AVX512" in (cpu_accel or ""):
        lines.append("- 🚀 本机 CPU 支持 AVX512，纯 CPU 推理速度可达同代 AVX2 机器的 1.5-2 倍，"
                     "建议优先用 llama.cpp / ollama 的 AVX512 构建版")
    elif "AVX2" in (cpu_accel or ""):
        lines.append("- ⚡ 本机 CPU 支持 AVX2（无 AVX512），CPU 推理可用但比 AVX512 慢约 40-50%；"
                     "建议量化到 Q4_K_M 再用")
    else:
        lines.append("- 🐢 CPU 仅 SSE4.2 级别，纯 CPU 推理极慢，不建议本地跑 3B 以上模型")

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
        "# 3. 拉取模型（以 qwen3:1.7b 为例，2025 新一代中文最优）",
        "ollama pull qwen3:1.7b",
        "",
        "# 4. 测试",
        "curl http://127.0.0.1:11434/api/generate -d '{\"model\":\"qwen3:1.7b\",\"prompt\":\"你好\"}'",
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
    print("[1/5] 探测本机硬件…")
    hw = probe_hardware()
    print("  CPU: %s" % (hw["cpu"] or "未知"))
    print("  RAM: %.1f GB" % hw["ram_gb"])
    print("  GPU: %s (%d MB VRAM)" % (hw["gpu"] or "无独显", hw["vram_mb"]))
    print("  磁盘: %.1f GB 可用 / %.1f GB 总" % (hw["disk_free_gb"], hw["disk_total_gb"]))
    if hw["probe_errors"]:
        for e in hw["probe_errors"]:
            print("  ⚠️ %s" % e)

    # 探测 CPU 指令集（决定纯 CPU 推理速度）
    print("[2/5] 探测 CPU 指令集…")
    cpu_accel = probe_cpu_accel(hw["cpu"])
    print("  指令集: %s" % (cpu_accel or "未探明"))

    # 模型库 diff（本次新入库）
    print("[3/5] 对比模型库滚动状态…")
    state = load_db_state()
    new_ids, state = diff_new_models(state)
    print("  本地库新入库: %d 个 %s" % (len(new_ids), ("→ " + ", ".join(new_ids)) if new_ids else ""))

    # 线上盯梢（ollama.com：新家族 + 新版本）
    print("[4/5] 线上盯梢 ollama.com（新模型/新优化版）…")
    online = online_watch(state)
    print("  新家族: %d 个 %s" % (
        len(online["new_families"]),
        "→ " + ", ".join(f[0] for f in online["new_families"]) if online["new_families"] else ""))
    print("  家族新版本: %d 个 %s" % (
        len(online["new_tags"]),
        "→ " + ", ".join("%s(%d)" % (k, len(v)) for k, v in online["new_tags"].items())
        if online["new_tags"] else ""))
    for e in online["errors"]:
        print("  ⚠️ %s" % e)

    # 评估模型
    rec, mar, imp = assess_models(hw, cpu_accel)
    print("[5/5] 对照模型库评估…")
    print("  ✅ GPU 可跑: %d 个" % len(rec))
    print("  ⚠️ 仅 CPU: %d 个" % len(mar))
    print("  ❌ 不可行: %d 个" % len(imp))

    # 产报告
    print("[5/5] 生成情报报告…")
    report = build_report(hw, rec, mar, imp, cpu_accel, new_ids, online)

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

    # 落盘后再更新滚动状态（避免 dry-run 污染状态）
    save_db_state(state)


if __name__ == "__main__":
    dry = "--dry-run" in sys.argv
    run(dry_run=dry)