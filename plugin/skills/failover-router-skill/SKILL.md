---
name: failover-router-skill
description: 中文说明：自愈中继聚合网关——把 30+ 免费大模型池化到一个本地 OpenAI 兼容端点，429/额度/断网/模型下线时自动换模型，上下文零丢失。调用即自动扫描当下可用并接入。当需要「免费使用智能体」「免费模型总挂/换着用」「把多个免费模型变成一个稳定端点」「自动跟进免费模型动态」时使用。与 free-model-mcp-connect（单模型直连接入）互补：本 skill 是聚合网关层，可叠加在其上。
---

# 自愈中继聚合网关（Failover Router Skill）

> 🚀 **一句话**：把一堆"随时可能 429/下线/欠费"的免费模型，变成**一个看起来永远稳定的模型**。调用方永远只面对 `http://127.0.0.1:8788`，故障自动切换，全程无感。
>
> 🔄 **接入即用**：每次使用本 skill，AI 只需跑 `python onboarding/intake.py` 一条命令——已配置就扫描接入最新免费模型，未配置就引导申请 key 并起服务；无 key 不阻塞，按既有模型照常工作（详见「接入即用」节）。

---

## ⚡ 接入即用（触发契约）

**用户只要触发本 skill（在 WorkBuddy 对话里提到"免费使用智能体/自动跟进免费模型/自愈中继"等），AI 执行 `python onboarding/intake.py` 即可，它会自动判断走哪条路**：

```
触发 skill → 跑 python onboarding/intake.py
   │
   ├─ 已配置（有可用 key + 有中继条目）？
   │      ├─ 是 → ① 确保 router 在线  ② 扫描接入当下可用新模型（写入即被 mtime 热重载）
   │      └─ 否 → 自动进 setup_wizard：引导申请 key → 写配置 → 起服务 → 首次扫描
   │
   ├─ 扫描逻辑（auto_intake）：读 models.json → 有 key 拉目录 → 过滤 chat 类 → 去重
   │      → 串行实测 → 只接入实测 200 且不在排除名单的；无 key 打印申请指引
   │
   └─ 无论如何 → 中继 127.0.0.1:8788 可用，模型池更新至当下状态（不阻塞、不卡死）
```

**关键设计（为什么这样写）**：
- **一条命令**：`intake.py` 编排「体检→起服务→扫描」，AI 不用记多个脚本；首次/已配置自动分流。
- **不阻塞**：缺 key 只给申请指引，绝不挡住用户用已有模型；不申请则按既有模型工作。
- **只接对的**：实测 200 ≠ 能进池。`EXCLUDE_PATTERNS` 内置排除名单（hy-mt2 复读元凶 / riva-translate 翻译 / safety-guard 非对话 / kimi-k3.1-pro 不稳定），命中即拒——否则会主动给中继埋雷。
- **复用 key**：不重复要用户申请，直接读 models.json 里该厂商已有条目。
- **即时生效**：新接入模型写回 models.json，router 的 `load_models()` 按 mtime 热重载，下一次请求就用上，无需重启。

**常用命令**：
```
python onboarding/intake.py                # ⭐ 全流程：体检→起服务→扫描接入（AI 首选）
python onboarding/intake.py --check         # 只体检报告，不写不改（安全）
python onboarding/intake.py --skip-wizard   # 已配置路径下跳过交互引导（纯自动）
python onboarding/auto_intake.py            # 只扫描接入（不引导/不起服务，已配置时用）
python onboarding/auto_intake.py --dry-run   # 只扫描/汇报，不写回
python onboarding/auto_intake.py --list      # 只看当前厂商分布
```

---

## 🧠 为什么需要它（原理）

免费大模型的共同痛点：**今天能用的明天就 429 或下线**。你直连任何一个免费模型，都像走钢丝——它随时断。

本 skill 的解法是**聚合 + 自愈**：

```
你的应用 / WorkBuddy
        │ 只调这一个"模型"（127.0.0.1:8788）
        ▼
┌─────────────────────────────────────────────┐
│  failover_router.py  （自愈中继）             │
│                                             │
│  ┌─────────┐  ┌─────────┐  ┌─────────┐      │
│  │ 模型 A   │  │ 模型 B   │  │ 模型 C   │ ... │
│  │ 免费    │  │ 免费    │  │ 免费    │      │
│  └─────────┘  └─────────┘  └─────────┘      │
│        ▲ 故障自动切换（429/欠费/超时/下线）    │
│        └─ 熔断冷却 → 按优先级换下一个         │
└─────────────────────────────────────────────┘
```

**核心机制**：
- 调用方永远携带**完整历史 messages** 发过来（上下文在调用方，不在中继）
- 中继判定故障 → 熔断该模型 → 按梯队优先级换下一个 → **原样重发同一份 messages**
- 切换对调用方**不可见** → 上下文天然连续、任务不停

**四层守护**（保证 7×24 在线，这是自愈的根基）：
```
L0 定时自愈(每日1次) → 模型池保鲜 + 中继保活（auto_heal.py，用户零干扰）★ 可选安装
L1 计划任务/登录启动   → 保证哨兵活着
L2 sentry.py (60s)   → 保证看门狗活着
L3 watchdog.py (10s) → 保证路由活着 + 代码变更热更
L4 failover_router.py → 实际对外服务 :8788
```

> ★ **定时自愈（推荐安装）**：双击「安装定时自愈计划任务.bat」注册 `RouterAutoHeal`。**每天凌晨 03:00** 后台静默跑一次 `auto_heal.py`（错过时间开机后自动补跑）：中继离线就拉起；距上次深度扫描 >6h 或可用模型 <5 条时，才调 `intake.py` 全量扫描接入最新免费模型（写入即热生效）。**每天仅一次、全程 pythonw 无窗口，绝不干扰你执行其他任务**——实现"免费模型自动更新 + 出问题自动修复"，无需手动切模型或惦记调用技能。
> - 只读体检：`python onboarding/auto_heal.py --check`
> - 手动强制：`python onboarding/auto_heal.py --force`
> - 卸载：`powershell -NoProfile -Command "Unregister-ScheduledTask -TaskName RouterAutoHeal -Confirm:0"`

---

## ✅ 前提条件

| 项 | 要求 |
|----|------|
| Python | 3.x（建议 3.10+；核心脚本纯标准库，零**必需** pip 依赖；`curl_cffi` 为可选增强——装了才支持需要浏览器指纹的厂商如 AMD/Agnes，缺了自动降级走 urllib，不影响基础使用） |
| 系统 | Windows（bat 启动器）；Linux/macOS 可手动跑 python 脚本 |
| 网络 | 能直连外网（中继强制直连，不被本机代理劫持） |
| 厂商账号 | 至少 1 个免费模型厂商的 API Key（见 `onboarding/PROVIDERS.md`） |

---

## 🚀 快速开始

### ⭐ 小白路径：一键上手（推荐，30 秒起步）

**前提**：已装 Python 3.10+（勾选 Add to PATH）。没装就去 [python.org/downloads](https://www.python.org/downloads/) 装一下。

```
① 双击「一键上手.bat」
     │  自动探测 Python + 体检环境（--check）
     │  └─ 没 Python → 给安装指引，装好重跑即可
     ▼
② 选一个免费厂商编号（智谱/商汤/硅基/火山方舟/美团 LongCat/NVIDIA/Z.ai 等；千帆、百炼已切断）
     │  向导直接打印注册地址 + 申请要点 + 默认模型名
     ▼
③ 去网页注册、粘回 Key
     │  向导自动：打一次 API 验证 → 无效则让你重试/换家（最多 3 次，不重跑）
     │  有效/429 → 自动写进 models.json（含中继条目，自动补，保留原格式）
     ▼
④ 起中继守护（哨兵→看门狗→路由，约 30 秒 /health 200）
     ▼
⑤ 重启 WorkBuddy，聊天模型下拉选「自愈中继(8788·全模型兜底)」
```

全程**一条交互流**：选厂商 → 粘 Key → 自动测试+写配置+起中继，不用手抄任何路径或 JSON。
- 想再加厂商提高切换底气：再双击一次「一键上手.bat」即可。
- 想查环境现状（不写配置、不起服务）：`python onboarding/setup_wizard.py --check`。

### 可选：注册开机自启（3 分钟自愈）
双击「安装第二层哨兵计划任务.bat」→ 注册 `RouterSentryBootstrap` 计划任务。此后进程被杀，3 分钟内自动拉起，无需人管。

### 🔧 进阶路径：手动 5 步（已有配置 / 想逐步骤细控）
1. 把 `scripts/` 的 6 个 .py 放一个目录（如 `C:\failover-router\`），两个 .bat 放同目录。
2. 申请厂商 Key：见 `onboarding/PROVIDERS.md`，注册 1~多家（key 越多切换底气越足）。
3. 配置模型池：`templates/models.template.json` → `~/.workbuddy/models.json`（已有则**合并**勿覆盖）。保留 `failover-router` 中继条目（`apiKey: "local"`），每个免费模型加一条（`id`=真实模型名，`apiKey`=你的 key）。
   > 🔴 三个 models.json 并存，改错=白干：桌面端读 `C:\Users\<你>\.workbuddy\models.json`（顶层**数组**）；CLI 读 `C:\Users\<你>\.codebuddy\models.json`（顶层 `{"models":[...]}`）。
4. 双击「启动中继守护.bat」，约 30 秒后 `http://127.0.0.1:8788/health` 返回 JSON。
5. （可选）双击「安装第二层哨兵计划任务.bat」注册自启。

**完成！** 聊天模型下拉框选「自愈中继(8788·全模型兜底)」，体验等同内置模型。

---

## ⚙️ 配置详解

### 环境变量（可选，用于覆盖默认路径）

| 变量 | 作用 | 默认 |
|------|------|------|
| `ROUTER_PYTHON` | 指定拉起路由的 Python 解释器 | `C:\Python314\python.exe` |
| `ROUTER_DIR` | 脚本/日志目录（watchdog 用） | 脚本所在目录（自动推导） |
| `ROUTER_MODELS_FILE` | 模型配置文件路径 | `~/.workbuddy/models.json` |
| `SENTRY_INTERVAL_S` | 哨兵探测周期（秒） | `60` |
| `SENTRY_STALL_S` | 看门狗僵死容忍（秒） | `300` |

### 模型条目关键字段（决定调度行为）

| 字段 | 说明 |
|------|------|
| `id` | **发给 API 的模型名**（不是显示名！显示名放 `name`） |
| `vendor` | 厂商分组（熔断按厂商聚合，同厂商故障一起冷却） |
| `url` | OpenAI 兼容端点 |
| `apiKey` | 你的 key（中继条目用 `local` 占位） |
| `maxInputTokens` | 输入窗口上限（中继按它做 token 预算） |
| `supportsToolCall` | 是否支持工具调用（弱模型会被跳过） |
| `supportsImages` | 是否支持视觉（多模态退化时用） |
| `capabilities.weak` | 弱模型标记（复杂任务跳过） |

---

## 🧭 与 free-model-mcp-connect 的分工

| Skill | 层 | 做什么 | 怎么用 |
|-------|----|--------|--------|
| **free-model-mcp-connect** | 接入层 | 教你把免费模型写进 models.json 直连、排查 401/400/429 | 单模型直接用，或用它确认 key 有效 |
| **本 skill（failover-router）** | 聚合网关层 | 把所有模型挂到中继后面，故障自动切换 | 想要"一个稳定端点"时用 |

**关系**：先按 free-model-mcp-connect 接入并验证各个免费模型 key 有效 → 再把这些模型条目统一挂到中继后面。两者可叠加。

---

## 🛠️ 维护

### 健康检查
```
curl http://127.0.0.1:8788/health
```
返回各模型熔断状态、冷却中、失败次数。

### 日志
```
watchdog.log      看门狗（心跳每 10 秒）
sentry.log        哨兵（判定每 60 秒）
failover_router.log  路由（请求与换模型）
```

### 常见排查
见 `TROUBLESHOOTING.md`（实战沉淀的 30+ 条故障铁律：熔断参数、代理劫持、流式断流续传、视觉退化兜底、token 估算陷阱等）。

### 🔴 推送口径：国内可直连优先（2026-12-16 萧康拍板 B · 规则本体在脚本）
- **口径定义**：「国内」= **国内可稳定直连、不需要翻墙**（不是品牌/地理概念）；叠加「适合个人（手机号实名）· 免费额度 · OpenAI 兼容 chat 端点」四条才进主推。
- **落地位置**（单一事实源）：`onboarding/web_intel_scan.py` → `CN_STRONG` / `CN_FOREIGN_FINGERPRINT` / `domestic_rating()` / `classify()`。
- **四栏输出**（每日 03:00 体检产 `~/.workbuddy/模型变更日志/web_intel_YYYY-MM-DD.md`）：
  | 栏 | 判据 | 用途 |
  |---|---|---|
  | 🟢 主推 | 渠道主体国内强指纹，无海外主体 | 萧康决策是否申请 key |
  | ⏳ 待验 | 无主体指纹/仅通用套话 | 须实测 chat 直连通过才考虑，**不进主推** |
  | 🟡 海外/不推荐 | 主体海外指纹 / 通用聚合条目 | 照样推送，**每条附「不推荐接入」理由** |
  | ⚠️ 观望 | 来源站已判下架/不稳 | 仅备查 |
- **主体优先铁律**：判定先看**渠道名**——名命中海外指纹即 `不可接`（例：Cloudflare Workers AI 代理 deepseek，主体仍是海外 CDN，国内直连不稳，不能因 models 里出现 deepseek 就算国内）。
- **降噪**：纯数字/符号名（解析错位）直接丢弃；口径只有「N 个免费模型可调用」且无具体模型 → 归「待验」。
- **防扣费**：脚本**只读网页 + 只写情报 md**，绝不自动申请 key、绝不自动入池。

### 🔴 坑点：key 探测必须双源（2026-12-11）
- **现象**：待申请提醒把火山方舟、智谱列为"缺 key，请申请"，但用户其实早已把 `ARK_API_KEY`/`ZAI_API_KEY` 存进 `~/.workbuddy/secrets.env`。
- **根因**：`auto_intake.py` 的 `has_key_for_label`/`find_key_for_vendor` 只翻 `models.json` 的 vendor 字段，**无视 secrets.env**——key 存在哪里没对账，导致误报。
- **修复**：新增 `load_secret_keys()` + `SECRET_ENV_BY_VENDOR` 映射，两处任一有 key 即算有；`find_key_for_vendor` 加 secrets 兜底。
- **核验铁律**：判断"某厂商有没有 key"必须先实测目录端点（401=真缺 / 200=有），再下结论；不能只看单一配置文件。
- **key 有效 ≠ 能免费调用（2026-12-11）**：目录 200 只证明身份正确，不代表能免费调。硅基流动/DeepSeek key 实测目录 200 但 chat 全 `402 Insufficient Balance`。**登记 key 与接入池是两件事**——接入前必须实测一次 chat 确认真能调且免费，仅目录 200 不算数。
- **撞免费闸门前缀的厂商禁止无脑进 PROVIDERS**：硅基流动/DeepSeek 的 `*-flash`/`qwen3-8b` 会命中 FREE_PREFIXES（`glm-5.3`/`deepseek-v4-flash`/`qwen3-8b`），欠费档会被误判为免费接进池 → 402 熔断拖垮中继。延续 hy4-flash 教训：**同名模型不同厂商计费不同，免费判定必须按 host 核验**。要接这类厂商，先给它单独实测确认免费档，再按 host 白名单接，不得套用全局前缀闸门。
- **每日更新三件事（2026-12-11 萧康拍板）**：①免费接入 ②不免费不接入 ③**收费的移出**。前两条由免费闸门实现，第三条由 `prune_paid_models()` 实现——每次 auto_intake 体检先清存量明确收费档（`is_free_candidate is False`），与接入闸门同源判定。**保守原则**：只删明确收费，免费/未知/本地全保留（未知≠收费，存量历史限免档不能误删）；`PROTECTED_IDS` 豁免本地中继/模型；移出前留 `.prune_bak`；`added or removed` 任一为真才写回（否则移出停留在内存）。
- **配置变更无需重启的判据**：router 用 `load_models()` 的 mtime 缓存失效（每次 candidates 比对 models.json mtime，变了自动重读）——改 models.json 不需要重启路由；watchdog 只检测**代码**mtime（failover_router.py）。核验收费档是否真移出：查 `/health` 调度池而非 metrics 历史残留（metrics 保留旧模型统计是正常的）。
- **同步坑**：`skill_sync_guard.py --sync` 只覆盖 skills↔我的skill↔plugin cache 三处，**marketplace 与 plugin 内嵌副本不覆盖**——改完须手动补齐 4 处 sha 一致。
- **🔴 写进 models.json ≠ 能调度（梯队登记，2026-12-11）**：`candidates()` 按 `TIER_TEMPLATE` 梯队名单遍历，模型若不在名单里，即便在 models.json 也**永远不会被选中**（当前有 6 个这样的"档案孤儿"：GLM-5.3-Flash、z-ai/glm-5.3-flash、MiniCPM-V-4.7-1B 等）。老 automation 靠改 router 源码的 TIER_TEMPLATE + REASONING_MODELS 补这一步——改代码=重启+不可撤回。**根治**：auto_intake 接入新模型后写 `~/.workbuddy/router_tier_additions.json`（普通/视觉→T1 末位，推理→T2 末位 + 登记 reasoning），router 的 `load_tiers()` 每次热读追加（mtime 缓存，删文件即回退）。推理三处分档（静默窗/首块窗/硬顶）全部派生自 `REASONING_MODELS` 单集合，`update` 集合即全生效，无需分改三处。
- **取代老 automation 的判定（2026-12-11）**：老「中继模型自动跟进」任务（拉 7 家目录→实测→写池→改梯队→重启）已被新流水线覆盖：拉目录/双源取 key/实测/免费闸门/收费移出/写池由 auto_intake 做，梯队+推理登记由补充文件做，重启不需要（mtime 缓存）。**两个外部 automation 现已全部 PAUSED**（「中继模型自动跟进」+「每日免费AI模型清单」）——路由体系彻底脱离 WorkBuddy 外部 automation 依赖。`http_test_chat` 已升级为返回 `(ok, is_reasoning)`，靠 max_tokens=10 时 reasoning_content 有内容+content 空判定推理型。
- **🔴 "全网检测"的能力边界（2026-12-11，萧康拍板 A 全做）**：用户希望"免费AI全网检测+加入路由"内置到路由、不靠外部 automation。真相分两层：①**厂商目录级**（拉 PROVIDERS 7 家 `/v1/models` + 实测）——纯 Python 可做，auto_intake 已在体检链路里跑；②**全网语义搜索级**（WebSearch 搜全网限免活动）——纯路由进程做不了，且连续 5 天 0 转化、路由不消费，故停掉外部清单任务不影响目标。**不要为了"全网"二字把扫描塞进 failover_router.py 常驻进程**（会阻塞用户等待中的对话，违背 auto_heal "不在关键路径扫描"的设计哲学）。体检链路 = Windows 计划任务 `RouterAutoHeal`（每日 03:00 + 开机 AtLogOn 双触发）→ `auto_heal.py` → `intake.py --skip-wizard` → `auto_intake.py`，全程 pythonw 静默、独立于 WorkBuddy automation。
- **每日模型变更日志（2026-12-11）**：`auto_intake.save_change_log()` 每次体检追加一条到 `~/.workbuddy/模型变更日志/YYYY-MM.md`（按月分文件，避免无限增长），记录池子总数/新增/移出/梯队登记/实测拒绝/收费拦截/目录故障；**零变更也记**（证明体检跑过、可追溯）。dry-run 与 --list 不写日志。开机触发用 `New-ScheduledTaskTrigger -AtLogOn` + `Set-ScheduledTask -Trigger @($old)+@($logon)` 追加，幂等（先查 `MSFT_TaskLogonTrigger` 是否已存在）；改完核验 State=Ready + 触发器数 + Action 未被破坏。
- **🔴 GitHub 备用源必须走镜像回退（2026-12-17）**：`raw.githubusercontent.com` 国内直连必挂（`WinError 10054`），旧版只试一次即跳过 → GitHub-FreeToken 源连续多轮静默失败、38 张卡片从未进过情报。**实测 25 端点 22 通**，其中 `gh-proxy.com` 0.74s / `ghproxy.net` 22.8s 可用，`jsDelivr`/`kkgithub`/`gitmirror`/直连全挂。修复：`SOURCES` 条目加 `mirrors` 列表（按实测速度排序），`fetch()` 改为 `(url, timeout, mirrors, min_len)` 逐镜像尝试、命中即用、返回 `used_url`；markdown 源加防空响应判据（`min_len=500` + 内容必须含表格行 `|`），否则错误页会被当正文解析。报告来源行自动标注「🔁 经镜像: X」。
- **🔴 `parse_markdown_table` 的 models 必须是列表（2026-12-17）**：旧版 `"models": cells[1][:200]` 存字符串，下游 `"、".join(c["models"])` 会**逐字符拆开**（`q、i、n、i、u、/、c、o、n、a、t、u、s...`），且 `MODEL_ID_HINT.findall` 识别失败导致卡片被误判（GitHub 主推从 20 条错降为 2 条）。修复：按 `[,、;|\s]+` 拆成列表（保留 `/` 路径分隔），与 `parse_cards` 输出结构对齐。**凡是 `models` 字段，一律列表，禁止字符串**。
- **🔴 口径核验清单：高风险口径自动标黄（2026-12-17 · 铁律#34 落地）**：情报站口径不校验官方一手源，是 LongCat「每日 5000 万」事故的结构性根因。修复：新增 `HIGH_RISK_QUOTA` 正则（每日/每天/刷新/重置/清零/限时 N 天/`N 万 tokens/天`），`is_high_risk_quota()` 命中即收集到 `high_risk_notes`；产出 md 头部加「口径核验声明」，文末加「⚠️ 口径核验清单」区块（当前 53 条命中）。**仅标注提醒，不改变五桶分类**——避免把有价值的国内渠道因口径可疑而误降级。接入前仍须按铁律#34 逐条查官方 changelog/FAQ/定价页。
- **✅ 判定精确化已落地（2026-12-17 萧康拍板「国内直连可达，这个才是我想要的」· 改为实测台账驱动）**：原「海外渠道因 detail 含 deepseek 误归 🟢 国内可接」的局限已根治。现 `web_intel_scan.py` 的可达性判据不再靠正则猜，改读**同目录 `cn_reach_measured.json` 实测台账**（25 端点 22 通/2 受限/4 断，2026-12-17 斩代理实测）：`reachable`→「🔵 海外·直连可达」（进可接名单，注明海外主体+实测日期+HTTP 码）；`limited`→「⚠️ 可达但受限（不主推）」（xplabs 需$1卡/UnoRouter 1请求/分钟）；`blocked`→「❌ 需翻墙」（Token Harbor 屏蔽大陆等）。**新增渠道只改 JSON 不改代码**（铁律#34：可达性必须来自实测）。匹配规则：ASCII 键按 `_` 词边界精确配（防 freemodel 误配 free_models），卡片名+host 双字段匹配，detail 不参与（防描述文本提到他渠道误贴标签）。`CN_STRONG` 已补「元景/yuanjing」，模型名（deepseek/kimi/glm）已拆入弱指纹 `CN_MODEL_HINTS`，不再单独作为国内主体证据。回归测试 = `模型接入/过程/_verify_domestic_rating.py`（19 用例全绿）。
- **🔴🔴 千帆欠费事故复盘 + 两道防线（2026-12-17 萧康拍板「a+接入前一定要多方核实是否真免费或是限期、限额，要有预警机制」）**：
  - **事故**：百度千帆曾被标「免费」接入池，实测 `official_billing` = `metered_paid`——31 个模型 `pricing` 全 >0，历史限免额度耗尽后**静默转按量扣费**（非 429 安全停），1300+ 次请求扣穿余额，最终 `403 account_overdue` 账户封账。**根因 = 接入时只测了目录 200，没核 `pricing` 字段的限额耗尽行为**（429=安全 vs 静默转计费=千帆同款病灶）。
  - **A 三层切断（对齐百炼 12-13 先例）**：① `models.json` 移除 6 条千帆模型（备份 `models.json.bak.20261217_qianfan`）② `secrets.env` `QIANFAN_API_KEY` 注释化（附根因说明）③ `auto_intake.py` PROVIDERS qianfan 块加 `disabled: True` + `disabled_reason`（体检层闸门·防每日体检自动抓回）。**可恢复通道保留在注释里**（萧康明确不再付费）。
  - **防线一「接入前多方核实」= `official_billing_gate(pv, mid, catalog_data)`**：机器核验目录 `pricing` 字段（**零扣费**·不发 chat 请求）优先于人工登记 `official_billing`。兼容千帆式 `pricing:{prompt,completion}` 双字段 + 其它厂商顶层 `price/input_price/output_price`；字符串价/数字/阶梯价 `[{up_to,price}...]` 三形态取最小值判定。返回 `("free"|"paid"|"unverified"|"unknown_ok", reason)`。**no_test 与 --test 双路径硬拒** `metered_paid`——官方登记为 `metered_paid` 的即使 `--test` 也不实测（防 --test 触发扣费）。单测 = `模型接入/过程/_test_billing_gate.py`（extract_pricing 四形态 / official_billing_gate 四场景 / emit_alert 合并计数·ALL PASS）。
  - **防线二「预警机制」= `billing_alerts.json` 持久化**：`scan_billing(catalog_results, existing_ids)` 每日体检自动扫描目录 pricing。**分级警示**：池内模型（`existing_ids` 命中）标价>0 → `stock_metered`（🚨🚨 存量计费风险·千帆同款病灶·需人工复核）；池外候选标价>0 → `metered`（🚨 已拦·仅记录）。`emit_alert(kind, vendor, detail, ids)` 同日同厂商同类型合并计数、ids 截尾 20 个。实测错误体带欠费特征（`arrears/overdue/insufficient/balance/欠费/余额不足/充值`）时 `http_test_chat` 额外 `emit_alert("account_arrears")`。**预警只提醒不操作**——切不切断存量由萧康决定，AI 绝不擅自移除非用户点名的模型。
  - **本轮真实发现**：AMD 11 条池内模型 `stock_metered`（官方目录价>0·¥3.5e-08 级别），与池内 13 条 AMD 高度重合——历史接入时未做 pricing 核验，**待萧康复核是否真免费**（AI 不擅自移出）。

---

## 🔒 安全须知

- **本 skill 不含任何厂商 API Key**。所有 key 由你自己申请、填进你自己的 `models.json`。
- 中继只监听 `127.0.0.1`（本机回环），**不对外网开放**——别改绑定地址。
- 若把脚本部署到服务器，请确保 key 只存本机，日志不含明文 key。

---

## ⚠️ 已知限制（诚实声明）

- 免费模型**不保证 SLA**：随时可能收费、下线、改限流。本 skill 的价值是"自动跟上变化"，不是"保证永不故障"。
- 免费模型池是**动态**的：本 skill 配套每日探测工具（`scripts/probe_tier_health.py`）可刷新可用性，建议定期重跑并更新 `models.json`。
- 单机单端口：一个中继实例服务一个 WorkBuddy 实例。

---

## 📄 文件清单

```
failover-router-skill/
├── SKILL.md                    ← 本文件
├── README.md                   ← 发布简介
├── TROUBLESHOOTING.md          ← 30+ 条实战故障铁律
├── scripts/
│   ├── failover_router.py      ← 核心调度（纯标准库）
│   ├── watchdog.py             ← 看门狗（10s 心跳+热更）
│   ├── sentry.py               ← 第二层哨兵（60s 判定）
│   ├── probe_tier_health.py    ← 梯队健康探测
│   ├── failover_replay.py      ← 故障重放
│   └── launch_detached.py      ← 派生工具
├── onboarding/
│   ├── setup_wizard.py         ← ⭐ 小白一键引导向导（选厂商→粘Key→自动测试+写配置+起中继）
│   ├── PROVIDERS.md            ← 厂商注册/申请 key 指南
│   ├── key_setup.py            ← 交互式填 key → 生成 models.json
│   ├── intake.py               ← ⭐ 统一入口：接入即用（体检→起服务→扫描接入，AI 首选）
│   ├── auto_heal.py            ← ⭐ 定时自愈：模型池保鲜+中继保活（智能触发，零干扰）
│   ├── auto_intake.py          ← 调用即扫描：自动跟进当下可用并接入（含排除名单）
│   └── affiliate_links.md      ← 推广链接（可选变现点）
├── templates/
│   ├── models.template.json    ← 模型配置模板（key 占位）
│   └── config.example.md       ← 环境变量说明
├── 一键上手.bat               ← ⭐ 小白首次配置（双击即用，自动探测 Python，拉起 setup_wizard.py）
├── 一键更新.bat               ← ⭐ 小白日常更新（双击即用，跑 intake.py 扫描最新免费模型）
├── 安装定时自愈计划任务.bat    ← ⭐ 注册定时自愈（每天1次凌晨3点，模型池保鲜+保活）
├── 启动中继守护.bat            ← 起守护链（参数化）
└── 安装第二层哨兵计划任务.bat  ← 注册自启（参数化）
```
