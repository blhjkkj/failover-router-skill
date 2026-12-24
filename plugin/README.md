# 自愈中继聚合网关（WorkBuddy 插件）

> 🚀 **把一堆"随时可能 429/下线/欠费"的免费模型，变成一个看起来永远稳定的模型。**

本插件安装后自带技能 `failover-router-skill`：把 30+ 个免费大模型（智谱、硅基流动、火山方舟、商汤、NVIDIA NIM、Z.ai……）池化到一个**本地 OpenAI 兼容端点**：

```
http://127.0.0.1:8788/v1/chat/completions
```

调用方永远只面对这一个端点。某模型 429 / 欠费 / 断网 / 下线时，中继**自动熔断并切换下一个模型**，用同一份上下文重发——对调用方完全不可见，任务不停、上下文零丢失。

## 插件里有什么

- 1 个技能：`failover-router-skill`（含 SKILL.md 完整使用说明 + 故障手册 + 申请向导 + 一键扫描接入脚本）
- 无连接器（中继是本地 HTTP 端点，直接调用，不走 MCP）
- 无命令行工具

## 安装后怎么用（在 WorkBuddy 里）

装好插件后，说触发词即自动加载技能：

| 场景 | 怎么说 | 发生什么 |
|------|--------|---------|
| 触发即扫描 | 「自动跟进免费模型」「免费使用智能体」 | 加载技能 → 跑 `auto_intake.py` 扫描接入 → 缺 key 给申请指引、不阻塞 → 既有池照常服务 8788 |
| 手动扫一次 | 「跑一下模型扫描接入」 | 同上（`--dry-run` 可先只看不动） |
| 体检 | 「查一下 8788 健康」 | 走 `/health` + `probe_tier_health.py` |

## 前提

- 本机有 **Python 3.10+**（部署脚本用标准库，零 pip 依赖）
- 能联网访问各厂商 API（个别厂商需代理/VPN，见 `onboarding/PROVIDERS.md`）
- 你需自己申请免费 API Key（不强制，缺 key 时技能会指引你，不申请也能用既有池）

## 快速开始

### ⭐ 小白路径：一键上手（30 秒起步）

**前提**：已装 Python 3.10+（勾选 Add to PATH）。没装去 [python.org/downloads](https://www.python.org/downloads/) 装一下。

```
① 双击「一键上手.bat」   ← 自动探测 Python，拉引导向导
② 选一个免费厂商编号     ← 智谱/商汤/硅基/火山方舟/美团 LongCat/NVIDIA/Z.ai 等
                            （千帆、百炼已核实存在静默转计费风险，默认切断）
③ 粘回 Key             ← 向导自动验证 → 写进 models.json（自动补中继条目）
④ 起中继守护            ← 哨兵→看门狗→路由，约 30 秒 /health 200
⑤ 重启 WorkBuddy，聊天模型下拉选「自愈中继(8788·全模型兜底)」
```

全程一条交互流，不用手抄任何路径或 JSON。想再加厂商，再双击一次即可。

### 进阶路径：手动 5 步

1. **部署**：技能里 `scripts/` 6 个 .py + 2 个 .bat 放同一目录
2. **申请 key**：看 `onboarding/PROVIDERS.md`，注册 1 个或多个免费厂商（可选）
3. **配置池**：复制 `templates/models.template.json` 为 `~/.workbuddy/models.json` 并合并你的模型，或跑 `onboarding/key_setup.py` 交互式添加
4. **启动**：双击 `启动中继守护.bat`，30 秒后访问 `http://127.0.0.1:8788/health` 应返回 JSON
5. **注册自启**（推荐）：双击 `安装第二层哨兵计划任务.bat`

然后在 WorkBuddy 聊天模型下拉框选「自愈中继(8788·全模型兜底)」。

> 💡 **日常更新**：双击 `一键更新.bat`（或让 AI 跑 `python onboarding/intake.py`），自动扫描当下可用免费模型并接入路由，无需手动维护。

## 诚实的限制声明

- 免费模型**不保证 SLA**：随时可能收费、下线、改限流。本插件价值是"自动跟上变化"，不是"保证永不故障"。
- 模型池是**动态**的：配套 `scripts/probe_tier_health.py` 可刷新可用性，建议定期重跑。
- 单机单端口：一个中继实例服务一个 WorkBuddy 实例。

## 文档

- `skills/failover-router-skill/SKILL.md` — 完整使用说明（原理、配置、维护、安全）
- `skills/failover-router-skill/TROUBLESHOOTING.md` — 30+ 条实战故障铁律
- `skills/failover-router-skill/onboarding/PROVIDERS.md` — 8 个厂商注册/申请 key 指南

## 安全

- **不含任何厂商 API Key**，所有 key 由你自己申请、填进你自己的 `models.json`。
- 中继只监听 `127.0.0.1`（本机回环），**不对外网开放**。

## 许可

MIT。部署到服务器或商业环境前，请确认各厂商的服务条款允许该用途。
