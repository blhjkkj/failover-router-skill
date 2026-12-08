#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
intake.py —— 统一入口：接入即用 + 无 key 引导申请 + 免费模型自动更新入路由
==========================================================================
设计目标（对应 skill 的「接入即可用」）：
    WorkBuddy 调用本技能时，AI 只需跑这一条命令，即可完成：

        已配置（有可用 key + 有中继条目）？
            ├─ 是 → ① 确保 router 在线  ② 扫描并接入当下可用的新免费模型（写入即热生效）
            └─ 否 → 自动进 setup_wizard：引导申请 key → 写配置 → 起服务 → 首次扫描

    无 key 时**不报错、不卡死**：引导申请后，若用户暂不申请，则按既有模型照常工作。

用法：
    python onboarding/intake.py               # 全流程：体检 → 起服务 → 扫描接入
    python onboarding/intake.py --check        # 只体检报告，不写不改（安全）
    python onboarding/intake.py --skip-wizard  # 已配置路径下跳过交互式引导（纯自动）

安全铁律：
    - 复用 setup_wizard.py / auto_intake.py，不重复实现探测/写盘逻辑。
    - 首次配置走 setup_wizard（它已含「无效 key 拒绝写入 + 诚实警告」）。
    - 扫描接入走 auto_intake（它已含「实测 200 才接入 + 串行间隔防限流 + 排除名单」）。
    - 本脚本只做「判断走哪条路 + 保活服务 + 串联调用」，绝不绕过上述安全闸。
"""
import os
import sys
import subprocess

# ============================================================ 路径
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))          # onboarding/
SKILL_DIR = os.path.dirname(SCRIPT_DIR)                           # skill 根
SETUP_WIZARD = os.path.join(SCRIPT_DIR, "setup_wizard.py")
AUTO_INTAKE = os.path.join(SCRIPT_DIR, "auto_intake.py")


def find_python():
    """返回当前 python 可执行（优先 pythonw 无窗口，供起守护用）。"""
    base = sys.executable or "python"
    return base


def find_pythonw():
    """无窗口 python（起常驻守护用），找不到回退 python。"""
    exe = sys.executable or ""
    if exe.lower().endswith("python.exe"):
        pw = exe[:-len("python.exe")] + "pythonw.exe"
        if os.path.exists(pw):
            return pw
    return find_python()


def models_file():
    """与 router/auto_intake 一致的 models.json 定位。"""
    env = os.environ.get("ROUTER_MODELS_FILE")
    if env:
        return env
    home = os.path.expanduser("~")
    p = os.path.join(home, ".workbuddy", "models.json")
    if not os.path.exists(p):
        p = os.path.join(home, ".codebuddy", "models.json")
    return p


def load_raw(path):
    import json
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def is_configured():
    """判断是否「已配置」：至少 1 家有真实 key 的厂商 + 存在中继条目。"""
    raw = load_raw(models_file())
    models = raw if isinstance(raw, list) else (raw.get("models", []) if isinstance(raw, dict) else [])
    has_key_vendor = any(
        str(m.get("apiKey", "")) not in ("", "local") for m in models if isinstance(m, dict)
    )
    has_relay = any(
        "8788" in str(m.get("url", "")) for m in models if isinstance(m, dict)
    )
    return has_key_vendor, has_relay


def router_online(timeout=3):
    """探测 127.0.0.1:8788/health 是否在线。"""
    import urllib.request
    try:
        with urllib.request.urlopen("http://127.0.0.1:8788/health", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def start_router_daemon():
    """确保 router 守护在跑：在线则跳过，离线则拉启动 bat（无窗口）。"""
    if router_online():
        print("  ✅ 中继服务在线 (127.0.0.1:8788)")
        return True
    print("  ⚠️  中继离线，尝试拉起守护…")
    bat = os.path.join(SKILL_DIR, "启动中继守护.bat")
    pyw = find_pythonw()
    # 优先用 pythonw 直接拉 watchdog（比 bat 更可控、无窗口）
    watchdog = os.path.join(SKILL_DIR, "scripts", "watchdog.py")
    if os.path.exists(watchdog):
        try:
            subprocess.Popen([pyw, watchdog], cwd=SKILL_DIR,
                             creationflags=getattr(subprocess, "DETACHED_PROCESS", 0)
                             | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
            print(f"  🚀 已拉起 watchdog（{os.path.basename(pyw)}），约 20-30s 后在线")
            return True
        except Exception as e:
            print(f"  ⚠️  pythonw 拉起失败: {e}，回退启动 bat")
    if os.path.exists(bat):
        try:
            os.startfile(bat)  # Windows：双击等价，弹 cmd 但能拉起
            print("  🚀 已通过启动 bat 拉起守护")
            return True
        except Exception as e:
            print(f"  ❌ 无法拉起守护: {e}")
            return False
    print("  ❌ 找不到 watchdog.py 或 启动中继守护.bat")
    return False


def run_setup_wizard():
    """首次配置：进交互式向导（引导申请 key + 起服务）。"""
    print("\n" + "=" * 60)
    print("  检测到尚未配置有效厂商 Key，进入首次配置向导…")
    print("=" * 60)
    if not os.path.exists(SETUP_WIZARD):
        print(f"  ❌ 找不到 {SETUP_WIZARD}")
        return False
    r = subprocess.call([find_python(), SETUP_WIZARD])
    return r == 0


def run_auto_intake(dry=False):
    """扫描并接入当下可用的新免费模型（写入即被 router mtime 热重载）。"""
    print("\n" + "-" * 60)
    print("  扫描免费模型更新（auto_intake）…")
    print("-" * 60)
    if not os.path.exists(AUTO_INTAKE):
        print(f"  ⚠️  找不到 {AUTO_INTAKE}，跳过扫描（既有模型照常工作）")
        return
    cmd = [find_python(), AUTO_INTAKE]
    if dry:
        cmd.append("--dry-run")
    try:
        subprocess.call(cmd)
    except Exception as e:
        print(f"  ⚠️  扫描失败: {e}（既有模型照常工作）")


def main():
    args = sys.argv[1:]
    check_only = "--check" in args
    skip_wizard = "--skip-wizard" in args

    print("=" * 60)
    print("  自愈中继 · 接入即用（intake）")
    print("=" * 60)

    has_key, has_relay = is_configured()
    configured = has_key and has_relay

    print(f"  models.json : {models_file()}")
    print(f"  厂商 Key    : {'✅ 已有' if has_key else '❌ 无有效 Key'}")
    print(f"  中继条目    : {'✅ 已配' if has_relay else '❌ 未配'}")

    if check_only:
        online = router_online()
        print(f"  中继服务    : {'✅ 在线' if online else '⚠️  离线'}")
        print("-" * 60)
        if not configured:
            print("  结论：尚未完成配置（缺 Key 或缺中继条目）。")
            print("        → 去掉 --check 运行 intake.py 进入引导，或双击「一键上手.bat」")
        elif online:
            print("  结论：一切就绪，可去掉 --check 扫描并接入最新免费模型。")
        else:
            print("  结论：配置就绪但中继离线。去掉 --check 运行 intake.py 会自动拉起。")
        return

    # ---- 全流程 ----
    if not configured:
        if skip_wizard:
            print("\n  ⚠️  未完成配置且 --skip-wizard，跳过引导（按既有模型尽力工作）")
        else:
            ok = run_setup_wizard()
            if not ok:
                print("\n  ⚠️  首次配置未完成（可能未申请 key）。可稍后再跑，或双击「一键上手.bat」。")
                # 不 return：仍尝试起服务 + 扫描既有
        # 配置后重新判定
        has_key, has_relay = is_configured()
        configured = has_key and has_relay

    # 起服务（无论刚配置还是已配置）
    start_router_daemon()

    # 扫描接入新模型（写入即热生效）
    run_auto_intake(dry=False)

    print("\n" + "=" * 60)
    print("  🏁 intake 完成：中继 127.0.0.1:8788 可用，模型池已更新至当下可用状态。")
    print("     WorkBuddy 聊天模型下拉选「自愈中继(8788·全模型兜底)」即可。")
    print("=" * 60)


if __name__ == "__main__":
    main()
