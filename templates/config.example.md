# 环境变量配置示例

> 本文件说明如何用环境变量覆盖默认路径/行为。**全部可选**——不设置就用自动推导的默认值。
> 设置方法（Windows）：系统环境变量，或在启动器的 `.bat` 里 `set VAR=value`（启动器已支持 `%~dp0` 推导）。

## 完整变量表

| 变量 | 作用 | 默认 | 设置示例 |
|------|------|------|---------|
| `ROUTER_PYTHON` | 拉起路由/看门狗/哨兵用的 Python 解释器 | `C:\Python314\python.exe` | `set ROUTER_PYTHON=C:\Python311\python.exe` |
| `ROUTER_DIR` | 脚本与日志目录（watchdog 推导用） | 脚本所在目录（`__file__` 派生） | `set ROUTER_DIR=D:\my-router` |
| `ROUTER_MODELS_FILE` | 模型配置文件路径 | `~/.workbuddy/models.json` | `set ROUTER_MODELS_FILE=D:\models\pool.json` |
| `SENTRY_INTERVAL_S` | 哨兵探测周期（秒） | `60` | `set SENTRY_INTERVAL_S=30` |
| `SENTRY_STALL_S` | 看门狗僵死容忍（秒） | `300` | `set SENTRY_STALL_S=180` |

## 关键调度参数（在 failover_router.py 内常量，非环境变量）

以下直接改 `failover_router.py` 顶部的常量即可（**改完会自动热更**，watchdog 检测到 mtime 变更后重启）：

| 常量 | 默认 | 说明 |
|------|------|------|
| `ROUTER_BUDGET` | 100 | 单请求 token 预算（推理 240） |
| 首块窗 | 20 / 推理 40 | 首块延迟窗口（秒），超时切换 |
| idle 窗 | 20(多任务)/25 | 流式静默判定（秒） |
| 并发 | 全局4/厂商2/单模型3 | 并发上限 |
| 黑名单 | 8 员 | 静默黑洞/复读元凶名单 |
| 熔断冷却 | 1800s（quota）/指数退避 | 故障冷却策略 |

> ⚠️ 改常量前先备份；改后跑 `scripts/` 里的回归测试（`_test_peek_hold` / `_cffi_gate` / `_autorestart` / `_orphan_stream` / `_stream_continue`），`py_compile` 抓不到运行期错误。

## 常见坑（详见 TROUBLESHOOTING.md）

- `ROUTER_MODELS_FILE` 必须指向**正确的文件**（桌面端 `~/.workbuddy/models.json` 顶层是数组；CLI 的 `~/.codebuddy/models.json` 顶层是 `{"models":[...]}`）——改错文件=白干。
- `ROUTER_PYTHON` 指向的解释器必须有权限读该目录，且能启动 HTTP 服务。
- 三处登记（`REASONING_MODELS` + 首块窗 + 硬顶分档）必须一致，漏登记=推理模型被误杀。
