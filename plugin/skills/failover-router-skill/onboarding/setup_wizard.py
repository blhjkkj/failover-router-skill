# -*- coding: utf-8 -*-
"""
setup_wizard.py —— 小白一键引导向导（零门槛上手）
===========================================================
把「申请 key → 写配置 → 起服务 → 验证」压成一条交互式流程。

小白只需做三件事：
  1. 双击「一键上手.bat」（自动探测 Python，无需手动装）
  2. 选一个厂商编号（内置免费厂商清单 + 端点 + 默认模型名）
  3. 粘贴你的 API Key → 向导自动测试、写配置、起中继

本脚本零第三方依赖，纯标准库。不会改动生产 8788 实例之外的任何东西；
中继条目（failover-router）自动保留。

用法：
  python setup_wizard.py            完整向导（推荐小白）
  python setup_wizard.py --list     只看当前 models.json 厂商分布
  python setup_wizard.py --check    只体检环境（不写配置、不起服务）
"""
import json
import os
import sys
import socket
import urllib.request
import urllib.error

# ------------------------------------------------------------------ 厂商预设
# 内置免费厂商清单：只放"国内注册顺 + 免费层真实可用"的，小白不用记端点/模型名。
# key 一律不内置；注册链接指向官方申请页。模型名取实测稳定值。
VENDORS = [
    {
        "key": "zhipu", "name": "智谱 GLM（国内最顺）",
        "url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4.7-flash",
        "reg": "https://open.bigmodel.cn",
        "note": "glm-4.7-flash 永久免费，200K 上下文。控制台→API Keys→新建",
    },
    {
        "key": "sensenova", "name": "商汤日日新（T0 稳定）",
        "url": "https://token.sensenova.cn/v1",
        "model": "sensenova-6.8-flash-lite",
        "reg": "https://console.sensenova.cn",
        "note": "sensenova-6.8-flash-lite 高吞吐。控制台→API Key",
    },
    {
        "key": "siliconflow", "name": "硅基流动 SiliconFlow（模型多）",
        "url": "https://api.siliconflow.cn/v1",
        "model": "Qwen/Qwen3-8B",
        "reg": "https://cloud.siliconflow.cn",
        "note": "注册送额度，id 必须带命名空间 Qwen/Qwen3-8B。控制台→API 密钥→新建",
    },
    {
        "key": "qianfan", "name": "百度千帆（免费档）",
        "url": "https://qianfan.baidubce.com/v2",
        "model": "ernie-4.5-turbo-32k",
        "reg": "https://console.bce.baidu.com/qianfan",
        "note": "ernie-4.5-turbo-32k 免费档。控制台→应用列表→创建应用拿 API Key",
    },
    {
        "key": "nvidia", "name": "NVIDIA NIM（国际，需外网）",
        "url": "https://integrate.api.nvidia.com/v1",
        "model": "meta/llama-3.1-8b-instruct",
        "reg": "https://build.nvidia.com",
        "note": "$1/day 免费层，429 次日重置。控制台→API Key",
    },
    {
        "key": "zai", "name": "Z.ai 国际（邮箱即可）",
        "url": "https://api.z.ai/api/paas/v4",
        "model": "glm-4.5-flash",
        "reg": "https://z.ai",
        "note": "🔴 必须选 Free API Key，别选 Coding Plan（$18-168/月）。控制台→API Keys",
    },
]

# 中继条目模板（apiKey 用 local 占位，勿改）
RELAY_ENTRY = {
    "id": "failover-router",
    "name": "自愈中继(8788·全模型兜底)",
    "vendor": "failover-router",
    "url": "http://127.0.0.1:8788/v1",
    "apiKey": "local",
    "maxInputTokens": 1048576,
    "maxOutputTokens": 32768,
    "supportsToolCall": True,
    "supportsImages": True,
    "supportsReasoning": True,
    "capabilities": {"reasoning": True, "multimodal": True, "weak": False,
                     "vendor_stable": False},
}


def log(msg=""):
    print(msg, flush=True)


def default_models_file():
    """桌面端优先，CLI 兜底，均不存在则用桌面端路径（创建）。"""
    env = os.environ.get("ROUTER_MODELS_FILE")
    if env:
        return env
    home = os.path.expanduser("~")
    desk = os.path.join(home, ".workbuddy", "models.json")
    cli = os.path.join(home, ".codebuddy", "models.json")
    if os.path.exists(desk):
        return desk
    if os.path.exists(cli):
        return cli
    return desk


def load_models(path):
    """读并归一化为 list，兼容顶层 list 与 {"models":[...]}。"""
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return []
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict) and "models" in raw:
        return raw["models"]
    return []


def save_models(path, models):
    """写回，保持原顶层格式。"""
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


def ensure_relay(models):
    """models.json 里没有中继条目就补上，返回 (models, 是否新增)。"""
    for m in models:
        if str(m.get("url", "")).find("8788") >= 0:
            return models, False
    models.append(dict(RELAY_ENTRY))
    return models, True


def test_key(url, api_key, model_id):
    """直连打一次，返回 (ok, status, msg)。"""
    endpoint = url.rstrip("/") + "/chat/completions"
    body = json.dumps({
        "model": model_id,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 8,
    }).encode("utf-8")
    req = urllib.request.Request(
        endpoint, data=body,
        headers={"Authorization": "Bearer " + api_key,
                 "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return (True, resp.status, "200 OK，key 有效：" + str(data.get("model", model_id)))
    except urllib.error.HTTPError as e:
        err = e.read().decode("utf-8", errors="replace")[:160]
        return (False, e.code, f"HTTP {e.code}: {err}")
    except Exception as e:
        return (False, 0, f"网络错误: {e}")


def port_open(host="127.0.0.1", port=8788, timeout=0.8):
    """探测中继端口是否已在监听。"""
    s = socket.socket()
    s.settimeout(timeout)
    try:
        return s.connect_ex((host, port)) == 0
    finally:
        s.close()


def health_ok(timeout=4):
    """GET /health，200 即算中继在线。"""
    try:
        with urllib.request.urlopen("http://127.0.0.1:8788/health", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def start_daemon(python_exe):
    """起守护链。返回 True 表示最终 /health 200。"""
    import subprocess
    here = os.path.dirname(os.path.abspath(__file__))
    scripts = os.path.join(here, "..", "scripts")
    scripts = os.path.abspath(scripts)
    wd = os.path.join(scripts, "watchdog.py")
    sentry = os.path.join(scripts, "sentry.py")

    # 已在线 → 不重复起
    if port_open():
        log("\n✅ 中继已在运行（127.0.0.1:8788）。")
        return health_ok()

    # 优先 pythonw.exe（无窗口常驻）
    py_dir = os.path.dirname(python_exe)
    pyw = os.path.join(py_dir, "pythonw.exe")

    if os.path.exists(sentry):
        # 起第二层哨兵（它会 bootstrap 看门狗，再看门狗拉路由）
        pyw_use = pyw if os.path.exists(pyw) else python_exe
        flags = 0
        for n in ("DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP",
                  "CREATE_BREAKAWAY_FROM_JOB"):
            flags |= getattr(subprocess, n, 0)
        try:
            subprocess.Popen([pyw_use, sentry, "--bootstrap"], cwd=scripts,
                             creationflags=flags,
                             stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL,
                             close_fds=True)
            log("  已派生第二层哨兵（负责看门狗 → 路由）")
        except Exception as e:
            log(f"  ⚠️ 派生哨兵失败：{e}")
    else:
        # 没有 sentry 就直接派生 watchdog
        wd_use = pyw if os.path.exists(pyw) else python_exe
        flags = 0
        for n in ("DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP",
                  "CREATE_BREAKAWAY_FROM_JOB"):
            flags |= getattr(subprocess, n, 0)
        try:
            subprocess.Popen([wd_use, wd], cwd=scripts, creationflags=flags,
                             stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL,
                             close_fds=True)
            log("  已派生看门狗（负责路由）")
        except Exception as e:
            log(f"  ⚠️ 派生看门狗失败：{e}")

    # 等待路由上线
    log("  等待路由上线（最多 30 秒）...")
    for i in range(30):
        if port_open():
            ok = health_ok()
            if ok:
                log("  ✅ 路由已上线：http://127.0.0.1:8788")
                return True
        import time
        time.sleep(1)
        log(f"    ... {i+1}s")
    log("  ⚠️ 30 秒内路由未上线。可能原因：8788 被占用 / Python 版本过低 / 代理劫持。")
    log("     排查：看 scripts/watchdog.log 与 scripts/ 下的 _router_stderr.log。")
    return False


def main():
    args = sys.argv[1:]
    path = default_models_file()
    models = load_models(path)

    if "--list" in args:
        log(f"\n📄 {path} 共 {len(models)} 条：")
        for m in models:
            if str(m.get("url", "")).find("8788") >= 0:
                continue
            log(f"  - {str(m.get('id','')):40s} {str(m.get('vendor','')):14s} "
                f"{'有key' if m.get('apiKey') else '无key'}")
        return 0

    log("=" * 60)
    log("   🚀 免费智能体·一键上手向导（failover-router-skill）")
    log("=" * 60)
    log(f"  配置文件：{path}")
    log(f"  现有模型：{len(models)} 条")
    # ---- 非交互体检：只报告，不问、不写、不起服务
    if "--check" in args:
        with_key = [m for m in models if m.get("apiKey") and str(m.get("url","")).find("8788") < 0]
        has_relay = any(str(m.get("url","")).find("8788") >= 0 for m in models)
        relay_up = port_open()
        log(f"  可用厂商(有key)：{len(with_key)} 家")
        for m in with_key:
            log(f"    - {str(m.get('id','')):40s} {str(m.get('vendor',''))}")
        log(f"  中继条目：{'✅ 已配置' if has_relay else '❌ 缺失（将自动补）'}")
        log(f"  中继服务：{'✅ 在线 :8788' if relay_up else '❌ 未运行'}")
        log()
        log("  体检结论：" + ("一切就绪 ✅" if (with_key and has_relay and relay_up)
                          else "待完成（跑一次向导即可自动补齐）"))
        return 0
    log()

    # ---- Step 1 选厂商
    key_added = False          # 是否成功写入了一个有效厂商
    last_error = ""            # 最近一次 key 失败原因（给小白看）
    log("—— Step 1：选一个厂商拿免费 Key（建议先加 1-2 家）——")
    for i, v in enumerate(VENDORS, 1):
        log(f"  [{i}] {v['name']}")
    log(f"  [0] 跳过（用已有配置继续起服务）")
    try:
        choice = input("\n输入编号 [1]: ").strip() or "1"
    except (EOFError, KeyboardInterrupt):
        log("\n已取消。"); return 1
    choice = int(choice) if choice.isdigit() else 1
    if choice == 0:
        log("跳过新增厂商。")
    else:
        v = VENDORS[choice - 1]
        # 小白友好：允许粘错后重试，最多 3 次，不必重跑向导
        for attempt in range(3):
            log(f"\n>>> 你选了【{v['name']}】")
            log(f"    注册地址：{v['reg']}")
            log(f"    申请要点：{v['note']}")
            log(f"    默认模型：{v['model']}")
            log(f"\n注册拿到 Key 后回来这里粘贴。打开网页会暂停本向导，"
                f"拿到 Key 后回到本窗口继续。")
            api_key = input("粘贴 API Key（回车返回厂商选择）: ").strip()
            if not api_key:
                log("未填 Key，返回厂商选择。")
                break
            model_in = input(f"模型名 [{v['model']}]: ").strip() or v["model"]
            log("\n  🔍 测试 Key（打一次 /chat/completions）...")
            ok, status, msg = test_key(v["url"], api_key, model_in)
            log(f"  {'✅' if ok else '❌'} {msg}")
            if not ok and "429" in str(status):
                log("  💡 429=限流/当日额度用尽，Key 仍可能有效，建议保留条目。")
            if ok or "429" in str(status):
                if "--check" not in args:
                    models, _ = ensure_relay(models)
                    new_models = [m for m in models if m.get("id") != model_in]
                    new_models.append({
                        "id": model_in, "name": v["name"], "vendor": v["key"],
                        "url": v["url"], "apiKey": api_key,
                        "maxInputTokens": 131072, "maxOutputTokens": 8192,
                        "supportsToolCall": True, "supportsImages": False,
                        "supportsReasoning": False,
                        "capabilities": {"reasoning": False, "multimodal": False,
                                         "weak": False, "vendor_stable": False},
                    })
                    save_models(path, new_models)
                    log(f"  ✅ 已写入 {path}（共 {len(new_models)} 条，含中继条目）")
                    key_added = True
                break
            else:
                # 真·无效 key（401/403/400 等），不写入，让小白重试或换家
                last_error = msg
                if attempt < 2:
                    again = input("  Key 无效，未写入配置。[r]重试 / [s]换厂商 / [k]跳过加厂商 [r]: ").strip().lower()
                    if again == "s":
                        # 换厂商：重新进入厂商选择（递归一次主流程太重，这里简单回到顶部循环外层由 retry 处理）
                        log("  请重跑本向导后选择其他厂商编号。")
                        break
                    if again == "k":
                        log("  已跳过。可以稍后双击「一键上手.bat」再配，或先用已有配置起服务。")
                        break
                    # 默认 r：重试（继续 for 循环）
                    continue
    log()

    # ---- Step 2 起服务
    if "--check" in args:
        log("—— Step 2：跳过起服务（--check 模式）——")
        return 0
    log("—— Step 2：起中继服务 ——")
    if input("现在启动中继守护？[Y/n]: ").strip().lower() == "n":
        log("已跳过。之后双击「启动中继守护.bat」即可起服务。")
        return 0
    start_daemon(sys.executable)

    # ---- Step 3 收尾
    log()
    log("=" * 60)
    if not key_added:
        # 诚实警告：没配成有效厂商，别让新手误以为成功
        log("   ⚠️ 未配置有效厂商 Key")
        log("=" * 60)
        if last_error:
            log(f"  最近一次失败：{last_error}")
        log("  中继服务可以起，但模型池里没有可用的免费模型时无法正常对话。")
        log()
        log("  建议下一步：")
        log("  1. 确认你申请的是「免费 API Key」，不是订阅/编程工具 Key")
        log("     （很多平台两种 Key 长得很像，看 PROVIDERS.md 各家「头号坑」）")
        log("  2. 重新双击「一键上手.bat」，粘贴 Key 时仔细核对")
        log("  3. 或参考 onboarding/PROVIDERS.md 对应章节排查 401/400/429")
        log()
        log("  若你已有其他可用模型配置，仍可继续起服务：")
        if input("  现在启动中继守护？[Y/n]: ").strip().lower() == "n":
            log("已跳过。之后双击「启动中继守护.bat」即可起服务。")
            return 0
        start_daemon(sys.executable)
        return 0

    log("   ✅ 完成！")
    log("=" * 60)
    log("  下一步：")
    log("  1. 重启 WorkBuddy 客户端")
    log("  2. 聊天模型下拉框选「自愈中继(8788·全模型兜底)」")
    log("  3. 像用内置模型一样聊天，后台免费模型自动切换兜底")
    log()
    log("  可选：双击「安装第二层哨兵计划任务.bat」注册开机自启（3 分钟自愈）。")
    log("  想加更多厂商提高切换底气：再跑一次本向导（或 key_setup.py）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
