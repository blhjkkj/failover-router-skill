---
name: failover-router-skill
description: 中文说明：自愈中继聚合网关——把 30+ 免费大模型池化到一个本地 OpenAI 兼容端点，429/额度/断网/模型下线时自动换模型，上下文零丢失。调用即自动扫描当下可用并接入。当需要「免费使用智能体」「免费模型总挂/换着用」「把多个免费模型变成一个稳定端点」「自动跟进免费模型动态」时使用。与 free-model-mcp-connect（单模型直连接入）互补：本 skill 是聚合网关层，可叠加在其上。
---

# 自愈中继聚合网关（Failover Router Skill）

> 🚀 **一句话**：把一堆"随时可能 429/下线/欠费"的免费模型，变成**一个看起来永远稳定的模型**。调用方永远只面对 `http://127.0.0.1:8788`，故障自动切换，全程无感。
>
> 🔄 **调用即扫描**：每次使用本 skill，先自动跑 `onboarding/auto_intake.py` 扫描当下可用模型并接入；无 key 的厂商给申请指引，不申请则按既有模型照常工作（详见「调用即扫描」节）。

---

## ⚡ 调用即扫描（触发契约）

**用户只要触发本 skill（在 WorkBuddy 对话里提到"免费使用智能体/自动跟进免费模型/自愈中继"等），第一步总是自动扫描接入**，流程如下：

```
触发 skill
   │
   ▼
[1] 跑 python onboarding/auto_intake.py   ← 自动扫描
   │      ├─ 读 models.json，识别已有 key 的厂商
   │      ├─ 有 key → 拉目录 → 过滤 chat 类 → 去重 → 串行实测 → 只接入实测 200 且不在排除名单的
   │      ├─ 无 key → 打印申请指引（onboarding/PROVIDERS.md 对应章节）
   │      └─ 目录故障/整线欠费 → 记日志跳过（不崩）
   ▼
[2] 无论接没接到新模型 → 确保既有模型池可用（中继照常服务 127.0.0.1:8788）
   │
   ▼
[3] 用户不申请 key → 按既有模型开始工作（不阻塞、不卡死）
```

**关键设计（为什么这样写）**：
- **不阻塞**：缺 key 的厂商只给指引，绝不挡住用户用已有模型。
- **只接对的**：实测 200 ≠ 能进池。`EXCLUDE_PATTERNS` 内置排除名单（hy-mt2 复读元凶 / riva-translate 翻译 / safety-guard 非对话 / kimi-k3.1-pro 不稳定），命中即拒——否则会主动给中继埋雷。
- **复用 key**：不重复要用户申请，直接读 models.json 里该厂商已有条目。

**常用命令**：
```
python onboarding/auto_intake.py              # 扫描+实测+接入（自动写回）
python onboarding/auto_intake.py --dry-run     # 只扫描/实测/汇报，不写回
python onboarding/auto_intake.py --list        # 只看当前厂商分布
python onboarding/auto_intake.py --no-test     # 按目录接入（跳过实测，慎用）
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

**三层守护**（保证 7×24 在线，这是自愈的根基）：
```
L1 计划任务/登录启动   → 保证哨兵活着
L2 sentry.py (60s)   → 保证看门狗活着
L3 watchdog.py (10s) → 保证路由活着 + 代码变更热更
L4 failover_router.py → 实际对外服务 :8788
```

---

## ✅ 前提条件

| 项 | 要求 |
|----|------|
| Python | 3.x（建议 3.10+；本 skill 脚本纯标准库，**零 pip 依赖**） |
| 系统 | Windows（bat 启动器）；Linux/macOS 可手动跑 python 脚本 |
| 网络 | 能直连外网（中继强制直连，不被本机代理劫持） |
| 厂商账号 | 至少 1 个免费模型厂商的 API Key（见 `onboarding/PROVIDERS.md`） |

---

## 🚀 快速开始（5 步）

### 第 1 步：部署脚本
把 `scripts/` 里的 6 个 .py 放到一个目录（例如 `C:\failover-router\`），两个 .bat 也放同目录。

### 第 2 步：申请厂商 API Key
打开 `onboarding/PROVIDERS.md`，按指引注册 1 个或多个免费模型厂商，拿到 API Key。
> 每个厂商的 key 都是独立的；多注册几个，故障切换的底气越足。

### 第 3 步：配置模型池
把 `templates/models.template.json` 复制为 `~/.workbuddy/models.json`（若已存在则**合并**，不要覆盖）：
1. 保留 `failover-router` 中继条目（`apiKey: "local"` 无需改）
2. 把你申请到的每个免费模型加成一个条目（`id` 必须是**真实模型名**，`apiKey` 填你的 key）
3. 🔴 三个 `models.json` 并存，改错文件=白干：桌面端读 `C:\Users\<你>\.workbuddy\models.json`（顶层是**数组**）；CLI 读 `C:\Users\<你>\.codebuddy\models.json`（顶层是 `{"models":[...]}`）

### 第 4 步：启动中继
双击 `启动中继守护.bat`（拉起哨兵+看门狗，级联拉起路由）。约 30 秒后访问 `http://127.0.0.1:8788/health` 应返回 JSON。

### 第 5 步：注册自启（可选，推荐）
双击 `安装第二层哨兵计划任务.bat`，注册 `RouterSentryBootstrap` 计划任务（每 3 分钟自检）。此后即使进程被杀，3 分钟内自动恢复。

**完成！** 现在在 WorkBuddy 聊天模型下拉框选「自愈中继(8788·全模型兜底)」即可，体验等同内置模型。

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
│   ├── PROVIDERS.md            ← 厂商注册/申请 key 指南
│   ├── key_setup.py            ← 交互式填 key → 生成 models.json
│   ├── auto_intake.py          ← 调用即扫描：自动跟进当下可用并接入（含排除名单）
│   └── affiliate_links.md      ← 推广链接（可选变现点）
├── templates/
│   ├── models.template.json    ← 模型配置模板（key 占位）
│   └── config.example.md       ← 环境变量说明
├── 启动中继守护.bat            ← 一键启动（参数化）
└── 安装第二层哨兵计划任务.bat  ← 注册自启（参数化）
```
