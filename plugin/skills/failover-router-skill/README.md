# 自愈中继聚合网关（failover-router-skill）

> 🚀 **把一堆"随时可能 429/下线/欠费"的免费模型，变成一个看起来永远稳定的模型。**

本 skill 帮你把 30+ 个免费大模型（智谱、硅基流动、火山方舟、商汤、NVIDIA NIM、Z.ai……）池化到一个**本地 OpenAI 兼容端点**：

```
http://127.0.0.1:8788/v1/chat/completions
```

调用方永远只面对这一个端点。某模型 429 / 欠费 / 断网 / 下线时，中继**自动熔断并切换下一个模型**，用同一份上下文重发——对调用方完全不可见，任务不停、上下文零丢失。

## 它解决什么问题

| 直连免费模型 | 用本 skill |
|------------|-----------|
| 今天能用，明天 429 | 自动换下一个，全程无感 |
| 单点故障，一挂全挂 | 30+ 模型梯队轮转 |
| 上下文断在错误里 | 切换后原样重发，连续不丢 |
| 需要盯它、重启它 | 三层守护自动恢复 |

## 🗺️ 目录地图（为什么看起来文件多）

仓库同时提供**两种安装形态**，因此约 37 个文件是规则要求的镜像副本（总计 88 个文件、源码约 2 MB，不含运行态）：

| 区域 | 文件数 | 作用 |
|---|---|---|
| 根目录 + `scripts/` + `onboarding/` + `templates/` | 约 37 | **Skill 安装形态**：拷到 `~/.workbuddy/skills/failover-router-skill/` 即用（根 `SKILL.md` 必须大写） |
| `plugin/skills/failover-router-skill/` | 37 | **插件包内嵌镜像**：WorkBuddy 插件规范强制插件自包含，安装时只拷 `plugin/`，故必须自带一份 |
| `plugin/.codebuddy-plugin/` + `plugin/README.md` | 3 | 插件清单与说明 |
| Windows `.bat` / `.pyw` 启动器 | 11 | 双击即用，零控制台弹窗 |
| `tests/` + `.github/` | 11 | 6 套回归 + CI 出厂质检门禁 |
| 根 `failover_router.py` | 1 | 测试/CI 的 `import failover_router` 入口（与 `scripts/`、`plugin/.../scripts/` 三份 sha 严格一致） |

> 镜像一致性由 `push_router_to_github.py` 的 `sync_nested()` 自动同步，并由 CI 的 `check_sync.py` 每次 push 强制校验——不会出现「改了外层忘了内嵌」的分叉。
> 你只需要按上方「快速开始」选一条路，**不必关心双份结构**。

## 快速开始

### ⭐ 小白路径：一键上手（30 秒起步）

**前提（3 样装好即下载即用）**：
1. Python 3.10+（勾选 *Add to PATH*），没装去 [python.org/downloads](https://www.python.org/downloads/)
2. `curl_cffi`（过 WAF 用）：`pip install curl_cffi`
3. 至少 1 个免费模型厂商 Key：`onboarding/PROVIDERS.md`

> 🔴 **零窗口承诺**：本仓库已内置三层 `pythonw` 零窗口守护（计划任务→哨兵→看门狗→router）。
> 看门狗自动重启 router 默认用 `pythonw.exe`（无控制台），切换模型/崩溃自愈全程**不弹任何窗口**。
> 详见 `安装前置说明.md`（前置条件 + 验证方法 + 排障）。

```
① 双击「一键上手.bat」   ← 自动探测 Python，拉引导向导
② 选一个免费厂商编号     ← 内置多家：智谱/商汤/硅基/火山方舟/美团 LongCat/NVIDIA/Z.ai 等
                            （千帆、百炼已核实存在静默转计费风险，默认切断）
③ 粘回 Key             ← 向导自动验证 → 写进 models.json（自动补中继条目）
④ 起中继守护            ← 哨兵→看门狗→路由，约 30 秒 /health 200
⑤ 重启 WorkBuddy，聊天模型下拉选「自愈中继(8788·全模型兜底)」
```

全程一条交互流，不用手抄任何路径或 JSON。想再加厂商，再双击一次即可。
- 查环境现状（不写配置）：`python onboarding/setup_wizard.py --check`

### 🔧 进阶：手动 5 步（已有配置 / 想逐步骤细控）
1. 部署：`scripts/` 里 6 个 .py + 2 个 .bat 放同一目录
2. 申请 key：`onboarding/PROVIDERS.md`，注册 1 或多个免费厂商
3. 配置池：`templates/models.template.json` → `~/.workbuddy/models.json`（已有则合并勿覆盖）
4. 启动：双击 `启动中继守护.bat`，30 秒后访问 `http://127.0.0.1:8788/health`
5. 自启（推荐）：双击 `安装第二层哨兵计划任务.bat`

然后，在 WorkBuddy 聊天模型下拉框选「自愈中继(8788·全模型兜底)」即可。

## 在 WorkBuddy 里使用（说清楚版）

装好之后，WorkBuddy 靠**触发词**自动加载本 skill。你不需要知道文件在哪，只要说对场景就触发。

| 场景 | 怎么说 | 发生什么 |
|------|--------|---------|
| 触发即扫描 | 「自动跟进免费模型」「免费使用智能体」 | 自动加载本 skill → 先跑 `onboarding/auto_intake.py` 扫描接入 → 缺 key 给申请指引、不阻塞 → 既有池照常服务 8788 |
| 手动扫一次 | 「跑一下模型扫描接入」 | 同上，`--dry-run` 可先只看不动 |
| 体检 | 「查一下 8788 健康」 | 走 `/health` + `scripts/probe_tier_health.py` |
| 验证已加载 | `/skills` 面板搜 `failover-router-skill` | 显示已加载 |

**日常循环就一句话**：说触发词 → 自动扫描 → 池子滚动更新 → 聊天模型继续指 8788。免费模型生态里"谁挂了谁复活"对你完全无感。

### 安装的 3 条路（按门槛从低到高）

| 路径 | 操作 | 适合 |
|------|------|------|
| **A 插件安装（目标态）** | `plugin/` 子目录就是一个**完整 WorkBuddy 插件包**。把它放到 `~/.workbuddy/plugins/marketplaces/workbuddy-plugins-local/` 下，WorkBuddy 插件市场即识别；或经插件分享机制一键装 | 小白，零门槛 |
| **B 手动 clone** | `git clone` 本仓库 → 把整个目录（不含 `.git`、`plugin/`）拷到 `~/.workbuddy/skills/failover-router-skill/`（必须含大写 `SKILL.md`）→ 重启会话 | 技术型，今天能用 |
| **C 纯手动** | 照上方「快速开始」5 步：部署脚本 → 申请 key → 配 `~/.workbuddy/models.json` → 双击 `启动中继守护.bat` → 下拉框选「自愈中继(8788·全模型兜底)」 | 不依赖 AI 引导的纯手动党 |

> 📌 **结构红线**：WorkBuddy 只认「`<技能目录>/SKILL.md`」这种结构，文件名必须大写 `SKILL.md`。放错位置（如把文件直接丢 `skills/` 根而不建子目录）WorkBuddy 不识别。

## 三层守护

```
L1 计划任务/登录启动   → 保证哨兵活着
L2 sentry.py (60s)   → 保证看门狗活着
L3 watchdog.py (10s) → 保证路由活着 + 代码变更热更
L4 failover_router.py → 实际对外服务 :8788
```

即使进程被杀，3 分钟内自动恢复。

## 故障分型：限流 ≠ 欠费 ≠ 下架

2026-12-24 起，路由对三类故障走**独立通道**，互不误伤：

| 故障类型 | 识别 | 处理 | 恢复 |
|---|---|---|---|
| **限流**（agnes / AMD / NVIDIA / 商汤 / LongCat 等） | 429 + `rate` / `rate_6004` / `Retry-After` | 单模型精确冷却（优先按上游给的 `Retry-After` / `reset at`）；厂商档案聚合后**半开只放 1 个探路** | 成功即整厂复位；失败续冷 90s（封顶 300s） |
| **额度/欠费** | `quota_account` / `quota_model` / `402` | 账户级才触发厂商 1800s 聚合；`quota_model`（如 `SetLimitExceeded`）只锁单模型 | 跨天 `_daily_unlock()` 自动解锁 |
| **模型下架/目录变更** | 404/410 且近 600s 无成功 | 写 `.dead_catalog.json` 持久墓碑；每 30min 只读探测 `/v1/models` 生成 `.catalog_drift.json` | 上游重现自动销碑；**新模型只报告、绝不自动增删 `models.json`** |

> 接入新模型前必查官方实时价格页 + 实测零费用（硅基流动以 `pricingApiItems.realTimePriceCnyUnit` 双零为准，内嵌 `price` 字段有误导），确认免费后再人工登记。

## 运行回归

```bash
pip install -r requirements.txt
python tests/run_all.py        # 6 套回归，不启服务、与生产落盘物理隔离
```

每次 push / PR 自动跑 **CI 出厂质检**（`.github/workflows/test.yml`，Python 3.10/3.11/3.12 矩阵）：
语法编译 → 6 套回归 → 密钥泄露扫描 → 四副本与内嵌层一致性 + 运行态零入库。

## 诚实的限制声明

- 免费模型**不保证 SLA**：随时可能收费、下线、改限流。本 skill 的价值是"自动跟上变化"，不是"保证永不故障"。
- 模型池是**动态**的：配套 `scripts/probe_tier_health.py` 可刷新可用性，建议定期重跑。
- 单机单端口：一个中继实例服务一个 WorkBuddy 实例。

## 文档

- `SKILL.md` — 完整使用说明（原理、配置、维护、安全）
- `TROUBLESHOOTING.md` — 30+ 条实战故障铁律（熔断参数、代理劫持、流式断流续传、视觉退化兜底、token 估算陷阱等）
- `onboarding/PROVIDERS.md` — 8 个厂商注册/申请 key 指南

## 安全

- **不含任何厂商 API Key**，所有 key 由你自己申请、填进你自己的 `models.json`。
- 中继只监听 `127.0.0.1`（本机回环），**不对外网开放**。

## 许可

MIT（见 `LICENSE`）。部署到服务器或商业环境前，请确认各厂商的服务条款允许该用途。
