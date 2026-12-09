#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
auto_heal.py —— 后台定时自愈：模型池保鲜 + 中继保活（对用户零干扰）
====================================================================
设计目标（对应「出问题时自动切换到可用模型并修复」）：

    交给 Windows 计划任务每天凌晨 03:00 静默跑一次，全程 pythonw 无窗口：

        [1] 轻量体检（每次都跑，近乎零开销）
              ├─ 中继 8788 在线？ 离线 → 复用 watchdog 拉起（不碰核心路由代码）
              └─ 数 models.json 里有 key 的模型条数
        [2] 智能判定是否深度扫描（关键：不在用户等待回答的关键路径上做）
              触发条件（任一）：
                ├─ 距上次深度扫描 > 6 小时（默认，可用 --interval-hours 调）
                ├─ 有 key 的模型 < 5 条（池子快空了）
                └─ 状态文件不存在（首次运行）
              深度扫描 = 调 intake.py --skip-wizard（起服务 + 全量实测接入新模型）
        [3] 全程写 auto_heal.log（5MB 轮转），可追溯

为什么这样设计：
    - 「当场自愈」会把扫描+实测（几十秒~几分钟）塞进用户等回答的关键路径，越修越慢。
    - 放到后台定时跑，模型池在用户没注意时就保鲜了，中继出问题也不影响对话。
    - 只调用现有脚本（intake/watchdog），不重复实现、不改核心路由 —— 低风险。

用法：
    python onboarding/auto_heal.py --check              # 只读体检报告（不拉起、不扫描、不写状态）
    python onboarding/auto_heal.py                      # 正常自愈（计划任务调用这个）
    python onboarding/auto_heal.py --force              # 强制深度扫描一次（手动触发）
    python onboarding/auto_heal.py --interval-hours 6 --min-models 5

安全铁律：
    - --check 绝不写状态文件、不拉服务、不扫描（可放心在任意环境跑）。
    - 深度扫描复用 intake.py → auto_intake.py 的全部安全闸（实测200才接入/串行间隔/排除名单）。
    - 状态文件跟随 models.json 所在目录，不硬编码任何本机路径。
    - 日志 5MB 轮转，保留 3 份，不会撑爆磁盘。
"""
import os
import sys
import json
import time
import subprocess

# ============================================================ 路径（全部相对推导，可移植）
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))       # onboarding/
SKILL_DIR = os.path.dirname(SCRIPT_DIR)                        # skill 根
INTAKE = os.path.join(SCRIPT_DIR, "intake.py")
LOG_FILE = os.path.join(SKILL_DIR, "auto_heal.log")
LOG_MAX = int(os.environ.get("ROUTER_LOG_MAX_MB", "5")) * 1024 * 1024
LOG_KEEP = 3

# 复用 intake 的体检/路径/读取函数（import 不触发其 main，有 __name__ 保护）
sys.path.insert(0, SCRIPT_DIR)
try:
    from intake import router_online, start_router_daemon, models_file, load_raw
    _REUSE_OK = True
except Exception as _e:  # 极端情况下独立降级，不依赖 intake
    _REUSE_OK = False


def log(msg=""):
    """写日志（5MB 轮转，保留 3 份）+ 同步 stdout（手动跑时可见）。"""
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) >= LOG_MAX:
            # .2 <- .1 <- 当前；最老的 .3 丢弃
            for i in range(LOG_KEEP - 1, 0, -1):
                src = LOG_FILE if i == 1 else "%s.%d" % (LOG_FILE, i - 1)
                dst = "%s.%d" % (LOG_FILE, i)
                if os.path.exists(src):
                    try:
                        if os.path.exists(dst):
                            os.remove(dst)
                        os.replace(src, dst)
                    except Exception:
                        pass
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line)
    except Exception:
        pass


def state_file():
    """状态文件跟随 models.json 所在目录；拿不到就退回用户 ~/.workbuddy。"""
    try:
        mf = models_file() if _REUSE_OK else ""
        if mf:
            return os.path.join(os.path.dirname(mf), "auto_heal_state.json")
    except Exception:
        pass
    return os.path.join(os.path.expanduser("~"), ".workbuddy", "auto_heal_state.json")


def load_state():
    try:
        with open(state_file(), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    try:
        p = state_file()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        return True
    except Exception as e:
        log("  ⚠️ 状态文件写入失败: %s" % e)
        return False


def usable_model_count():
    """数 models.json 里有真实 key 的模型条数（apiKey 非空且非 'local'）。"""
    if not _REUSE_OK:
        return -1
    try:
        raw = load_raw(models_file())
        models = raw if isinstance(raw, list) else (
            raw.get("models", []) if isinstance(raw, dict) else [])
        return sum(1 for m in models
                   if isinstance(m, dict)
                   and str(m.get("apiKey", "")) not in ("", "local"))
    except Exception:
        return -1


def need_deep_scan(state, usable, min_models, interval_hours, force):
    """返回 (是否需要, 原因)。"""
    if force:
        return True, "手动 --force 强制"
    last = state.get("last_scan_ts", 0)
    if not last:
        return True, "首次运行，无扫描记录"
    try:
        elapsed_h = (time.time() - float(last)) / 3600.0
    except Exception:
        return True, "扫描时间戳异常"
    if elapsed_h >= interval_hours:
        return True, "距上次 %.1fh ≥ %.1fh" % (elapsed_h, interval_hours)
    if 0 <= usable < min_models:
        return True, "可用模型仅 %d 条 < %d（池子将空）" % (usable, min_models)
    return False, "距上次 %.1fh，可用模型 %d 条 —— 无需扫描" % (elapsed_h, usable)


def run_deep_scan():
    """调 intake.py --skip-wizard：起服务 + 全量实测接入新模型（写入即 mtime 热生效）。"""
    if not os.path.exists(INTAKE):
        log("  ⚠️ 找不到 %s，跳过深度扫描" % INTAKE)
        return False
    exe = sys.executable or "python"
    # 🔴 pythonw 计划任务无控制台，子进程 stdout 走系统 GBK（中文 Windows 默认），
    #    intake/auto_intake 打印的 ✅/❌ emoji 会 UnicodeEncodeError 崩溃。
    #    强制 UTF-8，保证后台静默链（intake → auto_intake）与终端手动跑行为一致。
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        r = subprocess.run(
            [exe, INTAKE, "--skip-wizard"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, timeout=900, cwd=SKILL_DIR, env=env,
        )
        out = (r.stdout or "").strip()
        log("  intake 退出码=%d" % r.returncode)
        if out:
            # 只留尾部关键行，避免日志爆炸
            tail = out[-2000:]
            for ln in tail.splitlines():
                log("    | " + ln[:180])
        return r.returncode == 0
    except subprocess.TimeoutExpired:
        log("  ⚠️ intake 超时（>900s），本轮跳过；下轮再试")
        return False
    except Exception as e:
        log("  ⚠️ intake 执行异常: %s" % e)
        return False


def _opt(args, name, default):
    if name in args:
        i = args.index(name)
        if i + 1 < len(args):
            try:
                return float(args[i + 1])
            except Exception:
                pass
    return default


def main():
    args = sys.argv[1:]
    check_only = "--check" in args
    force = "--force" in args
    interval_hours = _opt(args, "--interval-hours", 6.0)
    min_models = int(_opt(args, "--min-models", 5))

    if not _REUSE_OK:
        log("⚠️ 无法 import intake.py，保活/扫描能力降级；请确认 onboarding/intake.py 存在")

    log("=" * 58)
    log("定时自愈启动" + ("  [--check 只读]" if check_only else
                       ("  [--force 强制扫描]" if force else "")))

    # [1] 轻量体检：中继保活
    online = router_online() if _REUSE_OK else False
    log("[1/3] 中继体检: %s" % ("✅ 在线 (8788)" if online else "⚠️ 离线"))
    if not online:
        if check_only:
            log("  [--check] 仅报告，不拉起")
        elif _REUSE_OK:
            ok = start_router_daemon()
            log("  拉起守护: %s" % ("✅ 已触发" if ok else "⚠️ 失败（等 sentry 3 分钟内补位）"))

    # [1] 模型池计数
    usable = usable_model_count()
    log("  模型池: 有 key 的模型 %s 条" % (usable if usable >= 0 else "未知"))

    # [2] 智能判定
    state = load_state()
    need, why = need_deep_scan(state, usable, min_models, interval_hours, force)
    log("[2/3] 深度扫描判定: %s —— %s" % ("需要" if need else "跳过", why))

    if check_only:
        log("[--check] 完成：未拉服务、未扫描、未写状态")
        log("=" * 58)
        return

    # [3] 按需深度扫描
    if need:
        log("[3/3] 执行深度扫描（后台静默，不影响当前对话）…")
        ok = run_deep_scan()
        if ok:
            state["last_scan_ts"] = time.time()
            state["last_scan_result"] = "ok"
            save_state(state)
            log("  ✅ 深度扫描完成，已记录时间戳（下轮 %g 小时内不再全量扫描）" % interval_hours)
        else:
            state["last_scan_result"] = "failed"
            save_state(state)
            log("  ⚠️ 本轮扫描未成功，未更新时间戳（下轮会重试）")
    else:
        log("[3/3] 轻量体检完成，未触发深度扫描（零干扰）")

    log("=" * 58)


if __name__ == "__main__":
    main()
