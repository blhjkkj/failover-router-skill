#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
failover_router.py —— 本地 OpenAI 兼容中继：429/额度/断网自动换模型，上下文零丢失

原理：WorkBuddy 的 models.json 里加一条指向 http://127.0.0.1:8788/v1/chat/completions
的中继模型。调用方永远只面对这一个"模型"，历史 messages 始终由调用方完整携带，
中继负责：故障判定 -> 熔断冷却 -> 按优先级换模型 -> 原样重发同一份 messages。
切换对调用方不可见 => 上下文天然连续、任务不停。

启动：python failover_router.py            （默认端口 8788；重复启动会自动让位给旧实例）
监控：GET  http://127.0.0.1:8788/health    （查看各模型熔断状态）

常驻方式（2026-10-04 萧康拍板 C）：
  - 计划任务 FailoverRouter-AutoStart：登录时触发，跑 启动failover中继.bat
  - 或直接双击 启动failover中继.bat（bat 自带重复启动防护）
"""

import random
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import threading
import urllib.request
import urllib.error
from urllib.parse import urlparse

# 本机代理会劫持部分 API 域名证书（如 agnes），本地中继场景放宽校验
SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE
from datetime import datetime, timedelta
import datetime as _dt  # noqa: E402  (闸一/闸二 helper 用 _dt.date.today()，上提至顶部避免运行期隐患)

# ⚠️ 关键修复（2026-10-04）：禁用一切系统/环境代理。
# WorkBuddy 会向其子进程注入 HTTP_PROXY/HTTPS_PROXY=127.0.0.1:55873（它自己的内部流量隧道，
# 只服务 WorkBuddy 自身请求，不对外放行）。Python urllib 默认自动读取这些环境变量，
# 导致中继发出的第三方 API 请求全被塞进该隧道 -> 整片 "net: " 空错误假故障。
# 这里显式构造 ProxyHandler({}) 的空代理 opener，让中继永远直连外网。
NO_PROXY_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    urllib.request.HTTPSHandler(context=SSL_CTX),
)

try:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
except ImportError:
    print("需要 Python3"); sys.exit(1)

# 🔧 2026-12-08 skill 化改造：models.json 路径支持环境变量覆盖。
#   默认行为不变（~/.workbuddy/models.json 存在则用，否则回退显式路径）；
#   skill 用户可通过 ROUTER_MODELS_FILE 指向自己的模型配置文件。
MODELS_FILE = os.environ.get("ROUTER_MODELS_FILE") or os.path.expanduser("~/.workbuddy/models.json")
if not os.path.exists(MODELS_FILE):
    # 兜底：脚本同目录的 models.json（skill 用户可从 templates/models.template.json 复制而来）
    MODELS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models.json")
QUEUE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_failover_queue")
LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "failover_router.log")
# 看门狗互监凭据：watchdog 启动时写入自己的 PID，路由维护线程每 60s 复核其存活
WATCHDOG_PID_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "watchdog.pid")
PORT = int(os.environ.get("ROUTER_PORT", "8788"))
# 熔断状态落盘：重启/登录自启后仍记得谁在冷却，不再"复活第一枪"白撞 402/429
HEALTH_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".failover_health.json")

# ---------------- 优先级梯队（数字越小越优先；按实测稳定性排的"主攻顺序"） ----------------
# 可用环境变量 TIER_OVERRIDE 指向自定义 json 覆盖
TIER_FILE = os.environ.get("TIER_OVERRIDE", "")
# 梯队按 2026-10-04 23:35「禁用代理后」的实测耗时重排（全免费模型）。
# ⚠️ 排序依据必须是**禁代理后**的实测值 —— 之前那版是代理劫持下的假数据，不可用。
# 🔴 2026-10-05 15:16 萧康拍板：按"工作性质 × 模型特色"重排梯队
#   背景：llama-3.2-11b 是最快（0.72s）但最弱的 11B 小模型，作为 T0 队首时
#   会主导一切请求 —— 它对复杂任务（多轮/工具/角色扮演）经常幻觉编造进度
#   （见会话日志：连发 4 次"Continue completing the previous tasks"占位话术）。
#   现在把 llama-11b 降到 T2，让 agnes 系列和 sensenova 主导脚本/图文/合规场景。
#   同时通过 _WEAK_MODELS 智能路由：带 tools / 多轮 / 角色扮演场景直接跳过弱模型。
TIER_TEMPLATE = [
    # Tier 0 创作主力（0.8~1.7s 档）：中高质量 + 工具调用 + 速度
    #   定位：短视频脚本 / 图文 / 短剧 / 合规审核 / 日常改写
    #
    # 🔴 2026-10-10 10:35 萧康最终拍板（中文优先 · agnes 兜底 · 快速跳过）：
    #   1. 中文理解能力强的模型放前面，按 T0 队首→末位顺序即"预算消耗顺序"
    #   2. agnes 系列全部沉到 T3 当兜底（网络恢复或 T0 全线熔断时复活接棒）
    #   3. 超时/限流/TCP 阻断必须立刻切换下一个候选（不做短冷却重试）
    #      → 配套改：ROUTER_BUDGET 45→70s、COOLDOWN["net"] 30→180s
    #
    #   梯队排序（2026-10-10 10:45 二次调优，实测 glm-5.2 30s 超时挪至 T1）：
    #     ① sensenova-6.8-flash-lite   商汤 1.1s   中文顶级 + vision + 推理
    #     ② glm-4.6v-flash             Z.ai 1.25s  视觉+中文稳（比 glm-5.2 快 24 倍）
    #     ③ glm-4.5-flash              Z.ai 3.76s  免费+中文通用
    #     ④ ernie-4.5-turbo-32k        百度 3.0s   长期免费兜底
    #   全部为国产中文模型，无一家是英文/代码偏科模型
    #
    #   🔴 glm-5.2 已下沉 T1（深度长文场景），原因：
    #     glm-5.2 是深度推理模型，处理简单任务时也爱思考（15-30s），
    #     若放 T0 ② 位：sensenova 一熔断，紧接着 30s 超时+30s 重试=60s 就烧光预算。
    #     挪到 T1 后，深度长文任务仍能命中它的推理能力，简单任务优先走快速模型。
    #
    #   熔断行为：
    #   · stream_idle/net 单模型熔断 60s 起（指数翻倍，封顶 600s）
    #   · tcp-unreachable（DNS 2-3s 内判死）→ 直接 180s 起步，不再"30s 撞一次"
    #   · 任一候选 mark_fail 后 continue 立刻换下一个（不重试同一模型）
    #   · 45s→70s 预算：给 3-4 次失败模型 + 1 次可用命中留足余量
    ["sensenova-6.8-flash-lite",             # ① 中文最强 + vision + 商汤稳定 1.1s
     "glm-4.6v-flash",                       # ② Z.ai 视觉+中文稳 1.25s（快速备用）
     "ernie-4.5-turbo-32k",                  # ④ 百度长期免费兜底 3.0s
     ],
    # Tier 1 深度长文（2.4~5.5s 档）：长上下文 + 复杂推理
    #   定位：长文本对标拆解 / 数据复盘 / 剧本续集 / 合规深挖
    #   🔴 2026-10-05 15:24：Qwen3.8 系 + glm 系放 agnes-2.0 之前
    #   🔴 2026-10-16 19:40 清理 T0 重复条目（glm-4.5-flash / ernie-4.5-turbo-32k
    #     已在 T0，重复导致 candidates() 每轮多打两条跳过日志）
    ["LongCat-2.6-Flash-Preview",            # 🔴 2026-12-23 19:28 新增 T1 队首：美团 1M ctx + tool✅ + 1.35s + 每日 500 万 token 免费（零点重置）。实测 tool_calls/stream 全通；额度量级远大于 150 次闸门型，放队首做 T0 之后的头号接棒者
     "Qwen3.8-27B",                          # 2.42s ✅ AMD 27B 强推理（通义千问，中文顶级）
     # 🔴 2026-10-15 14:20 Qwen3.8-Flash-Next / DeepSeek-V4-Flash-Vision-Exp 下沉 T2 队首
     #   （今日 1成9断流 / 4成8断流，且两次拖满 120s 硬顶 → 每次烧光 worker 配额拖死 16 池）
     "glm-5.2",                              # 商汤通道，2.5~13.9s ✅ 多轮稳定（中文强）
     # 🔴 2026-12-10 萧康拍板：agnes-2.0-flash 移除（收费/退役，不在免费名单）
     "nvidia/nemotron-3-ultra-550b-a55b",    # 5.46s ✅ 1M 上下文，长文主力
     # 🔴 2026-10-10 10:20 新增：TokenHub 复活 7 款（推理型，实测 200）
     "MiMo-V2.6-Flash",                      # 1.2s TokenHub MiMo V2.6 Flash 高速
     # 🔴 2026-10-11 10:00 新增（每日跟进 automation 实测 200 稳定）
     "nvidia/nemotron-3.5-lightning-30b-a3b",   # 1.06s ✅ NVIDIA 新旗舰 MoE A3B 极速（补 nemotron 家族 T1 位）
     "nvidia/nemotron-3-super-120b-a12b",        # 0.65s ✅ NVIDIA 新主力 MoE A12B（比 550b ultra 快 8 倍）
     # 🔴 2026-10-12 10:00 新增（每日跟进 automation 实测 200 稳定）
     "openai/gpt-oss-20b",                       # 1.89s ✅ NVIDIA GPT-OSS-20B reasoning
     # 🔴 2026-12-10 萧康拍板：agnes-2.5-pro-alpha/beta/3.0-pro 移除（收费档，按原价计费）
     # 🔴 2026-10-16 10:00 新增（每日跟进 automation 实测 200 稳定）
     "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b",  # 1.39s ✅ NVIDIA Nemotron-3.5-Super-VL-120B-A12B（视觉语言 MoE 新旗舰，比 nemotron-3-super-120b 快且支持视觉）
     # 🔴 2026-10-24 10:00 新增（每日跟进 automation 实测 200 稳定）
     "nvidia/nemotron-3.5-bolt-e4b",              # 0.85-2.19s ✅ NVIDIA Nemotron-3.5-Bolt-E4B MoE A4B 极速非推理（补 nemotron 家族 T1 末位，非视觉）
     # 🔴 2026-11-21 10:00 新增（每日跟进 automation 实测 200 稳定；非推理）
     # 🔴 2026-11-27 10:00 新增（每日跟进 automation 实测 200 稳定；非推理文本档）
     "Hy4-flash",                                 # AMD 端点 Hy4-flash（11-27 实测 max_tokens=10 即出 "Hi there!"，非推理；与腾讯 hy4-flash 不同厂商不同 id，供应商冗余）
     # 🔴 2026-11-30 10:00 新增（每日跟进 automation 实测 200 稳定；视觉多模态·非推理）
     "hunyuan-turbos-vision-video-20250728",      # TokenHub 混元 TurboS Vision-Video（11-30 实测 mt=10/256/1024 均稳定，中文 2.7s，无 reasoning；视觉多模态，T1 末位）
     # 🔴 2026-12-04 10:00 新增（每日跟进 automation 实测 200 稳定；非推理快速文本档）
     "minimax-m4",                                # TokenHub MiniMax M4（12-04 实测 mt=10 即出 content=29，512 复测 content=29+rl=78 稳定；非推理快速文本，1M 上下文，T1 末位）
     ],
    # Tier 2 慢/抖/弱/待观察（兜底候选）
    # 🔴 2026-10-10 15:20 重排：把 nemotron 挪到 T2 末位（30-40s 慢 + 3 并发即打满 16/16 池）
    #   原顺序 nemotron 在 T2 ⑥ 位，被前面 5 个（kimi-k3/poolside/llama-11b/GLM-5.3/glm-4.7）
    #   依次过滤后就它一个活着 → 独占所有流量 → WorkBuddy 池 16/16 打满。
    #   新顺序按"响应稳定 + 单次不 hang"排序，把已知稳定/中等的 DeepSeek 系列放前面。
    ["kimi-k3",                              # 商汤通道 ✅ 质量好但限流严（2026-10-05 从 Tier1 降下）
     "poolside/laguna-xs-2.1",               # 抖动大（0.53s~19.9s）
     "glm-4.7-flash",                        # Z.ai，25s 超时
     "deepseek-v4-flash",                    # 🔴 2026-10-09 新增：商汤通道 DeepSeek 推理
     "deepseek-flash",                       # 🔴 2026-10-09 新增：商汤通道 DeepSeek 新命名
     "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",  # 🔴 2026-10-10 15:20 沉底：30-40s 慢+hang 风险
     # 🔴 2026-10-11 10:00 新增（每日跟进 automation 实测 200 稳定）
     "DeepSeek-V4-Flash",                    # AMD 4s   DeepSeek V4-Flash（比 V4.1-Flash 快 8 倍）
     "hunyuan-role-latest",                  # 1s    TokenHub Hunyuan Role 角色扮演专精
     # 🔴 2026-10-12 10:00 新增（每日跟进 automation 实测 200 稳定）
     "deepseek-v4-pro-202606",               # 3.34s TokenHub DeepSeek V4-Pro 202606 新版（推理）
     "glm-5v-turbo",                         # 28.7s TokenHub GLM-5V Turbo（视觉+慢）
     "mimo-v2.5-pro",                        # 8.97s TokenHub MiMo V2.5 Pro（慢）
     "hy-vision-2.0-instruct",               # 1.22s TokenHub HunYuan Vision 2.0
     "youtu-vita",                           # 1.36s TokenHub YouTu-Vita 全模态
     "ernie-4.5-turbo-vl",                   # 0.88s 百度 ERNIE 4.5 Turbo VL 视觉
     # 🔴 2026-10-13 10:00 新增（每日跟进 automation 实测 200 稳定）
     "hy-role",                              # 1.60s TokenHub HunYuan Role 别名（角色扮演专属，兜底）
     # 🔴 2026-10-14 10:00 新增（每日跟进 automation 实测 200 稳定）
     "MiniCPM-V-4.7-35B-A3B",                # 10.2s AMD MiniCPM-V 视觉语言 MoE（中文强，视觉候选）
     "Gemma-4-31B-IT",                       # 2.8s AMD Gemma 4 31B（视觉+文本，历史乱码已修复）
     # 🔴 2026-10-16 10:00 新增（每日跟进 automation 实测 200 稳定）
     # 🔴 2026-10-18 10:00 新增（AMD 端点今日 3/3 稳定）
     "DeepSeek-V4.1-Flash",                    # AMD 5.8s  DeepSeek V4.1-Flash（10-17 端点级不稳定性已翻盘，3/3 中文验证通过 dt 4.35-7.2s）
     # 🔴 2026-10-19 10:00 新增（Qianfan 全线 403 唯 200，独立限免档）
     "deepseek-v4.1-flash-1017",                # Qianfan DeepSeek V4.1 Flash 1017（3/3 中文验证通过 dt 1.20-2.50s，推理型）
     "minimax-m3.1-flash",                     # 🔴 2026-10-20 新增：TokenHub MiniMax M3.1 Flash 独立限免档（3/3 中文 3.0-3.54s，reasoning 206-475，content 35-51；初测 8.65s 慢，T2 末位观察）
     "kimi-k3.1-pro",                           # 🔴 2026-10-25 新增：TokenHub Kimi K3.1 Pro 独立限免档（3/3 中文 6.37-11.46s，reasoning 201-724，content 6-55；推理型，T2 末位观察）
     "kimi-k3.1-pro-highspeed",                 # 🔴 2026-10-25 新增：TokenHub Kimi K3.1 Pro 高速变体（3 次中文内容命中 1/3，reasoning 232-805；推理型，T2 末位冗余）
     "minimaxai/minimax-m3.1-flash",            # 🔴 2026-10-31 新增：NVIDIA MiniMax M3.1 Flash 独立限免档（40 RPM·1M 上下文；3/3 中文 13-30s，非推理今日；延迟较 10-26 的 4-7s 退化，T2 末位慢档观察；10-26 记录称已接但未持久化，今日补登）
     "sensenova-6.8-flash",                     # 🔴 2026-11-03 新增：商汤 SenseNova 6.8-Flash（8/8 目录 +1；512 复测 2.7s content=72 字 reasoning_tokens=71；推理型，T2 末位观察；与 6.8-Flash-Lite 同端点同 key）
     # 🔴 2026-11-05 新增（每日跟进 automation 实测 200 稳定；两模型均深度推理型，配额足够即可用）
     "glm-5.3",                                 # 商汤 SenseNova 目录 +1（9/8）；2048 复测：秋养生 27.58s/695字/rk=1311 · 四神汤 9.53s/295字/rk=609；深度推理，T2 末位观察；与 glm-5.2 同端点同 key
     # 🔴 2026-11-11 新增（每日跟进 automation 实测 200 稳定）
     "ernie-5.5-flash-preview",                 # 百度千帆 目录 +1（28/27）ERNIE 5.5 Flash Preview；512 复测：四神汤 3.23s/茯苓芡实莲子山药✅ · 张仲景 1.71s/东汉末年✅ · 秋养生 3.85s 空(rk=513 烧光)；深度推理型，T2 末位观察；千帆久违可用新档（独立预览档）
     # 🔴 2026-11-12 新增（每日跟进 automation 实测 200 稳定）
     "ernie-light-dt-1.0",                      # 百度千帆 目录 +3（31/28）ERNIE Light DT 1.0；512 复测 1/3 中文（张仲景 282字/东汉末年✅，另 2 次 rk=513 烧光），2048 复测 3/3 全对（四神汤 334字/rk=920 · 张仲景 167字/rk=281 · 立秋养生 695字/rk=1240）；深度推理型，T2 末位观察；千帆免费新档（同 5.5-preview 独立预览模式）
     # 🔴 2026-11-17 新增（每日跟进 automation 实测 200 稳定；TokenHub 目录 +1 = Hy4 flash 11-16 新发）
     # 🔴 2026-11-20 10:00 新增（每日跟进 automation 实测 200 稳定；三模型均推理型，T2 末位观察）
     # 🔴 2026-11-21 10:00 新增（每日跟进 automation 实测 200 稳定；推理型，T2 末位观察）
     # 🔴 2026-12-10 萧康拍板：agnes-2.5-pro-theta 移除（收费档，按原价计费）
     # 🔴 2026-12-02 10:00 新增（每日跟进 automation 实测 200 稳定；三模型均推理型，T2 末位观察）
     "step-5",                                # TokenHub Step 5 正式版（12-01 入目录取代 step-5-preview，P0 换向；中文 2.6s/47字/rl=218；推理型；1M 上下文·支持视觉）
     "lingdt-3.0-flash",                      # 百度千帆 ERNIE LingDT 3.0 Flash（千帆 403 大环境下唯一 200 新档；中文 1.3s/60字/rl=81；推理型）
     "Inkling-2-Mini",                        # AMD Inkling-2-Mini（目录 +1；中文 4.7s/30字/rl=834；推理型）
     "thinkingmachines/inkling-2-small",      # 🔴 2026-12-03 10:00 新增（每日跟进 automation 实测 200 稳定；NVIDIA 目录 +1；中文 3.19s/30字/rl=254；推理型，T2 末位观察）
     # 🔴 2026-12-04 10:00 新增（每日跟进 automation 实测 200 稳定；推理型，T2 末位观察）
     "glm-5.4",                               # TokenHub GLM-5.4（12-04 实测 mt=512 200 content=199+rl=1149，mt=10 空(rl=59 烧光) 推理型；1M 上下文，支持视觉）
     # 🔴 2026-12-05 10:00 新增（每日跟进 automation 实测 200 稳定；推理型，T2 末位观察）
     "Qwen4-35B-A3B",                          # AMD Qwen4-35B-A3B（12-05 实测 mt=10 空(rl=41 烧光)/512 中文 1.41s/34字/rl=236/1024 0.94s，4/4 稳定；推理型；Qwen4 家族 35B总参/3B激活 MoE）
     "LongCat-2.5",                            # 🔴 2026-12-23 19:28 新增 T2 底牌：美团 1M ctx + tool✅ + 推理。⚠️ 额度=实名一次性 1000 万，官方明示用尽后转按量计费（¥2/M 入 ¥8/M 出）→ OFFICIAL_FREE_QUOTA 闸门 40 次/日 兜底防吃穿
     # ⚠️ DeepSeek-V4.1-Flash (AMD) 已 2026-10-05 15:42 提到 T0 首位
     ],
    # Tier 3 四线：欠费/余额不足/网络阻断的复活候选（保留不删，冷却结束自动回位）
    # 🔴 2026-10-10 10:20 追加：AMD + agnes 全线 TCP 阻断（可能需 VPN），降 T3 等网络恢复
    # 🔴 2026-10-13 14:30 追加：hy-mt2 系列翻译模型移到 T3（特殊用途，非通用对话）
    # 🔴 2026-10-16 19:30 移除幽灵 "step-5-preview"（models.json 真实 id 是
    #   stepfun-ai/step-5-preview，已在 T1 队尾；无前缀的旧名永远匹配不上任何模型）
    ["MiniCPM5-2B",                          # 🔴 2026-10-10 AMD 网络阻断
     "MiMo-V2.6-Flash",                      # 🔴 2026-10-10 AMD 网络阻断
     "agnes-3.0-flash",                      # 🔴 2026-10-10 agnes 网络阻断；12-10 解禁（官方全免费档，进 PROMO_BOOST 前列）
     # 🔴 2026-12-10 萧康拍板：agnes-2.5-pro 移除（收费档，按原价计费）
     "agnes-2.5-flash",                      # 🔴 2026-10-10 agnes 网络阻断（注：2026-11-30 退役档，当前仍可调用）
     # （agnes-2.0-flash 2026-10-16 19:40 删 T3 重复：已在 T1 末位正常梯队）
     # 🔴 2026-10-15 19:00 移除 hy-mt2-lite/plus/pro（原 10-13 移入 T3 的翻译模型）
     #   实锤：多轮对话中复读上一条 assistant 消息/队列状态，答非所问
     #   （hy-mt2-pro 与用户截图回复一字不差；plus 同病；lite 也无解题能力）。
     #   翻译专用模型不应混通用对话池，如后续需要翻译能力走独立专用路由。
     # 🔴 2026-11-16 降级：NVIDIA/AMD 端点大清理，以下 5 模型实测确认退役（不移除，留 T3 复活候选）
     "Qwen3.8-Flash-Next",                       # 11-16 实测 404 not available（AMD 下架，原 T2 队首）
     "DeepSeek-V4-Flash-Vision-Exp",             # 11-16 实测 400 not supported（AMD 下架，原 T2）
     "meta/llama-3.2-11b-vision-instruct",       # 11-16 实测 410 Gone（NVIDIA EOL，原 T2）
     # 🔴 2026-12-24 10:25 硅基流动新 key（pk-aczn...DOL）接入兜底位：
     #   官方 pricingApiItems 实时价 input/output 均 0.000000 + 新 key 实测 tool_calls 200；
     #   白名单 SILICONFLOW_FREE_WHITELIST 硬锁这 4 条，绝不放行任何付费变体。
     "Qwen/Qwen3-8B",                           # 32K · 默认推理 · tool 200
     "Qwen/Qwen2.5-7B-Instruct",                # 32K · 0.30s · tool 200 · 流式 200
     "THUDM/GLM-4-9B-0414",                     # 32K · 0.17s · tool 200
     "Qwen/Qwen3.5-4B",                         # 256K · 默认推理 · tool 200（铁律6三处已登记）
     ],
    # Tier 4 本地兜底：断网也能跑（需先启动 ollama）
    # 🔴 2026-10-19 P0-3 曾移除幽灵 "qwen2.5:7b"（models.json 无此 id → 静默跳过＝永远选不中）
    # 🔴 2026-10-19 A1（萧康拍板 a1）：已把 ollama/qwen2.5:7b 正式登记进 models.json
    #    （capabilities.local=true + 端口 11434），并在 candidates() 前置 TCP 探测：
    #    未安装/未启动 → 跳过并打一行日志（不白撞 connection refused）。
    #    本地模型 exempt 于内容任务路由锁（弱模型禁令），但排末位，仅远端全线熔断时才启用。
    # Tier 4 本地兜底（本地 qwen 3 款 · C 盘 NVMe · 三重礼貌）
    #   仅云端全灭/断网时自动启用；正常走云端，不影响用户其他工作。
    #   qwen3.5:4b=主力(思考可关·创作/合规)  qwen3:4b=备选(快·短问答)  qwen3:1.7b=极速(批处理/JSON)
    ["local/qwen3.5:4b", "local/qwen3:4b", "local/qwen3:1.7b"],
]

# ---------------- 熔断参数 ----------------
# 🔴 2026-12-16 厂商级当日请求软护栏（A1·治本：免费额度被超长会话舀干）
#   背景：12-16 那个 3666 条 / multi_turn=74 的超长校对会话，一下午把 15 个模型的
#   当日免费额度逐个舀干（每个 fails=1 撞 quota → 锁到 23:59:59），下午全池只剩
#   MiniCPM 视觉模型硬撑，最终 stream_idle 截断 + 续流无候选 → 卡死 45 分钟。
#   根因：_promo_daily_* 护栏只覆盖显式登记额度的少数模型（商汤/WorkBuddy免积分），
#   火山/Qwen/step/zai/deepseek 等未登记额度的模型完全没有当日用量护栏。
#   对策：按 host 统计当日成功请求数，超阈值就在 candidates 排序里把该厂商模型
#   沉底（软降权，非硬摘除）——让额度大的厂商接棒，细水长流，绝不写 models.json、
#   绝不自动拉黑、绝不影响已登记额度的精确护栏。可用环境变量关闭/调阈值。
_SOFT_QUOTA_ENABLED = os.environ.get("ROUTER_SOFT_QUOTA", "1") != "0"
_SOFT_QUOTA_LIMIT = int(os.environ.get("ROUTER_SOFT_QUOTA_LIMIT", "120"))  # 每厂商每日成功请求软阈值
_SOFT_QUOTA_WARN_AT = 0.8  # 达阈值 80% 开始告警

COOLDOWN = {
    # 🔴 2026-12-11 6004 频率限制（WorkBuddy 平台层 / code:6004）：冷却到 msg 里
    #   给出的精确重置时刻（存 _RATE6004_UNTIL["_last"]）。这里 1800s 只是解析失败时的兜底。
    #   6004 = "usage exceeds frequency limit, reset at <时刻>" —— 账号×模型维度，
    #   与积分/余额无关，官方建议切换其他模型继续用；不参与厂商聚合熔断。
    "rate_6004": 1800,   # 6004 兜底冷却（正常走重置时刻）
    # 🔴 2026-10-16 10:47 90s → 30s：上游 tpm/rpm 型 429（多任务并行打爆配额）恢复快（几秒~30s），
    #   旧 90s 让被限流的模型冷落太久；忙时"并发感知"会避开它，但 30s 后能更快回池复用。
    #   厂商聚合熔断的 rate 分支下限仍是 max(_VENDOR_BREAKER_S,90)=90s（雪崩场景防连撞），二者独立。
    "rate": 30,          # 429：30 秒（并行打爆型限流快速恢复）
    "auth": 300,         # 401/403：5 分钟起（1800s 太长，用户可能只是 key 短暂限流）
    "quota": 3600,       # 额度耗尽/1305/insufficient：1 小时（跨天额度自然恢复可再调大）
    "server": 60,        # 5xx：60 秒起指数翻倍
    # 🔴 2026-11-13 新增：422「input rejected by content safety screening」是
    #   这条请求内容被上游审核挡下，换模型即可解，不是服务端故障。短冷却 30s，
    #   避免主力模型被一次误拒指数锁死 8 分钟（step-5-preview 实测 479s）。
    "safety": 30,        # 422 内容安全拒绝：30 秒
    # 🔴 2026-10-10 10:35 30 → 180s 曾用于 45s 预算场景；11:25 用户反馈"手动能选但中继全灭"
    #   真实场景：11:12:54 sensenova 一次抖动 → 熔断到 11:26:14（180s），
    #             11:19 glm-5 就成功说明网络早恢复了 → 180s 熔断等于让主力"下线"3-10 分钟。
    #   60s 起步 → 60/120/240/480（封顶 600s）：第一次抖动 1 分钟后重探，
    #             连翻两次说明真的挂，指数翻倍到 2-8 分钟再探。
    #   用户手动能通 = 网络恢复的强信号，路由器必须能"感知到"并快速重投。
    "net": 60,           # 超时/连接失败：60 秒起（10:35 的 180 太长，误伤主力）
    "hijack": 60,        # 200+HTML 拦截页（网关伪装成功，如 AMD 间歇性拦截）：60 秒起指数退避
    "empty": 120,        # 200 但正文为空（推理模型把 token 全烧在 thinking 上）：2 分钟
    "tool_limit": 120,   # 模型不支持多 tool-calls（模型级局限）：2 分钟冷却后下次再试
    # 🔴 2026-10-06 12:44 新增：流式中断冷却
    #   场景：sensenova-6.8-flash-lite 处理 WorkBuddy agent 长上下文（100+ 消息）时
    #         频发"发首块 → 静默 90s"。旧逻辑静默后仅补 [DONE] 让客户端"以为成功"，
    #         但正文被截断 → 任务卡住。现在静默即视为失败、熔断换人。
    #   60s 起步 + 指数翻倍（见 cooldown_seconds 里加入 stream_idle）
    "stream_idle": 60,   # 流式中断：60 秒起（后续翻倍至 120/240/480）
}

# 🔴 2026-12-11 6004 频率限制：记录每个模型 msg 里给出的精确重置时刻（unix 秒）。
#   WorkBuddy 平台层 6004 = "usage exceeds frequency limit, reset at YYYY-MM-DD HH:MM:SS"，
#   账号×模型维度、与积分无关。撞到即熔断该模型到重置时刻，并立刻换其他免费模型。
#   classify 写入，mark_fail 读取后清掉。
_RATE6004_UNTIL = {}
_RATE6004_LOCK = threading.Lock()


def _parse_6004_reset(body, now=None):
    """从 6004 响应体解析重置时刻，返回 unix 秒；解析失败返回 None。
    支持中文「将在 YYYY-MM-DD HH:MM:SS 重置」与英文「reset at YYYY-MM-DD HH:MM:SS」。"""
    if not body:
        return None
    now = now or time.time()
    # 标准格式：YYYY-MM-DD HH:MM:SS（可能带 UTC+8 后缀）
    m = re.search(r"(?:reset\s*at|重置(?:时间)?(?:为|是)?|将在)\s*(\d{4})[-/](\d{1,2})[-/](\d{1,2})[ T](\d{1,2}):(\d{2})(?::(\d{2}))?", str(body), re.I)
    if m:
        try:
            y, mo, d, h, mi = (int(x) for x in m.group(1, 2, 3, 4, 5))
            s = int(m.group(6) or 0)
            ts = datetime(y, mo, d, h, mi, s).timestamp()
            # 只接受未来时刻（最多 48h），否则视为无效（防止上游给过期时间导致立即复活空撞）
            if now < ts <= now + 48 * 3600:
                return ts
        except (ValueError, TypeError):
            pass
    return None


# ==================== 🔴 2026-12-24 通道一：限流型厂商差异化处理 ====================
# 背景：agnes / AMD / NVIDIA 等厂商大多只是「瞬时并发限流（rpm/tpm）」，
#   既不是额度耗尽、也不是云宕机。旧版 rate 与 net/server/quota 共用一套厂商
#   聚合熔断（2 次 429 → 整厂 60s），且冷却到期后多个模型同时回池「复活第一枪」
#   又把同一台限流的云打爆 → 形成限流抖动循环；上游 Retry-After / reset 时刻
#   也被忽略，固定 30s 后照撞。
# 处理流程（五步闭环）：
#   ① 分类：429 精确区分 rate / rate_6004 / quota_*，不把限流误判成欠费
#   ② 单模型：优先按 Retry-After / reset 时刻精确冷却，否则走档案短冷却
#   ③ 厂商：仅同窗多个模型都撞 rate 才按厂商档案聚合，阈值/冷却按厂商分级
#   ④ 半开：冷却到期只放行 1 个权重最高的模型探路，不整厂一次性放开
#   ⑤ 复位：探路成功立即清厂商熔断/半开；探路失败续冷（上限 300s）
VENDOR_RATE_PROFILES = {
    # threshold: 同窗 rate 事件数阈值；window: 统计窗；cooldown: 厂商冷却；
    # half_open: 冷却到期后的半开观察窗（秒）
    "apihub.agnes-ai.cn":       {"threshold": 3, "window": 120, "cooldown": 45, "half_open": 60},
    "developer.amd.com.cn":     {"threshold": 3, "window": 120, "cooldown": 45, "half_open": 60},
    "integrate.api.nvidia.com": {"threshold": 2, "window": 120, "cooldown": 45, "half_open": 60},
    "api.qnaigc.com":           {"threshold": 3, "window": 120, "cooldown": 45, "half_open": 60},
    "token.sensenova.cn":       {"threshold": 3, "window": 120, "cooldown": 45, "half_open": 60},
    "api.longcat.chat":         {"threshold": 3, "window": 120, "cooldown": 45, "half_open": 60},
    # 🔴 2026-12-24 12:08 硅基流动 50602 TPM limit 属瞬时限速（实测 Qwen/Qwen3-8B 200/8.3s，
    #   非账户欠费）：旧默认档 60s 冷却 + 半开失败续冷 120s 会把 4 条免费模型整厂锁太久。
    #   温和档阈值 4/120s、冷却 30s、半开 30s，让 TPM 窗口过后快速回池。
    "api.siliconflow.cn":       {"threshold": 4, "window": 120, "cooldown": 30, "half_open": 30},
}
DEFAULT_RATE_PROFILE = {"threshold": 3, "window": 180, "cooldown": 60, "half_open": 60}
# host -> {"until": ts, "probe": mid|None}；只在限流厂商熔断期间存在
_VENDOR_HALFOPEN = {}
# 单模型精确限流重置时刻（classify 写入 _last，mark_fail 消费，5s 新鲜度校验）
_RATE_RESET_UNTIL = {"_last": None, "_ts": 0.0}
_RATE_RESET_LOCK = threading.Lock()


def _rate_profile(host):
    return VENDOR_RATE_PROFILES.get(host, DEFAULT_RATE_PROFILE)


def _parse_rate_reset(body, headers=None, now=None):
    """解析限流重置时刻 / Retry-After 秒数，返回 unix 秒；失败返回 None。

    覆盖三类常见形态：
      · HTTP header Retry-After: 12 / Wed, 21 Oct ... GMT
      · body {"retry_after": 12, "retryAfterMs": 12000, "reset_time": 17980...}
      · body "rate limit reset at YYYY-MM-DD HH:MM:SS" / "请于 ... 后重试"
    只接受 (now, now+3600] 的合理窗口，避免上游陈旧时刻导致立即复活空撞。
    """
    now = now or time.time()
    txt = body if isinstance(body, str) else json.dumps(body or {}, ensure_ascii=False)
    txt = txt or ""
    # 1) Retry-After 头优先（RFC 7231）
    if headers:
        try:
            ra = None
            for k, v in headers.items():
                if str(k).lower() == "retry-after":
                    ra = str(v).strip()
                    break
            if ra and re.fullmatch(r"\d+(?:\.\d+)?", ra):
                d = float(ra)
                if 0 < d <= 3600:
                    return now + d
            elif ra:
                from email.utils import parsedate_to_datetime
                try:
                    ts = parsedate_to_datetime(ra).timestamp()
                    if now < ts <= now + 3600:
                        return ts
                except Exception:
                    pass
        except Exception:
            pass
    # 2) body 里的秒/毫秒字段
    try:
        j = json.loads(txt) if txt.lstrip().startswith("{") else {}
        if isinstance(j, dict):
            for k in ("retry_after", "retryAfter", "retry_after_seconds", "reset_after", "wait_seconds"):
                v = j.get(k)
                if isinstance(v, (int, float)) and 0 < v <= 3600:
                    return now + float(v)
                if isinstance(v, str) and re.fullmatch(r"\d+(?:\.\d+)?", v.strip()):
                    d = float(v.strip())
                    if 0 < d <= 3600:
                        return now + d
            for k in ("retry_after_ms", "retryAfterMs", "reset_after_ms"):
                v = j.get(k)
                if isinstance(v, (int, float)) and 0 < v <= 3600000:
                    return now + float(v) / 1000.0
            for k in ("reset_time", "reset_at", "resets_at"):
                v = j.get(k)
                if isinstance(v, (int, float)):
                    ts = float(v)
                    if ts > 1e12:
                        ts /= 1000.0
                    if now < ts <= now + 3600:
                        return ts
            # 嵌套一层（常见 {"error":{"message":"...","retry_after":15}}）
            for v in j.values():
                if isinstance(v, dict):
                    for k2 in ("retry_after", "retryAfter", "retry_after_seconds", "reset_after"):
                        v2 = v.get(k2)
                        if isinstance(v2, (int, float)) and 0 < v2 <= 3600:
                            return now + float(v2)
                    for k2 in ("reset_time", "reset_at", "resets_at"):
                        v2 = v.get(k2)
                        if isinstance(v2, (int, float)):
                            ts = float(v2)
                            if ts > 1e12:
                                ts /= 1000.0
                            if now < ts <= now + 3600:
                                return ts
    except Exception:
        pass
    # 3) 文本时刻（复用 6004 解析器，窗口收窄到 1h）
    ts = _parse_6004_reset(txt, now=now)
    if ts and ts <= now + 3600:
        return ts
    m = re.search(r"(?:请于|将在|after|in)\s*(\d+(?:\.\d+)?)\s*(?:秒|s|sec|seconds?)\s*(?:后)?(?:重试|再试|retry)?", txt, re.I)
    if m:
        d = float(m.group(1))
        if 0 < d <= 3600:
            return now + d
    return None


def _vendor_halfopen_reset(host):
    """厂商探路成功后复位限流熔断/半开状态。"""
    with _state_lock:
        _VENDOR_HALFOPEN.pop(host, None)
        _VENDOR_COOLDOWN.pop(host, None)
        _VENDOR_FAILURES.pop(host, None)


# ==================== 🔴 2026-12-24 通道二：动态目录漂移处理 ====================
# 背景：Agnes / AMD / NVIDIA 等厂商的模型目录经常上下架。旧版只能等撞 404/410
#   才被动判 dead，且 dead 锁到当日末、次日 0 点又全部复活重新撞一遍；
#   新上架模型则完全靠人工发现。
# 处理流程（四步闭环）：
#   ① 被动确认：404/410（且非近 600s 成功过的请求侧错配）写入持久墓碑
#      .dead_catalog.json，跨天不再复活空撞
#   ② 主动探测：维护线程每 30min 对动态目录厂商 GET /v1/models，
#      写 .catalog_drift.json 漂移报告（下架候选 / 新上架候选）
#   ③ 复活销碑：上游目录重新出现墓碑 id → 自动销墓碑 + 清 dead 冷却
#   ④ 人工准入：新上架模型**只报告不自动接入**（铁律 31/34：必须先查官方
#      价格页 + 实测免费 + 人工确认，绝不自动改 models.json / 梯队，防误扣费）
CATALOG_DYNAMIC_HOSTS = (
    "apihub.agnes-ai.cn",
    "developer.amd.com.cn",
    "integrate.api.nvidia.com",
    "api.qnaigc.com",
    "token.sensenova.cn",
    "api.longcat.chat",
    "api.siliconflow.cn",
    "api-inference.modelscope.cn",
)
CATALOG_PROBE_INTERVAL_S = int(os.environ.get("ROUTER_CATALOG_INTERVAL", "1800"))
CATALOG_FILE = os.environ.get("ROUTER_CATALOG_FILE") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), ".catalog_drift.json")
DEAD_CATALOG_FILE = os.environ.get("ROUTER_DEAD_CATALOG_FILE") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), ".dead_catalog.json")
_dead_catalog = {}            # mid -> {"host", "first", "last", "hits"}
_dead_catalog_ts = 0.0
_LAST_CATALOG_REPORT = {}     # host -> 上次报告的指纹（无变化不刷日志）


def _atomic_json_write(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _dead_catalog_load():
    global _dead_catalog, _dead_catalog_ts
    if not os.path.isfile(DEAD_CATALOG_FILE):
        return
    try:
        with open(DEAD_CATALOG_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            _dead_catalog = {k: v for k, v in d.items() if isinstance(v, dict)}
            _dead_catalog_ts = os.path.getmtime(DEAD_CATALOG_FILE)
    except Exception as e:
        log("⚠️ 死模型墓碑加载失败（不阻塞路由）: %s" % e)


def _dead_catalog_save():
    """仅服务实例写盘（与 _PROMO_DAILY_PERSIST 同保护），离线 import 绝不覆盖生产墓碑。"""
    if not _PROMO_DAILY_PERSIST:
        return
    try:
        _atomic_json_write(DEAD_CATALOG_FILE, _dead_catalog)
    except Exception as e:
        log("⚠️ 死模型墓碑落盘失败: %s" % e)


def _dead_catalog_tombstone(mid, host):
    now = time.time()
    e = _dead_catalog.get(mid)
    if e:
        e["last"] = now
        e["hits"] = int(e.get("hits", 1)) + 1
    else:
        _dead_catalog[mid] = {"host": host, "first": now, "last": now, "hits": 1}
    _dead_catalog_save()


def _dead_catalog_revive(mid):
    if mid in _dead_catalog:
        _dead_catalog.pop(mid, None)
        _dead_catalog_save()
        return True
    return False


MAX_CONTEXT_SHRINK = 2   # 上下文超限时最多裁剪重试次数

# ---------------- 推理模型保护（2026-10-04 23:20）----------------
# 事故背景：TokenHub 全家 402 欠费后，sensenova-6.8-flash-lite 成为主力接棒者。
# 它是推理模型：thinking 会优先吃掉 token 预算，预算一紧张 content 就是空串 ——
# 客户端读到空正文 == "No response received from model"(10000)。
# 对策：① 转发前把 max_tokens 抬到下限，给 thinking 留出余量；② 兜底搬运（见 dispatch）。
# ---------------- 推理模型保护（2026-10-04 23:20）----------------
# 事故背景：TokenHub 全家 402 欠费后，sensenova-6.8-flash-lite 成为主力接棒者。
# 它是推理模型：thinking 会优先吃掉 token 预算，预算一紧张 content 就是空串 ——
# 客户端读到空正文 == "No response received from model"(10000)。
# 对策：① 转发前把 max_tokens 抬到下限，给 thinking 留出余量；② 兜底搬运（见 dispatch）。
REASONING_MODELS = {
    "sensenova-6.8-flash-lite",
    "agnes-2.5-flash",        # 🔴 2026-10-05 15:16 补入：日志显示 14:38-14:39 有 4 次 reasoning 兜底搬运
    # 🔴 2026-12-10 萧康拍板：agnes-2.5-pro 移除（收费档）
    "agnes-3.0-flash",
    "glm-4.7-flash", "glm-4.6v-flash",
    "glm-5.2",                # 商汤推理模型
    "kimi-k3",
    "deepseek-ai/DeepSeek-R1", "DeepSeek-V4.1-Flash",
    "DeepSeek-V4-Flash-Vision-Exp",
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
    "glm-5.3-flashx",
    # 🔴 2026-12-04 10:00 新增（每日跟进 automation 实测 200；推理型）
    "glm-5.4",            # TokenHub GLM-5.4（12-04 实测 mt=512 content=199+rl=1149，推理型）
    # 🔴 2026-10-09 10:30 新增（从免费清单实测接入）
    "deepseek-v4-flash",      # 商汤通道 DeepSeek 推理模型
    "deepseek-flash",         # 商汤通道 DeepSeek 新命名
    "ernie-4.5-turbo-32k",    # 百度千帆 ERNIE 4.5（保守起见）
    # 🔴 2026-10-10 10:20 新增（TokenHub 复活：7 款推理型，实测 200）
    "MiMo-V2.6-Flash",        # TokenHub MiMo V2.6 Flash（1.2s，推理型）
    # 🔴 2026-10-11 10:00 新增（每日跟进 automation 实测 200，reasoning_tokens 有消耗）
    # 🔴 2026-10-12 10:00 新增（每日跟进 automation 实测 200，reasoning/推理型）
    "openai/gpt-oss-20b",         # NVIDIA GPT-OSS-20B（reasoning 消耗 token）
    "deepseek-v4-pro-202606",     # TokenHub DeepSeek V4-Pro 202606（推理）
    # 🔴 2026-12-10 萧康拍板：agnes-3.0-pro 移除（收费档）
    # 🔴 2026-10-16 10:00 实测归入（AMD 端点直接测试）：
    #   Qwen3.8-27B 单请求 71 prompt + 一句话问题 -> 烧 265 reasoning tokens，
    #   正文仅 17 字却耗时 43s（AMD 推理端 ~6 token/s 慢性子）。
    #   旧代码未登记 -> 走"非推理"超时档（idle 25s）砍思考流 -> 反复 120s 硬顶砍断 -> 用户重发 -> 前端 429。
    "Qwen3.8-27B",               # AMD Qwen 3.8 27B（推理型，中文强但慢；权重响应时长惩罚自动沉底）
    # 🔴 2026-10-18 20:35 补入 Qwen3.8-Flash-Next（直连实证：max_tokens=20 时
    #   reasoning 28 字 / content 0，finish_reason=length——同 Qwen3.8-27B 的
    #   AMD 推理端点）。漏登记后果今天 14:59 实证：141KB 思考流走到"非推理"
    #   20s 静默窗被误杀 empty 换人。登记后：max_tokens 抬档 + peek 静默窗
    #   28s（BIG 档）+ pump idle 45s，思考停顿不误砍。
    "Qwen3.8-Flash-Next",        # AMD Qwen 3.8 Flash Next（推理型，10-15 因断流沉 T2 队首）
    "deepseek-v4.1-flash-1017",      # 🔴 2026-10-19 新增：Qianfan DeepSeek V4.1 Flash 1017（3/3 中文稳定 1.20-2.50s，reasoning_tokens 20-205）
    "minimax-m3.1-flash",            # 🔴 2026-10-20 新增：TokenHub MiniMax M3.1 Flash（3/3 中文 3.0-3.54s，reasoning 206-475 字）
    "kimi-k3.1-pro",               # 🔴 2026-10-25 新增：TokenHub Kimi K3.1 Pro（3/3 中文 6.37-11.46s，reasoning 201-724 字）
    "kimi-k3.1-pro-highspeed",     # 🔴 2026-10-25 新增：TokenHub Kimi K3.1 Pro Highspeed（3 次中文 reasoning 232-805 字）
    # 🔴 2026-10-16 19:30 补入（直连实证：max_tokens=20 时 content=null + reasoning_content 有内容，
    #   finish_reason=length——token 全烧思考。未登记的后果：① max_tokens 只给 1024 默认档，
    #   ping/agent 占位小请求（mt=20~99）正文必空 → fix_empty_content 短 reasoning 不搬 →
    #   判 empty 白白换人；② 思考停顿 30s+ 拿不到 REASONING 45s 宽容档被误砍；
    #   ③ 复杂任务 mt 抬升 4000 不生效）
    "minimaxai/minimax-m3.1-flash",  # 🔴 2026-10-31 新增：NVIDIA MiniMax M3.1 Flash（10-26 曾观测 reasoning 85-268，同家族 Tencent minimax 已登记，保守一致）
    "sensenova-6.8-flash",           # 🔴 2026-11-03 新增：商汤 SenseNova 6.8-Flash（512 复测 reasoning_tokens=71，推理型）
    "glm-5.3",                       # 🔴 2026-11-05 新增：商汤 SenseNova GLM-5.3（2048 复测 rk=609-1311，推理型）
    "ernie-5.5-flash-preview",       # 🔴 2026-11-11 新增：百度千帆 ERNIE 5.5 Flash Preview（512 复测 rk=216-513，深度推理型）
    "ernie-light-dt-1.0",            # 🔴 2026-11-12 新增：百度千帆 ERNIE Light DT 1.0（2048 复测 rk=281-1240，深度推理型）
    # 🔴 2026-11-20 10:00 新增（每日跟进 automation 实测 200，512 复测 reasoning_content 消耗）
    # 🔴 2026-12-10 萧康拍板：agnes-2.5-pro-theta 移除（收费档）
    # 🔴 2026-12-02 10:00 新增（每日跟进 automation 实测 200，均推理型：512 复测 reasoning_content 有消耗）
    "step-5",                              # TokenHub Step 5 正式版（中文 2.6s，rl=218；推理型）
    "lingdt-3.0-flash",                    # 百度千帆 ERNIE LingDT 3.0 Flash（中文 1.3s，rl=81；推理型）
    "Inkling-2-Mini",                      # AMD Inkling-2-Mini（中文 4.7s，rl=834；推理型）
    "thinkingmachines/inkling-2-small",    # 🔴 2026-12-03 新增：NVIDIA thinkingmachines Inkling-2-Small（512 复测 reasoning_content 有消耗，rl=254；推理型）
    "Qwen4-35B-A3B",                       # 🔴 2026-12-05 新增：AMD Qwen4-35B-A3B（12-05 实测 mt=10 空(rl=41 烧光)/512 中文有效，推理型）
    "LongCat-2.6-Flash-Preview",           # 🔴 2026-12-23 19:28 新增：美团 LongCat 2.6 Flash（实测"3个苹果"算术题 reasoning_tokens=162，默认思考开；须吃 40s 首块窗 + 4000 mt 下限）
    "LongCat-2.5",                         # 🔴 2026-12-23 19:28 新增：美团 LongCat 2.5（实测 reasoning_content 有内容，1M ctx；T2 底牌位）
    "Qwen/Qwen3.5-4B",                     # 🔴 2026-12-24 10:20 新增：硅基流动官方实时价 0/0，实测默认思考（reasoning_tokens=244），须吃 40s 首块窗 + mt 下限
    # glm-5.3-flash（TokenHub）小写 id 已在 line 271 集合内（与 Z.ai/AMD 同名共用），无需重复
}
# 🔴 2026-10-05 15:16 分层 max_tokens 下限（参照官方文档）
#   推理模型：thinking 会吃掉预算，必须留足余量
#   Agnes 家族：官方默认输出 4096，推理时抬到 800 就能覆盖短脚本
#   视觉模型：视觉 token 消耗大，抬到 1200 避免正文被吃光
#   其他：2048 起步，脚本/图文基本够用
MAX_TOKENS_FLOOR = {
    # 第一档：推理模型（thinking 吃 token）
    "sensenova-6.8-flash-lite": 2000,
    "glm-4.7-flash": 2000, "glm-4.6v-flash": 2000,
    "glm-5.2": 2000,
    "kimi-k3": 2000,
    "deepseek-ai/DeepSeek-R1": 2000, "DeepSeek-V4.1-Flash": 2000,
    "DeepSeek-V4-Flash-Vision-Exp": 2000,
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning": 2000,
    "glm-5.3-flashx": 2000,
    # 第二档：Agnes 家族（官方默认输出 4096，抬到 800 足够日常）
    "agnes-2.5-flash": 1500,
    "agnes-2.5-pro": 1500,
    "agnes-3.0-flash": 1500,
    "agnes-2.0-flash": 1500,
    # 第三档：视觉/长上下文模型（多模态 token 消耗大）
    "MiniCPM5-2B": 1200,
    "meta/llama-3.2-11b-vision-instruct": 1200,
    "nvidia/nemotron-3-ultra-550b-a55b": 2048,
    # 第四档：其他（默认）
    "Qwen3.8-27B": 2048,
    "Qwen3.8-Flash-Next": 2048,
    "poolside/laguna-xs-2.1": 2048,
    "MiMo-V2.6-Flash": 2048,
    "GLM-5.3-Flash": 2048,
    "hy3": 2048, "hy4-preview": 2048, "kimi-k2.8-preview": 2048,
    "minimax-m2.7": 2048, "qwen2.5:7b": 2048,
    # （原 "step-5-preview" 无前缀幽灵条目 2026-10-16 19:30 删除；
    #  真实 id "stepfun-ai/step-5-preview" 见下方 10-16 新增段）
    # 🔴 2026-10-10 TokenHub 复活（推理型需 2000 下限）
    "glm-5": 2000, "glm-5-turbo": 2000, "glm-5.1": 2000,
    "kimi-k2.6": 2000, "kimi-k2.7-code": 2000,
    "mimo-v2.6-pro": 2000, "mimo-v2.6-flash": 2000,
    # 🔴 2026-10-11 每日跟进新增（推理型/视觉下限 2000，普通模型 2048）
    "deepseek-v4-pro": 2000, "deepseek-v4-pro-0813": 2000,
    "hunyuan-t1-vision-20250916": 2000,   # 视觉+推理
    "nvidia/nemotron-3-super-120b-a12b": 2048,
    "nvidia/nemotron-3.5-lightning-30b-a3b": 2048,
    "DeepSeek-V4-Flash": 2048,
    "hunyuan-role-latest": 2048,
    # 🔴 2026-12-23 19:28 美团 LongCat（推理型 + 1M ctx/256K 输出，mt 给小必被思考吃光）
    "LongCat-2.6-Flash-Preview": 2048,
    "LongCat-2.5": 2048,
    "Qwen/Qwen3.5-4B": 2048,               # 🔴 2026-12-24：硅基免费推理模型，实测 reasoning_tokens=244
    # 🔴 2026-10-12 10:00 新增（每日跟进 automation 实测 200 稳定）
    "openai/gpt-oss-20b": 2000,                    # 推理型
    "agnes-2.5-pro-alpha": 1500,
    "agnes-2.5-pro-beta": 1500,
    "agnes-3.0-flash-max": 1500,
    "deepseek-v4-flash-0731": 2048,
    "deepseek-v4-flash-202605": 2048,
    "deepseek-v4-pro-202606": 2000,                # 推理型
    "glm-5.3": 2048,
    "kimi-k2.7-code-highspeed": 2000,              # 推理型
    "minimax-m3": 2048,
    # 🔴 2026-10-13 10:00 新增（每日跟进 automation 实测 200 稳定）
    "hy-role": 2048,                            # 角色扮演别名（非推理型）
    "hy-mt2-lite": 1024, "hy-mt2-plus": 1024,  # 翻译模型短输出（2026-10-15 已移出梯队，仅留配置兜底）
    "deepseek/deepseek-v4-flash-vision-exp": 1200, # 视觉
    "glm-5v-turbo": 1200,                          # 视觉
    "mimo-v2.5-pro": 2048,
    "hy-vision-2.0-instruct": 1200,                # 视觉
    "youtu-vita": 1200,                            # 视觉/全模态
    "ernie-4.5-turbo-vl": 1200,                    # 视觉
    # 🔴 2026-10-14 10:00 新增（AMD 视觉语言模型）
    "MiniCPM-V-4.7-35B-A3B": 1200,                # AMD 视觉语言 MoE
    "Gemma-4-31B-IT": 1200,                       # AMD 视觉+文本
    # 🔴 2026-10-15 10:00 新增（每日跟进 automation 实测 200 稳定）
    "agnes-3.0-pro": 1500,                         # Agnes 家族统一 1500 下限
    # 🔴 2026-10-16 10:00 新增（每日跟进 automation 实测 200 稳定）
    "deepseek-v4.1-flash-1017": 2000,              # 🔴 2026-10-19 Qianfan 独立限免，推理型
    "minimax-m3.1-flash": 2000,                     # 🔴 2026-10-20 TokenHub MiniMax M3.1 Flash 独立限免，推理型
    "kimi-k3.1-pro": 2000,                        # 🔴 2026-10-25 TokenHub Kimi K3.1 Pro 独立限免，推理型
    "kimi-k3.1-pro-highspeed": 2000,              # 🔴 2026-10-25 TokenHub Kimi K3.1 Pro Highspeed 独立限免，推理型
    "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b": 1200,  # 视觉模型（多模态 token 消耗大）
    "nvidia/nemotron-3.5-bolt-e4b": 2048,           # 🔴 2026-10-24 NVIDIA Nemotron-3.5-Bolt-E4B（非推理型，与 lightning-30b-a3b 同家族）
    "minimaxai/minimax-m3.1-flash": 2000,           # 🔴 2026-10-31 NVIDIA MiniMax M3.1 Flash 独立限免，推理型（10-26 观测 reasoning 85-268，保守一致）
    "sensenova-6.8-flash": 2000,                     # 🔴 2026-11-03 商汤 SenseNova 6.8-Flash 推理型（512 复测 reasoning_tokens=71）
    "ernie-5.5-flash-preview": 2048,                 # 🔴 2026-11-11 百度千帆 ERNIE 5.5 Flash Preview（深度推理型，512 下可烧光预算）
    "ernie-light-dt-1.0": 2048,                      # 🔴 2026-11-12 百度千帆 ERNIE Light DT 1.0（深度推理型，512 下可烧光预算）
    # 🔴 2026-11-20 10:00 新增（每日跟进 automation 实测 200，推理型 max_tokens 需抬档防烧光）
    # 🔴 2026-11-21 10:00 新增（每日跟进 automation 实测 200）
    "agnes-2.5-pro-theta": 1500,                     # Agnes 家族统一 1500 下限（推理型）
    "hunyuan-turbos-vision-video-20250728": 2048,    # 🔴 2026-11-30 每日跟进新增：TokenHub 混元 TurboS Vision-Video（视觉多模态·非推理，抬档防多模态烧光）
    # 🔴 2026-12-02 10:00 新增（每日跟进 automation 实测 200，推理型 max_tokens 需抬档防烧光）
    "step-5": 2048,                                  # TokenHub Step 5 正式版（推理型，1M 上下文）
    "lingdt-3.0-flash": 2048,                        # 百度千帆 ERNIE LingDT 3.0 Flash（推理型）
    "Inkling-2-Mini": 2048,                          # AMD Inkling-2-Mini（推理型）
    "thinkingmachines/inkling-2-small": 2048,        # 🔴 2026-12-03 新增：NVIDIA thinkingmachines Inkling-2-Small（推理型）
    "Qwen4-35B-A3B": 2048,                            # 🔴 2026-12-05 新增：AMD Qwen4-35B-A3B（推理型，512 下可烧光预算）
}
MAX_TOKENS_DEFAULT_FLOOR = 1024   # 未登记模型的兜底下限
REASONING_MIN_TOKENS = 1500       # 保留：给旧引用做向后兼容
# 🔴 2026-10-11 10:32 / 2026-10-12 收紧: reasoning 长度 < 此值时 не搬运到 content.
#   Короткий reasoning (<100 chars) — это обычно "我要查看文件、运行校验" type计划碎片.
#   Снижен с 200 до 100: раньше некоторые нормальные ответы обрезались.
REASONING_MOVE_MIN_CHARS = int(os.environ.get("ROUTER_REASONING_MOVE_MIN", "200"))

# 🔴 2026-10-05 15:16 智能路由：弱模型黑名单
#   llama-3.2-11b 是 11B 小模型，对复杂任务（多轮/工具/角色扮演）容易幻觉编造。
#   以下任一条件命中时，直接跳过 _WEAK_MODELS 里的模型：
#     · 请求带 tools（工具调用场景）
#     · messages 长度 > 5（多轮上下文）
#     · system prompt 出现"你是"（角色扮演/专家模式）
#     · messages 长度 > 3 且总字符 > 2000（长对话）
#   🔴 2026-10-05 16:27 追加 AMD DeepSeek-V4.1-Flash：
#     AMD Radeon Cloud 对复杂流式请求（多轮+tools）会先发首 token 然后静默 90s
#     触发 STREAM_IDLE_TIMEOUT_WIDE 收尾 → 返回空内容 → WorkBuddy 报 10000
#     AMD 在简单请求上仍是 0.88s 主力，只在复杂请求上跳过
_WEAK_MODELS = {
    "meta/llama-3.2-11b-vision-instruct",
    "MiniCPM5-2B",                # 2B 小模型，多轮场景不稳
    "DeepSeek-V4.1-Flash",        # AMD：复杂流式会静默 90s → 空内容（10000）
    # 🔴 2026-10-15 07:05 追加：NVIDIA GPT-OSS-20B 不支持 Gemini 风格工具调用
    #   症状：WorkBuddy 前端发送 functions.SearchAndOpen 类工具名，NIM 后端（Rust 实现）
    #         解析崩溃返回 400 `unexpected tokens remaining in message header: Some("to")=...`
    #         但日志里 200 状态，metrics 显示成功 → 前端报错但中继未熔断。
    #         对策：有 tools 的复杂任务跳过该模型，简单请求仍走它（1.89s 主力）。
    "openai/gpt-oss-20b",         # NVIDIA GPT-OSS-20B：Gemini 工具调用格式崩 400
}
ROLEPLAY_KEYWORDS = ("你是", "扮演", "persona", "You are", "as an", "作为")

# ============================================================================
# 🔴 2026-10-05 智能模态路由：内容分析器 + 多模态能力表
# ---------------------------------------------------------------------------
# 用户拍板：
#   · 请求含图片/视频/视觉识别 → 只走 supportsImages=True 的模型（严格过滤）
#   · 请求纯文本（理解/生成/翻译/脚本/改写） → 优先走纯文本模型（保留原梯队顺序）
#   · 分流对调用方透明，调用方只需发 /v1/chat/completions
#
# 检测信号（任一命中即判为多模态）：
#   1) OpenAI content-parts 格式：content 是 list 且存在 type 属于
#      {"image_url","image","input_image","file","video","input_video"} 的分片
#   2) content 是字符串但含明确多模态关键词（"这张图/看图/图片/视频/截屏/OCR/识别图..."）
#      —— 用户可能在文本里让模型"看图"，即使没真传 image_url
#   3) 消息级字段："image_url" / "images" / "video_url" 出现在 message 顶层
# ============================================================================

# 已确认视觉能力但未在 models.json supportsImages 里标注的模型（人工白名单）。
# 场景：某些上游模型明明支持视觉，但接入时的 supportsImages 字段被保守地置 False，
#       导致多模态请求被路由器错误地过滤掉。此表用于覆盖。
# ============================================================
# 🔴 P0-3（2026-10-19 萧康拍板）任务类型路由锁
#   请求头 x-task-type: content_create | qc | capture | chat
#   content_create / qc = 创作/质检任务 → **禁止路由到弱模型**（幻觉污染内容与判定）
#   弱模型判定双源：① 历史 _WEAK_MODELS ② models.json capabilities.weak（新口径单一事实源）
# ============================================================
CONTENT_TASK_TYPES = {"content_create", "qc"}


# ============================================================
# 🔴 2026-12-18 A 方案（萧康拍板）模型能力分类 + 等级软偏好
#   能力轴：vision / reasoning / tools / long_ctx（text = 默认轴，不加成）
#   等级：S/A/B/C —— 判定依据 = `参考/模型能力等级表.json`
#        （源数据 = .failover_health.json 实测 ok/fail/dur + models.json capabilities
#         + REASONING_MODELS + TIER_TEMPLATE 位置，2026-12-18 四源联合判定）
#   用法：客户端请求头 `x-task-type: <任务类型>,<能力轴>`（如 content_create,reasoning）
#         router 按「能力轴命中 × 等级」给候选模型加成分数（S+0.55/A+0.30），
#         只改排序、不改候选池成员 —— 不破坏多模态护栏/弱模型锁/厂商熔断。
#   目标：把对应能力的 S 级模型排到最前 → 首次命中率↑ → 切换次数↓ → token 省。
# ============================================================
CAPABILITY_AXES = ("vision", "reasoning", "tools", "long_ctx", "text", "any")
CAPABILITY_NOOP = ("", "text", "any", "*", "chat")   # 无加成的空标签
# 内置基线等级表（S=又快又能打 / A=能力在线的中坚；热加载文件可覆盖）
CAPABILITY_GRADES = {
    "S": [
        "agnes-2.5-flash",            # ok=16926 dur=1.8s 中文创作主力·推理·工具·长文524K
        "sensenova-6.8-flash",        # ok=10413 dur=2.8s 视觉+推理全能
        "agnes-3.0-flash",            # ok=3821  dur=2.0s 极速
        "Qwen4-35B-A3B",              # ok=1410  dur=1.4s 快速推理新档
    ],
    "A": [
        "sensenova-6.8-flash-lite",   # ok=11749 dur=9.5s 视觉+推理
        "MiniCPM-V-4.7-35B-A3B",      # ok=917   视觉主力（慢 38.7s）
        "glm-4.6v-flash",             # 视觉+推理（抖）
        "step-5",
        "glm-5v-turbo",
        "hy-vision-2.0-instruct",
        "z-ai/glm-5.3-flash",
        "hunyuan-turbos-vision-video-20250728",
        "LongCat-2.5",
    ],
}
# 加成幅度：刻意小于 health_weight 的健康差量级 —— 坏模型照样沉底，好模型才被抬升
CAPABILITY_BONUS = {"S": 0.55, "A": 0.30}
CAPABILITY_GRADES_FILE = os.environ.get("ROUTER_CAPABILITY_GRADES") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "router_capability_grades.json")
_CAP_GRADE_CACHE = {"mtime": 0, "data": None}
_CAP_AXIS_CACHE = {"ts": 0.0, "data": {}}
_CAP_LOG_TS = {}   # 能力软偏好日志节流（能力标签 -> 上次打日志时间）
_CAP_UNKNOWN_SEEN = set()   # 已提示过的未知能力标签（避免每请求刷屏）
_LONG_CTX_MIN = 100000   # 长文轴门槛：maxInputTokens ≥ 10 万（对标拆解/数据复盘）


def _load_capability_grades():
    """读等级表热加载文件（不存在/坏档 → 内置 CAPABILITY_GRADES），mtime 缓存。
    格式：{"grades": {"S": ["id"...], "A": [...]}, "remove": {"A": ["id"...]}}"""
    global _CAP_GRADE_CACHE
    base = {g: set(v) for g, v in CAPABILITY_GRADES.items()}
    try:
        _mt = os.path.getmtime(CAPABILITY_GRADES_FILE)
    except Exception:
        return base
    if _CAP_GRADE_CACHE["mtime"] == _mt and _CAP_GRADE_CACHE["data"] is not None:
        return _CAP_GRADE_CACHE["data"]
    try:
        with open(CAPABILITY_GRADES_FILE, encoding="utf-8") as f:
            data = json.load(f)
        merged = {g: set(v) for g, v in base.items()}
        for g, ids in (data.get("grades") or {}).items():
            if isinstance(ids, list):
                merged.setdefault(str(g).upper(), set()).update(
                    x for x in ids if isinstance(x, str))
        for g, ids in (data.get("remove") or {}).items():
            bucket = merged.get(str(g).upper())
            if bucket and isinstance(ids, list):
                bucket.difference_update(ids)
        _CAP_GRADE_CACHE = {"mtime": _mt, "data": merged}
        return merged
    except Exception:
        return base


def _capability_axis_sets():
    """能力轴 -> 模型 id 集合（TTL 60s 缓存，跟随 models.json 热加载）。"""
    global _CAP_AXIS_CACHE
    now = time.time()
    if _CAP_AXIS_CACHE["data"] and (now - _CAP_AXIS_CACHE["ts"]) < 60:
        return _CAP_AXIS_CACHE["data"]
    try:
        models = load_models()
    except Exception:
        return _CAP_AXIS_CACHE["data"] or {}
    out = {"vision": set(), "reasoning": set(), "tools": set(), "long_ctx": set()}
    for mid, m in models.items():
        try:
            if is_multimodal_capable(m):
                out["vision"].add(mid)
            if mid in REASONING_MODELS or m.get("supportsReasoning"):
                out["reasoning"].add(mid)
            if m.get("supportsToolCall"):
                out["tools"].add(mid)
            if (m.get("maxInputTokens") or 0) >= _LONG_CTX_MIN:
                out["long_ctx"].add(mid)
        except Exception:
            continue
    _CAP_AXIS_CACHE = {"ts": now, "data": out}
    return out


def capability_bonus(mid, capability=""):
    """能力软偏好加成：命中能力轴的 S 级 +0.55 / A 级 +0.30，其余 0.0。
    兼容复合写法（"reasoning,tools" 取第一段；解析在 handler 已做，这里双保险）。"""
    if not capability or capability in CAPABILITY_NOOP:
        return 0.0
    axis = capability.split(",")[0].strip() if "," in capability else capability
    if axis in CAPABILITY_NOOP or axis not in CAPABILITY_AXES or axis == "text":
        return 0.0
    if mid not in _capability_axis_sets().get(axis, ()):
        return 0.0
    grades = _load_capability_grades()
    for g in ("S", "A"):
        if mid in grades.get(g, ()):
            return CAPABILITY_BONUS[g]
    return 0.0


def _is_weak_model(mid, m=None):
    if mid in _WEAK_MODELS:
        return True
    try:
        caps = (m or {}).get("capabilities") or {}
        return bool(caps.get("weak"))
    except Exception:
        return False


# ============================================================
# 🔴 2026-10-19 A1（萧康拍板 a1）本地断网兜底探测
#   背景：T4 原引用的 qwen2.5:7b 在 models.json 里无登记（幽灵），
#         被 P0-3 清理后「断网兜底」名存实亡。
#   现登记 ollama 模型 + capabilities.local=true，并在进候选池前探 TCP 端口：
#     · ollama 没装/没启动 → 直接跳过并打日志，不白撞 connection refused（每次省 1-3s）
#     · 探测结果缓存 LOCAL_PROBE_TTL 秒（默认 30s），避免每个请求都开 socket
#   语义：本地模型**不受**内容任务路由锁（skip_weak）限制——断网时能出草稿 > 出不了，
#         但它在 T4 末位，只有远端全线熔断才轮得到。
# ============================================================
LOCAL_PROBE_TTL = int(os.environ.get("ROUTER_LOCAL_PROBE_TTL", "30"))
_LOCAL_PROBE = {"ts": 0.0, "ok": False, "logged": False}


# 🔴 2026-10-19 A1 修正（萧康核实：ollama 早已安装）
#   实测位置：exe = D:\ollama_app\ollama.exe，模型目录 = D:\ollama_models（qwen2.5:7b 4.36GB 在位）
#   上次误判「未安装」的原因：只探 11434 端口 → 服务没跑就当成没装（登录自启 vbs 失效/曾崩）。
#   现改为三层：① 探端口 ② 端口不通但 exe 在 → 自动分离拉起 serve 并等就绪 ③ 都没有才跳过。
OLLAMA_EXE_HINTS = [
    os.environ.get("XK_OLLAMA_EXE", ""),
    r"D:\ollama_app\ollama.exe",
    os.path.expanduser(r"~\AppData\Local\Programs\Ollama\ollama.exe"),
    os.path.expandvars(r"%ProgramFiles%\Ollama\ollama.exe"),
]
OLLAMA_MODELS_HINTS = [
    os.environ.get("OLLAMA_MODELS", ""),
    r"D:\ollama_models",
    os.path.expanduser(r"~\.ollama\models"),
]
AUTOSTART_COOLDOWN = int(os.environ.get("ROUTER_OLLAMA_AUTOSTART_COOLDOWN", "300"))
LOCAL_REQ_TIMEOUT = int(os.environ.get("ROUTER_LOCAL_REQ_TIMEOUT", "300"))   # 本地模型单请求超时
#   实测（2026-10-19）：qwen2.5:7b 4.36GB 首次加载 ~80s（Quadro P620 3.2 t/s），
#   30s 默认档必被误杀 → 本地档单独放宽；它只会出现在 T4 末位，不影响正常请求。
_AUTOSTART = {"last": 0.0}


def _port_open(host, port, timeout=1.2):
    try:
        s = socket.create_connection((host, port), timeout=timeout)
        s.close()
        return True
    except Exception:
        return False


def _ollama_ready(host, port, timeout=3.0):
    """真就绪判据：/api/tags 返回 200（端口 open 只代表 listen，不代表能应答）。"""
    try:
        req = urllib.request.Request("http://%s:%d/api/tags" % (host, port))
        with NO_PROXY_OPENER.open(req, timeout=timeout) as r:
            return getattr(r, "status", 200) == 200
    except Exception:
        return False


# 🔴 2026-10-19 曾设计「拉起后后台预热」，实测放弃：
#   预热请求与真实请求在 ollama 内**串行**排队 → 用户首个请求反而多等 ~85s（总时长更长）。
#   改用 keep_alive=30m：冷启动成本由第一个真实请求承担（超时已放宽到 300s），之后常驻。


# 🔴 2026-10-22 萧康拍板：本地模型暂不加入中继中（默认开启排除）。
#   背景：本地 ollama qwen2.5:7b 首次加载 4.36GB 权重 ~80s，且 T4 兜底一旦命中
#   就是长时占用 GPU/CPU 的慢路径；当前在线梯队容量充足，本地兜底暂不参与调度。
#   仅影响中继**调度**，models.json 条目保留（WorkBuddy 侧仍可单独调用本地模型）。
#   恢复：设环境变量 ROUTER_DISABLE_LOCAL=0。
DISABLE_LOCAL_MODELS = os.environ.get("ROUTER_DISABLE_LOCAL", "1") != "0"


def _local_meta(m):
    """models.json 里该模型的 local 元数据（exe_hints / models_dir）——换机器只改配置不改代码。"""
    try:
        return ((m or {}).get("local") or {}) if isinstance(m, dict) else {}
    except Exception:
        return {}


def _ollama_exe(m=None):
    meta = _local_meta(m)
    for p in list(meta.get("exe_hints") or []) + OLLAMA_EXE_HINTS:
        if p and os.path.isfile(p):
            return p
    return ""


def _ollama_models_dir(m=None):
    meta = _local_meta(m)
    for d in ([meta.get("models_dir") or ""] + OLLAMA_MODELS_HINTS):
        if d and os.path.isdir(d):
            return d
    return ""


def _spawn_ollama(host="127.0.0.1", port=11434, model_id="", m=None):
    """端口不通时自动拉起 ollama serve（分离进程，继承模型目录）。带冷却，避免反复撞。"""
    now = time.time()
    if now - _AUTOSTART["last"] < AUTOSTART_COOLDOWN:
        return False
    _AUTOSTART["last"] = now
    exe = _ollama_exe()
    if not exe:
        log("⏭️ 本地兜底：未找到 ollama.exe（可用 XK_OLLAMA_EXE 指定路径）")
        return False
    env = dict(os.environ)
    mdir = _ollama_models_dir(m)
    if mdir:
        env["OLLAMA_MODELS"] = mdir
    env.setdefault("OLLAMA_HOST", "%s:%d" % (host, port))
    flags = 0
    if os.name == "nt":
        flags = (getattr(subprocess, "DETACHED_PROCESS", 0)
                 | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                 | getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        subprocess.Popen([exe, "serve"], env=env,
                         stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL,
                         creationflags=flags, close_fds=True)
        log("🔌 本地兜底：ollama 服务未运行 → 已自动拉起（%s｜模型 %s）" % (exe, mdir or "默认"))
    except Exception as e:
        log("⚠️ 本地兜底：拉起 ollama 失败（%s）" % e)
        return False
    # 🔴 2026-10-19 实测教训：端口 open ≠ 可应答。
    #   端口 1s 就通，但 /api/tags 要 17.6s 才 200；此前用端口当就绪判据 → 首请求必 TimeoutError。
    for _ in range(45):          # 最多等 45s
        time.sleep(1.0)
        if _ollama_ready(host, port, 3.0):
            log("✅ 本地兜底：ollama 已就绪 %s:%d" % (host, port))
            return True
    log("⚠️ 本地兜底：拉起后 45s 仍未响应 /api/tags，本轮跳过")
    return False


def _local_model_ready(m):
    """判断模型是否可用。非本地模型恒 True；本地模型按开关与端口状态决定。

    🔴 2026-10-22 萧康拍板「本地模型暂不加入中继中」：
      ROUTER_DISABLE_LOCAL 默认 1 → capabilities.local=true 的模型（ollama 等）
      不进中继候选池。models.json 条目保留，WorkBuddy 侧仍可单独调用本地模型。
      恢复：设环境变量 ROUTER_DISABLE_LOCAL=0 即回到原行为（探端口→自启→兜底）。

    🔴 开关判断必须放在 capabilities.local 判定**之后**：
      此前误置于函数开头，导致云端模型（sensenova 等）全部被判 False 而整体瘫痪，
      2026-10-22 16:45 上线即暴露。
    """
    try:
        is_local = bool((m or {}).get("capabilities") and
                        (m.get("capabilities") or {}).get("local"))
    except Exception:
        return True
    if not is_local:
        return True
    if DISABLE_LOCAL_MODELS:
        return False
    now = time.time()
    if now - _LOCAL_PROBE["ts"] < LOCAL_PROBE_TTL and not _LOCAL_PROBE["ok"]:
        return False
    host, port = "127.0.0.1", 11434
    try:
        hp = (m.get("url") or "").split("://", 1)[-1].split("/")[0]
        if hp:
            h, _, p = hp.partition(":")
            host = h or host
            port = int(p or 80)
    except Exception:
        pass
    if _port_open(host, port, 1.2) and _ollama_ready(host, port, 3.0):
        _LOCAL_PROBE.update(ts=now, ok=True, logged=False)
        return True
    if _spawn_ollama(host, port, m.get("id", ""), m) and _ollama_ready(host, port, 5.0):
        _LOCAL_PROBE.update(ts=time.time(), ok=True, logged=False)
        return True
    _LOCAL_PROBE.update(ts=now, ok=False)
    return False


MANUAL_MULTIMODAL = {
    "MiniCPM5-2B",                       # 面壁 MiniCPM 5 2B 官方支持视觉，models.json 错标 False
    "meta/llama-3.2-11b-vision-instruct",   # 已 True，此处冗余保险
}

# 多模态关键词：命中任一即判为"用户想让我看图/看视频"
# 🔴 2026-10-07 21:26 收紧：旧版把「视频」「图片」「截图」「录屏」这些日常词直接当硬命中，
#   导致用户日常脚本里提到"拍个视频""写条图片文案"就被强制走视觉池，视觉池一满就雪崩。
#   现在只保留"指代性"或"命令性"短语——必须有明确"这是我要你看的对象"信号。
#   纯日常词（视频/图片/截图/录屏）单独出现不再触发；只有搭配明确指代/动词才命中。
# 🔴 2026-10-09 09:52 二次收紧
#   触发：日志显示 "这张提示词生成的图"、"看这张" 都是纯文本讨论，但被误判成视觉请求
#         → 强制走视觉池（更慢梯队）→ AMD/Agnes 挂时雪上加霜 → Worker 池堆积 16/16
#   规则：
#     · 删除所有 "看这张"、"看下这张"、"看一下这张" 类日常指代（误判率极高）
#     · "这张.*?[图照/视录]" 改成 "这张[图照/视录]"（必须紧挨，不跨词）
#     · 保留 OCR / image_url / screenshot / input_image 等强信号（明确技术语义）
#   结果：文本讨论不会误触视觉池，只有真带图片字段或明确 OCR 语义才命中
# 🔴 2026-10-10 20:00 三次收紧：删除所有"日常/描述性"关键词，只保留明确的技术语义信号
#   背景：2026-10-10 19:55 nemotron 请求挂死 20+ 分钟，根因是"上传图片"这类日常词
#         被 VISION_HINT_RE 命中 → 强制多模态过滤 → 候选池从 30+ 缩到只剩 nemotron 一个
#         → nemotron 挂死时没有退路，整个 WorkBuddy worker 池 16/16 被打满。
#   规则：只保留最强的技术语义（OCR = 光学字符识别，必须视觉模型）。
#         其他所有词汇（screenshot/image url/input_image/input_video 等）都由
#         STRUCTURAL 检测器处理（messages 里真带 image_url content-part 时）。
#         纯文本 hint 误伤率极高（WorkBuddy 编码任务里 "screenshot" 是常见词），
#         强行过滤会把纯文本请求路由到 vision 池 → 单点死锁。
#   真需要视觉的请求：
#     · OCR 命令 → 走 OCR hint
#     · 带真实图片的请求 → 走 MULTIMODAL_PART_TYPES 结构化检测（image_url 等）
#   两类都不依赖文本 hint，所以 VISION_HINT_RE 可以收窄到只剩 OCR。
VISION_HINT_RE = re.compile(
    r"(OCR|optical.*character)",
    re.I,
)

# 判定多模态的 content-part type（OpenAI / Claude / 各家兼容格式）
MULTIMODAL_PART_TYPES = {"image_url", "image", "input_image", "file",
                         "video", "input_video", "audio", "input_audio"}


def analyze_payload(payload):
    """分析请求 payload 判定是否需要多模态模型。

    返回 dict：
      {
        "has_multimodal": bool,       # True=需要多模态模型；False=纯文本
        "reason": str,                # 命中原因（诊断用）
        "media_count": int,           # 命中的媒体片段数
        "hint": str,                  # 命中的关键词（若来自文本嗅探）
      }

    设计要点：
      · content 是 list 时逐个 part 检查 type（OpenAI content-parts 主流格式）
      · content 是 str 时用正则嗅探"看图/图片/视频"等明确信号（保守，避免误伤）
      · 检查 message 顶层字段（image_url / images / video_url 等直接透传格式）
      · 任一命中即返回，短路优化
    """
    messages = payload.get("messages") or []
    media_count = 0
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        # 顶层直传字段（部分平台直接写 "image_url": "https://..."）
        for key in ("image_url", "images", "video_url", "videos",
                    "input_image", "input_video", "attachments"):
            v = msg.get(key)
            if v and isinstance(v, (list, str, dict)):
                return {"has_multimodal": True,
                        "reason": "message-level field '%s'" % key,
                        "media_count": 1, "hint": key}
        c = msg.get("content")
        if isinstance(c, str):
            # 纯文本内容 —— 用关键词嗅探"用户是否想让我看图"
            m = VISION_HINT_RE.search(c)
            if m:
                return {"has_multimodal": True,
                        "reason": "vision-hint in text: '%s'" % m.group(0)[:20],
                        "media_count": 0, "hint": m.group(0)[:20]}
        elif isinstance(c, list):
            # OpenAI content-parts：遍历每个 part 检查 type
            for part in c:
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type")
                if ptype in MULTIMODAL_PART_TYPES:
                    media_count += 1
                    return {"has_multimodal": True,
                            "reason": "content-part type='%s'" % ptype,
                            "media_count": media_count, "hint": ""}
                # 兼容某些实现用 "kind" 而非 "type"（Claude 老格式）
                if part.get("kind") in MULTIMODAL_PART_TYPES:
                    media_count += 1
                    return {"has_multimodal": True,
                            "reason": "content-part kind='%s'" % part.get("kind"),
                            "media_count": media_count, "hint": ""}
                # data: base64 图片直传（无 type 但 url 是 data: image/）
                url = part.get("image_url", {}).get("url") if isinstance(part.get("image_url"), dict) else part.get("url")
                if isinstance(url, str) and (url.startswith("data:image/") or url.startswith("data:video/")):
                    media_count += 1
                    return {"has_multimodal": True,
                            "reason": "data-URI media in content-part",
                            "media_count": media_count, "hint": ""}
    return {"has_multimodal": False, "reason": "text-only",
            "media_count": 0, "hint": ""}


def is_multimodal_capable(model):
    """判断模型是否有视觉/多模态能力（models.json 字段 + 人工白名单双来源）"""
    if not isinstance(model, dict):
        return False
    if model.get("supportsImages"):
        return True
    return model.get("id") in MANUAL_MULTIMODAL
MULTI_TURN_THRESHOLD = 5          # messages 条数超过此值视为多轮
LONG_DIALOG_THRESHOLD = 2000      # 总字符超过此值视为长对话
REQ_TIMEOUT = int(os.environ.get("ROUTER_REQ_TIMEOUT", "30"))       # 单请求超时（秒）
# 🔴 2026-10-08 19:38 事故修复：60s 太紧！sensenova 熔断 30s + non-stream 降级 10s
#    后只剩 19s 给 glm-4.6v-flash，但 glm 需要 25s → 输出内容不完整 → 用户看到
#    "上游流中断，已保留已完成部分"。抬到 90s 给兜底模型留 40s+ 完成时间。
# 🔴 2026-10-09 09:52 从 90s 降到 45s
#   触发：AMD 全线 auth + Agnes 全线 curl:(28) 时，每次失败请求占用 WorkBuddy worker 90s
#        → 并发堆积 → Worker local total request limit reached (16/16)
#   降到 45s 后：单请求最长占用缩短一半，Worker 池更快释放
#   兜底：complex/simple 分类仍在，简单任务 30s 上限，复杂任务也最多 45s
# 🔴 2026-10-10 10:35 萧康拍板：45s → 70s
#   背景：budget-too-low(剩余 7.5s) → 前面 2-3 个失败模型把 45s 吃光，
#         候选池里剩下的中文强模型一个都没轮到 → 软着陆入队。
#   70s 给 3-4 个失败模型留够切换时间，最后还有 10-15s 保底命中可用模型。
#   简单任务不受影响（首个模型 1s 就返回），只有"多个失败模型串联"场景才接近上限。
# 🔴 2026-10-10 10:59 萧康追问"总预算有必要吗？" → 70s 改为 150s 最后防线
#   分析：
#     · 正常任务不需要总预算限制（首个模型 1-10s 就返回）
#     · 但需要"防死循环兜底"（极端场景 3 轮 × 40s 单超时 = 120s，就要有出口）
#   150s 的依据：REASONING_REQ_TIMEOUT(40s) × DISPATCH_MAX_ROUNDS(3) + 30s 缓冲
#   实际分布：
#     · 简单任务     → 1-10s（首个模型命中，远不到 150s）
#     · T0 熔断接力  → 30-60s（1-2 次切换命中 T1）
#     · 极端场景     → 120-150s（3 轮全超时兜底入队）
#   结论：150s 是"最坏情况最后防线"，不是日常任务的期望上限。
# 🔴 2026-10-15 萧康拍板（方案A 降中继耗时）：150 → 100
#   触发：当日上午 nvidia 厂商冷却 + 多模型熔断时，复杂任务把整轮 150s 预算跑满，
#        每个这样的请求在白占 WorkBuddy 一个 worker 2.5 分钟 → 16 worker 池被拖满 →
#        "ResourceExhausted: Worker local total request limit reached (16/16)"。
#   100s 仍够 3 轮切换（3×30s 推理超时 + 缓冲），但把最坏占用压掉 1/3。
ROUTER_BUDGET = int(os.environ.get("ROUTER_BUDGET", "100"))        # 整轮扫描总预算（秒）：极端兜底，不限制正常任务
NET_BREAK_THRESHOLD = int(os.environ.get("ROUTER_NET_BREAK", "8"))  # 连击硬顶（探针通时也收手的安全阀；真断网由探针秒判）
# 🔴 2026-10-20 自动重开（萧康指令"应设计为自动重新开始"）：
#   内层 3 候选耗尽 → 不立即软着陆推给用户"请重发即可"，而是休眠等待池内瞬时冷却
#   （net/empty/server 熔断，多 11-37s）过期 → 重置总预算与排除集 → 整轮重新 dispatch，
#   给模型恢复窗口。今早 09:02 软着陆时池内冷却仅剩 11-37s，09:04 手动重发即成功，
#   证明自动重开可自愈。重开轮数 = 1 + ROUTER_RESTART_ROUNDS（默认 3 轮），仅最后一圈才软着陆。
# 🔴 2026-12-19 萧康拍板方案A：1 → 2（共 3 轮）。
#   触发：李时珍画像＝带参考图的视觉请求，撞上多模型集体「建连→收 21 字节 role 帧→
#        不吐正文」静默（13:54~13:59 连续 stream_idle/empty/rate），2 轮把本就小的视觉池
#        打光 + 旁路也静默 → 软着陆推给用户「请重发即可」。不是路由没救，是耐心不够。
#   收益：累计休眠 2×20s=40s，足以覆盖池内 net/empty/stream_idle 的 11~37s 瞬时冷却，
#        让「想到底」的静默模型有恢复窗口后整轮重 dispatch。
#   代价：最坏耗时 ~120s → ~340s（100s 预算×3 轮 + 2×20s 休眠），仅在「全池全灭」这种
#        极端场景才吃到；正常任务仍 1-10s 命中，前端表现为持续「思考中」，无告警。
#   回退：设环境变量 ROUTER_RESTART_ROUNDS=1 即恢复旧行为，或把默认值改回 "1"。
ROUTER_RESTART_ROUNDS = int(os.environ.get("ROUTER_RESTART_ROUNDS", "2"))  # 额外重开轮数（不含首轮）；默认 2 → 共 3 轮尝试
ROUTER_RESTART_SLEEP = int(os.environ.get("ROUTER_RESTART_SLEEP", "20"))   # 每轮重开前休眠秒数（等冷却过期）；默认 20s
# 🔴 2026-10-21 续流（萧康指令"应设计为自动重新开始"延伸到泵流阶段）：
#   truncated/idle/ceiling 且已交付纯文本时，自动带已交付内容重新 dispatch"无缝续写"，
#   新流拼进同一条客户端 SSE —— 客户端不再看到"上游流中断"告警；tool_call 断片不可续。
ROUTER_STREAM_CONTINUE_MAX = int(os.environ.get("ROUTER_STREAM_CONTINUE_MAX", "2"))  # 每请求续流次数上限
# 🔴 2026-11-03 修复「视觉请求被 240s 硬顶砍断 + 续流额度 0 + 视觉池坍缩」死锁：
#   视觉请求（image_url）单条流跑满 240s 硬顶后，常规额度 2 次续流易在"视觉候选池
#   被砍小 + 剩余额度 0"时双杀 → 直接断流收尾（用户截图那条）。视觉任务往往伴随
#   更大的 token 量与更长的思考，给它更宽的续流额度，让"视觉请求"优先多续几次。
#   纯文本请求维持 2 次（防文本长流被无限续流拖死），视觉请求放宽到 4 次。
ROUTER_STREAM_CONTINUE_MAX_VISUAL = int(os.environ.get("ROUTER_STREAM_CONTINUE_MAX_VISUAL", "4"))
QUICK_FAIL_FIRST_TOKEN = 20  # 流式首 token 等待上限（秒）
# 🔴 2026-10-19 13:30 推理模型首块分档（铁律 6/16）：600B MoE 级推理模型复杂任务
#   首块思考 >20s 是常态——今日 step-5-preview 9 次「建连后静默 20s」被误杀
#   （同一模型别的请求 12-13s 即交付，纯间歇慢启动），非推理 20s 档对推理模型=误杀。
QUICK_FAIL_FIRST_TOKEN_REASONING = int(os.environ.get(
    "ROUTER_FIRST_TOKEN_REASONING", "40"))
# 🔴 2026-10-05 事故修复：流式"首块/泵流"没有硬超时，导致上游"建连→发头→随即静默"
#   时 body.read() 永久阻塞（socket 超时只是"单次读"超时，慢速滴流可无限拖）——
#   调用方表现为任务一直卡住不推进（单个请求挂死，_stats 只涨 requests 不涨 switches/fails）。
#   对策：① 首块用 deadline 守护读取，超时判 net 换人；② 泵流整体加硬顶，超顶即收尾关流。
STREAM_IDLE_TIMEOUT = int(os.environ.get("ROUTER_STREAM_IDLE", "25"))    # 泵流中相邻块最长间隔（秒）
# 🔴 2026-10-15 降中继耗时：300 → 120。一条慢流能白占 WorkBuddy worker 5 分钟，
#   是 16/16 worker 池爆的最大单点。正常回答极少超过 2 分钟；到顶后照常补 [DONE] 收尾。
STREAM_HARD_CEILING = int(os.environ.get("ROUTER_STREAM_CEILING", "120"))  # 单次流式响应硬顶（秒）
# 🔴 2026-10-19 13:30 推理模型硬顶分档（铁律 16：推理思考 30-150s 常态+长输出）：
#   10-18 step-5-preview、10-19 Qwen3.8-27B×2/Flash-Next×1 全在 120s 被砍，
#   而截图事故同任务第 2 个请求正常流了 96s 才完——120s 就卡在正常完成时间边界。
#   注意：硬顶只管"活着但慢"的流；真挂死由 idle（urllib 45s）/ curl(28)（cffi 30s）抓。
STREAM_HARD_CEILING_REASONING = int(os.environ.get(
    "ROUTER_STREAM_CEILING_REASONING", "240"))
# 🔴 2026-10-05 修复：推理/长输出模型的"块间思考间隙"可能 >25s（模型在内部推理还没吐新 chunk），
#   此时掐断会让客户端拿到"半截流"、且无 [DONE] -> 调用方表现为"任务卡住不推进"。
#   策略：一旦首块已到（说明上游真的在吐字），后续空闲阈值放宽到 IDLE_WIDE；仅首块未到才用严格阈值。
# 🔴 2026-10-06 12:44 从 90s 收紧到 45s：多任务场景下 90s 太宽松，一个任务卡住
#   会让客户端感觉"整个工作区都停了"。45s 是"sensenova 正常吐字最长间隔"的安全余量。
# 🔴 2026-10-08 11:49 放宽 45→90s：复杂任务（长思考+大 JSON）上游中间 30-45s 静默
#   触发 idle 后补发 [DONE] 内容不完整，agent 侧收到截断响应重试又被截断 -> 循环
STREAM_IDLE_TIMEOUT_WIDE = int(os.environ.get("ROUTER_STREAM_IDLE_WIDE", "25"))  # 已有首块后的相邻块间隔上限（秒）
# 🔴 2026-10-17 12:xx peek「仅 reasoning 信号」有界持有窗口（秒）：
#   实证：DeepSeek-V4-Flash 偶发"reasoning 帧发完立即 EOF、content 0 字符"，
#   旧 peek 见到 reasoning 即交付 → 客户端 200 空回复 → 用户必须重发。
#   新逻辑：首信号只有 reasoning 时继续持有等待——见到 content/工具调用即放行；
#   EOF 即判 empty 无缝换人；静默 5s 或持有到期则交付（慢思考模型保护，铁律16）。
REASONING_PEEK_HOLD_S = int(os.environ.get("ROUTER_REASONING_PEEK_HOLD", "12"))
# 🔴 2026-10-17 16:10 静默确认窗：peek 已见到字节（如 reasoning 帧）后首现静默时，
#   不立即交付，进入确认期继续等——DeepSeek-V4-Flash@AMD 实证"思考帧发完即 EOF、
#   content 0 字符"，旧逻辑立即交付 → 客户端先收 200 再收空回复（用户必须重发）。
#   确认期内：EOF=空流（无缝换人）/ content=放行 / 再静默=真慢思考（交付，泵流宽松
#   idle 接管 + _CffiStream orphan 等队保证 pump 不会 already executing 误杀）。
SILENCE_CONFIRM_S = int(os.environ.get("ROUTER_SILENCE_CONFIRM", "8"))
# 🔴 2026-10-17 16:40 reasoning 帧后静默窗：与 STREAM_IDLE_TIMEOUT_WIDE 对齐。
#   reasoning 帧流式输出中断 = 端点异常签名（DeepSeek-V4-Flash@AMD 9/9 空流实证、
#   glm-4.5-flash reasoning245字/content2字），比 role 帧后静默（慢思考起步）等更久；
#   窗内来新 reasoning 帧则续等，到期交付（_rc>0 且未 EOF → pump 宽松 idle 接管，
#   思考停顿 30-40s 的推理模型不会误杀——铁律16）；EOF（_CffiStream 秒感知）即换人。
REASONING_SILENCE_S = int(os.environ.get("ROUTER_REASONING_SILENCE", "20"))
# 🔴 2026-10-18 20:30 推理模型的静默窗分档（按 used in REASONING_MODELS 选值）：
#   20s 窗对 27B 级大推理模型太短——Qwen3.8-27B@AMD 2026-10-18 11:43 实证
#   "思考停顿>20s → 静默窗满 → 误杀 empty 换人"（铁律16：推理思考静默 30-150s）。
#   同时 cffi 通道有 libcurl LOW_SPEED_TIME=30s 硬顶（curl_options 运行时覆盖会炸，
#   见 _CFFI_SESSION 注释）——窗口必须 <30s，让"窗满换人"或"curl:(28) 掐断→EOF"
#   都发生在 peek 期间（客户端零感知），而不是交付后 pump 才空。
REASONING_SILENCE_S_BIG = int(os.environ.get("ROUTER_REASONING_SILENCE_BIG", "28"))
# 🔴 2026-12-18 A 方案（萧康拍板）：urllib 通道推理模型"纯思考无正文"静默窗放宽到 45s。
#   背景（11:05-11:08 事故）：sensenova-6.8-flash / -lite 是"视觉+推理"双料模型，
#   拿到复杂视觉任务就烧掉 55-65KB 思考流（reasoning 2000-3600 字），28s 首块窗到期时
#   正文仍 0 字 → 被判定「思考流中断=端点异常」→ 换人。今日各空流 13 次、合计 26 次，
#   占全部 31 次首块失败的 84%，并把预算啃穿（自动重开第 2 轮只剩 12s 窗口）。
#   关键事实：这两个模型走 urllib 通道（不在 CFFI_HOSTS 白名单），**没有 libcurl
#   LOW_SPEED_TIME=30s 硬顶**——28s 这个"卡在硬顶前"的理由对它们根本不成立，
#   属于被 cffi 规则误伤。urllib 通道放宽到 45s 与 STREAM_IDLE_TIMEOUT_REASONING
#   对齐（实证安全下限：thinking 模型工具调用组装/长代码 prefill 块间停顿常态 30-40s）。
#   cffi 通道仍维持 28s（必须 < 30s 硬顶，让换人发生在 curl:(28) 掐断之前）。
REASONING_SILENCE_S_URLLIB = int(os.environ.get("ROUTER_REASONING_SILENCE_URLLIB", "45"))
SILENCE_CONFIRM_S_BIG = int(os.environ.get("ROUTER_SILENCE_CONFIRM_BIG", "25"))
# 🔴 2026-10-06 12:44 多任务并发时更严格：2 个以上任务同时跑时降到 25s
#   原因：多任务场景下每个卡住的请求都占线程 45s，累积起来 WorkBuddy 客户端
#   就会看到"一堆任务同时卡住"。用更短的空闲阈值可以让卡住的请求更快切换模型。
STREAM_IDLE_TIMEOUT_FAST = int(os.environ.get("ROUTER_STREAM_IDLE_FAST", "20"))
# 🔴 2026-10-11 09:58 / 2026-10-12 收紧：推理模型"想很久"，
#   首块后 может 30-60s 无 данных输出（в thinking chain-of-thought）。
#   Ранее 150s было слишком долго — один застрявший reasoning-модель держала worker 60s+.
#   60s — достаточный запас для нормальных推理 моделей; если тишина >60s, скорее всего
#   модель "думает и не вернёт результат" → лучше переключиться.
# 🔴 2026-10-15 12:10 回调 30→45（当日上午方案A 矫枉过正的修正）：
#   12:05 事故：DeepSeek-V4-Flash-Vision-Exp 在 agent 任务中正常输出后开始组织
#   工具调用/长代码，静默 30s 被 30s 档误杀 → 前端显示"[中继] 上游流中断，已保留已完成部分"。
#   thinking 模型在工具调用组装、长代码 prefill 时的块间停顿常态 30-40s，45s 是
#   实证安全下限——"降在途时间"该砍的是极端场景兜底（budget/ceiling），不是思考节奏。
STREAM_IDLE_TIMEOUT_REASONING = int(os.environ.get("ROUTER_STREAM_IDLE_REASONING", "45"))
MULTI_TASK_THRESHOLD = 2  # 并发请求数 ≥ 此值即视为"多任务"，用更严格的空闲阈值
# 🔴 2026-10-08 08:38 事故修复：复杂任务（多轮/tools/长系统提示）上游 prefill 慢、
#   sensenova 常在 prefill 阶段静默 30s+ 才吐首字，把 60s ROUTER_BUDGET 全烧光
#   且 log 只有"复杂任务命中"没有后续 → WorkBuddy 报 10000。
#   对策：复杂任务走更短的单请求超时（默认 15s），撞墙更快 failover 到下一个候选。
#   简单请求仍走默认 REQ_TIMEOUT=30s，不影响快模型。
# 🔴 2026-10-08 09:05 再次收紧到 10s：sensenova 常态 15s prefill 才吐首字，
#   15s 超时意味着它永远触发不了；缩到 10s 可以让 dispatch 有 2-3 轮切换预算。
REQ_TIMEOUT_COMPLEX = int(os.environ.get("ROUTER_REQ_TIMEOUT_COMPLEX", "10"))

# 🔴 2026-10-10 10:50 萧康拍板：单模型超时→立刻跳下一个，全部跳过后回到第一个再来一轮
#   背景：单请求 REQ_TIMEOUT=30s 在 sensenova 长思考场景（15-30s prefill）会误判超时；
#         改成 40s 给推理模型完整思考余量，仍远短于 ROUTER_BUDGET=70s，保证有换人空间。
#   · 简单模型 1-5s 就返回，不受 40s 影响
#   · 推理模型（sensenova）给足 40s prefill+thinking 时间
#   · 复杂任务仍走 REQ_TIMEOUT_COMPLEX=10s（长上下文避免死等）
#   · DISPATCH_MAX_ROUNDS=4：第一轮全跳过后 tried 清空再来一轮（最多 4 轮），
#                             轮间休眠 8-15s 等瞬时冷却到期（2026-10-17 hold-and-retry），
#                             4 轮 × (扫描~5s + 休眠~12s) ≈ 70s < ROUTER_BUDGET=100s
REASONING_REQ_TIMEOUT = int(os.environ.get("ROUTER_REQ_TIMEOUT_REASONING", "40"))
# 🔴 2026-10-10 11:44 复杂任务下推理模型单独超时：30s
#   背景：复杂任务（多轮/tools/长系统提示）会命中 REQ_TIMEOUT_COMPLEX=10s，
#         但 sensenova 是推理模型，prefill 常 15-30s 才吐首字，10s 必然超时误判。
#   旧症状：sensenova 在复杂任务下 10s 超时 -> mark_fail(net) -> 熔断 60s，
#           用户感觉"每次都卡"。
#   30s 让 sensenova 完成 prefill；真超时也会 mark_fail 但走 30s 短路熔断（见 REASONING_SHORT_BREAKER_S）。
REASONING_COMPLEX_REQ_TIMEOUT = int(os.environ.get("ROUTER_REQ_TIMEOUT_REASONING_COMPLEX", "30"))
DISPATCH_MAX_ROUNDS = int(os.environ.get("ROUTER_DISPATCH_ROUNDS", "4"))


def _set_sock_tmo(resp, tmo):
    """给 urllib HTTPResponse 的底层 socket 设读超时（peek/pump 单次读上限）。

    🔴 2026-10-17 16:50 为什么需要：_read_with_deadline 用线程包阻塞读，超时后
       线程残留——urllib 路径下残留线程会把后续到达的帧读进自己的局部变量
       （数据永久丢失），pump 再读只剩 EOF → 客户端收到 200 + 空回复
       （slowstart 回归实证：content=0 收尾）。socket 层超时让 read 抛
       TimeoutError 干净返回：无残留线程、buffer 数据不丢、连接可续读。
       curl_cffi 路径不需要（_CffiStream 内部控制 + pending 等队保数据）。
    """
    try:
        sock = resp.fp.raw._sock
        sock.settimeout(tmo)
        return True
    except Exception:
        return False


def _read_with_deadline(read_fn, n, timeout):
    """在独立线程里执行阻塞读取，超时即放弃并返回 None。
    用于给 urllib / curl_cffi 的阻塞 read() 套上"硬超时"——
    它们的 timeout 参数只管"单次 socket 读"，拦不住"建连后静默"的上游。

    🔴 2026-10-08 09:22 修复：区分"超时"和"读取异常"，避免异常被静默吞掉。
       返回 (chunk, reason)：
         - 超时：(None, "timeout: %ds")
         - 异常：(None, "error: %s")
         - 成功：(chunk, "ok")
    """
    box = {"chunk": None, "done": False, "err": None}

    def _work():
        try:
            box["chunk"] = read_fn(n)
        except Exception as e:
            box["err"] = "%s: %s" % (type(e).__name__, str(e)[:160])
        finally:
            box["done"] = True

    th = threading.Thread(target=_work, daemon=True)
    th.start()
    th.join(timeout)
    if not box["done"]:
        return None, "timeout: %ds" % timeout
    if box["err"] is not None:
        return None, "error: %s" % box["err"]
    return box["chunk"], "ok"

# 出网探针：区分"本机断网/代理挂"与"某厂商单独故障"，结果缓存 10 秒
_probe = {"ts": 0.0, "ok": True}


def gateway_alive():
    """轻量探测本机出网是否正常（绕过代理直连 baidu）"""
    now = time.time()
    if now - _probe["ts"] < 10:
        return _probe["ok"]
    ok = False
    try:
        r = NO_PROXY_OPENER.open("https://www.baidu.com", timeout=5)
        ok = 200 <= r.status < 500
    except Exception:
        ok = False
    _probe["ts"] = now
    _probe["ok"] = ok
    return ok


def quick_tcp_alive(url, timeout=4):
    """TCP 层快探（秒级）：连接层不通时立即判死，不必干等 30s 读超时。

    真断网/被拦截时，每个模型耗时从 ~30s 降到 ~4s => 60s 预算内能多试 5~7 个模型，
    大幅提升"梯队里只要还有一个活着就能救回来"的概率。
    """
    try:
        u = urlparse(url)
        host = u.hostname
        if not host:
            return True
        port = u.port or (443 if u.scheme == "https" else 80)
        s = socket.create_connection((host, port), timeout=timeout)
        s.close()
        return True
    except Exception:
        return False

# 🔴 2026-10-08 20:35 用 RLock 允许同线程递归获取（health_weight 内已带锁，
#    当外层 with _state_lock 时嵌套调用不会死锁）
_state_lock = threading.RLock()
_health = {}   # id -> {"until": ts, "fails": n, "last_err": str, "kind": str}
_last_routing = {}  # 🔴 2026-10-05 20:20 最近一次路由决策快照（/health 展示用）

# 🔴 2026-10-10 15:20 每模型并发槽位（防单模型垄断 worker 池）
#   背景：T0/T1/T3 全熔断时，T2 的 nemotron 变成唯一候选，16 个 worker 全挤到它身上
#        → nemotron 30-40s 超时 → 16/16 池打满 → WorkBuddy 报 10000。
#   对策：每个模型最多 MAX_CONCURRENT_PER_MODEL 个并发请求；达上限时 candidates 跳过
#        让下一个候选先试。若所有候选都满载，最后一个 slot 溢出（避免死锁）。
#   场景：nemotron 挂住 3 个 slot 时，第 4+ 个请求跳过 nemotron 换到下一个可用候选。
# 🔴 2026-10-15 13:55 3→2：13:47 三个并发 agent 请求同时压在 DeepSeek-V4-Flash-Vision-Exp
#   上，全部拖到 120s 硬顶才收尾 = 一次烧掉 6 个 worker-分钟。MAX_PER_MODEL=3 允许的
#   "三胞胎同时压一个抖模型"是并发治理最后的漏点；候选池 30+ 个模型，同模型 2 路足够。
MAX_CONCURRENT_PER_MODEL = int(os.environ.get("ROUTER_MAX_PER_MODEL", "2"))
_ACTIVE_COUNT = {}   # mid -> 当前正在跑的请求数
_active_lock = threading.Lock()


def _inc_active(mid):
    with _active_lock:
        _ACTIVE_COUNT[mid] = _ACTIVE_COUNT.get(mid, 0) + 1
        return _ACTIVE_COUNT[mid]


def _dec_active(mid):
    with _active_lock:
        _ACTIVE_COUNT[mid] = max(0, _ACTIVE_COUNT.get(mid, 0) - 1)


def _active_count(mid):
    with _active_lock:
        return _ACTIVE_COUNT.get(mid, 0)

# 🔴 2026-10-08 20:35 Phase 1：模型健康度 EWMA 指标（动态调度基础）
#   背景：静态梯队顺序让 sensenova(97% 失败) 和 glm-4.6v(89% 失败) 每次先试，
#         烧光预算后 MiMo(0% 失败) 才轮到。缺"实时质量"信号导致调度盲飞。
#   修复：每个模型维护 EWMA 指标，candidates 按健康权重降序产出，好模型自动前置。
#   指标：
#     ok_count  - 累计成功次数
#     fail_count- 累计熔断次数
#     last_ok   - 最近一次成功的 unix ts（用于新鲜度打分）
#     last_fail - 最近一次熔断的 unix ts（用于失败冷却惩罚）
#     ttft_ewma - 首 token 延迟 EWMA（秒），可选，数据点不足时忽略
#     alpha     - EWMA 衰减系数（默认 0.3，越大越看重最近）
_MODEL_METRICS = {}  # mid -> dict
_METRICS_ALPHA = 0.3   # EWMA 衰减系数
_METRICS_MIN_SAMPLES = 2  # 样本数低于此值时按中性权重处理
_METRICS_FAIL_PENALTY_TTL = 900  # 失败时间惩罚窗口（15 分钟）


def _metrics_update_ok(mid, ttft=None, elapsed=None):
    """成功时更新 EWMA：ok_count+1, last_ok=now, ttft_ewma 融合, 响应时长 ewma"""
    with _state_lock:
        m = _MODEL_METRICS.setdefault(mid, {
            "ok": 0, "fail": 0, "last_ok": 0, "last_fail": 0,
            "ttft": None, "ttft_n": 0, "dur": None, "dur_n": 0
        })
        m["ok"] += 1
        m["last_ok"] = time.time()
        if ttft and isinstance(ttft, (int, float)) and 0 < ttft < 120:
            if m["ttft"] is None:
                m["ttft"] = ttft
            else:
                m["ttft"] = (1 - _METRICS_ALPHA) * m["ttft"] + _METRICS_ALPHA * ttft
            m["ttft_n"] += 1
        # 🔴 2026-10-16 10:00 响应总时长 EWMA（端到端耗时，慢模型自动沉底）
        if elapsed and isinstance(elapsed, (int, float)) and 0 < elapsed < 600:
            if m.get("dur") is None:
                m["dur"] = elapsed
            else:
                m["dur"] = (1 - _METRICS_ALPHA) * m["dur"] + _METRICS_ALPHA * elapsed
            m["dur_n"] += 1


def _metrics_update_fail(mid):
    """熔断时更新 EWMA：fail_count+1, last_fail=now"""
    with _state_lock:
        m = _MODEL_METRICS.setdefault(mid, {
            "ok": 0, "fail": 0, "last_ok": 0, "last_fail": 0,
            "ttft": None, "ttft_n": 0
        })
        m["fail"] += 1
        m["last_fail"] = time.time()


def _metrics_update_ttft(mid, ttft):
    """🔴 2026-10-16 19:30 仅补记 TTFT，不增加 ok 计数。

    背景：health_weight 的 TTFT 惩罚（>5s ×0.8）从未上膛——dispatch 的成功路径
    只调 mark_ok(elapsed=...) 没传 ttft，metrics 里 ttft 全是 None。
    流式的首块耗时只有 _handle_post 的 peek 处能测到（建连→首字节），
    故在此补记（peek 成功后调用一次，样本随 ttft_n 累积）。
    """
    if not ttft or not isinstance(ttft, (int, float)) or not (0 < ttft < 120):
        return
    with _state_lock:
        m = _MODEL_METRICS.setdefault(mid, {
            "ok": 0, "fail": 0, "last_ok": 0, "last_fail": 0,
            "ttft": None, "ttft_n": 0, "dur": None, "dur_n": 0
        })
        if m.get("ttft") is None:
            m["ttft"] = ttft
        else:
            m["ttft"] = (1 - _METRICS_ALPHA) * m["ttft"] + _METRICS_ALPHA * ttft
        m["ttft_n"] = m.get("ttft_n", 0) + 1


def _metrics_update_dur(mid, dur):
    """🔴 2026-10-16 19:30 仅补记端到端响应时长，不增加 ok 计数。

    背景：流式请求的 mark_ok 在 dispatch 返回流对象时就执行，elapsed 只是
    "建连时间"（1-3s）——泵流阶段的真实生成时长完全没进 dur EWMA。
    后果："首块快但慢性子"的流式模型（泵 90s 才吐完）dur=1.2s 逃过
    dur>40s 沉底惩罚，反复当选主力。砍断路径已有 mark_fail(elapsed)，
    这里补的是"正常泵完"的时长（_handle_post 自然 EOF 时调用）。
    """
    if not dur or not isinstance(dur, (int, float)) or not (0 < dur < 600):
        return
    with _state_lock:
        m = _MODEL_METRICS.setdefault(mid, {
            "ok": 0, "fail": 0, "last_ok": 0, "last_fail": 0,
            "ttft": None, "ttft_n": 0, "dur": None, "dur_n": 0
        })
        if m.get("dur") is None:
            m["dur"] = dur
        else:
            m["dur"] = (1 - _METRICS_ALPHA) * m["dur"] + _METRICS_ALPHA * dur
        m["dur_n"] = m.get("dur_n", 0) + 1


def health_weight(mid):
    """返回模型调度权重 [0, 1]，用于 candidates 排序。

    🔴 2026-10-08 20:35 权重计算原则：
    · 样本数 < _METRICS_MIN_SAMPLES → 返回 0.5（新模型中性试探）
    · 成功率 = ok/(ok+fail)，越高越好
    · 时间衰减：只追"最近一次失败"的远近，不追总失败数
    · 成功新鲜度：30 分钟内成功过权重 ×1.15 加成
    · TTFT EWMA > 5s 额外 ×0.8 惩罚（首 token 慢的模型下沉）

    典型曲线（min_samples=2）：
      100% 成功 & 近期无熔断     → 1.0
      78% 成功(7ok/2fail) 刚失败  → 0.78×0.6×1.15 ≈ 0.54（仍高于未测 0.5）
      50% 成功(1ok/1fail) 旧失败  → 0.5
      0% 成功(0ok/2fail)          → 0.0（快速沉底）
      0 样本                      → 0.5（新模型中性试探）

    🔴 2026-10-15 19:00 关键修订（视觉请求"先撞未测慢模型烧光预算"根因）：
    · 旧值：未测模型=1.0 → 排在"已证实主力"前面（sensenova 7ok/2fail 仅 0.224）
      → 紧预算视觉请求先撞未测 NVIDIA 视觉模型（各 30s 超时）→ 预算耗尽停顿。
    · 新值：未测=0.5（中性，低于已证实好模型、高于已证实坏模型，仍会被轮到）。
    · 旧惩罚 0.5^总失败数 太狠（78% 成功率被压到 0.224）；新惩罚只按
      "最近一次失败距今"分档降权，旧失败不追溯（成功记录已体现恢复）。
    """
    with _state_lock:
        m = _MODEL_METRICS.get(mid)
        if not m:
            return 1.3 if mid in PROMO_BOOST else 0.5
        ok = m.get("ok", 0)
        fail = m.get("fail", 0)
        total = ok + fail
        if total < _METRICS_MIN_SAMPLES:
            # 🔴 2026-10-16 13:30 修复：样本不足也必须过"慢惩罚"——
            #   旧逻辑直接 return 0.5，Qwen3.8-27B 只成功 1 次（41.8s 慢）时
            #   拿满中性权重绕过 dur 惩罚，又排到主力位。
            w = 0.5
        else:
            # 基础成功率
            w = ok / total
        # 最近失败时间惩罚（只追近期，不追总数）
        now = time.time()
        if total >= _METRICS_MIN_SAMPLES:
            lf = m.get("last_fail", 0)
            if lf > 0:
                dt = now - lf
                if dt < 300:
                    # 5 分钟内刚失败：活跃抖动，明显降权
                    w *= 0.6
                elif dt < _METRICS_FAIL_PENALTY_TTL:
                    # 15 分钟内失败过：轻微降权
                    w *= 0.85
                # 超过 15 分钟的旧失败不追溯
        # 成功新鲜度加成
        lo = m.get("last_ok", 0)
        if lo > 0 and (now - lo) < 1800:
            w = min(1.0, w * 1.15)
        # TTFT 惩罚（首 token 慢于 5s 略降权）
        ttft = m.get("ttft")
        if ttft and m.get("ttft_n", 0) >= 3 and ttft > 5:
            w *= 0.8
        # 🔴 2026-10-16 10:00 响应总时长惩罚（慢性子模型自动沉底，快模型优先）
        #   背景：Qwen3.8-27B 首块 2.9s 很快（TTFT 惩罚抓不到），但 276 token 烧 43s，
        #         AMD 推理端 ~6 token/s 慢性子，反复触发 120s 硬顶砍断 -> 用户重发 -> 前端 429。
        #   规则：端到端响应时长 EWMA > 40s 明显降权（×0.4），> 20s 轻微降权（×0.7）。
        #   🔴 2026-10-16 13:30 修正生效条件 dur_n >= 3 → >= 1：
        #       症状：原阈值 3 导致 Qwen3.8-27B 只成功 1 次（41.8s）时惩罚未上膛，
        #             权重仍高 → 13:10 又被推上首位 → 又被 120s 硬顶砍断 →
        #             每次白占 worker 120s → 前端任务"完全没进展"。
        #       原则：宁可错杀一次慢（1 次 40s+ 的记录就是强信号），不可让慢性子
        #             连续当主力烧光在途时间。偶发一次 20-40s 只 ×0.7，代价可控。
        dur = m.get("dur")
        if dur and m.get("dur_n", 0) >= 1:
            # 🔴 2026-11-03 放宽慢惩罚阈值 40/20s → 80/50s：
            #   病根：dur 是被 240s 推理硬顶砍断时灌入的"在途时间"，非真实响应时长，
            #   导致有额度的慢模型（deepseek/stepfun/mimo/qwen，均数百次成功）被误沉底。
            #   放宽后：40-80s 的"慢但能出活"模型保留在候选池，>80s 真慢才沉底。
            if dur > 80:
                w *= 0.4
            elif dur > 50:
                w *= 0.7
        # 🔴 2026-12-10 方案A：限免档优先（PROMO_BOOST ×1.3 加成浮到前列）
        #   未测档：0.5→0.65；成功档：1.0→1.3；失败档：0.x→0.x×1.3（仍沉底）
        if mid in PROMO_BOOST:
            return max(0.0, min(1.3, w * PROMO_BOOST_FACTOR))
        return max(0.0, min(1.0, w))


# 🔴 2026-12-10 方案A（萧康拍板）限免模型优先 + 到期自动摘除
#   背景：像 hy4-flash / agnes 系这类"官方限免/功能相对强大"的模型，希望
#         ① 在调用时排到队列前列（否则被埋在 T2/T3 深处基本轮不到）；
#         ② 限免结束（退役/收费）时自动从池里摘除，不用手动改代码。
#   实现：
#     · PROMO_BOOST：{模型id: 描述}，凡在表内 → health_weight 末尾 ×1.3 加成，
#       让限免档浮到候选前列（×1.3 已足够跨过 0→1 的分档差，但又不会压过
#       长期 0% 失败率的 T0 主力——它们同样接近 1.0）。
#     · PROMO_EXPIRY：{模型id: ISO 日期}，启动时 + 每轮 candidates() 时检查，
#       到期（今天 ≥ 到期日）→ 直接从候选池剔除，等效 weight=0 摘除。
#       表留空即表示"当前无限免到期"，未来限免档接入时在此登记日期即可。
#   口径：agnes-2.5-flash 名义 2026-11-30 退役但当前仍是 ok=14888 的 #1 主力，
#         不机械填 PROMO_EXPIRY，留给萧康单独拍板是否摘除。

PROMO_BOOST_FACTOR = 1.3

PROMO_BOOST = {
    # 限免/全免费档，功能相对强大，应浮到调用前列
    "agnes-3.0-flash": "Agnes 官方全免费档（12-10 萧康确认全免费，原 10-18 cffi 六连死拉黑 → 12-10 解禁，纳入限免优先）",
    "Hy4-flash": "AMD Radeon 云 Hy4-flash（大写H，与腾讯 hy4-flash 不同厂商不同 id）",
    "ernie-5.5-flash-preview": "百度 ERNIE 5.5 flash preview 限免档",
}

PROMO_EXPIRY = {
    # 模型id -> ISO 日期（YYYY-MM-DD）。到期当天自动从候选池摘除。
    # 范例（当前留空，未启用）：
    # "agnes-2.5-flash": "2026-11-30",
}

# 到期摘除的日志去重（避免每轮 candidates() 都刷屏）
_PROMO_EXPIRY_LOGGED = {}
_PAID_GATE_LOGGED = {}   # 付费模型拦截日志去重（每模型只打一次）

# 🔴 2026-12-10 闸二：防扣费主动日额度计数——两套独立维度（萧康 12-10 拍板「按 host 来源分两类，各自独立计数」）
#   背景：免费额度耗尽后上游可能「静默转积分继续响应」（合法 200，被动熔断无感）。
#   主动计数=在到达计费边界前就切到其他免费模型，不依赖上游是否报错。
#   两套维度正交：
#     ① 官方限免(厂商侧 OFFICIAL_FREE_QUOTA)：厂商自有免费额度，超量转积分——限次
#     ② WorkBuddy 免积分(平台侧 WORKBUDDY_FREE_QUOTA)：平台内置通道补贴，超量也可能扣积分——限次
#   同一模型按 host 归入其中一类，两套额度各自独立计数、独立摘除，互不影响。
#   格式：{ 模型id: 每日免费次数上限 }。官方限免可用 models.json "dailyFreeQuota" 覆盖。
#   默认 150(官方)/300(免积分) 次/日（保守起点）；计数按自然日 0 点重置。
OFFICIAL_FREE_QUOTA = {
    # 商汤 token.sensenova.cn（厂商官方限免 = 60 万 token/日，非 150 次）
    # 🔴 2026-12-24 12:08 校准：旧 150 次闸门在 10:09 就把两条 T0 主力摘除，
    #   但 12:08 直连实测 sensenova-6.8-flash-lite 仍 200/0.9s（当日已成功 152 次）。
    #   根因=拿「调用次数」硬卡「token 额度」，且白天多为短请求 → 提前白扔剩余额度。
    #   放宽到 400 次（≈60 万 token ÷ 1.5k 均值，留余量），仍由 _promo_quota_factor
    #   阶梯降权（<50%→1.0 / 50-70%→0.85 / 70-90%→0.5 / ≥90%→0.2）均匀分散防吃穿。
    "sensenova-6.8-flash-lite": 400,
    "sensenova-6.8-flash": 400,
    "glm-5.2": 150,
    "kimi-k3": 150,
    "deepseek-v4-flash": 150,
    "deepseek-flash": 150,
    "glm-5.3": 150,
    # TokenHub hy4 正式版 tokenhub.tencentmaas.com（厂商限免至11-15档，超量弹「确认转积分」）
    #   ⚠️ hy4-flash 不在此表——它是 WorkBuddy 免积分通道（本机端唯一免积分模型），归下方 WORKBUDDY_FREE_QUOTA
    # AMD developer.amd.com.cn（Radeon 云官方限免，Hy4-flash 大写H 是 AMD 端，非 WorkBuddy 免积分）
    "Hy4-flash": 150,
    # Agnes 官方免费档 apihub.agnes-ai.cn（全免费，额度宽松，保留 150 保守值）
    "agnes-3.0-flash": 150,
    "agnes-2.5-flash": 150,
    # 百度千帆 qianfan.baidubce.com 独立限免档
    "ernie-5.5-flash-preview": 150,
    # 🔴 2026-12-23 19:28 美团 LongCat 双条登记（官方一手源 longcat.chat/platform/product?lang=zh）
    #   2.6-Flash-Preview：老用户每日 500 万 token 免费、北京时间 00:00 重置不结转。
    #   🔴 2026-12-24 10:05 萧康控制台截图实证：当日已用 37%（185.8 万 token），
    #     剩余 3,142,434 / 5,000,000；而旧 120 次闸门在 09:31 就把模型摘除了
    #     （120 次仅耗 185.8 万 → 均值 15.5k token/次，闸门过保守白扔 63% 免费额度）。
    #     另有 798.83 万赠送 token（到期 2027-01-16）兜底，资源包用尽前不转按量。
    #     → 12-24 10:05 先放宽到 250 次；12:08 直连实测仍 200/0.9s（当日已成功 250 次，
    #       短请求远未吃穿 500 万 token + 798.83 万赠送 token）→ 校准到 400 次，
    #       由 _promo_quota_factor 阶梯降权均匀分散。
    #   2.5：额度是「实名一次性 1000 万」，官方明示「资源包用尽后切换为按量计费」（¥2/M 入、¥8/M 出）
    #     → 只做底牌，闸门 40 次/日，即便误算也把按量暴露压在极低位。
    "LongCat-2.6-Flash-Preview": 400,
    "LongCat-2.5": 40,
    # 🔴 2026-12-24 10:00 魔搭魔粒每日自动领取已接入（ModelScopeMoliDaily 每天 08:00，
    #   实测到账 daily_active 200 + aliyun_bindlogin 50 = 250 魔粒，24h 过期）。
    #   账单实证：SPEND_CONFIRM api_inference model_tier=ultra 250 魔粒 / count=125
    #   → ultra 档 2 魔粒/次，250 魔粒 ≈125 次/日；4 条共享同一账户魔粒池。
    #   每条保守给 25 次（合计 100 次 ≈200 魔粒，留 50 魔粒缓冲），
    #   配合 _promo_quota_factor 阶梯降权让额度全天均匀消耗，不再开局 10 分钟打穿触发整厂 1800s 熔断。
    "deepseek-ai/DeepSeek-V4.1-Flash-1017": 25,
    "Qwen/Qwen3.8-27B": 25,
    "Qwen/Qwen3.8-Flash-Next": 25,
    "XingChen-AGI/Xing4.1-Preview": 25,
}

# ② WorkBuddy 免积分（平台侧）：本机端唯一免积分模型 = hy4-flash（萧康 12-10 实测确认）
#   ⚠️ 曾有臆断把 6 个 TokenHub 模型(glm-5.3-flash/glm-5.4/deepseek-v4.1-flash/
#      step-5/kimi-k3.1-pro/minimax-m4)归入此类，本机端并不显示免积分 → 已全部移除。
#   额度保守给 150；达到上限前主动切走，避免 WorkBuddy 免积分超量后扣积分。
WORKBUDDY_FREE_QUOTA = {
}

# 模型id → 计费类别（official_free / workbuddy_free / None 不限次）
_HOST_BILLING_CLASS = {}
for _mid in OFFICIAL_FREE_QUOTA:
    _HOST_BILLING_CLASS[_mid] = "official_free"
for _mid in WORKBUDDY_FREE_QUOTA:
    _HOST_BILLING_CLASS[_mid] = "workbuddy_free"


def _model_billing_class(mid):
    """返回模型计费类别：'official_free' / 'workbuddy_free' / None（未归类，不限次）。"""
    return _HOST_BILLING_CLASS.get(mid)


def _daily_quota_limit(mid, models_cache=None):
    """取模型每日免费额度上限。官方限免维度走 models.json dailyFreeQuota 覆盖；
    免积分维度只认 WORKBUDDY_FREE_QUOTA 表。返回 0 表示不限。"""
    cls = _model_billing_class(mid)
    if cls == "official_free":
        if models_cache is None:
            models_cache = load_models()
        m = models_cache.get(mid)
        if m and m.get("dailyFreeQuota"):
            try:
                return int(m["dailyFreeQuota"])
            except (ValueError, TypeError):
                pass
        return OFFICIAL_FREE_QUOTA.get(mid, 0)
    if cls == "workbuddy_free":
        return WORKBUDDY_FREE_QUOTA.get(mid, 0)
    return 0


# 计数状态：双键 (billing_class, mid) → {"date","count","logged","soft_logged"}
#   两套维度各自独立计数，互不串账（官方限免用尽不影响免积分额度，反之亦然）
_PROMO_DAILY = {}
_PROMO_DAILY_LOCK = threading.Lock()
_PROMO_DAILY_SOFT_FACTOR = 0.8   # 达到上限的 80% 开始告警日志，100% 摘除
# 🔴 2026-12-24 09:50 计数持久化（当日已用次数跨重启不归零）：
#   旧版 _PROMO_DAILY 纯内存 → 每次 router 重启计数清零 → 已用尽的限免模型「复活」
#   重新进候选池 → 再去撞官方已耗尽额度：轻则白耗请求，重则撞「转积分计费」真扣钱。
#   12-24 实锤：LongCat-2.6 09:31 已 120/120 摘除，09:42/09:47 两次热重启后计数归零，
#   额度被重复消耗（这也是它「一早上就打光」的真实成因之一）。
_PROMO_DAILY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".promo_daily.json")
# 🔴 2026-12-24 09:53 实锤：离线诊断 `python -c "import failover_router as R; R.candidates(...)"`
#   不会调用 main() → _PROMO_DAILY 为空 → _promo_daily_check 新建 count=0 后
#   _promo_daily_save_locked() 用空内存字典把生产 .promo_daily.json 的 12 条真实计数全抹成 0
#   （LongCat 120/40 复活）。治法：只有 main() 载入当日计数后才允许写盘；离线 import 只读不写。
_PROMO_DAILY_PERSIST = False


def _promo_daily_save_locked():
    """持锁调用：当日计数原子写盘（tmp + os.replace）。非服务实例禁止写生产文件。"""
    if not _PROMO_DAILY_PERSIST:
        return
    try:
        payload = {"date": _dt.date.today().isoformat(),
                   "counts": {"%s|%s" % k: v for k, v in _PROMO_DAILY.items()}}
        tmp = _PROMO_DAILY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, _PROMO_DAILY_FILE)
    except Exception as _e_ps:
        log("⚠️ 限免额度计数落盘失败（不影响本次调度）: %s" % _e_ps)


def _promo_daily_load():
    """启动时恢复当日计数。跨天或文件缺失 → 按全新一天处理（不加载）。
    宁可少恢复，也不把昨天的计数带到今天（那会把模型全天锁死）。"""
    global _PROMO_DAILY
    try:
        if not os.path.exists(_PROMO_DAILY_FILE):
            return
        with open(_PROMO_DAILY_FILE, encoding="utf-8") as f:
            payload = json.load(f)
        if payload.get("date") != _dt.date.today().isoformat():
            return
        loaded = {}
        for k, v in (payload.get("counts") or {}).items():
            if "|" not in k or not isinstance(v, dict):
                continue
            _cls, _mid = k.split("|", 1)
            if isinstance(v.get("count"), int):
                loaded[(_cls, _mid)] = v
        if loaded:
            with _PROMO_DAILY_LOCK:
                _PROMO_DAILY.update(loaded)
            _full = [m for (_c, m), v in loaded.items()
                     if _daily_quota_limit(m) > 0 and v.get("count", 0) >= _daily_quota_limit(m)]
            log("🔁 限免额度计数已恢复 %d 条（当日累计不因重启归零；已满 %d 条）"
                % (len(loaded), len(_full)))
    except Exception as _e_pl:
        log("⚠️ 限免额度计数加载失败（按全新一天处理）: %s" % _e_pl)


def _promo_daily_check(mid, models_cache=None):
    """候选阶段检查：模型今日免费额度是否已用尽（按计费类别独立计数）。
    用尽返回 True（摘除）。跨自然日重置。80% 告警一次，100% 摘除打日志（去重）。"""
    cls = _model_billing_class(mid)
    if not cls:
        return False
    limit = _daily_quota_limit(mid, models_cache)
    if limit <= 0:
        return False
    key = (cls, mid)
    label = "官方限免" if cls == "official_free" else "WorkBuddy免积分"
    today = _dt.date.today().isoformat()
    with _PROMO_DAILY_LOCK:
        st = _PROMO_DAILY.get(key)
        if not st or st.get("date") != today:
            st = _PROMO_DAILY[key] = {"date": today, "count": 0, "logged": False}
            _promo_daily_save_locked()          # 跨天新建即落盘，防重启重复告警
        count = st["count"]
        if count >= limit:
            if not st.get("logged"):
                st["logged"] = True
                _promo_daily_save_locked()      # 摘除状态落盘，重启后仍摘除
                log("💳 摘除 %s：今日%s额度已用尽（%d/%d 次），"
                    "切其他免费模型避免转积分计费；次日 0 点自动回池" % (mid, label, count, limit))
            return True
        if count >= int(limit * _PROMO_DAILY_SOFT_FACTOR) and not st.get("soft_logged"):
            st["soft_logged"] = True
            _promo_daily_save_locked()
            log("⚠️ %s 今日%s额度接近上限（%d/%d 次），将提前切走防计费" % (mid, label, count, limit))
        return False


def _promo_daily_incr(mid, models_cache=None):
    """成功响应后计数 +1（mark_ok 调用）。按计费类别独立计数，跨自然日重置。"""
    cls = _model_billing_class(mid)
    if not cls:
        return
    limit = _daily_quota_limit(mid, models_cache)
    if limit <= 0:
        return
    key = (cls, mid)
    today = _dt.date.today().isoformat()
    with _PROMO_DAILY_LOCK:
        st = _PROMO_DAILY.get(key)
        if not st or st.get("date") != today:
            st = _PROMO_DAILY[key] = {"date": today, "count": 0}
        st["count"] = st.get("count", 0) + 1
        _promo_daily_save_locked()              # 每次计数落盘：重启不归零（防重复消耗/误计费）


# 🔴 2026-12-23 19:25 额度轮换降权（萧康拍板「合理安排各模型轮换，保证任务顺畅」）
#   事故根因（12-23 17:00-17:19 七连全灭）：排序只按 health_weight（成功率/新鲜度/速度），
#   完全不看「今天这个模型还剩多少额度」→ 成功率最高的 T0 主力（sensenova-6.8-flash-lite）
#   永远排第一、一路吃到底，150 次/日额度在 17:00 前就打光；摘除后无人接棒，
#   加上 5 家厂商账户级硬失败 → 候选池从 20+ 塌到 4 → 全灭入队。
#   正解：已登记每日额度的模型按「已用比例」阶梯降权，让额度分散到全天均匀消耗，
#   快用完的自动让位给额度充足的接棒，而不是单点打光。
#   ⚠️ 只降权不摘除（摘除仍由 _promo_daily_check 在 100% 时执行），幅度小于 health_weight
#     差异量级，好模型即使降权也不会沉到坏模型之后。
_PROMO_ROTATE_TIERS = ((0.50, 1.00), (0.70, 0.85), (0.90, 0.50), (1.01, 0.20))


def _promo_quota_factor(mid, models_cache=None):
    """已登记每日额度模型的「剩余额度」降权系数 [0.2,1]：消耗越接近上限越沉底。
    未登记额度（cls=None）返回 1.0，交给 _soft_quota_factor 那套厂商软护栏。
    用于 candidates 排序键（与 health_weight、_soft_quota_factor 相乘）。"""
    cls = _model_billing_class(mid)
    if not cls:
        return 1.0
    limit = _daily_quota_limit(mid, models_cache)
    if limit <= 0:
        return 1.0
    today = _dt.date.today().isoformat()
    with _PROMO_DAILY_LOCK:
        st = _PROMO_DAILY.get((cls, mid))
        if not st or st.get("date") != today:
            return 1.0
        used = st.get("count", 0)
    ratio = used / float(limit)
    for edge, factor in _PROMO_ROTATE_TIERS:
        if ratio < edge:
            return factor
    return 0.20


# 🔴 2026-12-16 厂商级当日请求软护栏计数（未登记额度模型的通用保护）
#   key = host 字符串；value = {"date","count","warned"}，跨自然日重置。
#   仅作调度降权依据，不做硬熔断——与 _PROMO_DAILY（精确额度防计费）互不干扰。
_SOFT_QUOTA_DAILY = {}
_SOFT_QUOTA_LOCK = threading.Lock()


def _soft_quota_factor(mid, models_cache=None):
    """返回该模型所在厂商的软降权系数 [0,1]：未超阈值=1.0，越线逐步沉底。
    用于 candidates 排序（乘到 health_weight 上）。只降权不摘除，避免误伤无限额厂商。"""
    if not _SOFT_QUOTA_ENABLED:
        return 1.0
    cls = _model_billing_class(mid)
    if cls:  # 已登记额度的模型走 _promo_daily_* 精确护栏，不重复降权
        return 1.0
    host = _model_host(mid, models_cache or load_models())
    if not host:
        return 1.0
    today = _dt.date.today().isoformat()
    with _SOFT_QUOTA_LOCK:
        st = _SOFT_QUOTA_DAILY.get(host)
        if not st or st.get("date") != today:
            return 1.0
        count = st.get("count", 0)
        if count < _SOFT_QUOTA_LIMIT * _SOFT_QUOTA_WARN_AT:
            return 1.0
        # 80%~100% 轻降权 0.85；100%~150% 降到 0.5；150%+ 沉底 0.2
        if count < _SOFT_QUOTA_LIMIT:
            return 0.85
        if count < _SOFT_QUOTA_LIMIT * 1.5:
            return 0.5
        return 0.2


def _soft_quota_incr(mid, models_cache=None):
    """成功响应后按 host 计数 +1（mark_ok 调用），并在 80%/100% 打告警日志（去重）。"""
    if not _SOFT_QUOTA_ENABLED:
        return
    if _model_billing_class(mid):
        return
    host = _model_host(mid, models_cache or load_models())
    if not host:
        return
    today = _dt.date.today().isoformat()
    with _SOFT_QUOTA_LOCK:
        st = _SOFT_QUOTA_DAILY.get(host)
        if not st or st.get("date") != today:
            st = _SOFT_QUOTA_DAILY[host] = {"date": today, "count": 0, "warned_80": False, "warned_100": False}
        st["count"] = count = st.get("count", 0) + 1
        if count >= _SOFT_QUOTA_LIMIT * _SOFT_QUOTA_WARN_AT and not st.get("warned_80"):
            st["warned_80"] = True
            log("⚠️ 软护栏: 厂商 %s 今日已用 %d 次(阈值 %d)，接近额度上限，调度降权中"
                % (host, count, _SOFT_QUOTA_LIMIT))
        if count >= _SOFT_QUOTA_LIMIT and not st.get("warned_100"):
            st["warned_100"] = True
            log("🛑 软护栏: 厂商 %s 今日已用 %d 次(阈值 %d)，已沉底；请避免超长会话持续请求"
                % (host, count, _SOFT_QUOTA_LIMIT))


def _promo_expired(mid, _today=None):
    """检查模型是否已过限免到期日。到期返回 True（从候选池摘除）。"""
    expiry = PROMO_EXPIRY.get(mid)
    if not expiry:
        return False
    try:
        today = _today or _dt.date.today()
        return today >= _dt.date.fromisoformat(expiry)
    except (ValueError, TypeError):
        return False


def _promo_boosted(mid):
    """模型是否在限免优先表内。"""
    return mid in PROMO_BOOST



# 🔴 2026-10-06 14:40 厂商聚合熔断（Vendor Coalesced Breaker）
#   背景：AMD Radeon Cloud 一家承担了 6 个视觉模型（DeepSeek/MiMo/Qwen3.8-27B/
#         Qwen3.8-Next/DeepSeek-V4-Flash-Vision/MinerU），2026-10-06 14:28-14:32
#         期间 AMD 全线 net/hijack，模型级熔断按 id 逐个熔断 → 每次尝试耗 15-30s
#         → 6 个 AMD 模型把 60s ROUTER_BUDGET 全烧光 → 请求软着陆入队。
#   修复：记录每个厂商（按 url 的 host 归组）的时间戳化失败事件；若同一厂商在
#         滑动窗口（默认 90s）内累积 ≥2 次 net/hijack/server 类失败，则熔断
#         该厂商所有模型 180s（避免逐个撞同一台死云）。冷却结束自动复位。
_VENDOR_FAILURES = {}   # host -> [{"t":ts, "model":id, "kind":kind}, ...]
_VENDOR_COOLDOWN = {}   # host -> until_ts（0 表示未在熔断）
# 🔴 2026-10-08 10:00 放宽（默认 90/2/180 → 180/4/60）：
#   现象：AMD 有 6 个视觉模型，sensenova 10s 超时 1 次→ 同厂商其它模型即使健康也被冷却 180s
#   → dispatch 首轮就被整厂商跳过，全走 agnes-3.0 / MiMo，导致 multi_turn 循环拖长
#   新策略：阈值 4、窗口 180s、熔断 60s——只有真正"雪崩"才断，断了也快速自愈
_VENDOR_WINDOW_S = int(os.environ.get("ROUTER_VENDOR_WINDOW", "180"))
_VENDOR_THRESHOLD = int(os.environ.get("ROUTER_VENDOR_THRESHOLD", "4"))
_VENDOR_BREAKER_S = int(os.environ.get("ROUTER_VENDOR_BREAKER", "60"))


def _model_host(mid, models_cache):
    """从 models.json 的 url 字段抽取 host，用作厂商聚合 key。"""
    m = models_cache.get(mid) or {}
    url = m.get("url") or ""
    i = url.find("://")
    if i < 0:
        return "unknown"
    rest = url[i + 3:]
    j = rest.find("/")
    return rest if j < 0 else rest[:j]


def _vendor_breaker_on(host):
    """是否整个厂商在熔断中"""
    return _VENDOR_COOLDOWN.get(host, 0) > time.time()


def _note_vendor_failure(mid, kind, models_cache):
    """记录厂商失败事件；窗口内 ≥阈值则熔断整个厂商。

    net/hijack/server：基础设施级失败（云挂了/网络阻断），同厂商互相印证。
    rate：厂商级限流（tpm/rpm 打爆），阈值 2 快熔断。
    🔴 2026-10-16 19:30 quota 升为厂商级：
      额度类失败（NVIDIA OneClick $1/day 日限额、TokenHub/硅基 402 欠费）是
      **账户级 = host 级**问题——一个模型撞 quota，同 host 其它模型必然同样撞
      （共用同一个 key/限额池）。旧逻辑 quota 不聚合 → step-5-preview 限额后
      nemotron 全家逐个去撞 429，每个白耗 1-3s + 逐个记 1h 单模型冷却。
      新逻辑：1 次 quota 即熔断整厂商 1800s（与单模型 quota 3600s 错开，
      厂商级先到期探路；auth 仍走独立的 _note_vendor_auth_failure）。
    """
    if kind not in ("net", "hijack", "server", "rate", "quota", "quota_account"):
        return
    host = _model_host(mid, models_cache)
    if host in ("unknown", ""):
        return
    now = time.time()
    evs = _VENDOR_FAILURES.setdefault(host, [])
    # 只保留窗口内的最近事件，避免长期堆积
    while evs and (now - evs[0]["t"]) > _VENDOR_WINDOW_S:
        evs.pop(0)
    evs.append({"t": now, "model": mid, "kind": kind})
    # 🔴 通道一④：半开探路失败 → 直接续冷（不再等阈值），上限 300s
    ho = _VENDOR_HALFOPEN.get(host)
    if ho and ho.get("probe") == mid and not _vendor_breaker_on(host):
        prof = _rate_profile(host)
        _cd = min(max(int(prof["cooldown"] * 2), 60), 300)
        _VENDOR_COOLDOWN[host] = now + _cd
        ho["until"] = now + _cd + prof["half_open"]
        ho["probe"] = None
        log("🔒 厂商限流半开探路失败：%s 续冷 %ds（探路 %s）" % (host, _cd, mid))
        _save_health()
        return
    prof = _rate_profile(host)
    recent = [e for e in evs if (now - e["t"]) <= (prof["window"] if kind == "rate" else _VENDOR_WINDOW_S)]
    # 🔴 2026-12-24 通道一③：限流按厂商档案分级，且只统计 rate 事件
    #   （旧版把 net/quota 混进 rate 阈值，导致一次欠费后连正常限流也被误聚合）
    if kind == "rate":
        threshold = prof["threshold"]
        cooldown_s = prof["cooldown"]
        count = len([e for e in recent if e["kind"] == "rate"])
    elif kind in ("quota", "quota_account"):
        threshold = 1
        cooldown_s = 1800
        count = len(recent)
    else:
        threshold = _VENDOR_THRESHOLD
        cooldown_s = _VENDOR_BREAKER_S
        count = len(recent)
    if count >= threshold and not _vendor_breaker_on(host):
        _VENDOR_COOLDOWN[host] = now + cooldown_s
        if kind == "rate":
            _VENDOR_HALFOPEN[host] = {
                "until": now + cooldown_s + prof["half_open"], "probe": None}
            log("🛑 厂商限流熔断：%s 在 %ds 窗口内累计 %d 次 rate（阈值 %d），"
                "冷却 %ds + 半开探路 %ds（本次触发 %s）"
                % (host, prof["window"], count, threshold, cooldown_s,
                   prof["half_open"], mid))
        else:
            log("🛑 厂商熔断：%s 在 %ds 窗口内累计 %d 次失败（阈值 %d），"
                "全厂商冷却 %ds（本次触发 %s/%s）"
                % (host, _VENDOR_WINDOW_S, count, threshold,
                   cooldown_s, mid, kind))
        _save_health()


def _pool_exhausted_by_quota():
    """🔴 2026-12-19 20:xx 额度耗尽型全灭熔断判据（治「重开轮空转拖死客户端」）。

    背景：萧康 16:17 拍板 ROUTER_RESTART_ROUNDS=2（共 3 轮）治「视觉静默软着陆」，
    代价注释写明「最坏 ~120s→340s，仅全池全灭极端场景吃到」。当晚 20:00 该极端
    场景成真：傍晚免费额度耗尽，大量模型 quota/dead 冷却到当日 23:59:59。此时
    重开轮 sleep 20s 完全无效（额度锁到当日末，不是 11~37s 的瞬时冷却），客户端
    等到超时断开 → 表现为「断开/假完成」，比改动前更差。

    判据：扫描 _health 里「仍在冷却」的模型，若 quota/dead/auth 类（当日末不可
    恢复）占比 ≥80% 且总数 ≥8，判定为「额度耗尽型全灭」——sleep 无法让它恢复，
    应立即软着陆，不空转重开。视觉静默场景（net/empty/stream_idle 短冷却为主）
    占比不达标 → 仍走完整 3 轮重开，萧康拍板的收益完整保留。

    返回：(bool, str)  (是否额度耗尽型全灭, 诊断摘要)
    """
    now = time.time()
    cooling = 0
    locked = 0
    kinds = {}
    # 🔴 2026-12-22 15:22 根治：最短恢复时间（含厂商熔断）。
    #   旧判据只数 _health 单模型 quota/dead，漏掉 _VENDOR_COOLDOWN 厂商熔断——
    #   12-22 15:15 那次全灭主力是「厂商熔断连锁」（硅基/火山/tokenhub/AMD 全家
    #   锁 1400s + sensenova empty 74s，几分钟就恢复），却被误判成「当日末额度
    #   耗尽」→ 跳过等待直接入队 → 任务卡死。而 15:22 sensenova 又成功交付，
    #   实锤是「短暂全灭」而非「额度型」。修法：把厂商熔断计时也纳入，用最短
    #   恢复时间判定「是否有模型在等待窗口内能回来」。
    min_left = 1 << 30
    for _mid, _h in _health.items():
        if not isinstance(_h, dict):
            continue
        _until = _h.get("until") or 0
        if _until > now:
            cooling += 1
            min_left = min(min_left, _until - now)
            _k = _h.get("kind") or "?"
            kinds[_k] = kinds.get(_k, 0) + 1
            if _k in ("quota", "quota_account", "quota_model", "dead", "auth"):
                locked += 1
    # 厂商熔断（普通 + auth）——之前完全漏算，是误判元凶
    for _host, _until in _VENDOR_COOLDOWN.items():
        if (_until or 0) > now:
            cooling += 1
            min_left = min(min_left, _until - now)
    for _host, _until in _VENDOR_AUTH_COOLDOWN.items():
        if (_until or 0) > now:
            cooling += 1
            min_left = min(min_left, _until - now)
    diag = "冷却 %d（额度锁定 %d，最短恢复 %ds，分布 %s）" % (
        cooling, locked, (0 if min_left == 1 << 30 else int(min_left)),
        ",".join("%s×%d" % (k, n) for k, n in
                  sorted(kinds.items(), key=lambda x: -x[1])))
    # 🔴 新判据（2026-12-22 语义升级：quota占比 → 最短可恢复时间）：
    #   旧判据「quota/dead≥80% → 额度耗尽」是 15:15 误判元凶——那次 84% 是
    #   quota/dead 没错，但 sensenova 只是 empty 74s（5 分钟内必回），
    #   厂商熔断 1400s 也在 24 分钟内恢复，15:22 sensenova 果然成功交付。
    #   真正该问的不是「多少模型锁当日末」，而是「5 分钟内有没有任何一个
    #   模型/厂商能回来」——有 → 走等待激活（值得等），全锁长时间 → 才放弃。
    #   宁可多等 90s 也不错杀一次可恢复的全灭（等待末干净入队，代价可控）。
    if cooling >= 8 and min_left > 300:
        return True, diag
    return False, diag


# 🔴 2026-10-09 09:52 厂商级 auth 熔断（AMD 全线 403 场景）
#   背景：2026-10-09 09:46-09:48 AMD 云全线 403（Qwen3.8-27B / Qwen3.8-Flash-Next /
#         DeepSeek-V4-Flash-Vision-Exp / MiniCPM5-2B 全部 auth 熔断 30 分钟）
#         → dispatch 每来一次就要白撞一次 auth → 每次耗 5-8s
#         → 加剧 Worker 池堆积
#   修复：如果同厂商 3 分钟内 2+ 次 auth，触发厂商级 auth 冷却 600s（10 分钟）
#         candidates 阶段直接跳过该厂商，避免反复撞同一台挂云
#   注：auth 是"云级问题"（key/配额/账户），不是"单模型问题"——所以跟上面的
#       _note_vendor_failure（只对 net/hijack/server）分开独立管理
_VENDOR_AUTH_FAILURES = {}   # host -> [{"t":ts, "model":id}, ...]
_VENDOR_AUTH_COOLDOWN = {}   # host -> until_ts
_VENDOR_AUTH_WINDOW_S = 180   # 3 分钟窗口
_VENDOR_AUTH_THRESHOLD = 2    # 2 次即触发（auth 不像 net，出现即云级问题）
_VENDOR_AUTH_BREAKER_S = 180  # 🔴 2026-10-10 11:25 600→180：厂商 auth 冷却 10 分钟太久，5 分钟内即可重探


def _note_vendor_auth_failure(mid, models_cache):
    """记录同厂商的 auth 失败事件，达到阈值则整厂商 auth 冷却。"""
    host = _model_host(mid, models_cache)
    if host in ("unknown", ""):
        return
    now = time.time()
    evs = _VENDOR_AUTH_FAILURES.setdefault(host, [])
    while evs and (now - evs[0]["t"]) > _VENDOR_AUTH_WINDOW_S:
        evs.pop(0)
    evs.append({"t": now, "model": mid})
    recent = [e for e in evs if (now - e["t"]) <= _VENDOR_AUTH_WINDOW_S]
    if len(recent) >= _VENDOR_AUTH_THRESHOLD and _VENDOR_AUTH_COOLDOWN.get(host, 0) <= now:
        _VENDOR_AUTH_COOLDOWN[host] = now + _VENDOR_AUTH_BREAKER_S
        log("🚫 厂商 auth 熔断：%s 在 %ds 窗口内累计 %d 次 auth（阈值 %d），"
            "全厂商 auth 冷却 %ds（本次触发 %s）"
            % (host, _VENDOR_AUTH_WINDOW_S, len(recent), _VENDOR_AUTH_THRESHOLD,
               _VENDOR_AUTH_BREAKER_S, mid))
        _save_health()


# 🔴 2026-12-21 全灭自动唤醒信号（方案A·萧康拍板）
#   maintenance 线程每 30s 探候选池；「由空翻非空」瞬间置位 _AWAKE_SIGNAL[0]。
#   dispatch 全灭兜底入队前若见该信号 → 睡一小段再重探一次，有货就取消入队、
#   回主循环重新调度（任务被自动激活，不再卡死到手动重发）。
#   形态用列表[flag, ts] 以便跨函数读写；flag 即「有待消费的唤醒」，ts 供诊断。
_AWAKE_SIGNAL = [False, 0.0]

# 🔴 2026-12-22 方案C（萧康拍板·A+B 双管）：全灭自动激活任务
#   病灶：全灭兜底立即软着陆入队 → 任务"停在那"，队列里的 payload 无人重放，
#         且原客户端已断开、结果无法回传 —— 唯一能真正"自动激活"的路径是
#         在 dispatch 全灭兜底处**等待 + 周期探活 + 就地重发**（结果回原客户端）。
#   A（实时探活）：maintenance 线程每 30s 打 1 个轻量真实请求(max_tokens=1)，
#         确认候选池里"真有模型能响应"（纯内存 candidates() 非空会被 quota/dead
#         锁死误判为"有货"）→ 从"全灭"翻"有响应"写唤醒信号。
#   B（每日解锁）：跨天 0 点后强制清 quota/dead/auth 当日末锁 + 厂商熔断，
#         额度重置后模型立刻回池（health_ok 只判 until<=now，够不到主动清厂商表）。
#   全灭兜底：非额度型全灭 → 等 ROUTER_AWAKE_WAIT_S 秒窗口，每 ROUTER_AWAKE_PROBE_S
#         秒探一次，命中就就地重发；额度型全灭（当日末不可恢复）→ 跳过等待立即软着陆，
#         不拖死客户端（沿用 12-19 熔断判据）。
ROUTER_AWAKE_WAIT_S = int(os.environ.get("ROUTER_AWAKE_WAIT_S", "90"))
ROUTER_AWAKE_PROBE_S = int(os.environ.get("ROUTER_AWAKE_PROBE_S", "15"))
# 🔴 2026-12-23 11:32 事故根治：唤醒信号新鲜度上限 + 单轮重发候选上限
#   旧版 _AWAKE_SIGNAL 置位后直到有人消费才清，跨全灭周期残留（实锤 755s 前的
#   信号被 11:32 全灭当成"刚唤醒"消费，抢在厂商冷却清零瞬间撞上不稳模型）；
#   且 _wake_attempted 在首次重发前置 True，导致第一次重发无论成败都立即退出
#   等待窗口入队（注释写"失败继续探"，实现却一次就收手）。
ROUTER_AWAKE_SIGNAL_MAX_AGE_S = int(os.environ.get("ROUTER_AWAKE_SIGNAL_MAX_AGE_S", "45"))
ROUTER_AWAKE_PROBE_MAX_CANDS = int(os.environ.get("ROUTER_AWAKE_PROBE_MAX_CANDS", "3"))
_AWAKE_PROBE_LAST = [0.0]          # 上次探活时刻（节流）
_AWAKE_REAL_OK = [False]            # 上次真实探活是否成功
_AWAKE_EPISODE_TS = [0.0]           # 最近一次全灭发生时刻（探活只在全灭后 5min 内打真实请求）
_AWAKE_EPISODE_WINDOW = 300         # 全灭后真实探活持续窗口（秒）；平时纯内存零开销
_DAILY_UNLOCK_DATE = [""]          # 上次执行每日解锁的日期（YYYY-MM-DD）
# 🔴 2026-12-23 11:38 根治：解锁日期必须跨进程持久化，否则每次路由重启
#   （watchdog 热更/崩溃恢复）都会把内存日期清零 → 中午重启也误触发"跨天解锁"，
#   把当日已耗尽的 quota/dead/auth 锁全清 → 模型池假复苏 → 全池连击雪崩。
_DAILY_UNLOCK_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  ".daily_unlock_date")

# 🔴 2026-12-22 全灭诊断面板（方案A·萧康拍板）：
#   最近一次 candidates() 调用里，7 道闸各挡了多少个模型 + 总入池/总产出。
#   /health 输出 exhaust_diag 字段，让人一眼看到「全灭」到底是哪道闸挡的
#   （额度？厂商连击？能力过滤？），不用翻日志反推。每次 candidates() 调用刷新。
_LAST_EXHAUST_DIAG = {
    "total_in_pool": 0,        # 进 candidates() 的模型总数（73）
    "passed": 0,               # 过完 7 道闸进候选池的
    "blocked_by": {            # 每道闸被挡的数量（首次命中的那道计数）
        "1_promo_expired": 0,
        "2_daily_quota": 0,
        "3_blacklist": 0,
        "4_vendor_breaker": 0,
        "5_vendor_auth": 0,
        "6_single_circuit": 0,
        "7_capability_filter": 0,
    },
    "blocked_models": {        # 每道闸被挡的模型 id 列表（仅前 20，防爆）
        "1_promo_expired": [],
        "2_daily_quota": [],
        "3_blacklist": [],
        "4_vendor_breaker": [],
        "5_vendor_auth": [],
        "6_single_circuit": [],
        "7_capability_filter": [],
    },
    "ts": 0.0,
}


def _vendor_auth_breaker_on(host):
    return _VENDOR_AUTH_COOLDOWN.get(host, 0) > time.time()


# 🔴 2026-10-06 12:44 并发请求计数器（多任务场景下收紧空闲阈值）
_active_tasks = 0    # 当前正在处理中的请求数
_active_tasks_peak = 0  # 峰值（诊断用）
_START_TS = time.time()   # 进程启动时刻：排障时可据此判断"熔断记录是被重启清空的"还是"仍在跑"
_stats = {"requests": 0, "switches": 0, "fails": 0, "overload_reject": 0,
          "empty_probe_ok": 0}   # 空 messages 假 OK 计数（health probe 保护）
_PROBE_HIT_RECENT = [0, 0.0]     # [总次数, 最近命中时间] — health probe 命中追踪

# 🔴 2026-10-10 17:20 稳定性大修：全局/厂商级并发闸门
#   症状：WorkBuddy 16 个 worker 同时压过来 → 4 家厂商被同时打爆 → 全线 503/429
#         → router 反复重试 150s 才软着陆 → WorkBuddy worker 池爆 → ResourceExhausted 16/16
#   原则：
#     1) 单条请求最多同时打一家厂商（每厂商 MAX_PER_VENDOR）
#     2) 整个 router 同时最多打这么多条上游（MAX_GLOBAL_CONCURRENT）
#     3) 超限时立刻回 503 + Retry-After 让客户端稍后重试，不傻等 150s
#   数值依据：T0 有 ~4 家可用厂商；单厂商并发 2 → 全局 8 上限
# 🔴 2026-10-15 降中继耗时（方案A）：6 → 4。全局并发是"排队闸"不是"吞吐"——
#   WorkBuddy 前端有自己的 16 worker 队列，中继排到 6 条时每条平均在途时间被拉长，
#   反而让 WorkBuddy 的 worker 被拖更久。闸小 → 每条更快 → 整体周转更快。
MAX_GLOBAL_CONCURRENT = int(os.environ.get("ROUTER_MAX_GLOBAL", "4"))
MAX_PER_VENDOR = int(os.environ.get("ROUTER_MAX_PER_VENDOR", "2"))
_vendor_active = {}  # host -> 当前该厂商在跑的请求数
_vendor_active_lock = threading.Lock()
_global_gate_lock = threading.Lock()


def _global_slot_try_acquire(timeout_s=0):
    """非阻塞/短等待获取全局并发槽位；返回 True 表示成功获取"""
    if timeout_s <= 0:
        with _global_gate_lock:
            if _active_tasks < MAX_GLOBAL_CONCURRENT:
                return True
        return False
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        with _global_gate_lock:
            if _active_tasks < MAX_GLOBAL_CONCURRENT:
                return True
        time.sleep(0.2)
    return False


def _vendor_slot_inc(host):
    with _vendor_active_lock:
        _vendor_active[host] = _vendor_active.get(host, 0) + 1
        return _vendor_active[host]


def _vendor_slot_dec(host):
    with _vendor_active_lock:
        _vendor_active[host] = max(0, _vendor_active.get(host, 0) - 1)


def _vendor_active_count(host):
    with _vendor_active_lock:
        return _vendor_active.get(host, 0)
_cffi_forced = set()   # 已被判定"需要浏览器指纹"的模型 id（后续请求直接走 curl_cffi，不再浪费一次 urllib）


# 🔴 2026-10-10 20:35 全场景可靠性加固：日志轮转 + 磁盘护栏
#   症状：failover_router.log 从 3.1MB 起步，长时间运行会涨到 GB 级 → 磁盘爆 → 全线挂
#   策略：单个 log 文件 >5MB 时滚动 → 保留 3 份历史 → 老文件自动删
#   触发：每次 log() 前检查（低频 IO，几乎无开销）
LOG_MAX_BYTES = int(os.environ.get("ROUTER_LOG_MAX_MB", "5")) * 1024 * 1024  # 单个 log 5MB
LOG_KEEP = 3   # 保留 .log.1 / .log.2 / .log.3 三份历史
_last_log_rotate_check = 0.0
_log_rotate_check_interval = 30  # 30s 检查一次（避免每行都 stat）


def _rotate_log_if_needed():
    """日志大小超过阈值时轮转：log → log.2 → log.1 → log（保留 3 份）"""
    global _last_log_rotate_check
    now = time.time()
    if now - _last_log_rotate_check < _log_rotate_check_interval:
        return
    _last_log_rotate_check = now
    try:
        if not os.path.exists(LOG_FILE):
            return
        size = os.path.getsize(LOG_FILE)
        if size < LOG_MAX_BYTES:
            return
        # 轮转：log.2 ← log.1 ← log → log.1
        for i in range(LOG_KEEP - 1, 0, -1):
            src = "%s.%d" % (LOG_FILE, i)
            dst = "%s.%d" % (LOG_FILE, i + 1)
            if os.path.exists(src):
                os.replace(src, dst)
        os.replace(LOG_FILE, "%s.1" % LOG_FILE)
        # 超过 KEEP 的老文件直接删
        oldest = "%s.%d" % (LOG_FILE, LOG_KEEP + 1)
        if os.path.exists(oldest):
            os.remove(oldest)
        # 记录（用 print，避免递归进 log）
        print("[LOG-ROTATE] %d bytes → rotated, kept %d files" % (size, LOG_KEEP))
    except Exception:
        pass


def log(msg):
    line = "[%s] %s" % (datetime.now().strftime("%H:%M:%S"), msg)
    print(line)
    _rotate_log_if_needed()
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(datetime.now().isoformat() + " " + msg + "\n")
    except Exception:
        pass


# 🔴 2026-10-10 20:35 Payload 大小限制：防超大 base64 图片/上下文打爆内存
#   症状：客户端传几十 MB base64 图片 → 路由器 OOM → 进程被系统杀掉
#   策略：>20MB 直接 413，>5MB 打警告日志（提醒排查）
MAX_PAYLOAD_BYTES = int(os.environ.get("ROUTER_MAX_PAYLOAD_MB", "20")) * 1024 * 1024
WARN_PAYLOAD_BYTES = 5 * 1024 * 1024  # 5MB 打日志


# 🔴 2026-10-16 19:30 models.json 读取缓存（mtime 失效），见 load_models()
_MODELS_CACHE = {"mtime": 0, "data": {}}


def load_models():
    # 🔴 2026-10-16 19:30 mtime 缓存：candidates/mark_fail 每次调用都全量读盘
    #   （一个请求最多 4-6 次），models.json 变动不频繁，按 mtime 失效即可
    global _MODELS_CACHE
    try:
        _mt = os.path.getmtime(MODELS_FILE)
        if _MODELS_CACHE["mtime"] == _mt and _MODELS_CACHE["data"]:
            return _MODELS_CACHE["data"]
    except Exception:
        pass
    with open(MODELS_FILE, encoding="utf-8") as f:
        data = json.load(f)
    models = data if isinstance(data, list) else data.get("models", [])
    out = {m.get("id"): m for m in models if m.get("id")}
    try:
        _MODELS_CACHE = {"mtime": os.path.getmtime(MODELS_FILE), "data": out}
    except Exception:
        pass
    return out


# 🔴 2026-12-11 梯队补充文件（auto_intake 写入，router 热加载，幂等可撤回）
#   背景：新模型写进 models.json 后，若不在 TIER_TEMPLATE 里，candidates() 按梯队遍历
#   永远选不中它（=进了档案库却没上花名册，当前有 6 个这样的历史孤儿）。
#   老 automation 靠改 router 源码登记梯队+推理集合——改代码=触发重启+不可撤回。
#   改为：auto_intake 只写这份数据文件，router 每次 load_tiers() 热读；删文件即回退。
#   推理集合三处分档（静默窗/首块窗/硬顶）全部派生自 REASONING_MODELS，故只需 update 集合。
TIER_ADDITIONS_FILE = os.environ.get("ROUTER_TIER_ADDITIONS") or os.path.expanduser("~/.workbuddy/router_tier_additions.json")
_TIER_ADD_CACHE = {"mtime": 0, "data": None}

def _load_tier_additions():
    """读补充梯队/推理集合，mtime 缓存。文件不存在或坏档 → 视为无补充（安全回退）。"""
    global _TIER_ADD_CACHE
    try:
        _mt = os.path.getmtime(TIER_ADDITIONS_FILE)
    except Exception:
        return {"tiers": {}, "reasoning": []}
    if _TIER_ADD_CACHE["mtime"] == _mt and _TIER_ADD_CACHE["data"] is not None:
        return _TIER_ADD_CACHE["data"]
    try:
        with open(TIER_ADDITIONS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        out = {"tiers": data.get("tiers", {}), "reasoning": [x for x in data.get("reasoning", []) if isinstance(x, str)]}
        _TIER_ADD_CACHE = {"mtime": _mt, "data": out}
        return out
    except Exception:
        return {"tiers": {}, "reasoning": []}

def load_tiers():
    base = TIER_TEMPLATE
    if TIER_FILE and os.path.exists(TIER_FILE):
        try:
            with open(TIER_FILE, encoding="utf-8") as f:
                base = json.load(f)
        except Exception:
            pass
    # 🔴 2026-12-11 热注入：补充推理集合（三处分档同源，update 即全生效）
    add = _load_tier_additions()
    if add["reasoning"]:
        REASONING_MODELS.update(add["reasoning"])
    if not add["tiers"]:
        return base
    # 深拷贝 + 追加到对应层末位（不污染 TIER_TEMPLATE 本身；去重跨全层）
    merged = [list(t) for t in base]
    existing = {m for t in merged for m in t}
    for key, ids in add["tiers"].items():
        try:
            idx = int(str(key).lstrip("Tt"))
        except Exception:
            continue
        if idx < 0 or idx >= len(merged):
            continue
        for mid in ids:
            if isinstance(mid, str) and mid not in existing:
                merged[idx].append(mid)
                existing.add(mid)
    return merged


def ghost_entries():
    """🔴 P0-3（2026-10-19）幽灵条目双向校验：
    梯队(TIER_TEMPLATE) 与 models.json 的 failover.nextModel 兜底链中的每个 id，
    必须都能在 models.json 里找到；缺失 = 路由空洞（candidates() 静默 continue，不报错）。
    返回 [(model_id, 引用来源), ...]
    """
    models = load_models()
    refs = {}
    for ti, tier in enumerate(load_tiers()):
        for mid in tier:
            refs.setdefault(mid, "T%d" % ti)
    for mid, m in models.items():
        nm = ((m.get("failover") or {}).get("nextModel") or "").strip()
        if nm:
            refs.setdefault(nm, "nextModel(%s)" % mid)
    return [(mid, src) for mid, src in refs.items() if mid not in models]


def _quota_kind(t):
    """额度类故障细分：quota_account（账户级欠费） vs quota_model（单模型额度用尽）。

    🔴 2026-12-24 09:45 新增（12-24 全灭事故的放大器之一）：
      旧逻辑把一切 quota 当「账户级 = host 级」→ 1 次即全厂商冷却 1800s。
      但 12-24 实测 5 家厂商里只有 2 家真是账户欠费，另 2 家是**单模型**限额：
        · 魔搭  {"message":"insufficient balance"}                        → 账户级 ✅
        · 硅基  {"code":30001,"message":"...account balance is insufficient"} → 账户级 ✅
        · 火山  {"code":"SetLimitExceeded","message":"Your account [...] reached
                 the set usage limit for the [deepseek...]"}            → 模型级 ❌
        · TokenHub {"code":"401008","message":"The free trial quota for the
                 service has been exhausted"}                           → 模型级 ❌
      误把模型级当账户级 → ark/TokenHub 全厂 1800s 冷却，白砍 40+ 条健康候选。
      账户级关键词只认「钱不够/欠费」语义；其余额度类一律模型级（只锁该模型）。
    """
    if re.search(
        r"insufficient.{0,20}(balance|fund|credit|money)|balance.{0,20}insufficient"
        r"|account balance|arrears|overdue|payment required|余额不足|欠费|魔粒不足"
        r"|账户.{0,6}(欠费|余额|不足)|recharge", t):
        return "quota_account"
    return "quota_model"


def classify(status, body_text):
    """故障分类 -> None(成功) / 类别字符串"""
    t = (body_text or "").lower()
    if 200 <= status < 300:
        # 2xx 必须严格 JSON 校验：代理劫持会返回 200+HTML 伪装成功
        try:
            j = json.loads(body_text or "")
        except Exception:
            head = (body_text or "").lstrip()[:200].lower()
            if head.startswith("<!doctype") or head.startswith("<html") or "<html" in head:
                return "hijack"      # 200+HTML 拦截页：网关伪装成功，重罚长冷却
            return "net"
        ch = (j.get("choices") or [{}])[0] if j.get("choices") else {}
        msg = ch.get("message") or {}
        c = (msg.get("content") or ch.get("text") or "")
        r = msg.get("reasoning") or msg.get("reasoning_content") or ""
        if not j.get("choices"):
            # 🔴 2026-10-08 09:25 DeepSeek 把 rate-limit 错误放在 detail.error 里
            #   （HTTP 200 + {"detail":{"error":{"code":"model_concurrency_rate_limit_exceeded",...}}}）
            #   旧逻辑只认顶层 error 字段，直接返回 server 让上层误判成功。
            err = j.get("error")
            if not err and isinstance(j.get("detail"), dict):
                err = j["detail"].get("error") or j["detail"]
            if err:
                t2 = json.dumps(err, ensure_ascii=False).lower()
                if "1305" in t2 or "rate" in t2 or "limit" in t2 or "concurrent" in t2:
                    return "rate"
                if "insufficient" in t2 or "quota" in t2 or "overdue" in t2 or "balance" in t2:
                    return _quota_kind(t2)
                if "invalid_model" in t2 or "model" in t2 and "exist" in t2:
                    return "auth"
                return "server"
            return "server"
        if not str(c).strip() and not str(r).strip():
            # 🔴 2026-10-05：content 空但 message 里有 tool_calls 也是合法成功（模型直接返回工具调用）
            if msg.get("tool_calls"):
                return None
            return "empty"
        # 🔴 2026-12-10 闸三：静默「转积分/确认付费」嗅探。
        #   官方限免模型当日额度用尽转积分时，可能返回 200 OK + 正文提示
        #   「需确认/转为积分/继续将计费」——这是合法 200，被动熔断无感，会直接扣费。
        #   嗅探 message/error 字段里典型转积分字样，归为 quota（闸一冷却到当日末）。
        _scan_t = (json.dumps(j, ensure_ascii=False).lower() if j else "")
        if re.search(
            r"转.{0,2}积分|转为.{0,4}(积分|计费|付费)|confirm.{0,12}(charge|paid|credit)"
            r"|postpaid|按.{0,2}(积分|用量).{0,4}(计费|扣费)|将.{0,4}计费|转为付费"
            r"|(免费|free).{0,8}(额度|quota).{0,8}(用尽|耗尽|exhaust|exceeded)|需.{0,4}确认.{0,6}扣费",
            _scan_t):
            return "quota_model"
        return None
    # 🔴 2026-12-14 死模型识别（12-14 11:12-11:21「9 候选全失败」事故根因）：
    #   410 Gone = 厂商已下线该模型（NVIDIA EOL，body 带 end of life 字样）；
    #   404 page not found = model 名在该厂商不存在（models.json 幽灵条目，
    #     如 nvidia/z-ai/glm-5.3-flash 多了 nvidia/ 前缀，同 URL 已有正常
    #     z-ai/glm-5.3-flash）。两者都不是瞬时抖动——任何时候重试都一样失败。
    #   旧逻辑无分支 → 落默认 "server"（120-600s 冷却 + 进瞬时旁路池反复撞 +
    #   毒害厂商熔断计数），本次实测：5 个死模型 0.4s 秒失败刷爆 NVIDIA 厂商
    #   熔断，把同厂商健康模型（ising/step-5）拖下水 60s，可用池 42→18。
    #   归 "dead"：冷却到当日末、不进旁路池、不计厂商熔断（见 _note_vendor_failure
    #   白名单不含 dead）、BLACKLIST_MODELS 同步拉黑。
    if status == 410:
        return "dead"
    if status == 404:
        return "dead"
    # 🔴 2026-11-13 修复视觉池雪崩帮凶：422 内容安全拒绝旧版落入默认 "server"，
    #   走 60s×2^fails 指数冷却，一次误拒就把主力视觉模型下线 8 分钟。
    if status == 422:
        return "safety"
    if status == 429:
        # 🔴 2026-12-11 6004 频率限制（WorkBuddy 平台层）：
        #   真实形态 429 + {"code":6004,"msg":"usage exceeds frequency limit, ... reset at <时刻>"}
        #   6004 = 账号×模型维度频率限制，与积分/余额无关，官方建议切其他模型继续用。
        #   归 rate_6004（不参与厂商聚合熔断），并记录精确重置时刻供 mark_fail 精确冷却。
        if re.search(r"6004|usage exceeds frequency limit|frequency limit.*reset", t):
            _ts = _parse_6004_reset(body_text if isinstance(body_text, str) else json.dumps(body_text, ensure_ascii=False))
            # 重置时刻按 body 特征存一个全局键（mark_fail 会按 mid 取最近一次；单请求内先写后读）
            with _RATE6004_LOCK:
                _RATE6004_UNTIL["_last"] = _ts
            return "rate_6004"
        # 🔴 2026-10-15 17:00 修复：NVIDIA NIM 免费层日额度耗尽时返回
        #   HTTP 429 + "Daily usage limit exceeded: maximum $1 per period for this OneClick user"
        #   这是"当日用量上限"型故障——当天不会再恢复，必须归 quota（3600s 长冷却）而非 rate(90s)，
        #   否则 90s 后又重试 nvidia 全家桶、浪费梯队并把无效 429 反复空撞；
        #   正确做法：长冷却后直接绕开，等次日额度自然重置。
        #   普通 rpm/tpm 瞬时限流（"rate limit reached"/"too many requests"/"429006"）仍归 rate，不误伤。
        # 🔴 2026-12-23 11:31 魔搭事故：429 + {"message":"insufficient balance"}
        #   是账户魔粒/余额耗尽（当日不会恢复），旧版漏判 → 落 rate 触发厂商
        #   60s 熔断，4 个魔搭模型反复复燃空撞并拖垮全池；归 quota 长冷却，
        #   厂商级 1800s 先到期探路、不再反复连击。
        # 🔴 2026-12-24 09:45 补 free trial quota / 401008：TokenHub step-5 实测 429 +
        #   {"code":"401008","message":"The free trial quota for the service has been exhausted"}
        #   旧正则无匹配 → 落 rate(60s) → 反复空撞同一条死额度。
        if re.search(r"oneclick|per period|daily usage|usage limit|daily limit|maximum \$|free tier|free.{0,8}trial.{0,8}quota|trial.{0,12}(exhaust|used up|over)|service.{0,12}(quota|exhaust)|401008|account.{0,8}limit|exceeded your (daily|quota)|daily quota|insufficient.{0,16}(balance|quota|credit|fund)|balance.{0,16}insufficient|余额不足|魔粒不足", t):
            return _quota_kind(t)
        # 🔴 2026-12-24 通道一①：纯限流记录上游精确重置时刻/Retry-After，
        #   供 mark_fail 精确冷却（避免固定 30s 后撞墙，也不必长冷却浪费可用时间）。
        with _RATE_RESET_LOCK:
            _rr = _parse_rate_reset(body_text)
            if _rr:
                _RATE_RESET_UNTIL["_last"] = _rr
                _RATE_RESET_UNTIL["_ts"] = time.time()
        return "rate"
    if status in (401, 402):
        if status == 402 or "insufficient" in t or "quota" in t or "balance" in t:
            # 🔴 2026-12-24 09:45 402 Payment Required 语义本身就是「要钱」= 账户级；
            #   只有 body 明说是「单模型/服务额度用尽」才降级 quota_model。
            #   无 body 时按 402 语义判账户级（旧版 _quota_kind("") 会落模型级，误放整厂）。
            if re.search(r"set.{0,2}limit|usage limit for the \[|trial.{0,12}(quota|exhaust)"
                         r"|service.{0,12}(quota|exhaust)|401008", t):
                return "quota_model"
            return _quota_kind(t) if t.strip() else "quota_account"
        return "auth"
    if status == 403:
        return _quota_kind(t) if ("quota" in t or "insufficient" in t) else "auth"
    if status == 400:
        if re.search(r"token|context|length|too long|超过|max", t):
            return "context"
        # 🔴 2026-12-24 09:45 400 也可能承载额度耗尽（TokenHub 实测 401008 走 400），
        #   旧逻辑一律 badreq → 不熔断 → 每次请求都白撞同一条死额度。
        #   ⚠️ 顺序必须在 context 之后：先排除"上下文超限/token 太长"这类参数错，
        #   否则 body 里同时出现 token+quota 会被误锁到当日末。
        if re.search(r"quota|exhaust|insufficient|trial.{0,12}(over|used)|401008", t):
            return _quota_kind(t)
        # 模型级 tool-call 限制：不是请求问题，换模型可能支持
        if re.search(r"single.*tool|tool.call.*once|parallel.*tool|only.*support.*tool", t):
            return "tool_limit"
        return "badreq"   # 请求本身不对：不熔断该模型（换模型大概率也一样错），直接返回错误
    # 🔴 2026-10-10 16:30 关键修复：5xx 里带限流/超载文本的按 rate 处理
    #   症状：agnes-ai / 商汤 / ERNIE 在并发超限时返回 HTTP 503 + "Service temporarily overloaded"
    #         旧逻辑 503 → "server"（60s 冷却）；应识别为 rate（90s）→ 熔断更精准
    #         而且 body 里的 "quota" / "insufficient" / "overdue" 也应算 quota（1 小时冷却）
    if status in (500, 502, 503, 504, 529):
        # 529 = Cloudflare "Too Many Requests" 专用码
        if status == 529:
            return "rate"
        # 5xx 里出现典型限流关键词：按 rate 处理（比 server 更严格 90s）
        if re.search(r"overload|too many|rate.limit|throttl|concurrent|429|limit exceeded|quota exceeded", t, re.I):
            # quota/余额耗尽走 quota 冷却（更长），其他限流走 rate
            if re.search(r"insufficient|overdue|balance", t):
                return _quota_kind(t)
            return "rate"
        # 5xx 里出现额度耗尽关键词
        if re.search(r"quota|insufficient|balance|overdue", t):
            return _quota_kind(t)
        return "server"
    return "server"


REASONING_SHORT_BREAKER_S = int(os.environ.get("ROUTER_REASONING_BREAKER", "30"))  # 推理模型 net/stream_idle 冷却 30s

# 🔴 2026-12-24 09:45 dead(404/410) 误杀护栏窗口：该模型在此秒数内有过成功记录，
#   则 404/410 判为「请求侧写错」（payload.model 与目标厂商不匹配等），不判死。
#   12-24 事故实证：agnes-3.0-flash 09:02 还 200，09:05 因重发漏换 model 字段被判
#   dead 锁到当日末，同批 12 个健康模型连坐 → 池子骤减 → 连续 5 次全灭入队。
DEAD_GUARD_RECENT_OK_S = int(os.environ.get("ROUTER_DEAD_GUARD_S", "600"))


def cooldown_seconds(kind, fails):
    # 波动型故障（连接失败 / 5xx / 拦截页 / 流式中断）用指数退避：短暂冷却后给机会，
    # 持续失败则逐步拉长。stream_idle 是 sensenova 处理 WorkBuddy agent 长上下文
    # 时的典型症状（发首块 → 静默 90s），必须熔断而不是每来一次就撞一次。
    if kind in ("net", "server", "hijack", "stream_idle"):
        return min(COOLDOWN[kind] * (2 ** min(fails, 3)), 600)
    # 🔴 2026-10-17 10:20 empty 渐进冷却：120→240→480→960→1800 封顶。
    #   稳定空流模型（poolside 4/4 实证）固定 120s 冷却=每 2 分钟复活一次抢首位，
    #   拖慢整体调度。渐进拉长隔离间隔 + dur 惩罚沉底双管齐下；
    #   仍不拉黑（黑名单留人工，铁律24）。fails 已先 +1，首犯用 2^0=120s。
    if kind == "empty":
        return min(COOLDOWN.get("empty", 120) * (2 ** min(fails - 1, 4)), 1800)
    # 🔴 2026-12-10 闸一：quota（额度耗尽/转积分）冷却到当日 23:59:59。
    #   背景：官方限免模型当日额度用尽后会「转积分计费」，当天不再恢复，
    #   固定 3600s 冷却会到次日 0 点后自动复活、继续撞（若静默扣费则已经发生收费）。
    #   直接锁到当日末：撞一次 quota 即当日彻底摘除，次日 0 点额度重置才回池。
    if kind in ("quota", "quota_account", "quota_model"):
        now = datetime.now()
        end_of_day = datetime(now.year, now.month, now.day, 23, 59, 59)
        return max(COOLDOWN.get("quota", 3600), int((end_of_day - now).total_seconds()))
    # 🔴 2026-12-14 dead（410 EOL / 404 幽灵条目）：死模型当天不会复活，
    #   与 quota 同策略冷却到当日末，绝不做短冷却反复空撞。
    if kind == "dead":
        now = datetime.now()
        end_of_day = datetime(now.year, now.month, now.day, 23, 59, 59)
        return max(int((end_of_day - now).total_seconds()), 3600)
    return COOLDOWN.get(kind, 120)


def health_ok(mid):
    # 🔴 通道二①：目录下架墓碑（404/410 确认）跨天不复活，避免每天 0 点
    #   重新撞一遍已下线模型；只有上游 /v1/models 重新出现该 id 或实测成功才销碑。
    if mid in _dead_catalog:
        return False
    h = _health.get(mid)
    if not h:
        return True
    until = h.get("until", 0)
    if until <= time.time():
        return True
    # 🔴 2026-12-21 跨天自愈：quota/dead 类「锁到当日末」的熔断记录，
    #   冷却时刻是"昨天 23:59:58"——跨天后其实早已失效（额度已重置/模型已下线
    #   但当天不再重试），却因 until 是绝对时间戳、只比 now 小就判过期，
    #   在内存里残留成「仍冷却 N 小时」把可用模型误杀。
    #   治法：until 落在"今天 0 点之前"（跨天）即视为过期可复活。
    #   不影响当天内的正常冷却（12:00 的 until 仍在今天，照常跳过）。
    from datetime import datetime as _dt
    _eod = _dt.now()
    _midnight = _dt(_eod.year, _eod.month, _eod.day)
    if until < _midnight.timestamp():
        log("♻️ %s 跨天过期熔断自愈（until=%s 属昨日，kind=%s）→ 复活"
            % (mid, datetime.fromtimestamp(until).strftime("%H:%M:%S"),
               h.get("kind", "?")))
        # 顺带清理内存残留，避免下次再判
        h["until"] = 0
        h["kind"] = ""
        return True
    return False


def mark_fail(mid, kind, elapsed=None):
    # 🔴 2026-12-24 09:45 dead 误杀护栏（12-24「12 模型连坐」事故的第二道防线）：
    #   dead 的设计前提是「任何时候重试都必然失败」，但 404 也完全可能来自**请求侧**
    #   ——payload.model 与目标厂商不匹配时，上游回 model_not_found(404)，模型本身健康。
    #   判据：该模型近 DEAD_GUARD_RECENT_OK_S 秒内有过成功记录 → 404/410 只可能是
    #   请求侧写错，降级为 server 短冷却（60s 起），绝不锁到当日末。
    #   实测依据：agnes 同一 URL，model 正确 200/0.7s、model 写错 404/0.24s。
    if kind == "dead":
        _g_ok = (_MODEL_METRICS.get(mid) or {}).get("last_ok") or 0
        _g_age = (time.time() - _g_ok) if _g_ok else -1
        if _g_ok and 0 <= _g_age < DEAD_GUARD_RECENT_OK_S:
            log("🛡 dead 误杀护栏：%s 在 %.0fs 前还成功过 → 404/410 判为请求侧问题，"
                "降级 server 短冷却（不锁当日末）" % (mid, _g_age))
            kind = "server"
        else:
            # 🔴 通道二①：真·404/410 确认下架 → 持久墓碑，跨天不再复活空撞
            _dead_catalog_tombstone(mid, _model_host(mid, load_models()))
            log("🪦 目录墓碑：%s 判定 404/410 下架，写入 %s（跨天不复活，"
                "待 /v1/models 重现或实测成功销碑）" % (mid, os.path.basename(DEAD_CATALOG_FILE)))
    with _state_lock:
        h = _health.setdefault(mid, {"until": 0, "fails": 0, "last_err": "", "kind": ""})
        h["fails"] += 1
        h["kind"] = kind
        # 🔴 2026-10-16 13:30 被砍断的在途时间也算"响应时长"：
        #   慢性子（Qwen3.8-27B 120s ceiling 砍断）旧代码只在成功时记 dur →
        #   被砍反而没惩罚，下次照旧上首位。现在 stream_idle/ceiling 的 elapsed
        #   直接进 dur EWMA，砍断即沉底（不用等它再成功一次）。
        # 🔴 2026-11-03 修复「视觉池坍缩」：ceiling 砍断的在途时间（推理模型可高达 240s）
        #   若原样灌入 dur EWMA，会让健康视觉模型被 240s 慢惩罚瞬间沉底 → 视觉候选池
        #   坍缩到 2-3 个 → 续流时"池小+额度0"双杀（10:14 MiMo 那条实证）。
        #   cap 到 60s：保留"砍断即沉底"的调度意图，但不让 240s 把整个视觉池拖垮。
        if elapsed and isinstance(elapsed, (int, float)) and 0 < elapsed < 600:
            # 🔴 2026-11-03 P2 收窄：只对 ceiling 砍断 cap 到 60s（240s 硬顶不应原样灌慢惩罚）；
            #   stream_idle（真实静默）保留原在途时间——真慢的模型必须被沉底，不能误放过。
            if kind == "ceiling":
                elapsed = min(elapsed, 60)
            mm = _MODEL_METRICS.get(mid)
            if mm is None:
                mm = _MODEL_METRICS[mid] = {
                    "ok": 0, "fail": 0, "last_ok": 0, "last_fail": 0,
                    "ttft": None, "ttft_n": 0, "dur": None, "dur_n": 0
                }
            if mm.get("dur") is None:
                mm["dur"] = elapsed
            else:
                mm["dur"] = (1 - _METRICS_ALPHA) * mm["dur"] + _METRICS_ALPHA * elapsed
            mm["dur_n"] = mm.get("dur_n", 0) + 1
        # 🔴 2026-10-10 11:44 推理模型 net/stream_idle 短路熔断：
        #   sensenova prefill 慢（15-30s）容易被误判超时→误熔断 60s。
        #   但网络本身是通的，让 sensenova 快速重探（30s）比 60s 更合理。
        #   rate/quota/auth/badreq 不受影响（是真故障，仍走原 cooldown）。
        _cd = cooldown_seconds(kind, h["fails"])
        # 🔴 2026-12-11 6004：用 msg 里的精确重置时刻冷却（到点自动回池重探），
        #   解析不到才退回 COOLDOWN["rate_6004"]=1800s 兜底。不参与厂商聚合熔断
        #   （_note_vendor_failure 白名单不含 rate_6004）——6004 是账号×模型维度，
        #   实测同账号其他模型仍 200，连累整厂商会误杀。
        if kind == "rate_6004":
            with _RATE6004_LOCK:
                _reset_ts = _RATE6004_UNTIL.pop("_last", None)
            if _reset_ts and _reset_ts > time.time():
                _cd = int(_reset_ts - time.time())
                log("⏳ %s 命中 6004 频率限制：冷却到重置时刻 %s（%ds），期间切其他模型"
                    % (mid, datetime.fromtimestamp(_reset_ts).strftime("%H:%M:%S"), _cd))
            else:
                log("⏳ %s 命中 6004 频率限制：未解析到重置时刻，兜底冷却 %ds" % (mid, _cd))
        elif kind == "rate":
            # 🔴 通道一②：上游 Retry-After / reset 时刻精确冷却（5s 新鲜度防串模型）
            with _RATE_RESET_LOCK:
                _rr = _RATE_RESET_UNTIL["_last"]
                _rr_ts = _RATE_RESET_UNTIL["_ts"]
                _RATE_RESET_UNTIL["_last"] = None
            if _rr and (time.time() - _rr_ts) < 5 and _rr > time.time():
                _cd = min(int(_rr - time.time()), 600)
                log("⏱️ %s 命中限流：按上游重置时刻精确冷却 %ds（到 %s）"
                    % (mid, _cd, datetime.fromtimestamp(_rr).strftime("%H:%M:%S")))
        if mid in REASONING_MODELS and kind in ("net", "stream_idle"):
            _cd = min(_cd, REASONING_SHORT_BREAKER_S)
        h["until"] = time.time() + _cd
        h["last_err"] = kind + "@" + datetime.now().strftime("%H:%M:%S")
        # 🔴 2026-10-05：tool_limit 是"模型级功能限制"，不会随冷却结束自动消失。
        #   持久记一下最近一次撞 tool_limit 的时间，candidates 可据此直接快筛，不再每次白撞一次。
        if kind == "tool_limit":
            h["tool_limited_since"] = time.time()
        # 🔴 2026-11-03 移除 badreq 6h 候选短路（误杀视觉主力 → 视觉池坍缩 → 无可用候选）。
        #   旧行为：任何 400 badreq 都打 6h 时间戳 → 视觉主力（如 DeepSeek-V4-Flash-Vision-Exp）
        #   被锁 6h → 视觉候选池坍缩到 0 → failover/exhausted。400 是"该模型不收这个 payload"，
        #   不是"该模型坏了"，冷却 30-120s（正常 mark_fail 冷却）足够，无需 6h 短路。
    # 🔴 2026-10-06 14:40 厂商聚合熔断：模型级失败同时累积到厂商层面
    # 🔴 2026-10-16 19:30 先 _metrics_update_fail 再走厂商熔断——后者触发时会
    #   _save_health 把 metrics 写盘，顺序反了 fail 计数永远慢一条落盘
    _metrics_update_fail(mid)
    _note_vendor_failure(mid, kind, load_models())
    # 🔴 2026-10-09 09:52 厂商 auth 熔断：auth 是云级问题，同厂商聚合短路
    if kind == "auth":
        _note_vendor_auth_failure(mid, load_models())


def mark_ok(mid, ttft=None, elapsed=None):
    with _state_lock:
        if mid in _health:
            _health[mid]["fails"] = 0
            _health[mid]["until"] = 0
            _health[mid]["kind"] = ""
    # 🔴 通道二③：实测成功 = 模型未下架，销墓碑
    if _dead_catalog_revive(mid):
        log("♻️ 墓碑销碑：%s 实测 200，确认已恢复" % mid)
    # 🔴 通道一⑤：半开探路成功 = 厂商限流已过，整厂复位
    _ho_host = _model_host(mid, load_models())
    if _ho_host in _VENDOR_HALFOPEN:
        _vendor_halfopen_reset(_ho_host)
        log("✅ 厂商限流半开探路成功：%s 复位（探路 %s）" % (_ho_host, mid))
    # 🔴 2026-10-08 20:35 Phase 1：同步更新 EWMA 指标（ttft 可选）
    # 🔴 2026-10-16 10:00 响应时长 EWMA（elapsed）：慢性子模型自动沉底
    # 🔴 2026-10-16 19:30 先更新 metrics 再写盘：旧顺序 _save_health 在前，
    #   导致 v2 文件里的 metrics 永远慢一条（最新成功记录丢到下次才落盘）。
    _metrics_update_ok(mid, ttft=ttft, elapsed=elapsed)
    # 🔴 2026-12-10 闸二：成功响应计数 +1（官方限免当日额度防计费）。
    #   只对 OFFICIAL_FREE_QUOTA / WORKBUDDY_FREE_QUOTA 表内模型分别独立计数；
    #   达上限后下一轮 candidates 自动摘除（两套维度互不影响）。
    _promo_daily_incr(mid)
    # 🔴 2026-12-16 软护栏：未登记额度模型按 host 计当日请求数（超长会话舀干防御）
    _soft_quota_incr(mid)
    _save_health()


def _save_health():
    """熔断状态写盘（调用方需已释放 _state_lock，避免持锁做 IO）

    🔴 2026-10-10 20:35 原子写：先写 .tmp，os.replace 原子替换。
       症状：进程被 kill -9 或磁盘瞬间满时，_save_health 写到一半 → 文件损坏
             → 下次启动 _load_health 抛 JSONDecodeError → 熔断记录全丢
       策略：tmp 写失败就回滚，主文件永远要么完整旧、要么完整新

    🔴 2026-10-16 19:30 v2 格式：health + metrics 双段持久化。
       背景：_MODEL_METRICS（调度权重的依据）旧版是纯内存态，每次重启清零 →
             已证实坏模型（glm-4.6v 0.00 / agnes-2.0 0.00 沉底）复活成 fresh 0.5，
             重新排到好模型前面试错；step-5-preview 这类"赢家"的 143 次成功
             记录也丢。v2 把 ok/fail/last_ok/last_fail/ttft/dur 一并写盘，
             重启后调度权重连续（last_ok/last_fail 是绝对时间戳，跨进程有效）。
       兼容：_load_health 同时认 v2 新格式和旧平铺格式，。bak 同理。
    """
    tmp = HEALTH_FILE + ".tmp"
    try:
        with _state_lock:
            payload = {
                "_v": 2,
                "ts": datetime.now().isoformat(timespec="seconds"),
                "health": _health,
                "metrics": _MODEL_METRICS,
            }
            data = json.dumps(payload, ensure_ascii=False)
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, HEALTH_FILE)  # 原子替换（POSIX/Windows 都支持）
        _save_health_backup()  # 顺带做一份 .bak 兜底
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def _load_health():
    """启动时恢复仍在冷却的熔断记录，过期条目直接丢弃。返回恢复条数。

    🔴 2026-10-10 20:35 双重保险：主文件损坏时尝试从 .bak 恢复（备份由 _save_health 自动维护）
       症状：主 health 文件被截断 → 加载失败 → 全部模型瞬间"复活"→ 全线打爆
       策略：读主文件 → 失败尝试读 .bak → 两者都失败才返回 0（至少不会崩）

    🔴 2026-10-16 19:30 v2 格式：同时恢复 _MODEL_METRICS（调度权重连续，
       坏模型不再重启复活）。旧平铺格式（无 _v 字段）向前兼容。
    """
    if not os.path.exists(HEALTH_FILE):
        return 0
    for path in (HEALTH_FILE, HEALTH_FILE + ".bak"):
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                saved = json.load(f)
            if not isinstance(saved, dict):
                continue
            now = time.time()
            if saved.get("_v") == 2:
                # v2：health（熔断）+ metrics（权重）双段
                live = {k: v for k, v in (saved.get("health") or {}).items()
                        if isinstance(v, dict) and v.get("until", 0) > now}
                m_restored = 0
                for mid, mm in (saved.get("metrics") or {}).items():
                    if not isinstance(mm, dict) or not mid:
                        continue
                    # 只继承调度信号字段，防文件被手工改坏引入奇怪键
                    clean = {kk: vv for kk, vv in mm.items()
                             if kk in ("ok", "fail", "last_ok", "last_fail",
                                       "ttft", "ttft_n", "dur", "dur_n")}
                    with _state_lock:
                        _MODEL_METRICS[mid] = clean
                    m_restored += 1
                if path != HEALTH_FILE:
                    print("[HEALTH-RECOVER] 主文件损坏，从备份恢复 %d 条" % len(live))
                if live:
                    with _state_lock:
                        _health.update(live)
                if live or m_restored:
                    print("[HEALTH-LOAD] v2 恢复熔断 %d 条 + metrics %d 个模型"
                          % (len(live), m_restored))
                return len(live)
            # 旧格式（平铺 _health dict）向前兼容
            live = {k: v for k, v in saved.items()
                    if isinstance(v, dict) and v.get("until", 0) > now}
            if path != HEALTH_FILE:
                # 从备份恢复，记录事件
                print("[HEALTH-RECOVER] 主文件损坏，从备份恢复 %d 条" % len(live))
            if live:
                with _state_lock:
                    _health.update(live)
            return len(live)
        except Exception as e:
            print("[HEALTH-LOAD] %s 加载失败: %s" % (path, type(e).__name__))
            continue
    return 0


def _save_health_backup():
    """每次 save_health 成功后复制一份 .bak，防主文件损坏无救。"""
    try:
        if os.path.exists(HEALTH_FILE):
            with open(HEALTH_FILE, "rb") as src:
                data = src.read()
            with open(HEALTH_FILE + ".bak", "wb") as dst:
                dst.write(data)
    except Exception:
        pass


# 🔴 2026-11-14：媒体附件按「视觉 token/张」粗估，绝不按字符数计费
#   一张 386KB 的 base64 截图 ≈ 386,610 字符，旧估算器会当成 ~11 万 token；
#   13 张图直接把 3.87MB 请求虚报成 105 万 token（真实约 5~8 万）。
MEDIA_TOKEN_ESTIMATE = int(os.environ.get("ROUTER_MEDIA_TOKEN_ESTIMATE", "1024"))
_MEDIA_B64_RE = re.compile(
    r"data:(?:image|video|audio)/[^;,\s]+;base64,[A-Za-z0-9+/=]+")


def _text_len_of_content(c):
    """返回 (纯文本字符串, 媒体附件数)。content-part 里的 base64 不按文本算。"""
    if isinstance(c, (list, tuple)):
        texts, media_n = [], 0
        for p in c:
            if not isinstance(p, dict):
                texts.append(str(p))
                continue
            t = p.get("type")
            if t in ("image_url", "video_url", "input_image",
                     "input_audio", "image"):
                media_n += 1
                continue
            v = p.get("text")
            if v is None:
                v = p.get("content") or p.get("value") or ""
            if isinstance(v, (dict, list)):
                v = json.dumps(v, ensure_ascii=False)
            texts.append(_MEDIA_B64_RE.sub("", str(v)))
        return "".join(texts), media_n
    return _MEDIA_B64_RE.sub("", str(c)), 0


def estimate_tokens(messages):
    """粗估：中文 1 字 ≈ 1 token，其余 3.5 字符 ≈ 1 token；媒体按张计。

    🔴 2026-11-14 修复：旧版用 str(content) 把 content-part 列表的 Python
    repr（含 base64 图片）整段当文本，导致候选池被 maxInputTokens 过滤
    静默清空 -> 0 候选、0.3s 软着陆（详见 _fix_1114_context.py 文件头）。
    """
    chunks, media_n = [], 0
    for m in messages or []:
        try:
            t, n = _text_len_of_content(m.get("content", ""))
        except Exception:
            t, n = str(m.get("content", "")), 0
        chunks.append(t)
        media_n += n
    s = _MEDIA_B64_RE.sub("", "".join(chunks))
    zh = len(re.findall(r"[\u4e00-\u9fff]", s))
    return int(zh + (len(s) - zh) / 3.5) + media_n * MEDIA_TOKEN_ESTIMATE


DEAD_POOL_BYPASS = os.environ.get("DEAD_POOL_BYPASS", "")  # 逗号分隔的模型id：无视熔断（测试用）
# 🔴 2026-10-16 14:45 静态黑名单：某些模型端点静默挂死（发出「试...」无下文），
#   候选池坍缩时会被反复选中导致死循环。加入此处即视为"永久跳过"，不占候选池。
#   当前成员：nemotron-3-super-120b-a12b（AMD/NVIDIA 端点 14:17 起连续 20+ 次静默黑洞）
#   移除条件：观察 24h 无再犯后删除（或设置 env BLACKLIST_MODELS="" 覆盖）
BLACKLIST_MODELS = set(
    x.strip() for x in os.environ.get(
        "BLACKLIST_MODELS",
        # 🔴 2026-10-16 15:58 追加 nemotron-3-nano-omni：与 nemotron-3-super 同源症状，
        #   返回 HTTP 200 + stream body 但泵流后无任何有效 chunk（无首块/无 idle/无 pump 日志），
        #   前端拿到 200 但内容为空 → 判 task failed → 重试堆积 16/16 ResourceExhausted。
        # 🔴 2026-10-17 09:45 nemotron 全家第三次再犯（ultra 假流：peek 到非 SSE 字节、
        #   泵流即 EOF、前端"未知错误暂无响应"）→ 按家族批量拉黑剩余全部成员：
        #   ultra / lightning / super-vl（双 nvidia/ 前缀是 models.json 原样 id）。
        #   铁律：NVIDIA nemotron 系端点整体不可靠（super 硬顶黑洞 / nano-omni 空流 /
        #   ultra 假流，症状各异根因同源），新增成员前必须直连实测收到有效 chunk 再入池。
        # 🔴 2026-10-17 10:10 追加 poolside/laguna-xs-2.1：直连实证 4/4 稳定返回
        #   HTTP 200 + SSE error 帧 {"error":{"message":"ResourceExhausted: Worker
        #   local total request limit reached (68/32)"}}——它自己也套了个 worker
        #   池中继且池子常年打满。冒烟/线上共命中 4 次（09:56、10:02 各一发，
        #   10:10 直连两发），无一次返回真实内容。peek error 帧检测已能无缝换人，
        #   拉黑是避免它反复消耗首挑位 + 厂商聚合计数。
        # 🔴 2026-10-17 16:15 追加 DeepSeek-V4-Flash（AMD 通道）：今日实证 9/9 全部
        #   "HTTP 200 + stream + reasoning 帧后静默 EOF、content 0 字符"（10:12 一发、
        #   16:02-16:08 用户重发 8 连撞），用户侧症状=「该模型返回了空内容，已自动跳过」。
        #   注意：同族 DeepSeek-V4-Flash-Vision-Exp 有 4成8断流历史但未 100% 实锤，
        #   暂留 T2 观察；TokenHub 侧 deepseek-v4-flash-0731/202605 是另一通道不受影响。
        #   移除条件：AMD 端点修复后直连实测 3/3 收到有效 content 再入池。
        # 🔴 2026-10-18 21:30 追加 agnes-3.0-flash（Agnes 通道，cffi 流式）：
        #   20:55-21:03 六连死实证——全部「HTTP 200 + stream + role 帧后全静默、
        #   reasoning 0 字符」→ libcurl LOW_SPEED 30s 硬顶 curl(28) → content 0。
        #   其中 21:02:26 一次穿透到 pump 判 empty，用户侧看到「该模型返回了空内容」。
        #   归因：该端点在 cffi 通道上不可用（urllib 又过不了 Agnes WAF），非瞬时抖动
        #   （6/6 全败、横跨 8 分钟、含快慢两种建连）。与 DeepSeek-V4-Flash@AMD
        #   同属"200+静默"家族但根因是通道不兼容。
        #   移除条件：直连实测（urllib 空代理或 curl_cffi）3/3 在 30s 内收到有效
        #   content 再入池；Agnes 主力仍是 2.5-flash/pro 系（走 T1/T3 正常梯队）。
        # 🔴 2026-12-10 解禁：萧康确认 agnes-3.0-flash 为 Agnes 官方全免费档，
        #   从黑名单移出，纳入 PROMO_BOOST 限免优先（T3 起跳 + ×1.3 加成浮前列）。
        "nvidia/nemotron-3-super-120b-a12b,"
        "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning,"
        "nvidia/nemotron-3-ultra-550b-a55b,"
        "nvidia/nemotron-3.5-lightning-30b-a3b,"
        "poolside/laguna-xs-2.1,"
        "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b,"
        "DeepSeek-V4-Flash",
    ).split(",") if x.strip()
)

# 🔴 2026-12-22 15:30 硅基流动付费模型硬闸门（萧康拍板·全面核查修正）：
#   事故：models.json 混入 10 条 SiliconFlow 模型，其中 6 条是官方价格页标价的付费模型，
#         14:38 实测 zai-org/GLM-4.5-Air 返回 402 "account balance is insufficient"，
#         还触发 api.siliconflow.cn 整厂商熔断 1800s，把同厂商的免费模型一起拖下水。
#   权威口径（2026-12-24 10:20 二次核验，官方价格页内嵌 pricingApiItems 实时价）：
#     ✅ 输入/输出 realTimePriceCnyUnit 均 0.000000 且实测工具调用 200 的对话模型（5 条）：
#        Qwen/Qwen3-8B / Qwen/Qwen2.5-7B-Instruct / THUDM/GLM-4-9B-0414 /
#        Qwen/Qwen3.5-4B（256Kctx，默认推理）
#     ⚠️ 双零但不支持 tools（400 20015/20037）→ 不进工具池：
#        deepseek-ai/DeepSeek-R1-0528-Qwen3-8B / THUDM/GLM-Z1-9B-0414
#     ❌ 付费陷阱（精确 id，禁子串匹配）：Pro/Qwen/Qwen2.5-7B-Instruct(¥0.35/M)、
#        XingChenAGI/Xing4.1-Preview(¥0.30/¥1.20)、zai-org/GLM-5.3-Flash(¥0.80/¥2.80)、
#        GLM-4.5-Air(¥1/¥6)、Qwen3-30B/32B/14B
#   ⚠️ 页面内嵌 JSON 的 `price` 字段有误导（GLM-5.3-Flash 标 price=0 但实时价 ¥0.80/¥2.80）
#      → 唯一权威源 = pricingApiItems.realTimePriceCnyUnit 双零。
#   治本：白名单制——只对 api.siliconflow.cn 生效，不在白名单的一律拒绝。
#         以后 auto_intake 再把硅基付费模型写进梯队也进不了候选池（默认拒绝）。
SILICONFLOW_FREE_WHITELIST = {
    "Qwen/Qwen3-8B",
    "Qwen/Qwen2.5-7B-Instruct",
    "THUDM/GLM-4-9B-0414",
    "Qwen/Qwen3.5-4B",
}


def _paid_host_blocked(mid, host):
    """付费厂商硬闸门：硅基流动仅放行官方价格页标「免费」的 4 条，其余一律拒绝。"""
    if "siliconflow" not in (host or "").lower():
        return False
    return mid not in SILICONFLOW_FREE_WHITELIST


def candidates(need_tokens, need_tools, skip_weak=False, needs_multimodal=False,
               capability=""):
    """按梯队顺序产出候选：跳过熔断中/上下文装不下/能力不满足的模型。

    🔴 2026-10-05 15:16 新增 skip_weak：当请求命中"复杂任务"特征（多轮/工具/
    角色扮演）时，直接跳过 _WEAK_MODELS 里的 11B/2B 小模型，避免它主导调度
    然后幻觉编造进度。

    🔴 2026-10-05 20:20 新增 needs_multimodal：
      · True  → 严格过滤：仅产出 supportsImages=True 或 MANUAL_MULTIMODAL 里的模型
                （把 image_url 发给纯文本模型会静默丢图或 400，必须挡住）
      · False → 保留原梯队顺序，不做模态过滤（文本请求走哪个都行）

    🔴 2026-10-08 20:35 Phase 1：按健康权重降序产出候选。
      · 保留原梯队的"能力过滤"（skip_weak / needs_multimodal / vendor breaker），
        但在通过过滤后按 health_weight(mid) 降序排列。
      · 效果：0% 失败率的模型自动前置，97% 失败率的模型自动沉底。
      · 样本 < _METRICS_MIN_SAMPLES 时权重=1.0，与老梯队顺序等价。

    🔴 2026-12-18 A 方案（萧康拍板）能力软偏好：
      · capability 非空时，对命中该能力轴且属 S/A 级的模型加成排序
        （见 capability_bonus，S+0.55 / A+0.30），把对应能力的 S 级模型抬到最前
        → 首次命中率↑ → 切换次数↓ → token 省。
      · 只加成分数、不改候选池成员：多模态护栏/弱模型锁/厂商熔断全不受影响；
        加成幅度小于健康权重差量级，实测差的模型照样沉底。
    """
    models = load_models()
    tiers = load_tiers()
    bypass = set(x.strip() for x in DEAD_POOL_BYPASS.split(",") if x.strip())
    picked = []
    # 🔴 2026-12-22 全灭诊断：重置 7 道闸计数器，循环里逐道计数
    _diag = _LAST_EXHAUST_DIAG
    _diag["ts"] = time.time()
    _diag["total_in_pool"] = 0
    _diag["passed"] = 0
    for _k in _diag["blocked_by"]:
        _diag["blocked_by"][_k] = 0
        _diag["blocked_models"][_k] = []

    def _blk(gate, mid):
        """记一道闸被挡的模型（每模型只记首次命中的那道，防重复计数）。"""
        _diag["blocked_by"][gate] += 1
        _lst = _diag["blocked_models"][gate]
        if len(_lst) < 20:
            _lst.append(mid)

    for tier in tiers:
        for mid in tier:
            m = models.get(mid)
            if not m or not m.get("apiKey"):
                continue
            _diag["total_in_pool"] += 1
            # 🔴 2026-12-10 方案A：限免到期自动摘除（PROMO_EXPIRY）
            if _promo_expired(mid):
                if not _PROMO_EXPIRY_LOGGED.get(mid):
                    _PROMO_EXPIRY_LOGGED[mid] = True
                    log("⏹️ 摘除 %s (限免已于 %s 到期，见 PROMO_EXPIRY)" % (
                        mid, PROMO_EXPIRY.get(mid)))
                _blk("1_promo_expired", mid)
                continue
            # 🔴 2026-12-10 闸二：官方限免当日额度用尽提前摘除（防静默转积分计费）。
            #   在到达计费边界前就切到其他免费模型，不依赖上游是否报错
            #   （见 OFFICIAL_FREE_QUOTA / WORKBUDDY_FREE_QUOTA 双表注释）。
            if _promo_daily_check(mid, models):
                _blk("2_daily_quota", mid)
                continue
            # 🔴 2026-12-22 15:30 付费模型硬闸门：硅基流动(host=api.siliconflow.cn)
            #   仅放行官方价格页标「免费」的 4 条，其余（GLM-4.5-Air 等 6 条付费）
            #   一律拒绝——14:38 实测 GLM-4.5-Air 402 扣费失败 + 整厂商熔断 1800s。
            #   放在闸二之后、闸三之前：即使 auto_intake 把付费模型写进梯队也进不了池。
            #   计入 3_blacklist（同为永久静态拒绝，语义一致，不动诊断结构）。
            if not bypass and _paid_host_blocked(mid, _model_host(mid, models)):
                if not _PAID_GATE_LOGGED.get(mid):
                    _PAID_GATE_LOGGED[mid] = True
                    log("⛔ 拦截付费模型 %s (硅基流动非官方免费档，见 SILICONFLOW_FREE_WHITELIST)" % mid)
                _blk("3_blacklist", mid)
                continue
            # 🔴 2026-10-16 14:45 静态黑名单：已知静默黑洞模型永久跳过（除非显式 DEAD_POOL_BYPASS）
            if mid in BLACKLIST_MODELS and mid not in set(
                x.strip() for x in DEAD_POOL_BYPASS.split(",") if x.strip()):
                _blk("3_blacklist", mid)
                continue
            # 🔴 2026-10-06 14:40 厂商聚合熔断：AMD/NVIDIA 整云挂时跳过同厂商所有模型
            host = _model_host(mid, models)
            if mid not in bypass and _vendor_breaker_on(host):
                # 🔴 2026-10-08 08:38 让 vendor cooldown 显式可见：
                #   之前静默跳过 → 表现为"整个梯队都在，但没一个可用"，WorkBuddy 报 10000。
                _until = _VENDOR_COOLDOWN.get(host, 0)
                _left = max(0, int(_until - time.time()))
                log("⏭️ 跳过 %s (host=%s 厂商冷却 %ds)" % (mid, host, _left))
                _blk("4_vendor_breaker", mid)
                continue
            # 🔴 2026-10-09 09:52 厂商 auth 熔断：同厂商 3 分钟内 2+ 次 auth → 短路
            #   场景：AMD 云级 403（Qwen/MiniCPM 全线），别反复白撞一次 auth
            if mid not in bypass and _vendor_auth_breaker_on(host):
                _until_a = _VENDOR_AUTH_COOLDOWN.get(host, 0)
                _left_a = max(0, int(_until_a - time.time()))
                log("⏭️ 跳过 %s (host=%s 厂商 auth 冷却 %ds)" % (mid, host, _left_a))
                _blk("5_vendor_auth", mid)
                continue
            if not health_ok(mid) and mid not in bypass:
                # 🔴 2026-10-10 11:25 显式日志：之前静默跳过 → 用户看不到主力（sensenova/glm-4.6v 等）
                #   因被熔断而跳过，误以为"整个梯队都挂了"。加日志后一眼可见"谁在冷却、还剩多久"。
                _h = _health.get(mid) or {}
                _left = max(0, int((_h.get("until") or 0) - time.time()))
                if _left > 0:
                    log("⏭️ 跳过 %s (单模型熔断 %s 冷却 %ds)" % (mid, _h.get("kind", "?"), _left))
                else:
                    log("⏭️ 跳过 %s (health_ok=False)" % mid)
                _blk("6_single_circuit", mid)
                continue
            # 🔴 2026-10-05 20:20 智能模态路由：多模态请求必须落到有视觉能力的模型
            if needs_multimodal and not is_multimodal_capable(m):
                _blk("7_capability_filter", mid)
                continue
            # 🔴 2026-10-19 A1：本地兜底（ollama）先探端口，未安装/未启动直接跳过
            # 🔴 2026-10-22 萧康拍板：ROUTER_DISABLE_LOCAL 默认 1 → 本地模型永久排除
            if not _local_model_ready(m):
                if DISABLE_LOCAL_MODELS:
                    if not _LOCAL_PROBE.get("disabled_logged"):
                        _LOCAL_PROBE["disabled_logged"] = True
                        log("⏭️ 本地模型已按 2026-10-22 指令排除出中继调度（%s；"
                            "恢复：ROUTER_DISABLE_LOCAL=0）" % mid)
                elif not _LOCAL_PROBE.get("logged"):
                    _LOCAL_PROBE["logged"] = True
                    log("⏭️ 跳过本地兜底 %s（ollama 未安装/未启动：127.0.0.1 端口不通）" % mid)
                _blk("7_capability_filter", mid)
                continue
            # 🔴 2026-10-05 智能路由：复杂任务跳过弱模型
            if skip_weak and _is_weak_model(mid, m):
                _blk("7_capability_filter", mid)
                continue
            # 🔴 2026-10-05 修复：需要 tools 时，若模型最近因 tool_limit 失败（不支持并行 tool-calls），
            #   直接跳过、不要等冷却结束再撞一次。省掉每次请求 3-5s 的白开开销。
            #   TTL 6 小时：超过则重置，防止上游修好后我们一直不试。
            if need_tools:
                hs = _health.get(mid) or {}
                tls = hs.get("tool_limited_since") or 0
                if tls and (time.time() - tls) < 2 * 3600:
                    _blk("7_capability_filter", mid)
                    continue  # 6 小时内已确认不支持 -> 直接让路
            # 🔴 2026-11-03 移除 badreq 6h 候选短路（误杀视觉主力 → 视觉池坍缩 → 无可用候选）。
            #   400 badreq 的正常冷却（30-120s，见 cooldown_seconds）已足够，
            #   坏模型靠冷却 + health_weight 沉底即可，不再 6h 锁死。
            mx = m.get("maxInputTokens") or 0
            if mx and need_tokens > mx * 0.9:
                _blk("7_capability_filter", mid)
                continue
            if need_tools and not m.get("supportsToolCall"):
                _blk("7_capability_filter", mid)
                continue
            picked.append(m)
            _diag["passed"] += 1

    # 🔴 2026-10-08 20:35 Phase 1：按健康权重降序产出，权重相同时保持原梯队顺序
    #    使用 Python sorted 稳定排序，同权重保持插入顺序
    # 🔴 2026-12-16 软护栏：乘入厂商当日用量系数——某厂商用量越线就整体沉底，
    #    让额度充裕的厂商接棒；只降权不摘除，绝不改 models.json / 不自动拉黑。
    # 🔴 2026-12-18 A 方案：能力软偏好加成（加在健康权重之外，非乘算）——
    #    命中能力轴的 S/A 级模型上浮；未命中/无能力标签 = 加 0，老行为逐位不变。
    _cap_on = bool(capability) and capability not in CAPABILITY_NOOP
    picked.sort(key=lambda mm: -(
        health_weight(mm.get("id", ""))
        * _soft_quota_factor(mm.get("id", ""), models)
        * _promo_quota_factor(mm.get("id", ""), models)   # 12-23 额度轮换：剩余额度少的自动让位
        + (capability_bonus(mm.get("id", ""), capability) if _cap_on else 0.0)))
    # 🔴 通道一④：厂商限流半开探路——冷却到期后每厂商一次只放行权重最高的 1 个模型，
    #   杜绝"复活第一枪"多模型并发再把限流云打爆；成功复位 / 失败续冷（见 mark_ok/mark_fail）。
    _now = time.time()
    _ho_seen = {}
    _ho_final = []
    for m in picked:
        _mid = m.get("id", "")
        _host = _model_host(_mid, models)
        _ho = _VENDOR_HALFOPEN.get(_host)
        if _ho and _now >= _ho["until"]:
            _VENDOR_HALFOPEN.pop(_host, None)   # 半开窗过期未见探路 → 恢复正常
            _ho = None
        if _ho and _now >= _VENDOR_COOLDOWN.get(_host, 0):
            if _host in _ho_seen:
                _blk("4_vendor_breaker", _mid)
                _diag["passed"] -= 1
                continue
            _ho_seen[_host] = _mid
            if not _ho.get("probe"):
                _ho["probe"] = _mid
                log("🔓 厂商限流半开探路：%s 放行 %s（同厂商其余模型暂缓）" % (_host, _mid))
        _ho_final.append(m)
    for m in _ho_final:
        yield m


# 🔴 2026-10-15 19:00 永不停顿兜底：瞬时故障冷却旁路
#   背景（萧康目标：中继自动不停顿运行，除非所有模型都连不上）：
#   晚间 3 次停顿（18:08/18:11/18:27）全是视觉复杂请求——新鲜候选耗尽即软着陆，
#   但大量模型只是"瞬时故障冷却中"（net/server/rate），冷却到期前大概率已恢复。
#   旧行为：候选池空 → 立即 FAILOVER-QUEUED（用户看到的"停顿"）。
#   新行为：旁路重试瞬时冷却模型；视觉请求再退化文本模型；全部穷尽才软着陆。
_TRANSIENT_KINDS = ("net", "server", "rate", "stream_idle", "empty", "hijack", "safety")
# quota/auth/badreq/tool_limit/context 不旁路：日限额/欠费/请求坏，重试纯浪费


def _fallback_candidates(need_tokens, need_tools, needs_multimodal=False,
                         skip_weak=False, tried=None):
    """新鲜候选耗尽时的兜底候选：旁路"瞬时故障"冷却中的模型。

    · 只旁路 net/server/rate/stream_idle/empty/hijack（网络抖动/临时过载，大概率已恢复）
    · 绝不旁路 quota/auth（日限额/欠费，当天不会再恢复）
    · 仍遵守能力过滤（视觉/tools/上下文/弱模型），不把图发给纯文本模型
    · 按冷却剩余时间升序（最接近恢复的优先）
    """
    models = load_models()
    tried = tried or set()
    now = time.time()
    out = []
    for mid, h in list(_health.items()):
        if mid in tried:
            continue
        # 🔴 2026-11-13 修复运行期炸弹：旧版在下方 badreq 分支里先调用
        #   is_multimodal_capable(m)，m 却要等分支之后才赋值 —— 循环首项命中即
        #   UnboundLocalError；首项未命中时更隐蔽，会拿「上一个模型」判视觉能力。
        m = models.get(mid)
        until = h.get("until") or 0
        if until <= now:
            continue  # 没在冷却（正常候选已覆盖）
        kind = h.get("kind") or ""
        if kind not in _TRANSIENT_KINDS:
            # 🔴 2026-11-02 修复"中继模型错误"视觉池雪崩：视觉请求下，视觉模型的 400
            #   badreq 也纳入瞬时旁路。原因：stream 通道 400（body=stream 拿不到错误体）
            #   常被误归 badreq，但它是"该视觉模型不接受这类 image_url"——换一个视觉
            #   模型可能就对。旧行为：badreq 永不旁路 → 视觉候选池被打光 → failover/exhausted。
            #   安全边界：仅 needs_multimodal=True 且模型确有视觉能力时才放行；纯文本请求
            #   与 payload 真错的场景维持原行为（不旁路），避免反复空撞。
            if (needs_multimodal and kind == "badreq"
                    and is_multimodal_capable(m)):
                pass  # 放行到下方能力过滤
            else:
                continue
        if not m or not m.get("apiKey"):
            continue
        if _is_weak_model(mid, m) and skip_weak:
            continue
        if needs_multimodal and not is_multimodal_capable(m):
            continue
        if need_tools and not m.get("supportsToolCall"):
            continue
        mx = m.get("maxInputTokens") or 0
        if mx and need_tokens > mx * 0.9:
            continue
        out.append((until, m))
    out.sort(key=lambda x: x[0])
    return [m for _, m in out]


def strip_media_for_text(messages):
    """🔴 2026-11-13 视觉请求退化到纯文本模型时，剥离图片/视频分片。

    退化兜底若仍把 image_url 发给纯文本模型，上游多半 400 或静默丢图，
    等于"退化了个寂寞"。此函数只生成新对象，不改入参（原 payload 仍需带
    完整附件入队存档）。返回：有改动 -> 新列表；无改动 -> None。
    """
    _media_types = {"image_url", "image", "input_image",
                    "video", "input_video", "file"}
    _top_media_keys = ("image_url", "images", "video_url", "video")
    out, changed = [], False
    for msg in messages or []:
        if not isinstance(msg, dict):
            out.append(msg)
            continue
        new_msg = msg
        c = msg.get("content")
        if isinstance(c, list):
            parts, n_media = [], 0
            for p in c:
                if isinstance(p, dict) and str(p.get("type") or "").lower() in _media_types:
                    n_media += 1
                else:
                    parts.append(p)
            if n_media:
                parts.append({"type": "text",
                              "text": "[系统提示：本请求含 %d 个图片/视频附件，"
                                      "当前兜底模型不支持视觉，附件已省略；请依据文字内容作答]"
                                      % n_media})
                new_msg = dict(msg)
                new_msg["content"] = parts
                changed = True
        if any(k in new_msg for k in _top_media_keys):
            new_msg = dict(new_msg)
            for k in _top_media_keys:
                new_msg.pop(k, None)
            changed = True
        out.append(new_msg)
    return out if changed else None


def shrink_messages(messages, keep_tail=6):
    """上下文超限时：保留首条(任务设定)+最近 keep_tail 条，中间塞一条省略说明"""
    if len(messages) <= keep_tail + 2:
        return None
    head, tail = messages[:1], messages[-keep_tail:]
    return head + [{"role": "user", "content": "[系统提示：中段对话历史因长度限制已省略]"}] + tail


# ⚠️ 传输层 2（2026-10-04 新增）：curl_cffi —— 伪装浏览器 TLS/HTTP 指纹。
# 起因：AMD（developer.amd.com.cn）出口有 WAF，按"客户端指纹"挑人：
#   · 系统 curl  → HTTP 200 真实回复（0.4~3s）✅
#   · Python urllib → 302 跳转 / HTML 拦截页 / 10054（18~60s）❌
# curl_cffi 用 curl-impersonate 的指纹库，impersonate="chrome131" 实测 0.83s 通过。
# 策略：已知 WAF 域名直接走 cffi；其他域名先用 urllib，被 net/hijack 拦下时自动换指纹重试。
try:
    from curl_cffi import requests as _cffi_requests
    HAS_CFFI = True
except Exception:
    # 兜底：curl_cffi 装在托管 venv 里，若当前解释器没有，就把该 venv 的 site-packages 挂进来
    # （两个解释器同为 CPython 3.13.14，ABI 一致，安全）
    _FALLBACK_SP = os.path.expanduser(
        "~/.workbuddy/binaries/python/envs/default/Lib/site-packages")
    _cffi_requests = None
    HAS_CFFI = False
    if os.path.isdir(_FALLBACK_SP):
        if _FALLBACK_SP not in sys.path:
            sys.path.append(_FALLBACK_SP)
        try:
            from curl_cffi import requests as _cffi_requests
            HAS_CFFI = True
        except Exception:
            _cffi_requests = None
            HAS_CFFI = False

CFFI_IMPERSONATE_CANDIDATES = ["chrome131", "edge101", "safari17_0", "firefox133",
                               "chrome124", "chrome120", "chrome116", "chrome110", "safari15_5"]
_cffi_state = {"imp": os.environ.get("ROUTER_IMPERSONATE", "") or None, "idx": 0}

# 🔴 2026-10-08 13:35 curl_cffi Session 池（预留扩展）
# 说明：curl_cffi 的 curl_options 属性设置（无论用名字还是数字常量）在 Session.post
# 时都会被 libcurl 内部 // 运算炸掉（TypeError: unsupported operand type(s)），
# 因此当前仅创建 Session 以复用连接（TLS 握手更快），但 low_speed 参数无法运行时
# 覆盖。libcurl 默认 LOW_SPEED_TIME=30s + LOW_SPEED_LIMIT=50B/s，触发 curl:(28)
# 时会通过 _CffiStream._fill() 抛异常 → _eof=True → mark_fail(net) → 换下一个
# 候选。这是"最差 30s 才失败"，比旧方案 urllib 120s 才超时好一个数量级。
_CFFI_SESSION = None
_CFFI_SESSION_OK = False
if HAS_CFFI:
    try:
        from curl_cffi.requests import Session as _CffiSession
        _CFFI_SESSION = _CffiSession()
        _CFFI_SESSION_OK = True
    except Exception:
        _CFFI_SESSION = None
        _CFFI_SESSION_OK = False

# 🔴 2026-10-04 23:30 重大修复：curl_cffi 底层是 libcurl，**照样读 HTTP_PROXY 环境变量**！
#   WorkBuddy 会向子进程注入 HTTP_PROXY=http://127.0.0.1:<port>（它自己的内部隧道）。
#   之前只在 urllib 路径（NO_PROXY_OPENER）斩断了代理，cffi 这条一直裸奔 ——
#   结果 AMD / Agnes 的请求全被劫持，返回「HTTP 200 + 百度首页」（带 <!-- STATUS OK --> 标记）。
#   这解释了一个长期谜团：为什么 AMD "时好时坏"—— 取决于当时走的是 urllib 还是 cffi 通道。
#   对策：① 清空进程内代理环境变量（libcurl 也读它）② 每次调用再显式传空 proxies 双保险。
for _pk in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
            "ALL_PROXY", "all_proxy"):
    os.environ.pop(_pk, None)
os.environ["NO_PROXY"] = "*"
os.environ["no_proxy"] = "*"
CFFI_NO_PROXY = {"http": "", "https": ""}   # 显式传空 = 强制直连
# 已知需要"浏览器指纹"才能通过的域名（逗号分隔，可环境变量覆盖）
CFFI_HOSTS = tuple(h.strip().lower() for h in os.environ.get(
    # 2026-10-04 23:20：实测 Agnes(apihub.agnes-ai.cn) 走 urllib 同样 SSL 握手失败，
    #   必须直上浏览器指纹，否则每个 Agnes 请求都要白等一次 ~13s 超时才自愈重试。
    # 🔴 2026-10-08 14:40 sensenova.cn 曾加入白名单，但 libcurl LOW_SPEED_TIME=30s 硬限制
    #    复杂任务 stream prefill >30s 时 curl:(28) 硬超时 → 撤回。
    #    urllib 用 socket timeout 10s 更快触发熔断，比 libcurl 30s 硬卡更划算。
    # 🔴 2026-12-16 新增 api.qnaigc.com（七牛云 Conatus）：Windows 系统 curl 证书吊销
    #    检查 CRYPT_E_REVOCATION_OFFLINE → urllib 连不上（0.2s 内 cffi 实测通），
    #    必须走 cffi 通道。限免活动 12-31 截止，届时条目自然失效，无需移除。
    "ROUTER_CFFI_HOSTS",
    "developer.amd.com.cn,amd.com.cn,apihub.agnes-ai.cn,api.qnaigc.com").split(",") if h.strip())

# 🔴 2026-10-08 14:55 non-stream 专用 cffi hosts
#    场景：sensenova non-stream cffi 直连 1s 返回 200 ✅（不受 libcurl 30s 限制，因为非流式立即返回）
#    但 stream cffi 30s 硬顶 ❌（LOW_SPEED_TIME 触发）
#    → non-stream 走 cffi（快+稳），stream 走 urllib（无 30s 硬顶）
#    与 CFFI_HOSTS 分开维护，避免"stream 30s 硬顶"污染 non-stream 决策。
CFFI_NONSTREAM_HOSTS = tuple(h.strip().lower() for h in os.environ.get(
    "ROUTER_CFFI_NONSTREAM_HOSTS",
    "token.sensenova.cn").split(",") if h.strip())


def _cffi_impersonate():
    if _cffi_state["imp"]:
        return _cffi_state["imp"]
    return CFFI_IMPERSONATE_CANDIDATES[min(_cffi_state["idx"], len(CFFI_IMPERSONATE_CANDIDATES) - 1)]


def _host_needs_cffi(url):
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return any(host == h or host.endswith("." + h) for h in CFFI_HOSTS)


class _CffiStream:
    """把 curl_cffi 的流式响应适配成 file-like（read/read1），供上层泵流复用同一套代码

    🔴 2026-10-08 09:05 修复：curl_cffi 的 timeout 参数只作用于建连和初始 header，
       流式 body 的 iter_content.__next__() 会永久阻塞（网络端不吐字时），
       导致 dispatch 挂死、WorkBuddy 客户端断开但中继还在等 -> 报 10000。
       对策：_fill() 里用独立 daemon 线程包装 next()，超时即视为无数据收尾。

    🔴 2026-10-17 16:20 重构（peek+pump 两阶段复用同一流的并发安全）：
       DeepSeek-V4-Flash@AMD「200 + reasoning 帧后静默」实证旧结构三大隐患：
        ① peek 读超时后 reader 线程残留挂在 next() 上（仍持 generator），
            pump 再读 → 两线程同时 next() 同一 generator →
            "generator already executing" → 好流被误判 EOF/empty，
            客户端收到 200 + 空回复（用户侧「该模型返回了空内容，已自动跳过」，
            今日 9/9 复现，16:04/16:08 日志实锤）
        ② 超时即置 _eof=True：语义过激——只是这次读没等到数据，不代表流结束
            （慢思考模型后续还有 content）
        ③ 无超时穿透：调用方（peek 5s 确认窗 / pump idle 30s）无法控制单次读
           的等待上限，只能吃 _fill_timeout
       新结构三件套：
         · _fill_lock ：全局串行化 _fill，同一时刻只有一个 reader 碰 generator
         · _pending   ：上一个超时未归队的 reader 线程，下次 _fill 先 join 等它
                        （它归队时结果已写进实例级 _slot，数据不丢）
         · timeout 穿透：read/read1(n, timeout) → _fill(timeout)
    """

    def __init__(self, resp, chunk=2048, fill_timeout=None):
        self._r = resp
        # 🔴 2026-10-17 16:55 双通道适配：
        #   · curl_cffi 响应：iter_content(chunk) 的 __next__
        #   · urllib HTTPResponse：read1(65536)，b'' = EOF（reader 里转 StopIteration）
        #   urllib 流式路径也包本类——peek/pump 两阶段复用时靠 pending 等队 +
        #   slot 实例化保数据不丢（裸 resp 用 _read_with_deadline 线程包会残留
        #   线程偷帧，slowstart 回归实证 pump content=0；3.14 socket 超时更会
        #   直接报废连接 cannot read from timed out object）
        if hasattr(resp, "iter_content"):
            self._next = resp.iter_content(chunk_size=chunk).__next__
        else:
            self._next = lambda: resp.read1(65536)
        self._buf = b""
        self._eof = False
        self._pending = None      # 超时未归队的 reader 线程（可能仍持 generator）
        self._slot = None         # 实例级结果容器（reader 线程写，_collect 读）
        self._fill_lock = threading.Lock()
        # 默认取 STREAM_IDLE_TIMEOUT（多任务时是 FAST）；避免用 _active_tasks 造成循环依赖
        # 🔴 2026-10-08 09:23 修复：之前填了 fill_timeout 但没赋给 self，_fill() 里 AttributeError
        if fill_timeout is None:
            fill_timeout = max(10, STREAM_IDLE_TIMEOUT_FAST)
        self._fill_timeout = fill_timeout

    def _collect(self):
        """把 reader 线程的结果搬进 buf / eof（必须由持 _fill_lock 的线程调用）

        返回 True=有数据或流已终止（while 可继续/退出）；False=读超时无数据
        （连接未死，调用方按 timeout 语义处理，_fill 立即收工）
        🔴 2026-10-19 20:50 异常分类（A 类假 truncated 根治）：
           curl_cffi「The read operation timed out」= 单次读没等到数据，
           **不是流结束**（慢思考续命窗口，连接未死）。旧代码一律置 _eof=True
           → pump 走「自然 EOF 无 [DONE]」→ 假 truncated + 用户可见
           「回复被中断」告警（20:25:55/20:28:06 sensenova ×2 实证）。
           仅 curl(28) LOW_SPEED 硬砍 / 连接级错误才置 eof（连接确定已死）。
        """
        slot, self._slot = self._slot, None
        if slot is None:
            return True
        err = slot.get("err")
        if isinstance(err, StopIteration):
            self._eof = True
        elif err is not None:
            _emsg = str(err).lower()
            if "timed out" in _emsg or "timeout" in _emsg:
                log("⏳ _CffiStream 读超时不当 EOF（连接未死，续等）: %s"
                    % str(err)[:120])
                return False
            # 🔴 2026-10-08 09:20 之前异常被静默吞掉，看不到真实原因
            log("⚠️ _CffiStream.iter_content 异常: %s" % str(err)[:200])
            self._eof = True
        else:
            self._buf = slot.get("chunk") or b""
        return True

    def _fill(self, timeout=None):
        tmo = self._fill_timeout if timeout is None else max(1, int(timeout))
        # 串行化：拿不到锁说明上个 reader 还在等它的 next()（正持 generator），
        # 本次读直接放弃（无数据），绝不起第二个 next() 去撞 generator
        if not self._fill_lock.acquire(timeout=tmo):
            log("⏳ _CffiStream fill 锁 %ds 未得（上游 reader 仍在跑）-> 本次读无数据" % tmo)
            return
        try:
            while not self._buf and not self._eof:
                if self._pending is not None:
                    # 上一个 reader 超时未归 → 先等它：它归队时 _slot 已有结果
                    # （数据不丢）；它还活着就说明还不能碰 generator
                    self._pending.join(tmo)
                    if self._pending.is_alive():
                        return          # 仍无数据（不置 eof：流未必结束）
                    self._pending = None
                    if not self._collect():
                        return          # 读超时：无数据但流未死（timeout 语义）
                    continue
                slot = {"chunk": None, "err": None, "done": False}
                self._slot = slot

                def _reader(_slot=slot):
                    try:
                        c = self._next()
                        if not c:
                            # b'' = EOF（urllib read1 语义；curl_cffi 少见）
                            _slot["err"] = StopIteration()
                        else:
                            _slot["chunk"] = c
                    except StopIteration:
                        _slot["err"] = StopIteration()
                    except Exception as e:
                        _slot["err"] = e
                    finally:
                        _slot["done"] = True

                th = threading.Thread(target=_reader, daemon=True)
                self._pending = th
                th.start()
                th.join(tmo)
                if th.is_alive():
                    return              # 无数据；_pending 留下次等队（不置 eof）
                self._pending = None
                if not self._collect():
                    return              # 读超时：无数据但流未死（timeout 语义）
        finally:
            self._fill_lock.release()

    def read1(self, n=-1, timeout=None):
        self._fill(timeout=timeout)
        if not self._buf:
            return b""
        if n is None or n < 0:
            b, self._buf = self._buf, b""
            return b
        b, self._buf = self._buf[:n], self._buf[n:]
        return b

    def read(self, n=-1, timeout=None):
        if n is None or n < 0:
            parts = []
            while True:
                c = self.read1(65536, timeout=timeout)
                if not c:
                    break
                parts.append(c)
            return b"".join(parts)
        parts, need = [], n
        while need > 0:
            c = self.read1(need, timeout=timeout)
            if not c:
                break
            parts.append(c)
            need -= len(c)
        return b"".join(parts)

    def close(self):
        try:
            self._r.close()
        except Exception:
            pass


def _do_request_cffi(model, payload, stream=False, timeout=None):
    """curl_cffi 通道：伪装浏览器指纹（过 WAF）"""
    tmo = timeout or REQ_TIMEOUT
    try:
        # 用 Session（含 low_speed 放宽）；不可用时退回模块级 requests.post
        _post = _CFFI_SESSION.post if _CFFI_SESSION_OK else _cffi_requests.post
        r = _post(
            model["url"], json=payload,
            headers={"Authorization": "Bearer " + model["apiKey"],
                     "Content-Type": "application/json"},
            impersonate=_cffi_impersonate(), timeout=tmo, verify=False,
            stream=bool(stream),
            proxies=CFFI_NO_PROXY)   # 🔴 必须显式禁用代理，否则 libcurl 读环境变量被劫持
        if stream:
            return r.status_code, _CffiStream(r), None
        return r.status_code, r.text, None
    except Exception as e:
        msg = str(e)
        name = type(e).__name__
        # 指纹目标在当前 curl_cffi 版本里不存在 -> 换下一个候选
        if "Impersonate" in name or "impersonat" in msg.lower():
            if _cffi_state["idx"] < len(CFFI_IMPERSONATE_CANDIDATES) - 1:
                _cffi_state["idx"] += 1
                _cffi_state["imp"] = None
                log("⚠️ curl_cffi 指纹不支持(%s)，自动切换 -> %s" % (name, _cffi_impersonate()))
        return 0, "%s: %s" % (name, msg[:180]), "net"


def do_request(model, payload, stream=False, timeout=None, precheck=True, force_cffi=False):
    """返回 (status, body_text 或 流式response, err_kind) —— 走无代理直连通道"""
    tmo = timeout or REQ_TIMEOUT
    # TCP 快探：网络层不通直接判 net（~4s），避免每个死模型白烧 30s 超时
    if precheck and not quick_tcp_alive(model["url"], timeout=min(4, max(2, tmo))):
        return 0, "tcp-unreachable: 连接层不通(快速探测)", "net"
    # 传输层选择：已知 WAF 域名 / 被要求强制 -> curl_cffi 浏览器指纹；否则 urllib
    # 🔴 2026-10-08 11:49 历史注释（2026-10-18 21:30 勘误）：当时想"流式强制走
    #   urllib"避开 libcurl LOW_SPEED 检查，但实现缩进错误从未生效；且 Agnes/AMD
    #   urllib SSL 过不去，真回落反而更糟。现行策略 = WAF 域名 stream 照常走 cffi，
    #   30s 硬顶由 peek 的 _cffi_hard_cap 静默窗管理（见下方勘误块）。
        # 🔴 2026-10-18 21:30 勘误：此处原有一段"stream 强制回落 urllib"的代码，
        #   但缩错在 `if precheck` 块内 `return` 之后 = 死代码，从未执行过。
        #   实际运行形态（2026-10-09 至今）：AMD/Agnes 等 WAF 域名的 stream 一直
        #   走下方 cffi 分支——这些域名 urllib 连 SSL 握手都过不去，必须浏览器指纹，
        #   "强制回落 urllib"一旦真生效会让每个 Agnes 请求白等 ~13s 才自愈。
        #   cffi stream 的 libcurl LOW_SPEED 30s 硬顶由 peek 侧管理：BIG 静默窗
        #   25/28s + cffi 通道 role 帧静默满判 empty 就地换人（_handle_post 里的
        #   _cffi_hard_cap，2026-10-18 agnes-3.0-flash 六连死实证），不靠回退。
        #   2026-10-09 "cffi stream 挂死"事故也已由 _CffiStream 双通道 daemon
        #   reader + timeout 穿透根治（10-17 16:20/16:55 重构），无需回避 cffi。
    if HAS_CFFI and (force_cffi or _host_needs_cffi(model["url"])):
        return _do_request_cffi(model, payload, stream, tmo)
    # 🔴 2026-10-08 14:55 non-stream 专用 cffi 白名单：
    #    sensenova non-stream cffi 直连 1s 返回 200，不受 libcurl 30s LOW_SPEED 限制
    #    （因为非流式一次性返回，不像流式有空档触发 low_speed 检查）
    _nstream_host = (urlparse(model["url"]).hostname or "").lower()
    if not stream and _nstream_host in CFFI_NONSTREAM_HOSTS:
        return _do_request_cffi(model, payload, stream, tmo)
    return _do_request_urllib(model, payload, stream, tmo)


def _do_request_urllib(model, payload, stream=False, timeout=None):
    """urllib 通道：原生直连（无代理），绝大多数厂商可直通"""
    tmo = timeout or REQ_TIMEOUT
    req = urllib.request.Request(
        model["url"],
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + model["apiKey"]},
        method="POST")
    try:
        resp = NO_PROXY_OPENER.open(req, timeout=tmo)   # ← 关键：绕过代理直连
        if stream:
            # 🔴 2026-10-17 16:55 包 _CffiStream：pending 等队 + slot 实例化，
            #   peek/pump 两阶段复用不丢帧（裸 resp 线程包读会残留偷帧，
            #   slowstart 回归实证 content=0 空回复）
            return resp.status, _CffiStream(resp), None
        return resp.status, resp.read().decode("utf-8", "replace"), None
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        return e.code, body, None
    except Exception as e:
        return 0, str(e)[:200], "net"


_THINK_TAG_RE = re.compile(r"<think>[\s\S]*?</think>|</?think>", re.I)


def _sse_content_delta(text):
    """统计一段 SSE 文本的：delta.content 字符增量 / tool_calls / reasoning 字符 / error 帧。

    🔴 2026-10-17 10:00 流式空响应检测的解析器：poolside/laguna-xs-2.1 实测
       发送合法 SSE 帧（role 帧 + [DONE]）但 delta 无 content——peek 的
       "有 data: 行"检测抓不到（帧合法但内容为空），前端收到零字符 → task failed。
    只统计完整行；调用方负责行缓冲（半行留到下轮）。

    🔴 2026-10-17 10:20 扩展（三/四返回值，服务"等内容 peek"无缝切换）：
       · reasoning_chars：推理模型思考期只发 reasoning_content 帧——"流活着"的
         信号。peek 见到 reasoning 即放行交付（不能因首帧无 content 误杀慢思考模型，
         铁律16：推理思考停顿 30-40s 是常态），交给泵流循环的宽松超时接管。
       · has_error：2026-10-17 10:10 直连实测 poolside/laguna-xs-2.1 返回
         `data: {"error":{"message":"ResourceExhausted: Worker local total request
         limit reached (68/32)"}}`——HTTP 200 + SSE 错误帧。既非 content 也非
         reasoning，旧检测全放行 → 客户端收到空回复。peek 见到 error 帧即判
         server 故障换人（客户端零感知）；泵流期见到则记入 finally 的熔断。
    返回 (content_chars, has_tool_calls, reasoning_chars, has_error)。
    坏 JSON / 非 data: 行 / [DONE] 全忽略。
    """
    chars = 0
    tools = False
    reasoning = 0
    has_error = False
    for line in text.split("\n"):
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("error"):
            has_error = True
            continue
        for ch in (obj.get("choices") or []):
            if not isinstance(ch, dict):
                continue
            delta = ch.get("delta") or ch.get("message") or {}
            if not isinstance(delta, dict):
                continue
            c = delta.get("content")
            if c:
                chars += len(c)
            rc = delta.get("reasoning_content") or delta.get("reasoning")
            if rc and isinstance(rc, str):
                reasoning += len(rc)
            if delta.get("tool_calls"):
                tools = True
    return chars, tools, reasoning, has_error


def _sse_collect_text(text, field="content"):
    """🔴 2026-10-21 续流用：提取 data: 帧里 delta.<field> 的实际文本。

    与 _sse_content_delta（只计数）平行；只认完整 data: 行的字符串，
    坏 JSON / error 帧 / [DONE] / tool_calls 全忽略。
    field="content" 取正文；field="reasoning" 取 reasoning_content/reasoning
    （2026-10-22：推理模型在 thinking 阶段被砍时 content 恒为 0，只交付了
    reasoning——必须也能累计，否则续流永远判定"内容过少"直接跳过）。
    """
    out = []
    for line in text.split("\n"):
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except Exception:
            continue
        if not isinstance(obj, dict) or obj.get("error"):
            continue
        for ch in (obj.get("choices") or []):
            if not isinstance(ch, dict):
                continue
            delta = ch.get("delta") or ch.get("message") or {}
            if isinstance(delta, dict):
                if field == "reasoning":
                    c = delta.get("reasoning_content") or delta.get("reasoning")
                else:
                    c = delta.get("content")
                if isinstance(c, str) and c:
                    out.append(c)
    return "".join(out)


def fix_empty_content(body_text, mid):
    """抢救「200 但正文为空」——推理模型的经典坑。

    推理模型（sensenova / R1 / glm-4.7 等）会先把 token 烧在 thinking 上；
    预算一紧，content 就是空串，而 HTTP 仍是 200。
    客户端读到空正文 == "No response received from model"(10000)。

    返回：
      False -> 正文正常，无需处理
      str   -> 已用 reasoning 兜底搬运，返回改写后的 body
      None  -> 正文与 reasoning 皆空，交由调用方判 'empty' 故障并换人
    """
    try:
        obj = json.loads(body_text)
        ch = (obj.get("choices") or [{}])[0]
        msg = ch.get("message") or {}
    except Exception:
        return False
    if (msg.get("content") or "").strip():
        return False
    # 🔴 2026-10-05：模型直接返回 tool_calls（无 content 无 reasoning）是合法成功，不要搬运
    if msg.get("tool_calls"):
        return False
    reasoning = (msg.get("reasoning") or msg.get("reasoning_content") or "").strip()
    reasoning = _THINK_TAG_RE.sub("", reasoning).strip()
    if not reasoning:
        return None
    # 🔴 2026-10-11 10:32 关键修复：推理模型"假完成"陷阱
    #   症状：sensenova 想 chain-of-thought，max_tokens 小就把"我要查看文件、运行校验"
    #         这种**计划的碎片**塞进 reasoning。旧逻辑无脑搬到 content -> 前端看到有内容
    #         -> 认为完成 -> agent 没真做 -> 用户报"假完成"。
    #   规则：reasoning 长度 < REASONING_MOVE_MIN_CHARS 时视为"内部思考未展开"，
    #         不搬运，返回 None 让调用方判 empty 换下一个模型。
    if len(reasoning) < REASONING_MOVE_MIN_CHARS:
        return None
    msg["content"] = reasoning
    return json.dumps(obj, ensure_ascii=False)


def dispatch(payload, excluded=None, deadline_override=None, task_type="",
             capability=""):
    """核心调度：按梯队依次尝试，失败即熔断+换下一个；messages 原样透传 => 上下文零丢失。

    2026-10-04 加固：
      · 总预算 deadline：整轮扫描最多 ROUTER_BUDGET 秒，到点立刻软着陆（防拖死客户端）
      · 单请求动态超时：min(REQ_TIMEOUT, 剩余预算)
      · 断网秒判：连续 net 失败 + 网关探针不通 => 立即短路，不再空转到天明

    🔴 2026-10-08 09:05 新增：
      · excluded: 排除已尝试过且流首块静默的模型（供 _handle_post 重试时使用）
      · deadline_override: 让重试 dispatch 沿用原 deadline（不重置 60s 预算）
    """
    t_start = time.time()
    deadline = deadline_override if deadline_override else (t_start + ROUTER_BUDGET)
    messages = payload.get("messages") or []
    stream = bool(payload.get("stream"))

    # 🔴 2026-10-10 12:20 入口校验：payload 明显非法时立刻回 400，禁止透传到上游
    #   背景：WorkBuddy 偶发发送 messages=[] 的 health probe / 断连残余，
    #         若不拦会 40 个模型各返一次 400 badreq -> 路由器把整池 mark_fail
    #         -> 后续 200s 内所有请求 FAILOVER-QUEUED -> 用户看到"假完成"
    #   触发条件（任一命中）：
    #     ① messages 是空列表或缺失
    #     ② 最后一条 user message 的 content 完全为空（含纯空白）
    #   处理：**假 200 OK**（不 mark_fail、不切模型、不进软着陆）
    #   ⚠️ 2026-10-10 22:22 事故：曾经返 400，WorkBuddy 前端把 400 包装成
    #       429 "Quota exceeded: Service temporarily overloaded" 直接显示给萧康——
    #       实际上我们完全健康，但被前端误报。故改为返回假 OK，让前端正常显示。
    if not messages:
        if _PROBE_HIT_RECENT[0] == 0 or time.time() - _PROBE_HIT_RECENT[1] > 60:
            _PROBE_HIT_RECENT[0] = 0
            _PROBE_HIT_RECENT[1] = time.time()
            _stats["empty_probe_ok"] += 1
        _PROBE_HIT_RECENT[0] += 1
        _PROBE_HIT_RECENT[1] = time.time()
        if _PROBE_HIT_RECENT[0] == 1 or _PROBE_HIT_RECENT[0] % 20 == 0:
            log("[静默] 空 messages health probe (本次窗口命中 %d 次)，返 200 假 OK"
                % _PROBE_HIT_RECENT[0])
        if stream:
            # 空 SSE 帧 + [DONE]
            fake = ('data: {"id":"probe","object":"chat.completion.chunk",'
                    '"model":"%s","choices":[{"index":0,"delta":{"content":""},'
                    '"finish_reason":null}]}\n\ndata: [DONE]\n\n'
                    ) % (payload.get("model") or "unknown")
            return 200, fake, None
        fake_json = json.dumps({
            "id": "probe-empty",
            "object": "chat.completion",
            "model": payload.get("model") or "unknown",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": ""},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }, ensure_ascii=False)
        return 200, fake_json, None

    # 最后一条消息的 content 空/纯空白也算坏 payload——同样返 200 假 OK
    _last = messages[-1] if messages else {}
    _c = _last.get("content")
    if _c is None:
        _c_last_valid = False
    elif isinstance(_c, str):
        _c_last_valid = bool(_c.strip())
    elif isinstance(_c, list):
        # OpenAI content-part 格式：至少要有一块非空 text / image_url
        _c_last_valid = any(
            (isinstance(p, dict) and (
                (p.get("type") == "text" and str(p.get("text", "")).strip())
                or p.get("type") in ("image_url", "video_url", "input_image")
            ))
            for p in _c
        )
    else:
        _c_last_valid = bool(str(_c).strip())
    if not _c_last_valid:
        log("[静默] 最后一条消息 content 空（messages[-1].role=%s），返 200 假 OK"
            % _last.get("role"))
        if stream:
            fake = ('data: {"id":"probe-empty-content","object":"chat.completion.chunk",'
                    '"model":"%s","choices":[{"index":0,"delta":{"content":""},'
                    '"finish_reason":null}]}\n\ndata: [DONE]\n\n'
                    ) % (payload.get("model") or "unknown")
            return 200, fake, None
        fake_json = json.dumps({
            "id": "probe-empty-content",
            "object": "chat.completion",
            "model": payload.get("model") or "unknown",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": ""},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }, ensure_ascii=False)
        return 200, fake_json, None

    need_tokens = estimate_tokens(messages)
    need_tools = bool(payload.get("tools") or payload.get("functions"))

    # 🔴 2026-10-05 20:20 智能模态路由：分析请求是否含多模态内容
    #   · 命中 image_url / video / 视觉关键词 → 严格只挑 supportsImages=True 的模型
    #   · 纯文本请求 → 保留既有梯队顺序（不做模态过滤）
    modality_info = analyze_payload(payload)
    needs_multimodal = modality_info["has_multimodal"]

    # 🔴 2026-10-05 15:16 智能路由：检测"复杂任务"特征，命中则跳过弱模型
    #   规则（任一命中即跳过）：
    #     ① 带 tools/functions
    #     ② messages 长度 > 5（多轮）
    #     ③ system prompt 出现"你是/扮演/persona/You are/as an/作为"
    #     ④ 总字符 > 2000（长对话）
    skip_weak = False
    sys_txt = ""
    total_len = 0
    # 🔴 P0-3（2026-10-19）任务类型路由锁：content_create / qc 无条件禁弱模型
    if task_type in CONTENT_TASK_TYPES:
        skip_weak = True
        log("🧠 任务类型 %s → 禁路由弱模型（P0-3 路由锁）" % task_type)
    if need_tools:
        skip_weak = True
    elif len(messages) > MULTI_TURN_THRESHOLD:
        skip_weak = True
    else:
        # 检查 system prompt 与总长度
        for msg in messages:
            c = msg.get("content") or ""
            if isinstance(c, list):  # OpenAI content-part 格式
                c = " ".join(str(p.get("text", "")) for p in c if isinstance(p, dict))
            total_len += len(str(c))
            if msg.get("role") == "system":
                sys_txt += str(c) + " "
        if any(kw in sys_txt for kw in ROLEPLAY_KEYWORDS):
            skip_weak = True
        elif total_len > LONG_DIALOG_THRESHOLD:
            skip_weak = True
    tried = set(excluded) if excluded else set()
    shrink_left = MAX_CONTEXT_SHRINK
    cur_payload = dict(payload)
    # 🔴 2026-11-14 前置上下文瘦身（永不停顿补强）：
    #   旧版 shrink_messages 只在「上游返回 context 错误后」调用，可是当
    #   need_tokens 超过全池最大窗口时，candidates() 的 maxInputTokens 过滤会
    #   在选人之前把候选池静默砍成 0，根本走不到重试那一步 —— 表现为
    #   「0 个候选全部失败 / no candidate」，0.3s 软着陆、一枪未发。
    #   现在：进 dispatch 前先按全池最大窗口裁剪并重算 need_tokens。
    _max_ctx = 0
    try:
        _max_ctx = max((mm.get("maxInputTokens") or 0)
                       for mm in load_models().values())
    except Exception:
        pass
    _pre_shrunk = 0
    if _max_ctx and need_tokens > _max_ctx * 0.9:
        _orig_need = need_tokens
        while (need_tokens > _max_ctx * 0.9 and shrink_left > 0
               and _pre_shrunk < MAX_CONTEXT_SHRINK):
            _sm = shrink_messages(cur_payload.get("messages") or [], keep_tail=6)
            if not _sm:
                break
            cur_payload["messages"] = _sm
            need_tokens = estimate_tokens(_sm)
            shrink_left -= 1
            _pre_shrunk += 1
        log("📦 上下文瘦身(前置): need_tokens %d -> %d (上限 %d, 裁剪 %d 次)"
            % (_orig_need, need_tokens, int(_max_ctx * 0.9), _pre_shrunk))
    sw_this = 0          # 本次请求的切换计数（不再误用全局 _stats）
    net_streak = 0       # 连续连接失败计数
    # 🔴 2026-10-15 19:00 永不停顿：新鲜候选耗尽后的旁路状态
    _fb_mode = False       # 是否已进入瞬时故障旁路
    _fb_relaxed_mm = False  # 视觉请求是否已退化到文本模型兜底
    _pool_relax_logged = False   # 🔴 2026-11-14 候选池空兜底只记一次日志
    round_idx = 1        # 🔴 2026-10-10 10:50 多轮支持：全部候选跳过后回到第一个再跑一轮，防死循环硬顶 DISPATCH_MAX_ROUNDS
    _trunc_retries_this_picked = 0  # 🔴 2026-10-10 12:45 截断重试计数：picked 切换时清零
    _last_picked_for_trunc = None
    if needs_multimodal:
        # 🔴 2026-10-10 20:00 关键护栏：多模态过滤前预检候选池规模
        #   背景：候选池里只有 1 个多模态模型时（nemotron 独占），一旦它挂死
        #         请求就完全没退路，16 worker 全在这里 -> 35/16 溢出
        #   规则：过滤后剩余 <3 个可用模型 -> 退化到全候选池（纯文本兜底）
        #         宁可让非视觉模型收 400，也比死在单点上强
        _mm_cand_count = 0
        try:
            for _m in candidates(need_tokens, need_tools, skip_weak=skip_weak,
                                 needs_multimodal=True):
                _mm_cand_count += 1
        except Exception:
            _mm_cand_count = 0
        if _mm_cand_count < 3:
            log("🖼 多模态候选仅 %d 个（<3），退化到全候选池避免单点死锁 (reason=%s)"
                % (_mm_cand_count, modality_info["reason"]))
            needs_multimodal = False
        else:
            log("🖼 多模态请求命中 -> 严格过滤非视觉模型 (候选 %d 个, reason=%s hint=%s)"
                % (_mm_cand_count, modality_info["reason"], modality_info.get("hint", "")))
    if skip_weak:
        log("🧠 复杂任务特征命中 -> 跳过弱模型 (multi_turn=%d tools=%d syslen=%d total=%d)"
            % (len(messages), need_tools, len(sys_txt), total_len))

    # 🔴 2026-12-18 A 方案：能力轴归一化 + 软偏好日志（只改排序、不改候选池）
    #   标签来源：x-task-type 第二段 / 独立 x-capability 头（handler 已解析）
    capability = (capability or "").strip().lower()
    if "," in capability:
        capability = capability.split(",")[0].strip()
    if capability and capability not in CAPABILITY_AXES:
        log("🎯 未知能力标签 %r -> 忽略（可选：%s）" % (capability, "/".join(CAPABILITY_AXES)))
        capability = ""
    if capability and capability not in CAPABILITY_NOOP:
        _cap_now = time.time()
        _cap_axis = _capability_axis_sets().get(capability, set())
        _cap_grades = _load_capability_grades()
        _cap_hits = [m for g in ("S", "A") for m in _cap_grades.get(g, ()) if m in _cap_axis]
        # 同能力标签 5 分钟内只打一条（避免每个请求刷屏；/health 面板始终可见）
        if _cap_now - (_CAP_LOG_TS.get(capability) or 0) > 300:
            _CAP_LOG_TS[capability] = _cap_now
            log("🎯 能力软偏好=%s -> 池内可加成 %d 个（S+%.2f/A+%.2f，仅排序不加过滤）%s"
                % (capability, len(_cap_hits), CAPABILITY_BONUS["S"], CAPABILITY_BONUS["A"],
                   (" 候选前列=" + "/".join(_cap_hits[:4])) if _cap_hits else
                   "（该能力轴无 S/A 级模型，回退常规健康权重排序）"))

    # 路由决策快照：/health 面板展示用（最近一次）
    global _last_routing
    _last_routing = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "has_multimodal": needs_multimodal,
        "reason": modality_info["reason"],
        "hint": modality_info.get("hint", ""),
        "media_count": modality_info["media_count"],
        "skip_weak": skip_weak,
        "need_tools": need_tools,
        "capability": capability,
    }

    last_err = "no candidate"
    # 🔴 2026-11-13 记录本轮各候选失败类别，供软着陆精准提示（不参与调度判定）
    _fail_kinds = []
    # 🔴 2026-10-09 15:00 假完成防线：记录最近一次"非空可用"的 body/model，软着陆前抢救。
    _last_body = ""
    _last_model = ""
    # 🔴 2026-10-08 08:38 复杂任务收紧单请求超时：multi_turn 多 / tools / 长系统提示
    #   时上游 prefill 慢，长超时会让 sensenova 之类模型把 60s 预算全烧光且无响应。
    #   简单请求走默认 REQ_TIMEOUT，不受影响。
    # 🔴 2026-10-15 19:00 提为每轮基础值 _base_req_timeout：旧代码 req_timeout_this 在循环内
    #   被推理模型/旁路下限抬高后跨轮粘住，导致后续普通 pick 也吃 30s+ 超时白烧预算。
    _base_req_timeout = REQ_TIMEOUT
    if skip_weak and (len(messages) > MULTI_TURN_THRESHOLD or need_tools or total_len > LONG_DIALOG_THRESHOLD):
        _base_req_timeout = min(REQ_TIMEOUT, REQ_TIMEOUT_COMPLEX)
    req_timeout_this = _base_req_timeout
    # 🔴 2026-10-10 10:50 简单请求给推理模型（sensenova 等）单独更宽的 40s 超时
    #   sensenova 是推理模型，长 prefill 常 20-30s 才吐首字，30s 硬顶会误判超时
    #   简单请求场景：sensenova 1-9s 返回；即使 40s 也不超 ROUTER_BUDGET=70s
    #   复杂任务（多轮/tools/长系统提示）仍走 10s，避免长思考拖光预算
    _is_complex = bool(skip_weak and (len(messages) > MULTI_TURN_THRESHOLD
                                      or need_tools or total_len > LONG_DIALOG_THRESHOLD))
    # 🔴 2026-12-25 12:35 根治 UnboundLocalError('forced')（今日 09:24/10:02/10:39/11:04
    #   四次异常中断的直接元凶）：forced 原本只在候选循环体内赋值（原 4467 行），
    #   当本轮候选池为空/全部冷却 → while 直接 break 没进循环体 → forced 未绑定 →
    #   走到全灭等待激活的重发路径（原 4981 行 force_cffi=forced）→ 抛异常 →
    #   请求线程崩溃、客户端连接被直接掐断 → WorkBuddy 显示「已中断」。
    #   治法：循环前给默认值 + 重发路径按被选模型自行判定是否走 cffi。
    forced = False
    while True:
        remain = deadline - time.time()
        # 🔴 2026-10-15 19:00 每轮重置超时为基础值（推理模型/旁路下限只作用于当轮 pick）
        req_timeout_this = _base_req_timeout
        if remain <= 3:
            if last_err == "no candidate":
                last_err = "budget-exhausted(预算 %.0fs 用尽)" % ROUTER_BUDGET
            log("⏱ 总预算用尽(%.0fs)，提前软着陆" % ROUTER_BUDGET)
            break
        # 🔴 2026-10-09 10:55 外层 deadline 硬顶：预算 <10s 时不再启动新请求
        if remain < 10:
            log("⏱ 预算不足 10s（%.1fs），提前软着陆避免 do_request 硬顶外溢" % remain)
            last_err = "budget-too-low(剩余 %.1fs)" % remain
            break
        picked = None
        _picked_is_fallback = False   # 🔴 2026-10-15 19:00 本 pick 是否来自瞬时故障旁路
        # 🔴 2026-10-10 11:25 先缓存候选列表（原代码 while True 里每轮都重新生成，
        #   导致 picked=None 时无法判断"是候选池空"还是"tried 全占"）
        _cand_list = list(candidates(need_tokens, need_tools, skip_weak=skip_weak,
                                     needs_multimodal=needs_multimodal,
                                     capability=capability))
        # 🔴 2026-11-14 候选池空兜底（永不停顿最后一道防线）：
        #   任何原因（上下文估算虚高、能力过滤叠加、清单抖动）让候选池为 0，
        #   都不得以「没车」为由直接软着陆。放宽窗口过滤重取、按容量降序，
        #   并顺手裁一次历史，保证真发出去的 payload 也装得下。
        if not _cand_list:
            _cand_list = list(candidates(0, need_tools, skip_weak=skip_weak,
                                         needs_multimodal=needs_multimodal))
            if _cand_list:
                _cand_list.sort(key=lambda mm: -(mm.get("maxInputTokens") or 0))
                _sm = shrink_messages(cur_payload.get("messages") or [], keep_tail=6)
                if _sm:
                    cur_payload["messages"] = _sm
                    need_tokens = estimate_tokens(_sm)
                if not _pool_relax_logged:
                    _pool_relax_logged = True
                    log("🛟 候选池被窗口/能力过滤清空 -> 放宽重取 %d 个"
                        "（按容量降序，need_tokens=%d）" % (len(_cand_list), need_tokens))
        # 🔴 2026-10-16 14:45 候选池快照：候选池小或含已知"静默黑洞"模型时全量打出
        #   背景：nemotron-3-super 端点静默挂死（发出「试...」无下文，无切换/无熔断日志），
        #   候选池坍缩后每轮都被选中 → 死循环。加诊断日志后一眼看清"哪些在池、哪些被跳过、谁被选中"。
        _pool_ids = [m["id"] for m in _cand_list]
        _pool_top = [m["id"] for m in _cand_list[:5]]
        # 🔴 2026-10-16 19:30 检测目标从"nemotron-3 关键词"改为"黑名单泄漏"：
        #   BLACKLIST_MODELS 的模型本应被 candidates() 跳过，若仍出现在池里说明
        #   过滤逻辑被改坏——这才是真报警。旧版按 "nemotron-3" in id 误判：未拉黑的
        #   nemotron-3.5 系（权重 0.0 已沉底、根本不会抢首位）也触发，每请求刷一条
        #   📊 候选池日志（18:31 实测 242 次尝试几乎每次一条）。
        _blacklist_leak = [i for i in _pool_ids if i in BLACKLIST_MODELS]
        if _blacklist_leak:
            log("🚨 黑名单模型泄漏进候选池: %s（BLACKLIST 过滤未生效？）"
                % ",".join(_blacklist_leak))
        if len(_pool_ids) <= 5 or len(_pool_ids) == 0:
            log("📊 候选池 top=%s 共%d个 已试=%d tried=%s"
                % ("/".join(_pool_top) if _pool_top else "(空)",
                   len(_pool_ids), len(tried),
                   ",".join(list(tried)[:3]) if tried else "-"))
        if not _pool_ids:
            log("🩺 候选池空诊断: need_tokens=%d 全池最大窗口=%d "
                "skip_weak=%s need_tools=%s needs_multimodal=%s 前置裁剪=%d次"
                % (need_tokens, _max_ctx, skip_weak, need_tools,
                   needs_multimodal, _pre_shrunk))
        # 🔴 2026-10-10 15:20 并发槽位过滤：单模型最多 MAX_CONCURRENT_PER_MODEL 个并发，
        #   防止 nemotron 这类"唯一可用"模型把 16 个 worker slot 全占住 → 16/16 池打满。
        #   若所有候选都满载（唯一候选场景），仍允许溢出（避免死锁，让最后的 slot 挤进去）。
        _picked_at_cap = False
        # 🔴 2026-10-10 17:20 厂商级并发上限：单厂商最多 MAX_PER_VENDOR 个并发，
        #   避免同一厂商被同时打爆（多 worker 同时压 sensenova → 503 全线）
        _vendor_models_cache = load_models()
        _host_cache_local = {}
        def _host_of(mid):
            if mid not in _host_cache_local:
                _host_cache_local[mid] = _model_host(mid, _vendor_models_cache)
            return _host_cache_local[mid]

        # 🔴 2026-10-16 10:47 并发感知选模型（判断"多任务并行"并自动换模型的核心）
        #   判断钥匙：_active_tasks（中继此刻在途请求数）+ 各模型/厂商的 rate 冷却记录。
        #   规则：当前并发 ≥2（多任务并行）时，主动避开"因 429 限流正处冷却"的模型
        #   （它们就是被并行打爆 tpm/rpm 配额的那批，撞它们必再 429 → 响应超时 → 前端
        #   "请求过于频繁"）。直接切到健康快模型。并发==1（单任务）不启用——此时 rate
        #   冷却大概率是瞬时抖动，保留重试机会更符合"永不停顿"。兜底：若忙时健康模型
        #   全满/耗尽，会退到溢出逻辑（_overload_pick）仍能用，不会因本过滤导致无候选。
        _busy = _active_tasks >= 2
        if _busy:
            _now = time.time()
            _rate_skip = []
            for m in _cand_list:
                _mid = m["id"]
                if _mid in tried:
                    continue
                _h = _health.get(_mid) or {}
                if _h.get("kind") == "rate" and (_h.get("until") or 0) > _now:
                    _rate_skip.append(_mid)
            if _rate_skip:
                log("⚡ 并发感知: 在途任务=%d(≥2 多任务并行) -> 避开 %d 个 429 限流冷却模型 %s，直切健康模型"
                    % (_active_tasks, len(_rate_skip), "/".join(_rate_skip[:5])))
            # 把 rate 冷却模型从本轮 pick 优先级末尾挪开（不删，仍保留给溢出兜底）
            _cand_list.sort(key=lambda mm: 1 if ((_health.get(mm.get("id")) or {}).get("kind") == "rate"
                                                  and ((_health.get(mm.get("id")) or {}).get("until") or 0) > time.time())
                            else 0)
        else:
            _rate_skip = None

        for m in _cand_list:
            if m["id"] in tried:
                continue
            if _active_count(m["id"]) >= MAX_CONCURRENT_PER_MODEL:
                continue
            _h = _host_of(m["id"])
            if _h and _vendor_active_count(_h) >= MAX_PER_VENDOR:
                continue
            if picked is not None and picked["id"] == _last_picked_for_trunc:
                pass  # 同一 picked 复用，保留计数
            else:
                _trunc_retries_this_picked = 0
                _last_picked_for_trunc = m["id"]
            picked = m
            break
        if picked is None:
            # 所有候选都被 tried / 模型满载 / 厂商满载，退而求其次选"厂商 active 最少"
            _overload_pick = None
            _overload_cnt = 10**9
            _overload_vendor = ""
            for m in _cand_list:
                if m["id"] in tried:
                    continue
                _h = _host_of(m["id"])
                _c = max(_active_count(m["id"]), _vendor_active_count(_h) if _h else 0)
                if _c < _overload_cnt:
                    _overload_cnt = _c
                    _overload_pick = m
                    _overload_vendor = _h
            if _overload_pick is not None:
                if _overload_pick["id"] != _last_picked_for_trunc:
                    _trunc_retries_this_picked = 0
                    _last_picked_for_trunc = _overload_pick["id"]
                picked = _overload_pick
                _picked_at_cap = True
                log("⚠️ 所有候选满载(模型/厂商)，溢出到 %s (active=%d vendor=%s)"
                    % (_overload_pick["id"], _overload_cnt, _overload_vendor))
        if picked is None:
            # 🔴 2026-10-15 19:00 永不停顿兜底（萧康目标：除非所有模型都连不上，否则不许停）
            #   新鲜候选耗尽 ≠ 所有模型不可用——大量模型只是"瞬时故障冷却中"
            #   （net/server/rate），冷却到期前大概率已恢复。旁路重试它们；
            #   视觉请求再退化文本模型；只有全部穷尽才软着陆。
            if not _fb_mode:
                _fb_mode = True
                log("🔁 新鲜候选耗尽 -> 进入瞬时故障旁路（net/server/rate 冷却模型重试；quota/auth 日限额不重试）")
            _fb_pool_mm = needs_multimodal and not _fb_relaxed_mm
            _fb_list = _fallback_candidates(need_tokens, need_tools,
                                            needs_multimodal=_fb_pool_mm,
                                            skip_weak=skip_weak, tried=tried)
            if not _fb_list and _fb_pool_mm:
                log("🖼 视觉旁路候选穷尽 -> 退化文本模型做最后兜底（永不停顿）")
                _fb_relaxed_mm = True
                # 🔴 2026-11-13 根治「全模型联系不上」误报：
                #   旧实现只把 needs_multimodal=False 传给 _fallback_candidates，
                #   但那个函数只遍历 _health 里「仍在冷却的故障模型」——健康、
                #   从未失败或已过冷却期的纯文本模型根本不在池里，于是"退化"
                #   永远拿到空池 → 直接软着陆。实测当时旁边有 27 个健康文本
                #   强模型待命却无人问津。修法：
                #     ① 关闭视觉过滤，让下一轮 _cand_list 走真实全池；
                #     ② 本轮把 candidates() 的健康文本模型并入兜底池（健康优先）；
                #     ③ 剥掉 image_url，避免纯文本模型收到附件直接 400。
                needs_multimodal = False
                _text_msgs = strip_media_for_text(cur_payload.get("messages") or [])
                if _text_msgs:
                    cur_payload["messages"] = _text_msgs
                    log("🧹 文本兜底已剥离图片/视频分片（避免纯文本模型 400）")
                _healthy_text = [
                    m for m in candidates(need_tokens, need_tools,
                                          skip_weak=skip_weak,
                                          needs_multimodal=False)
                    if m.get("id") not in tried
                ]
                _fb_list_text = _fallback_candidates(
                    need_tokens, need_tools, needs_multimodal=False,
                    skip_weak=skip_weak, tried=tried)
                _seen_ids, _merged = set(), []
                for _m in list(_healthy_text) + list(_fb_list_text):
                    _mid = _m.get("id")
                    if not _mid or _mid in _seen_ids:
                        continue
                    _seen_ids.add(_mid)
                    _merged.append(_m)
                _fb_list = _merged
                log("🛟 文本兜底池：健康 %d + 瞬时旁路 %d = %d 个可用候选"
                    % (len(_healthy_text), len(_fb_list_text), len(_fb_list)))
            if _fb_list:
                picked = _fb_list[0]
                _picked_is_fallback = True
                _fb_kind = (_health.get(picked["id"]) or {}).get("kind", "?")
                log("🔁 [旁路] 重试瞬时冷却模型 %s（kind=%s，视觉=%s）"
                    % (picked["id"], _fb_kind,
                       "是" if (_fb_pool_mm and not _fb_relaxed_mm) else "否-已退化"))
            else:
                # 旁路也穷尽 → 这才是"所有模型确实不可用"的真实场景
                if not _cand_list:
                    log("❌ 新鲜池空 + 瞬时旁路穷尽（所有模型确实不可用）-> 软着陆")
                    break
                # 🔴 2026-10-10 10:50 萧康拍板：全部候选跳过后，回到第一个再来一轮（最多 DISPATCH_MAX_ROUNDS 轮）
                if round_idx < DISPATCH_MAX_ROUNDS and remain > 15:
                    # 🔴 2026-10-17 10:20 轮间休眠（hold-and-retry，服务"永不中断"）：
                    #   旧逻辑轮间零等待——扫完全池只要几秒，瞬时冷却（rate 30s/
                    #   net 30s/empty 120s）一个都没到期，"再战"还是同一批跳过 →
                    #   N 轮空转后软着陆，用户必须重发。现在轮间睡 8-15s 等最短
                    #   冷却到期，预算 100s 内 4 轮可覆盖 30s 级冷却复苏；
                    #   请求全程在途（前端显示"思考中"），客户无感知。
                    _nap = min(15, max(8, int(remain) - 25))
                    if _nap > 0 and remain > 25:
                        log("↻ [轮%d] 旁路穷尽，休眠 %ds 等瞬时冷却到期后再战（%ds 剩余）"
                            % (round_idx, _nap, int(remain)))
                        time.sleep(_nap)
                    else:
                        log("↻ [轮%d] 旁路穷尽，立即再战（%ds 剩余，不够休眠）"
                            % (round_idx, int(remain)))
                    tried.clear()
                    round_idx += 1
                    _fb_mode = False
                    _fb_relaxed_mm = False
                    continue
                log("❌ 旁路穷尽且轮次用尽 -> 走软着陆")
                break
        tried.add(picked["id"])
        # 🔴 2026-10-10 15:20 并发槽位占用（防 nemotron 单点垄断 16 worker slot）
        #   每个 exit point（return/break/continue 到本 iteration 尾部）都必须 _dec_active
        #   continue 到下一轮 while 之前也 _dec_active
        _inc_active(picked["id"])
        # 🔴 2026-10-10 17:20 厂商级并发占用（防单厂商被打爆）
        _picked_vendor_host = _host_of(picked["id"])
        if _picked_vendor_host:
            _vendor_slot_inc(_picked_vendor_host)
        # 🔴 2026-10-10 11:44 推理模型超时分层：
        #   简单任务 -> 40s（REQ_TIMEOUT_REASONING）：sensenova prefill+thinking 常 15-30s
        #   复杂任务 -> 30s（REQ_TIMEOUT_REASONING_COMPLEX）：比 10s 复杂任务超时多给 20s，
        #             让 sensenova 有 prefill 时间；真卡也 30s 换人，不会像 10s 那样必熔断
        #   非推理模型复杂任务 -> 10s（REQ_TIMEOUT_COMPLEX）：非推理模型 prefill 快，10s 够了
        if picked["id"] in REASONING_MODELS:
            _rt = REASONING_REQ_TIMEOUT if not _is_complex else REASONING_COMPLEX_REQ_TIMEOUT
            req_timeout_this = max(req_timeout_this, _rt)
        # 🔴 2026-10-15 19:00 旁路 pick 超时下限 20s：视觉/慢 prefill 模型在 10s 复杂档必被误杀，
        #   旁路是最后机会，给足真实尝试时间（预算外层仍有 100s 硬顶兜底）
        if _picked_is_fallback:
            req_timeout_this = max(req_timeout_this, 20)
        # 🔴 2026-10-19 A1：本地 ollama 兜底单独放宽（首次加载 4.36GB 权重 ~80s）
        #   本地模型只出现在 T4 末位（远端全线熔断），放宽不拖累正常链路。
        if (picked.get("capabilities") or {}).get("local"):
            req_timeout_this = max(req_timeout_this, LOCAL_REQ_TIMEOUT)
            if deadline - time.time() < LOCAL_REQ_TIMEOUT:
                deadline = time.time() + LOCAL_REQ_TIMEOUT
                log("🕒 本地兜底：本轮预算延长至 %ds（模型冷启动慢）" % LOCAL_REQ_TIMEOUT)
        # 🔴 2026-10-08 08:38 每次循环记录诊断，防再次出现"只有复杂任务命中 log、无后续"的黑洞
        log("🔀 [轮%d] 试 %s  预算余=%.1fs  超时=%ds" %
            (round_idx, picked["id"], remain, req_timeout_this))
        # 🔴 2026-12-13 撞名隔离：models.json 条目可带 upstreamId（上游真实模型名）。
        #   id 用厂商后缀（如 qwen4-max@bailian）隔离冷却/黑名单，转发时还原上游 id；
        #   无 upstreamId 的老条目行为不变（向后兼容）。
        cur_payload["model"] = picked.get("upstreamId") or picked["id"]
        # 🔴 2026-11-14 按「实际选中模型」窗口就地裁剪：
        #   前置瘦身按全池最大窗口(1M)判断，可选中的主力模型常只有 128k，
        #   50 万 token 的 payload 仍会把上游打爆。这里按 picked 窗口再收一次，
        #   keep_tail 逐级收紧(6->4->2->1)，兼顾「少裁历史」与「装得下」。
        _win = picked.get("maxInputTokens") or 0
        if _win and need_tokens > _win * 0.9 and shrink_left > 0:
            _before_fit = need_tokens
            for _k in (6, 4, 2, 1):
                if need_tokens <= _win * 0.9 or shrink_left <= 0:
                    break
                _sm2 = shrink_messages(cur_payload.get("messages") or [],
                                       keep_tail=_k)
                if not _sm2:
                    break
                cur_payload["messages"] = _sm2
                need_tokens = estimate_tokens(_sm2)
                shrink_left -= 1
            log("📦 上下文瘦身(按模型窗口 %s=%d): need_tokens %d -> %d"
                % (picked["id"], _win, _before_fit, need_tokens))
        if (picked.get("capabilities") or {}).get("local"):
            cur_payload.setdefault("keep_alive", "30m")   # ollama：加载后常驻 30 分钟
        # 🔴 2026-10-05 15:16 分层 max_tokens 下限（参照官方文档）
        #   推理模型：thinking 会先吃掉一大截预算，必须留足余量（默认 2000）
        #   Agnes 家族：官方默认 4096，抬到 1500 覆盖日常脚本
        #   视觉模型：视觉 token 消耗大，抬到 1200
        #   其他长文模型：2048 起步
        #   老值 REASONING_MIN_TOKENS=1500 保留但仅作兜底
        mid_picked = picked["id"]
        try:
            mt = int(cur_payload.get("max_tokens") or 0)
        except Exception:
            mt = 0
        floor = MAX_TOKENS_FLOOR.get(mid_picked)
        if floor is None:
            floor = MAX_TOKENS_DEFAULT_FLOOR
        if mid_picked in REASONING_MODELS and floor < REASONING_MIN_TOKENS:
            floor = REASONING_MIN_TOKENS  # 推理模型至少 1500（向后兼容）
        # 🔴 2026-10-10 15:58 关键修正：仅当客户端"未指定或极小值"时才抬高
        #   症状：WorkBuddy 内部有 ping/健康检查类请求会发 max_tokens=5/10（明确要求短答）
        #         旧逻辑一律抬到 2000 → 模型生成 200-900 tokens → 单请求 20-30s
        #         → WorkBuddy 16 个 worker 全卡在等待响应 → ResourceExhausted 16/16
        #   规则：mt < 20 视为"客户端忘填/默认占位"→ 抬到 floor
        #         mt >= 20 尊重客户端意图（比如 ping 用 5、摘要用 100、正式任务 2000）
        #         这样既保住 reasoning 模型的正文余量，又不劫持小请求
        # 🔴 2026-10-11 10:32 假完成陷阱修复：推理模型对 mt < 100 也视为忘填
        #   症状：WorkBuddy agent 请求常带 max_tokens=20（agent 内部占位）
        #         推理模型（sensenova）拿 20 预算 -> 内容全塞进 reasoning -> 搬运后
        #         只有"我要做X"的碎片 -> 前端看到有 content -> 认为完成 -> 假完成
        #   推理模型 thinking 天然要烧 token，20-99 都是"忘填"区间，必须抬升
        _is_reasoning = mid_picked in REASONING_MODELS
        _mt_threshold = 100 if _is_reasoning else 20
        if mt < _mt_threshold:
            # 🔴 2026-10-10 12:48 复杂任务+推理模型额外抬高：thinking 会吃满预算
            _complex_hint = skip_weak  # 前面已算好的复杂任务标记
            if _is_reasoning and _complex_hint:
                floor = max(floor, 4000)
            cur_payload["max_tokens"] = floor
        # else: 客户端已明确 max_tokens（>=20），尊重原值不动
        forced = picked["id"] in _cffi_forced
        # 🔴 2026-10-08 21:10 硬顶超时保护：cffi.post(stream=True) 在 WAF 静默拦截时
        #   会挂死——libcurl 只限制建连 timeout，不限制 body 读取；LOW_SPEED_TIME=30s
        #   硬顶到点后 libcurl 抛 curl:(28)，但 cffi.post 有时仍会一直阻塞。
        #   表现：dispatch 卡在 do_request 里 30s+ 不返回 → 不 mark_fail → 客户端
        #   收到空流 → "上游流中断"。用 daemon thread + join 硬顶，超时视为 net 错误。
        _req_timeout = max(5, min(req_timeout_this, int(remain)))
        _hard_cap = max(_req_timeout + 5, 30)   # 至少比请求超时多 5s 缓冲
        _box = {"result": None, "done": False}
        _req_t0 = time.time()
        def _do_req_run():
            try:
                _box["result"] = do_request(
                    picked, cur_payload, stream,
                    timeout=_req_timeout, force_cffi=forced)
            except Exception as _e:
                _box["result"] = (0, "%s: %s" % (type(_e).__name__, str(_e)[:200]), "net")
            finally:
                _box["done"] = True
        _th = threading.Thread(target=_do_req_run, daemon=True)
        _th.start()
        _th.join(_hard_cap)
        if not _box["done"]:
            log("⏱ do_request 硬顶 %ds 超时@%s -> 视为 net 换人" % (_hard_cap, picked["id"]))
            status, body, err_kind = 0, "dispatcher hard timeout", "net"
        else:
            status, body, err_kind = _box["result"]
        # 🔴 2026-10-16 14:45 do_request 前后诊断：nemotron-3-super 曾出现"发出后无下文"黑洞，
        #   此处补一处耗时/status/kind 诊断日志，让卡点显形。仅当耗时>=5s 或流式时打，避免刷屏。
        _req_dur = time.time() - _req_t0
        _body_kind = "str" if isinstance(body, str) else ("stream" if hasattr(body, "read") else "none")
        if _req_dur >= 5 or stream:
            log("  ⏱ do_request 返回@%s 耗时=%.1fs status=%s err=%s body=%s"
                % (picked["id"], _req_dur, status, err_kind or "-", _body_kind))
        # 🔴 2026-10-09 15:00 记录"最近一次可用的非空 body"，供软着陆前抢救（见全灭兜底）。
        #   流式时 body 是响应对象，不能读（会消费流），只记 non-stream 的字符串 body。
        if isinstance(body, str) and body.strip():
            _last_body = body
            _last_model = picked["id"]
        # ⚠️ 关键：流式响应时 body 是"响应对象"而非字符串。
        #   （历史 bug：曾把空串喂给 classify -> 2xx 严格 JSON 校验失败 -> 误判 net，
        #    导致"所有流式请求全部假失败"，日志表现为一排排空 'net: '。2026-10-04 修复）
        if err_kind:
            kind = err_kind
        elif isinstance(body, str):
            kind = classify(status, body)
        elif 200 <= status < 300:
            kind = None   # 流式 2xx 已成功建连，交给后续泵流（拦截页在泵流首块处另行识别）
        else:
            # 🔴 2026-10-08 09:27 流式但非 2xx：DeepSeek 达到并发上限时返回 HTTP 429 + JSON 错误体，
            #   旧逻辑把 body 当流直接交给 _handle_post，客户端拿到错误 JSON 以为是成功。
            #   现在嗅探 body 前 1KB 让 classify 识别错误类型（rate/quota/auth/server）。
            try:
                if hasattr(body, "read"):
                    # 🔴 2026-10-17 16:50 带超时嗅探：_CffiStream.read 支持 timeout；
                    #   urllib 响应走 socket 层超时（TypeError 退回 + _set_sock_tmo），
                    #   防错误体读取永久悬挂
                    try:
                        err_sniff = body.read(1024, timeout=8)
                    except TypeError:
                        _set_sock_tmo(body, 8)
                        err_sniff = body.read(1024)
                    if isinstance(err_sniff, bytes):
                        err_sniff = err_sniff.decode("utf-8", "replace")
                    else:
                        err_sniff = str(err_sniff)
                else:
                    err_sniff = str(body)
            except Exception:
                err_sniff = ""
            kind = classify(status, err_sniff) or ("badreq" if status >= 400 else "server")

        # 🔴 2026-11-13 失败分布采样（含 cffi 重试前初判，仅用于提示文案）
        if kind:
            _fail_kinds.append(kind)

        # ---- 传输层自愈（2026-10-04）：urllib 被 WAF/CDN 按指纹拦下 -> 换浏览器指纹重试同模型 ----
        #   判据：net / hijack 且当前用的还是 urllib（forced=False）。curl_cffi 实测能过 AMD 的 WAF。
        # 🔴 2026-10-08 09:05 流式场景跳过 curl_cffi 重试：
        #   curl_cffi 的 iter_content() 在流式 body 阶段无超时保护，
        #   切换后 _CffiStream._fill() 里 next() 可能永久阻塞 → dispatch 挂死。
        #   流式请求被 WAF 拦下就直接换下一个模型（T0/T1 有足够候选），
        #   非流式请求仍走 curl_cffi 重试（一次性 body，无阻塞风险）。
        if kind in ("net", "hijack") and HAS_CFFI and not forced:
            if stream:
                log("⚠️ %s 流式被 WAF/CDN 拦下(%s) -> 跳过 curl_cffi 重试（流式不稳定），直接换下一个模型"
                    % (picked["id"], kind))
            else:
                _cffi_forced.add(picked["id"])
                log("🔁 %s 疑似被 WAF 按指纹拦下(%s) -> 切换 curl_cffi 浏览器指纹重试" % (picked["id"], kind))
                status, body, err_kind = do_request(
                    picked, cur_payload, stream,
                    timeout=max(5, min(req_timeout_this, int(deadline - time.time()))),
                    force_cffi=True)
                if err_kind:
                    kind = err_kind
                elif isinstance(body, str):
                    kind = classify(status, body)
                else:
                    kind = None
                if kind is None:
                    log("✅ 指纹切换奏效：%s 用 curl_cffi 通道成功" % picked["id"])

        # ---- 空正文抢救（2026-10-04）：200 但 content 为空 -> 先搬 reasoning，再不行判故障换人 ----
        if kind is None and isinstance(body, str):
            fixed = fix_empty_content(body, picked["id"])
            if fixed is None:
                kind = "empty"
                log("⚠️ %s 返回 200 但正文为空（reasoning 皆空或短于阈值 %d 字）-> 判 empty 并换人"
                    % (picked["id"], REASONING_MOVE_MIN_CHARS))
            elif fixed is not False:
                body = fixed
                _stats["reasoning_move"] = _stats.get("reasoning_move", 0) + 1
                log("🩹 %s 正文为空，已用 reasoning 兜底搬运（累计 %d 次）"
                    % (picked["id"], _stats["reasoning_move"]))

        if kind is None:
            # 🔴 2026-10-12 18:30 质量检查：如果响应内容过短或像"思考过程"而非直接回答，
            #   视为低质量响应，标记失败并换下一个模型。
            #   症状：模型返回"让我分析一下..."、"我认为..."等铺垫而非直接答案
            # 🔴 2026-10-16 19:40 修复"判 empty 后仍当成功返回"：
            #   旧代码 2480 行只设 kind="empty" 却没跳出本成功块 → 继续走下面的
            #   "✅ 成功模型"日志 + return status, body —— 2 字残答直接发给客户端
            #   （19:31 实测：glm-4.5-flash content=2字 reasoning=245字被判质量差，
            #    却又打印"✅ 成功模型=glm-4.5-flash"并返回，自相矛盾）。
            #   新逻辑：质量差直接走统一换人路径（mark_fail + dec_active + continue），
            #   与 2477 行的常规熔断换人完全一致。
            if isinstance(body, str):
                try:
                    _p = json.loads(body)
                    _ch = (_p.get("choices") or [{}])[0]
                    _msg = _ch.get("message") or {}
                    _content = (_msg.get("content") or "").strip()
                    _reasoning = (_msg.get("reasoning") or _msg.get("reasoning_content") or "").strip()
                    # 如果 content 很短 (<50字) 且 reasoning 很长 (>200字) → 模型在"思考"而非回答
                    # 或者 content 以"让我"/"我认为"/"首先"开头 → 典型推理模型废话开头
                    # 🔴 2026-10-16 19:40 完整句子豁免：一句话类 prompt 的合格短答
                    #   （"杭州是……城市。"27 字）曾被误判质量差白白换人（实测误伤）。
                    #   规则：content ≥20 字且以句末标点结尾 = 完整回答，不参与"短+长思考"判定；
                    #   真碎片（"让我分析" / "OK" 2 字）仍被抓。
                    _quality_bad = False
                    _complete_sentence = len(_content) >= 20 and _content.rstrip()[-1:] in "。！？.!?\"』」)"
                    if not _complete_sentence and len(_content) < 50 and len(_reasoning) > 200:
                        _quality_bad = True
                        log("⚠️ %s 响应质量差：content=%d字 reasoning=%d字 -> 判 empty 换人"
                            % (picked["id"], len(_content), len(_reasoning)))
                    elif _content and any(_content.startswith(p) for p in ["让我", "我认为", "首先", "好的", "嗯"]):
                        _quality_bad = True
                        log("⚠️ %s 响应以废话开头：'%s...' -> 判 empty 换人" % (picked["id"], _content[:20]))
                    if _quality_bad:
                        mark_fail(picked["id"], "empty")
                        _stats["switches"] += 1
                        sw_this += 1
                        last_err = "empty: content=%d字 reasoning=%d字（质量差）" % (len(_content), len(_reasoning))
                        log("🔁 %s 响应质量差 -> 熔断[empty] 换人（%s）" % (picked["id"], last_err))
                        _dec_active(picked["id"]); (_vendor_slot_dec(_picked_vendor_host) if _picked_vendor_host else None)
                        continue
                    # 🔴 2026-10-16 19:40 dur 语义修复：旧代码 elapsed=time.time()-t_start
                    #   把"含前面 N 次失败切换的总耗时"记成该模型的响应时长——ernie 真实
                    #   只花 2.3s 却记 34.1s，被 dur>20s 惩罚压到 0.2 沉底（误伤）。
                    #   新语义：只记本模型真实耗时（do_request 单次 _req_dur）。
                    #   流式不传 elapsed：建连只有 1-3s，真实时长由 _handle_post 泵完
                    #   后 _metrics_update_dur 补记（更准），这里传反而稀释 EWMA。
                    #   注：截断重试发生在下方，成功后另用 _metrics_update_dur 补总时长。
                    mark_ok(picked["id"], elapsed=None if stream else _req_dur)
                except Exception:
                    mark_ok(picked["id"], elapsed=None if stream else _req_dur)
            else:
                mark_ok(picked["id"], elapsed=None if stream else _req_dur)
            # 🔴 2026-10-10 12:45 截断重试（简化版）
            #   detect finish_reason == "length"（非流式响应）-> 抬高 max_tokens 重试
            #   同模型最多 3 次；每次 2x；封顶 16384。避免死循环。
            _trunc_retried = False
            if not stream and isinstance(body, str) and status == 200:
                try:
                    _p = json.loads(body)
                    _ch = _p.get("choices") or []
                    if _ch and isinstance(_ch[0], dict) and _ch[0].get("finish_reason") == "length":
                        _cur_mt = int(cur_payload.get("max_tokens") or 0)
                        _ceil = 16384
                        while _cur_mt < _ceil and _trunc_retries_this_picked < 3:
                            _new_mt = min(_ceil, _cur_mt * 2)
                            log("↻ %s 截断 finish_reason=length（max_tokens=%d）-> 抬到 %d 重试"
                                % (picked["id"], _cur_mt, _new_mt))
                            cur_payload["max_tokens"] = _new_mt
                            _trunc_retries_this_picked += 1
                            _rem = deadline - time.time()
                            if _rem <= 20:
                                break
                            _rt = max(20, min(req_timeout_this, int(_rem)))
                            _r2 = do_request(picked, cur_payload, False,
                                              timeout=_rt, force_cffi=forced)
                            if isinstance(_r2, tuple) and len(_r2) >= 2:
                                _st2, _b2 = _r2[0], _r2[1]
                                _k2 = _r2[2] if len(_r2) > 2 else None
                                if _st2 == 200 and not _k2:
                                    _trunc_retried = True
                                    status, body = _st2, _b2
                                    _cur_mt = _new_mt
                                    # 检查重试后是否还截断
                                    try:
                                        _p2 = json.loads(_b2)
                                        _ch2 = _p2.get("choices") or []
                                        if _ch2 and _ch2[0].get("finish_reason") == "length":
                                            continue
                                    except Exception:
                                        break
                                    break
                            break
                        if _trunc_retried:
                            log("✅ %s 截断重试后长度充足（max_tokens=%d）"
                                % (picked["id"], cur_payload.get("max_tokens")))
                            # 🔴 2026-10-16 19:40 截断重试含额外生成时间，
                            #   用"原请求+重试"的总时长补记 dur（替换质量检查处那条短的）
                            _metrics_update_dur(picked["id"], time.time() - _req_t0)
                except Exception as _e_trunc:
                    log("⚠️ 截断检测异常@%s: %s" % (picked["id"], _e_trunc))
            if sw_this or _trunc_retried:
                log("✅ 成功模型=%s（切换 %d 次，截断重试 %d 次，耗时 %.1fs）"
                    % (picked["id"], sw_this, _trunc_retries_this_picked, time.time() - t_start))
            _dec_active(picked["id"]); (_vendor_slot_dec(_picked_vendor_host) if _picked_vendor_host else None)   # 🔴 2026-10-10 15:20
            return status, body, picked["id"]
        if kind == "badreq":
            # 🔴 2026-10-10 12:20 关键修复：区分"payload 自身坏"vs"模型不支持"
            #   旧行为（2026-10-09 17:40）：所有 badreq 都 mark_fail + continue
            #   症状：若 payload.messages 空/畸形，40 个模型各返一次 400 ->
            #         整个模型池被一次性熔断 200s -> 后续请求全部 FAILOVER-QUEUED
            #         -> 用户感知"假完成"（收到错误 JSON 但被当成完成消息）
            #   新行为：
            #     · payload-shape badreq（messages 空/输入不能为空）：直接返回 400，
            #       不熔断任何模型——这类错误换任何模型都一样错，无脑重试=雪崩
            #     · 其他 badreq（version deprecated / param unsupported）：仍 mark_fail 换人
            _body_sniff = body[:500] if isinstance(body, str) else ""
            _payload_bad_kw = (
                "messages cannot be empty", "messages is required", "messages must",
                "field Messages invalid", "输入不能为空", "输入为空",
                "messages.*empty", "messages.*required", "empty message",
                "must be non-empty",
            )
            _is_payload_bad = any(
                k in _body_sniff.lower() for k in
                [x.lower() for x in _payload_bad_kw if not x.startswith(".")]
            )
            if not _is_payload_bad:
                # 非关键字匹配时也检查一下正则型 pattern（含 *）
                for pat in _payload_bad_kw:
                    if "." in pat:
                        import re as _re
                        if _re.search(pat, _body_sniff, _re.IGNORECASE):
                            _is_payload_bad = True
                            break
            if _is_payload_bad:
                last_err = "payload-bad: %s" % (_body_sniff[:160])
                log("🚫 %s 返回 payload-bad（不熔断、不换人）：%s"
                    % (picked["id"], _body_sniff[:120]))
                # 400 直接透传给客户端，同时把 body 里的 error 结构补一个提示
                try:
                    _parsed = json.loads(_body_sniff) if _body_sniff else {}
                except Exception:
                    _parsed = {"error": {"message": _body_sniff[:400]}}
                _parsed.setdefault("error", {})["note"] = (
                    "payload rejected by upstream; check messages/content shape"
                )
                _dec_active(picked["id"]); (_vendor_slot_dec(_picked_vendor_host) if _picked_vendor_host else None)   # 🔴 2026-10-10 15:20
                return 400, json.dumps(_parsed, ensure_ascii=False), picked["id"]
            # 真正的模型侧 badreq（版本弃用/参数不支持等）：仍熔断换人
            mark_fail(picked["id"], "badreq")
            _stats["switches"] += 1
            sw_this += 1
            last_err = "badreq: %s" % (body[:160] if isinstance(body, str) else "")
            log("🔁 %s 返回 400 badreq -> 熔断换人（%s）" % (picked["id"], last_err[:120]))
            _dec_active(picked["id"]); (_vendor_slot_dec(_picked_vendor_host) if _picked_vendor_host else None)   # 🔴 2026-10-10 15:20
            continue
        if kind == "tool_limit":
            # 模型不支持多 tool-calls -> 熔断换人（换的模型可能支持）
            mark_fail(picked["id"], "tool_limit")
            _stats["switches"] += 1
            sw_this += 1
            log("🔁 %s 不支持并行 tool-calls -> 熔断换人" % picked["id"])
            _dec_active(picked["id"]); (_vendor_slot_dec(_picked_vendor_host) if _picked_vendor_host else None)   # 🔴 2026-10-10 15:20
            continue
        if kind == "context" and shrink_left > 0:
            shrunk = shrink_messages(cur_payload.get("messages") or [])
            if shrunk:
                shrink_left -= 1
                cur_payload["messages"] = shrunk
                log("上下文超限@%s -> 裁剪历史后同模型重试" % picked["id"])
                tried.discard(picked["id"])   # 允许同模型带裁剪后再试
                _dec_active(picked["id"]); (_vendor_slot_dec(_picked_vendor_host) if _picked_vendor_host else None)   # 🔴 2026-10-10 15:20
                continue
        mark_fail(picked["id"], kind)
        _stats["switches"] += 1
        sw_this += 1
        last_err = "%s: %s" % (kind, body[:120] if isinstance(body, str) else "")
        log("切换 %s -> 熔断[%s] %s" % (picked["id"], kind, last_err))

        # 🔴 2026-10-08 14:40 流式失败 → non-stream 降级重试
        #    根因：sensenova 等模型 stream prefill >30s 触发 libcurl LOW_SPEED_TIME 硬顶
        #    但同一模型 non-stream 请求 1s 内就返回 200 → non-stream 是可靠兜底
        #    只对 net/timeout/hijack 三类走降级，每个 dispatch 循环只允许 1 次
        # 🔴 2026-10-09 10:55 事故修复（Worker 池打满）：
        #    ① 降级前重算 remain（旧用循环开始值，stream 30s 硬顶后 remain 已过时）
        #    ② remain 阈值 15→25s（降级 ns_timeout≥15s + 5s 缓冲，否则降级本身就把预算吃光）
        #    ③ ns_timeout 上限 45→15s（旧 45s 让降级一次吃光 45s 预算 → 后续模型一个都轮不到）
        #    ④ 复杂任务（skip_weak=True）候选池 >5 时不降级：候选多，直接换人比在同模型降级更划算
        remain_now = deadline - time.time()
        ns_timeout = 0
        want_downgrade = (stream and kind in ("net", "timeout", "hijack")
                          and remain_now > 25 and "nonstream-retry" not in tried)
        # 复杂任务候选多 → 不降级，直接换人
        _pool_size = 0
        if want_downgrade and skip_weak:
            _pool_size = sum(1 for _ in candidates(need_tokens, need_tools,
                                                   skip_weak=skip_weak,
                                                   needs_multimodal=needs_multimodal))
            if _pool_size > 5:
                log("  ↳ 跳过降级（skip_weak 复杂任务，候选池 %d 个，换人优先）" % _pool_size)
                want_downgrade = False
        if want_downgrade:
            tried.add("nonstream-retry")
            log("🔁 stream 降级 non-stream 重试 [%s] kind=%s 预算余=%.1fs (重算)"
                % (picked["id"], kind, remain_now))
            cur_payload_nstream = dict(cur_payload)
            cur_payload_nstream["stream"] = False
            # 🔴 2026-10-09 10:55 收紧 ns_timeout 上限 45→15s，防止降级吃光预算
            ns_timeout = max(5, min(int(remain_now) - 5, 15))
            ns_status, ns_body, ns_err = do_request(
                picked, cur_payload_nstream, False,
                timeout=ns_timeout,
                force_cffi=forced)
            if ns_err:
                log("  ↳ non-stream 降级失败: %s -> 继续换模型" % ns_err)
            elif 200 <= ns_status < 300 and isinstance(ns_body, str) and ns_body.strip():
                log("✅ non-stream 降级成功 [%s] 字节数=%d"
                    % (picked["id"], len(ns_body)))
                # 转换成 SSE 分片 + [DONE]，让上游 agent 正常解析
                try:
                    parsed = json.loads(ns_body)
                    choices = parsed.get("choices") or []
                    content = ""
                    if choices:
                        content = (choices[0].get("message") or {}).get("content") or ""
                    if content:
                        sse_chunk = {
                            "id": parsed.get("id", ""),
                            "object": "chat.completion.chunk",
                            "created": int(time.time()),
                            "model": picked["id"],
                            "choices": [{"index": 0,
                                         "delta": {"role": "assistant", "content": content},
                                         "finish_reason": "stop"}]
                        }
                        sse_text = "data: " + json.dumps(sse_chunk, ensure_ascii=False) \
                            + "\n\ndata: [DONE]\n\n"
                        # 返回流对象让 _handle_post 正常泵出
                        from io import BytesIO
                        class _SSEResponse:
                            def __init__(self, text):
                                self._buf = BytesIO(text.encode("utf-8"))
                                self.status = 200
                                self.headers = {"Content-Type": "text/event-stream; charset=utf-8"}
                            def read_chunked(self):
                                return iter(lambda: self._buf.read() or b"@@EOF@@", lambda b: b == b"@@EOF@@")
                            def read(self, n=-1):
                                return self._buf.read(n)
                        mark_ok(picked["id"], elapsed=time.time() - _req_t0)
                        log("✅ 成功模型=%s (non-stream降级) 耗时=%.1fs"
                            % (picked["id"], time.time() - t_start))
                        _dec_active(picked["id"]); (_vendor_slot_dec(_picked_vendor_host) if _picked_vendor_host else None)   # 🔴 2026-10-10 15:20
                        return ns_status, _SSEResponse(sse_text), picked["id"]
                except Exception as _e:
                    log("  ↳ non-stream 降级解析异常: %s -> 继续换模型" % _e)
            # 恢复 stream 状态
            cur_payload["stream"] = stream

        # ---- 断网判定（2026-10-04 改进）----
        #   真断网（探针也不通）→ 立即收手，秒级软着陆
        #   探针通但个别模型连不上 → 继续扫完整梯队，别因 3 个死模型浪费后面 20 多个
        net_streak = net_streak + 1 if kind in ("net", "hijack") else 0
        if kind == "net" and not gateway_alive():
            last_err = "network-down: 本机出网不通(探针 baidu 失败) 最近: %s" % last_err
            log("🚨 出网探针不通，判定真断网，立即软着陆不再空转")
            _dec_active(picked["id"]); (_vendor_slot_dec(_picked_vendor_host) if _picked_vendor_host else None)   # 🔴 2026-10-10 15:20
            break
        if net_streak >= NET_BREAK_THRESHOLD:
            # 🔴 2026-11-13 第二处「永不停顿」漏洞：视觉小池（常只剩 4~5 个）若
            #   全以 net 失败，8 连败安全阀会在走到文本退化之前就 break —— 旁边
            #   40 个健康文本模型又一次被跳过。探针既然通，先拐去文本全池再判全灭。
            if needs_multimodal and not _fb_relaxed_mm:
                needs_multimodal = False
                _fb_relaxed_mm = True
                _text_msgs = strip_media_for_text(cur_payload.get("messages") or [])
                if _text_msgs:
                    cur_payload["messages"] = _text_msgs
                net_streak = 0
                log("🚨 视觉池连续 %d 个连接失败（探针通）-> 不收手，先退化文本全池再判全灭"
                    % NET_BREAK_THRESHOLD)
                _dec_active(picked["id"]); (_vendor_slot_dec(_picked_vendor_host) if _picked_vendor_host else None)
                continue
            last_err = "network-unreachable: 连续 %d 个模型连接失败/被拦截(探针通) 最近: %s" % (net_streak, last_err)
            log("🚨 连续 %d 个模型连接失败/被拦截（探针通），收手软着陆" % net_streak)
            _dec_active(picked["id"]); (_vendor_slot_dec(_picked_vendor_host) if _picked_vendor_host else None)   # 🔴 2026-10-10 15:20
            break

        _dec_active(picked["id"]); (_vendor_slot_dec(_picked_vendor_host) if _picked_vendor_host else None)   # 🔴 2026-10-10 15:20 循环末尾兜底（覆盖非 break/非 return 的 continue 路径）

    # 🔴 2026-10-09 15:00 假完成防线（A 案）：软着陆前把已拿到但非空的残留 body 抢救回上游。
    #   背景：worker 报"已完成"但任务的真实内容从未回来 → 若此时把本地排队提示当正文发给调用方，
    #         调用方会当成"模型真实回复"静默丢弃 → 用户看到"假完成"。
    #   判据：last_body 是字符串、能解析出非空 content、且不是中继自身兜底/排队标记。
    if isinstance(_last_body, str) and _last_body.strip():
        _lb = _last_body.lstrip()
        if not _lb.upper().startswith("[FAILOVER-QUEUED]") \
                and "中继" not in _lb[:200] \
                and not _lb[:15].lower().startswith(("<!doctype", "<html", "<head")):
            try:
                _obj = json.loads(_last_body)
                _mt = ((_obj.get("choices") or [{}])[0].get("message") or {})
                _txt = (_mt.get("content") or "").strip()
                if _txt or _mt.get("tool_calls"):
                    mark_ok(_last_model or "?")
                    log("⚠️ 全梯队不可用，但已抢救到最后一次非空回复@%s（%d 字）→ 回给调用方而非排队提示"
                        % (_last_model or "?", len(_txt)))
                    return 200, _last_body, (_last_model or "failover/salvaged")
            except Exception as _e_sv:
                log("  ↳ 软着陆前抢救残留 body 失败（忽略）: %s" % _e_sv)

    # ---------------- 全灭兜底 ----------------
    _stats["fails"] += 1
    _AWAKE_EPISODE_TS[0] = time.time()   # 置全灭标记：唤醒线程此后 5min 内打真实探活

    # 🔴 2026-12-22 方案C·A（萧康拍板）：全灭后「等待 + 周期探活 + 就地重发」
    #   旧版（12-21）只在唤醒信号已置位时探一次就返回——竞态下几乎从不命中，等于死代码，
    #   任务照样软着陆入队卡死。新版：走到全灭兜底时先判断病因——
    #   · 额度耗尽型全灭（quota/dead/auth 锁当日末）→ 当天不会恢复，sleep 无意义
    #     还会拖死客户端 → 跳过等待，直接软着陆（沿用 12-19 熔断判据）
    #   · 短时全灭（net/rate/server/stream_idle 几十秒冷却）→ 进入等待窗口
    #     ROUTER_AWAKE_WAIT_S（默认 90s），每 ROUTER_AWAKE_PROBE_S（默认 15s）重探
    #     候选池；一旦有货就**就地 do_request 重发**，成功直接 return 给原客户端
    #     —— 这才是真正"间隔探测到有可用模型时自动激活任务"，结果不丢、无需手动重发。
    #   成本：仅全灭时付出等待；正常路径零开销。等待上限受外层 deadline 约束不越界。
    _quota_exhausted, _quota_diag = _pool_exhausted_by_quota()
    _awake_wait = 0 if _quota_exhausted else ROUTER_AWAKE_WAIT_S
    if _awake_wait > 0:
        _remain_now = max(0, int(deadline - time.time()))
        # 🔴 2026-12-22 15:22 根治：等待窗口给【独立预算】，不再被原预算吃成 0。
        #   旧式 _window = min(90, remain-20)：全灭时 100s 预算已烧完(remain=0)
        #   → 窗口=0 → 探 0 次 → 等待激活形同虚设（15:11 日志实锤「窗口 0s」）。
        #   「探测到可用模型自动激活」本就需要额外等待时间，这个代价必须付。
        #   取自 ROUTER_AWAKE_WAIT_S 独立计时，不受 deadline 约束；重发用短 timeout
        #   快速验证，命中即交付、未命中在窗口末干净入队（最多多等 ROUTER_AWAKE_WAIT_S）。
        _window = _awake_wait
        log("🌅 全灭等待激活：短暂全灭（%s）→ 独立窗口 %ds，每 %ds 重探候选（原预算余 %ds）"
            % (_quota_diag, _window, ROUTER_AWAKE_PROBE_S, _remain_now))
        _awake_deadline = time.time() + _window
        _probe_n = 0
        _wake_sends = 0
        _awake_tried = set(tried)   # 本窗口已试模型：失败不再重复撞，继续探新候选
        while time.time() < _awake_deadline:
            time.sleep(min(ROUTER_AWAKE_PROBE_S, max(1, _awake_deadline - time.time())))
            _probe_n += 1
            # 优先消费唤醒线程写的真实信号；超过新鲜度上限的陈旧信号一律丢弃
            # （12-23 11:32 实锤：755s 前的旧信号被误当"刚唤醒"，抢跑撞上冷却刚清的模型）
            _has_signal = _AWAKE_SIGNAL[0]
            if _has_signal:
                _sig_age = time.time() - _AWAKE_SIGNAL[1]
                _AWAKE_SIGNAL[0] = False
                if _sig_age <= ROUTER_AWAKE_SIGNAL_MAX_AGE_S:
                    log("🌅 收到唤醒信号（%.0fs 前）→ 重探候选" % _sig_age)
                else:
                    _has_signal = False
                    log("🌅 忽略陈旧唤醒信号（%.0fs 前 > %ds）→ 按周期探活"
                        % (_sig_age, ROUTER_AWAKE_SIGNAL_MAX_AGE_S))
            _awake_cands = []
            try:
                _awake_cands = list(candidates(need_tokens, need_tools, skip_weak=skip_weak,
                                               needs_multimodal=needs_multimodal,
                                               capability=capability))
            except Exception as _e_ac:
                log("⚠️ 唤醒重探异常: %s" % _e_ac)
            # 🔴 2026-12-23 根治：本轮取最多 ROUTER_AWAKE_PROBE_MAX_CANDS 个未试候选，
            #   任一重发失败只把该模型加入 _awake_tried，**继续试下一个/下一轮探活**，
            #   直到窗口耗尽才入队。旧版 _wake_attempted=True 在首次重发前置位，
            #   第一次失败即跳出 while 入队（注释"失败继续探"从未生效）。
            _awake_batch = [_ac for _ac in _awake_cands
                            if _ac.get("id") not in _awake_tried][:ROUTER_AWAKE_PROBE_MAX_CANDS]
            if not _awake_batch:
                if _probe_n == 1 or _probe_n % 4 == 0:
                    log("🌅 第 %d 次探活：候选池仍空/全试过（信号=%s）→ 继续等"
                        % (_probe_n, _has_signal))
                continue
            # 🔴 2026-12-22 15:22：独立窗口下不再看原预算剩余（原预算早已烧完），
            #   改用独立短 timeout（默认 30s）快速验证——命中即交付，失败继续探。
            _retry_to = int(os.environ.get("ROUTER_AWAKE_RETRY_TIMEOUT", "30"))
            for _bi, _awake_pick in enumerate(_awake_batch, 1):
                if time.time() >= _awake_deadline:
                    break
                _awake_mid = _awake_pick["id"]
                _awake_tried.add(_awake_mid)
                _wake_sends += 1
                log("🌅 第 %d 次探活命中：候选 %s（共 %d 个，本轮 %d/%d）→ 就地重发激活任务（独立超时 %ds）"
                    % (_probe_n, _awake_mid, len(_awake_cands), _bi, len(_awake_batch), _retry_to))
                _awake_payload = dict(cur_payload)
                # 🔴 2026-12-24 09:45 根治「重发漏换 model 字段 → 12 模型误判 dead」：
                #   cur_payload["model"] 在正常 dispatch 里按 picked 逐次改写（见 3961 行），
                #   但本路径沿用上一次失败尝试的 model 名去发给**另一个厂商** →
                #   上游回 404 model_not_found → classify 归 dead → 锁到当日末。
                #   12-24 09:05:51~09:06:32 实测：agnes/TokenHub/sensenova/AMD 共 12 个
                #   健康模型被一次网络抖动连带判死（agnes 实测：model 正确 200/0.7s，
                #   model 写错 404/0.24s）。重发前必须按 _awake_pick 还原上游模型名。
                _awake_payload["model"] = _awake_pick.get("upstreamId") or _awake_mid
                _awake_payload["stream"] = False
                # 🔴 2026-12-25：强制走 cffi 的判定必须按「本次重发的模型」算，
                #   不能复用主循环里上一个（可能不存在的）picked 的 forced（见 while 前注释）
                _awake_forced = _awake_mid in _cffi_forced
                _awake_status, _awake_body, _awake_err = do_request(
                    _awake_pick, _awake_payload, False,
                    timeout=_retry_to, precheck=True, force_cffi=_awake_forced)
                if _awake_err is None and 200 <= _awake_status < 300:
                    _awake_txt = ""
                    try:
                        _awake_obj = json.loads(_awake_body) if isinstance(_awake_body, str) else {}
                        _awake_choices = _awake_obj.get("choices") or []
                        if _awake_choices:
                            _awake_txt = (_awake_choices[0].get("message") or {}).get("content") or ""
                            if _awake_choices[0].get("message", {}).get("tool_calls"):
                                _awake_txt = "tool_calls"
                    except Exception:
                        _awake_txt = "unparsed"
                    if _awake_txt:
                        mark_ok(_awake_mid, elapsed=_retry_to)
                        log("✅ 自动激活成功：模型=%s（non-stream 命中，%d 字）"
                            "→ 结果直接交付原客户端，任务不再卡死"
                            % (_awake_mid, len(_awake_txt) if isinstance(_awake_txt, str) else 0))
                        _stats["switches"] += 1
                        return _awake_status, _awake_body, _awake_mid
                    else:
                        log("⚠️ 自动激活 200 但正文空 → 当失败继续探")
                        _awake_kind = "empty"
                        mark_fail(_awake_mid, _awake_kind)
                        _fail_kinds.append(_awake_kind)
                else:
                    _awake_kind = classify(_awake_status, _awake_body) if _awake_err is None else "net"
                    mark_fail(_awake_mid, _awake_kind)
                    log("⚠️ 自动激活重发失败：模型=%s kind=%s → 继续探其余候选/下一轮"
                        % (_awake_mid, _awake_kind))
                    _fail_kinds.append(_awake_kind)
        log("🌅 全灭等待窗口耗尽（%ds，探 %d 次，重发 %d 次均未成功）→ 正常入队"
            % (int(time.time() - (_awake_deadline - _window)), _probe_n, _wake_sends))
    elif _quota_exhausted:
        log("🛑 额度耗尽型全灭（%s）→ 跳过等待（当天不会恢复），直接软着陆入队"
            % _quota_diag)

    os.makedirs(QUEUE_DIR, exist_ok=True)
    _qrec = {"payload": payload, "last_err": last_err,
             "tried": sorted(tried), "ts": datetime.now().isoformat()}
    # 🔴 2026-10-09 15:00 A 案（队列存储加固）：
    #   旧实现直接 open(qfile,"w") 非原子写 —— 单文件在并发/断电时可能写半截，
    #   且同一毫秒多任务会撞名互相覆盖 → 任务凭空消失（用户看到的"丢任务"）。
    #   现在：① 唯一文件名（毫秒+pid+随机）；② 先写 .tmp 再 os.replace 原子落盘；
    #         ③ 追加写 JSONL 台账（append 是原子小写、天然抗并发），双保险。
    qfile = os.path.join(QUEUE_DIR, "task_%d_%d_%04x.json"
                         % (int(time.time() * 1000), os.getpid(), random.randint(0, 0xFFFF)))
    try:
        _tmp = qfile + ".tmp"
        with open(_tmp, "w", encoding="utf-8") as f:
            json.dump(_qrec, f, ensure_ascii=False, indent=2)
        os.replace(_tmp, qfile)
    except Exception as _e_qw:
        log("⚠️ 队列原子写入失败(尝试直接写): %s" % _e_qw)
        try:
            with open(qfile, "w", encoding="utf-8") as f:
                json.dump(_qrec, f, ensure_ascii=False, indent=2)
        except Exception as _e_qw2:
            log("❌ 队列写入彻底失败: %s" % _e_qw2)
    try:
        with open(os.path.join(QUEUE_DIR, "_queue.jsonl"), "a", encoding="utf-8") as lf:
            lf.write(json.dumps(_qrec, ensure_ascii=False) + "\n")
    except Exception:
        pass
    log("全部模型失败，任务已入队 %s（耗时 %.1fs）" % (qfile, time.time() - t_start))
    # 🔴 2026-11-13 修复误报：旧版只要 last_err 含 "net:" 就宣称「本机出网通道
    #   异常 / 代理 VPN 抽风」，但 "net: The read operation timed out" 只是某一个
    #   上游模型读取超时（WAF/CDN 拦截），与本机网络无关；实测探针通、四家厂商
    #   直连秒回，这句提示把排查方向整个带偏。现在只有探针真不通才用它。
    _probe_ok = gateway_alive()
    _kc = {}
    for _k in _fail_kinds:
        _kc[_k] = _kc.get(_k, 0) + 1
    _kind_desc = "、".join("%s×%d" % (k, n) for k, n in
                          sorted(_kc.items(), key=lambda x: -x[1]))
    if (not _probe_ok) or "network-down" in last_err:
        tip = ("⚠️ 中继：本机出网通道异常，全部模型暂时联系不上（本轮扫过 %d 个候选）。\n\n"
               "大概率是代理/VPN 抽风，稍等 1~2 分钟重发即可；完整上下文已存档，不会丢。\n"
               "最近错误：%s" % (len(tried), last_err))
    elif "network-unreachable" in last_err:
        # 这条错误自带「(探针通)」：是上游/CDN 侧集体连接失败触发的连击安全阀，
        # 不是本机断网。旧版把它和 network-down 混为一谈，是第二个误报源。
        tip = ("⚠️ 中继：本轮 %d 个候选连续连接失败/被 WAF 拦截，触发连击安全阀提前收手。\n\n"
               "本机出网探针正常（已直连复核），不是代理/VPN 问题；多为上游服务或 CDN 侧抖动。\n"
               "失败分布：%s。完整上下文已存档，稍后重发即可。\n最近错误：%s"
               % (len(tried), _kind_desc or "未记录", last_err))
    elif "net:" in last_err or "tcp-unreachable" in last_err:
        tip = ("⚠️ 中继：本轮 %d 个候选全部失败，最后一个是上游读取超时/被 WAF 拦截。\n\n"
               "本机出网探针正常（已直连复核），不是代理/VPN 问题；失败分布：%s。\n"
               "完整上下文已存档，稍后重发即可。\n最近错误：%s"
               % (len(tried), _kind_desc or "未记录", last_err))
    elif last_err == "no candidate":
        # 🔴 2026-11-14：0 候选 = 一枪未发，与「候选全灭」是两种完全不同的病，
        #   旧文案却统一说「多为额度耗尽、限流或上游报错」，把排查方向带偏。
        tip = ("⚠️ 中继：本轮未选出任何候选模型（0 次上游请求）。\n\n"
               "常见原因：请求上下文/附件过大超出全部模型窗口，或能力过滤"
               "（工具/视觉/弱模型）叠加。中继已自动裁剪历史并放宽窗口重试；"
               "若仍失败，请缩减附件或历史后重发。\n"
               "本机出网探针正常；完整上下文已存档，可直接重放。\n"
               "最近错误：%s" % last_err)
    else:
        tip = ("⚠️ 中继：本轮 %d 个候选全部失败（多为额度耗尽、限流或上游报错）。\n\n"
               "本机出网探针正常；失败分布：%s。完整上下文已存档，恢复后可直接重放。\n"
               "最近错误：%s" % (len(tried), _kind_desc or "未记录", last_err))
    synth = {
        "id": "failover-queue", "object": "chat.completion", "model": "failover-router",
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant",
                                 "content": "[FAILOVER-QUEUED] " + tip}}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }
    # 200 + 特殊标记：调用方拿到"软着陆"回复而不是硬报错，任务链不中断
    return 200, json.dumps(synth, ensure_ascii=False), "failover/exhausted"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, status, body, ctype="application/json"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        # 🔴 2026-10-10 12:22 修复"假完成"根因之一：400 曾伪装成 200 返回给客户端
        #   旧逻辑 `200 if status==400 else status` 让 WorkBuddy 客户端看到 200
        #   + error JSON -> 客户端当作"成功但内容是错"处理 -> 显示"任务完成"
        #   而实际是 payload 校验失败。现在原样返回真实状态码。
        # 🔴 2026-10-10 20:35 加 BrokenPipe 静默捕获：
        #   客户端提前断开（用户刷新/切换/超时）时 wfile.write 会抛 BrokenPipe
        #   → 让上层 try/except 兜住 → 记日志不刷屏 → 不重复处理
        try:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as e:
            log("📴 客户端提前断开 @%s status=%d: %s" % (self.path, status, type(e).__name__))
        except Exception as e:
            log("⚠️ _send 异常 @%s status=%d: %s: %s"
                % (self.path, status, type(e).__name__, str(e)[:100]))

    def do_GET(self):
        if self.path.startswith("/health"):
            with _state_lock:
                # 🔴 2026-12-10：/health 模型键统一小写，修复严格 JSON 解析器
                #    （PowerShell ConvertFrom-Json 等 case-insensitive）因
                #    "hy4-flash" vs "Hy4-flash" 这类仅大小写不同的重复键报
                #    Duplicate token 而误判中继异常。冲突键合并，原始 id 记入
                #    _model 字段溯源；仅展示层，不影响路由决策。
                hs = {}
                for k, v in _health.items():
                    _nk = str(k).lower()
                    _rec = {"cooldown_until": datetime.fromtimestamp(v["until"]).strftime("%H:%M:%S") if v["until"] > time.time() else "ok",
                            "fails": v["fails"], "kind": v.get("kind", ""), "last": v["last_err"],
                            "_model": str(k)}
                    if _nk in hs:
                        _prev = hs[_nk]
                        _pids = _prev.get("_model")
                        if not isinstance(_pids, list):
                            _pids = [_pids]
                        if str(k) not in _pids:
                            _pids.append(str(k))
                        _prev["_model"] = _pids
                    else:
                        hs[_nk] = _rec
                # 🔴 2026-10-08 20:35 Phase 1：EWMA 指标快照（调度权重可视化）
                # 🔴 2026-12-10：键同样小写化 + 冲突合并 + _model 溯源（见 hs 注释）
                mm = {}
                for mid, m in _MODEL_METRICS.items():
                    _nk = str(mid).lower()
                    _rec = {
                        "weight": round(health_weight(mid), 3),
                        "ok": m.get("ok", 0),
                        "fail": m.get("fail", 0),
                        "ttft_ewma": round(m["ttft"], 2) if m.get("ttft") else None,
                        "ttft_n": m.get("ttft_n", 0),
                        # 🔴 2026-10-16 19:30 dur 上面板：慢性子模型（dur>40s 沉底）
                        #   此前只在代码里惩罚，面板不可见 → 排查时看不到谁慢
                        "dur_ewma": round(m["dur"], 1) if m.get("dur") else None,
                        "dur_n": m.get("dur_n", 0),
                        "last_ok": datetime.fromtimestamp(m["last_ok"]).strftime("%H:%M:%S") if m.get("last_ok", 0) > 0 else None,
                        "last_fail": datetime.fromtimestamp(m["last_fail"]).strftime("%H:%M:%S") if m.get("last_fail", 0) > 0 else None,
                        "_model": str(mid),
                    }
                    if _nk in mm:
                        _prev = mm[_nk]
                        _pids = _prev.get("_model")
                        if not isinstance(_pids, list):
                            _pids = [_pids]
                        if str(mid) not in _pids:
                            _pids.append(str(mid))
                        _prev["_model"] = _pids
                    else:
                        mm[_nk] = _rec
            info = {
                "pid": os.getpid(),
                "uptime_s": round(time.time() - _START_TS, 1),
                "health_file": HEALTH_FILE,
                "proxy_mode": "bypass(直连,已忽略系统代理)",
                "proxy_env": {k: os.environ.get(k) for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY") if os.environ.get(k)},
                "transport_cffi": HAS_CFFI,
                "impersonate": _cffi_impersonate() if HAS_CFFI else None,
                "cffi_hosts": list(CFFI_HOSTS),
                "cffi_forced_models": sorted(_cffi_forced),
                "req_timeout": REQ_TIMEOUT,
                "req_timeout_complex": REQ_TIMEOUT_COMPLEX,
                "budget": ROUTER_BUDGET,
                "net_break": NET_BREAK_THRESHOLD,
                "gateway_alive": gateway_alive(),
                # 🔴 2026-10-05 20:20 智能模态路由：最近一次路由决策快照
                "last_routing": dict(_last_routing),
                "multimodal_whitelist": sorted(MANUAL_MULTIMODAL),
                # 🔴 2026-10-06 12:44 并发监控：多任务场景下的活跃请求数
                "active_tasks": _active_tasks,
                "active_tasks_peak": _active_tasks_peak,
                "multi_task_threshold": MULTI_TASK_THRESHOLD,
                "stream_idle_wide": STREAM_IDLE_TIMEOUT_WIDE,
                "stream_idle_fast": STREAM_IDLE_TIMEOUT_FAST,
                "stream_idle_reasoning": STREAM_IDLE_TIMEOUT_REASONING,
                "reasoning_move_min_chars": REASONING_MOVE_MIN_CHARS,
                # 🔴 2026-10-10 17:20 全局/厂商并发闸门
                "max_global_concurrent": MAX_GLOBAL_CONCURRENT,
                "max_per_vendor": MAX_PER_VENDOR,
                "vendor_active": dict(_vendor_active),
                # 🔴 2026-10-06 14:40 厂商聚合熔断状态
                "vendor_window_s": _VENDOR_WINDOW_S,
                "vendor_threshold": _VENDOR_THRESHOLD,
                "vendor_breaker_s": _VENDOR_BREAKER_S,
                "vendor_cooldowns": {
                    h: {"cooldown_until": datetime.fromtimestamp(u).strftime("%H:%M:%S") if u > time.time() else "ok",
                        "recent_failures": len([e for e in _VENDOR_FAILURES.get(h, [])
                                                if (time.time() - e["t"]) <= _VENDOR_WINDOW_S])}
                    for h, u in _VENDOR_COOLDOWN.items()
                },
                # 🔴 2026-12-24 通道一：限流厂商档案 + 半开探路状态
                "rate_profiles": VENDOR_RATE_PROFILES,
                "vendor_halfopen": {
                    h: {"until": datetime.fromtimestamp(ho["until"]).strftime("%H:%M:%S"),
                        "probe": ho.get("probe")}
                    for h, ho in _VENDOR_HALFOPEN.items()
                },
                # 🔴 2026-12-24 通道二：动态目录漂移与下架墓碑
                "dead_catalog_size": len(_dead_catalog),
                "catalog_drift_file": CATALOG_FILE,
            }
            self._send(200, json.dumps({"stats": _stats, "router": info, "models": hs,
                                        "metrics": mm, "last_routing": dict(_last_routing),
                                        "exhaust_diag": _LAST_EXHAUST_DIAG},
                                       ensure_ascii=False, indent=1))
        else:
            self._send(404, '{"error":"not found"}')

    def _send_sse_from_text(self, body_text, model_name="failover-router"):
        """把兜底 JSON 包装成 SSE 流：调用方请求了 stream=true 时，
        若我们回普通 JSON，客户端的 SSE 解析器会"看到空流" -> 报 No response received。
        这里伪造一段合规的 SSE，让提示真正显示在用户眼前。"""
        try:
            obj = json.loads(body_text) if isinstance(body_text, str) else {}
            content = obj["choices"][0]["message"]["content"]
            model_name = obj.get("model", model_name) or model_name
        except Exception:
            content = body_text if isinstance(body_text, str) else str(body_text)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        # HTTP/1.0 无 Content-Length 时，必须靠"关连接"标记流结束，
        # 否则客户端会一直等（表现为请求挂到超时 -> 假死 30s）
        self.close_connection = True

        def frame(delta, finish=None):
            return ("data: " + json.dumps({
                "id": "failover-queue", "object": "chat.completion.chunk",
                "created": int(time.time()), "model": model_name,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }, ensure_ascii=False) + "\n\n").encode("utf-8")

        try:
            self.wfile.write(frame({"role": "assistant", "content": ""}))
            step = 100   # 分片推送，客户端呈现更自然
            for i in range(0, len(content), step):
                self.wfile.write(frame({"content": content[i:i + step]}))
                self.wfile.flush()
            self.wfile.write(frame({}, "stop"))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except Exception as e:
            log("SSE 兜底发送中断: %s" % e)

    def do_POST(self):
        """入口总闸门。

        ⚠️ 2026-10-04 22:56 事故：任何未捕获异常都没有被兜住，基类只把 traceback
        打到控制台就静默断连 —— 调用方看到 "provider temporarily unavailable"（11134），
        而我们这边 failover_router.log 里一条记录都没有，等于盲飞。
        现在：任何异常都必须落日志 + 回结构化错误体，绝不裸断连。
        """
        global _active_tasks, _active_tasks_peak
        _stats["requests"] += 1
        # 🔴 2026-10-10 17:20 全局并发闸门：超载立刻回 503 + Retry-After
        #   症状：16 并发全被接进来 → 每家厂商都被同时打爆 → 全线 503 → 150s 后软着陆
        #   对策：进不来就直接告诉客户端"请稍后"，让客户端排队而不是让厂商扛雷
        if not _global_slot_try_acquire(timeout_s=0):
            # 🔴 2026-10-15 护住 health probe：503 会被 WorkBuddy 前端包装成
            #   "Quota exceeded / 服务出错" 灾难提示（见铁律19），健康检查绝不能吃到 503。
            #   空 messages 的探测请求直接放行（占用 <1s，不影响并发治理）。
            _pre_body = None
            try:
                _cl = int(self.headers.get("Content-Length") or 0)
                if 0 < _cl <= 65536:
                    _pre_body = self.rfile.read(_cl)
            except Exception:
                _pre_body = None
            _is_probe = False
            if _pre_body is not None:
                try:
                    _pj = json.loads(_pre_body.decode("utf-8", "ignore"))
                    if not _pj.get("messages"):
                        _is_probe = True
                except Exception:
                    pass
            if _is_probe:
                log("💓 全局并发满但命中 health probe，放行假 OK（不占槽）")
                _stats["empty_probe_ok"] = _stats.get("empty_probe_ok", 0) + 1
                try:
                    if _pj.get("stream"):
                        fake = ('data: {"id":"probe","object":"chat.completion.chunk",'
                                '"model":"%s","choices":[{"index":0,"delta":{"content":""},'
                                '"finish_reason":null}]}\n\ndata: [DONE]\n\n'
                                ) % (_pj.get("model") or "failover-router")
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.close_connection = True
                        self.wfile.write(fake.encode("utf-8"))
                    else:
                        fake_json = json.dumps({
                            "id": "probe-empty", "object": "chat.completion",
                            "model": _pj.get("model") or "failover-router",
                            "choices": [{"index": 0, "message": {"role": "assistant",
                                         "content": ""}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 0, "completion_tokens": 0,
                                      "total_tokens": 0},
                        }, ensure_ascii=False)
                        self._send(200, fake_json)
                except Exception:
                    pass
                return
            _stats["overload_reject"] = _stats.get("overload_reject", 0) + 1
            log("⛔ 全局并发满 %d/%d，请求被限流拒绝（overload_reject=%d）"
                % (_active_tasks, MAX_GLOBAL_CONCURRENT, _stats["overload_reject"]))
            try:
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Retry-After", "30")
                self.send_header("Connection", "close")
                body = json.dumps({
                    "error": {
                        "message": "Router temporarily overloaded (%d/%d active). Retry in 30s.",
                        "type": "rate_limit_error",
                        "code": "router_overloaded",
                    },
                }, ensure_ascii=False)
                self.send_header("Content-Length", str(len(body.encode("utf-8"))))
                self.end_headers()
                self.wfile.write(body.encode("utf-8"))
            except Exception:
                pass
            return
        _active_tasks += 1
        if _active_tasks > _active_tasks_peak:
            _active_tasks_peak = _active_tasks
        t_arrive = time.time()
        try:
            self._handle_post()
        except Exception as e:
            log("❌ 请求处理异常@%s 耗时 %.2fs: %s: %s"
                % (self.path, time.time() - t_arrive, type(e).__name__, str(e)[:200]))
            try:
                self._send(500, json.dumps({"error": {"message":
                    "router internal error: %s" % str(e)[:200]}}))
            except Exception:
                pass   # 客户端已断开：日志已落，无话可回
            return
        finally:
            # 🔴 2026-10-06 12:44 无论成功失败都要递减，防止 _active_tasks 泄漏
            try:
                _active_tasks -= 1
            except Exception:
                pass

    def _handle_post(self):
        n = int(self.headers.get("Content-Length", 0))
        # 🔴 P0-3（2026-10-19）任务类型通道：content_create / qc 禁路由弱模型
        # 🔴 2026-12-18 A 方案（萧康拍板）：请求头第二段 = 能力轴，例：
        #     x-task-type: content_create,reasoning      （任务类型 + 能力轴）
        #     x-capability: reasoning                    （只给能力轴，无任务类型）
        #   旧写法 x-task-type: content_create 完全兼容（第二段缺省 = 无能力偏好）。
        _tt_raw = (self.headers.get("x-task-type") or "").strip().lower()
        _tt_parts = [p.strip() for p in _tt_raw.split(",") if p.strip()]
        _task_type = _tt_parts[0] if _tt_parts else ""
        if _task_type not in ("", "content_create", "qc", "capture", "chat"):
            _task_type = ""
        _capability = (_tt_parts[1] if len(_tt_parts) > 1 else "") or \
                      (self.headers.get("x-capability") or "").strip().lower()
        if _capability not in CAPABILITY_AXES:
            if _capability and _capability not in _CAP_UNKNOWN_SEEN:
                _CAP_UNKNOWN_SEEN.add(_capability)
                log("🎯 忽略未知能力标签 %r（可选：%s）"
                    % (_capability, "/".join(CAPABILITY_AXES)))
            _capability = ""
        # 🔴 2026-10-10 20:35 Payload 大小护栏：>20MB 直接拒收 413
        #   症状：客户端传几十 MB base64 图片 → 路由器 OOM → 进程被杀
        #   策略：入口就拒，不让大 payload 进内存
        if n > MAX_PAYLOAD_BYTES:
            _stats["payload_too_large"] = _stats.get("payload_too_large", 0) + 1
            log("⚠️ Payload 过大 %d bytes（>%d）拒绝第 %d 次"
                % (n, MAX_PAYLOAD_BYTES, _stats["payload_too_large"]))
            self._send(413, json.dumps({
                "error": {"message": "Payload too large: %d bytes (max %d). "
                    "请压缩图片或缩短上下文。" % (n, MAX_PAYLOAD_BYTES),
                    "type": "invalid_request_error",
                    "code": "payload_too_large"}}))
            return
        if n > WARN_PAYLOAD_BYTES:
            log("📦 大 payload %d bytes (>= 5MB)" % n)
        try:
            payload = json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception as e:
            self._send(400, json.dumps({"error": {"message": "bad json: %s" % e}}))
            return
        stream = bool(payload.get("stream"))
        # 🔴 2026-10-08 09:05 全局 deadline：整个 _handle_post 生命周期共享 ROUTER_BUDGET
        #   流首块失败重试 dispatch 时沿用同一 deadline，防止无限重试拖死客户端
        overall_deadline = time.time() + ROUTER_BUDGET
        status, body, used = dispatch(payload, deadline_override=overall_deadline,
                                      task_type=_task_type, capability=_capability)
        if stream and hasattr(body, "read"):
            # 流式：先窥探首块，识破"200+HTML 拦截页"伪装的流
            # 🔴 2026-10-05：首块读取套 deadline 守护 —— 上游"建连后静默"时不再无限挂死
            # 🔴 2026-10-08 09:05：首块失败后重试 dispatch（排除静默模型），最多重试 2 次
            first = b""
            overall_excluded = set()
            first_success = False
            used_final_synth = None
            for _round in range(1 + ROUTER_RESTART_ROUNDS):
                if _round > 0:
                    # 🔴 2026-12-19 20:xx 额度耗尽型全灭熔断：3 轮重开治的是「瞬时静默」
                    #   （net/empty 短冷却，sleep 20s 有效）。但若全池是 quota/dead
                    #   当日末锁定（额度耗尽），sleep 20s 毫无意义，只会把请求拖到
                    #   客户端超时断开 → 用户看到「断开/假完成」。此时立即软着陆。
                    _qd, _qdiag = _pool_exhausted_by_quota()
                    if _qd:
                        log("🛑 重开熔断：额度耗尽型全灭（%s），跳过 %ds 休眠空转 -> 立即软着陆"
                            % (_qdiag, ROUTER_RESTART_SLEEP))
                        _synth_txt = ("⚠️ 中继：本轮全部模型额度已用尽（" + _qdiag
                                      + "），当日暂不可用。上下文已存档，请稍后或次日重发即可。")
                        self._send_sse_from_text(
                            json.dumps({"model": "failover/queue", "choices": [
                                {"message": {"content": _synth_txt}}]}, ensure_ascii=False),
                            "failover/queue")
                        return
                    log("🔄 中继：内层候选耗尽，自动重开第 %d/%d 轮（休眠 %ds 等池内冷却恢复）"
                        % (_round + 1, 1 + ROUTER_RESTART_ROUNDS, ROUTER_RESTART_SLEEP))
                    time.sleep(ROUTER_RESTART_SLEEP)
                    overall_deadline = time.time() + ROUTER_BUDGET
                    overall_excluded = set()
                    first_success = False
                    first = b""
                    status, body, used = dispatch(
                        payload, deadline_override=overall_deadline,
                        task_type=_task_type, capability=_capability)
                    if not (stream and hasattr(body, "read")):
                        if _round < ROUTER_RESTART_ROUNDS:
                            log("🔄 重开轮 dispatch 仍软着陆（%s），准备下一轮重新预算" % used)
                            continue
                        log("🔚 重开轮全部耗尽，回传 dispatch 软着陆正文（%s）" % used)
                        self._send_sse_from_text(body, used)
                        return
                for _attempt in range(3):
                    remaining = max(5, int(overall_deadline - time.time()))
                    # 🔴 2026-10-19 13:30 首块窗按模型分档（铁律 6：漏分档=走错超时档
                    #   被误杀）：推理模型慢思考起步 30s+ 常态 → 40s 窗；其余 20s。
                    #   预算不足时 remaining 自动压窗，不会拖死整体 deadline。
                    _ft_cap = (QUICK_FAIL_FIRST_TOKEN_REASONING
                               if used in REASONING_MODELS
                               else QUICK_FAIL_FIRST_TOKEN)
                    peek_timeout = max(5, min(_ft_cap, remaining))
                    if not (stream and hasattr(body, "read")):
                        # 🔴 2026-10-20 内层 dispatch 返回非流式软着陆正文（预算耗尽/
                        #   全梯队不可用/断网）→ 本轮回退，交外层决定重开或最终软着陆，
                        #   避免对字符串 body 调 .read 触发 AttributeError 走 except 分支。
                        log("⚠️ 内层 dispatch 返回非流式软着陆（%s），本轮回退" % used)
                        break
                    try:
                        rd = getattr(body, "read1", None)
                        if isinstance(body, _CffiStream):
                            # 🔴 2026-10-17 16:20 timeout 穿透：peek 的每轮读窗
                            #  （首读 20s / 确认读 5s / 静默档期）直接作为 _CffiStream
                            #  ._fill 的单次读上限；外层 _read_with_deadline 再 +5s
                            #  只兜异常悬挂。curl_cffi 与 urllib 响应都已包 _CffiStream
                            #  （16:35 回归修复：urllib 的 read1 无 timeout 参数）
                            def _read_fn(n, _t=None, _rd=rd):
                                return _rd(n, timeout=_t)
                        elif callable(rd):
                            def _read_fn(n, _t=None, _rd=rd):
                                return _rd(n)
                        else:
                            def _read_fn(n, _t=None, _body=body):
                                return _body.read(n)
                        _peek_t0 = time.time()   # 🔴 2026-10-16 19:30 首块耗时=流式 TTFT
                        # 🔴 2026-10-17 10:20 "等内容"peek（无缝切换的核心升级）：
                        #   旧逻辑"读到 256 字节即宣告成功"——三类故障因此漏过首检：
                        #    ① role帧+EOF（poolside 型：帧合法但零 content）
                        #    ② SSE error 帧（poolside 直连实证：200+{"error":{"message":
                        #       "ResourceExhausted..."}}——它自己也套了个 worker 池中继）
                        #    ③ 非 SSE 字节（nemotron-3-ultra 型假流）
                        #   旧结果：客户端先看到 200 空回复，再由 EOF 检测兜底 → 用户必须重发。
                        #   新逻辑：循环读到"有效信号"才交付——
                        #     · content>0 / tool_calls / reasoning>0 → 放行
                        #       （推理模型慢思考靠 reasoning 放行，铁律16：思考停顿 30-40s 常态）
                        #     · EOF/超时仍无信号 → 按 net/empty/server/hijack 换人，客户端零感知
                        import codecs as _codecs
                        _dec = _codecs.getincrementaldecoder("utf-8")("replace")
                        _peek_buf = b""
                        _acc = ""          # 增量解码后的未解析残文本（跨 read 累积，半帧留尾）
                        _cc = 0            # content 字符累计
                        _rc = 0            # reasoning 字符累计（流活着信号）
                        _ht = False        # tool_calls
                        _er = False        # SSE error 帧（200+错误帧签名）
                        _er_msg = ""
                        _eof = False
                        _perr = None       # 读取异常 reason
                        _first_byte_t = None
                        _got_bytes = False
                        _silence_started = False  # 已有字节后进入过静默等待（分档见下）
                        _silence_win = 0         # 当前静默窗时长（秒，按信号+模型类别）
                        _reasoning_hold = False    # 仅 reasoning 信号已见 → 处于有界持有
                        _peek_deadline = time.time() + peek_timeout
                        # 🔴 2026-10-18 21:30 cffi 通道硬顶判定（curl(28) 型空内容根治）：
                        #   AMD/Agnes 等 WAF 域名流式走 curl_cffi，libcurl LOW_SPEED_TIME=30s
                        #   硬顶——role 帧后静默交付 pump 必空（pump idle 30/45s > 30s 硬顶，
                        #   agnes-3.0-flash 20:55-21:03 六连死实证，用户侧看到
                        #   「该模型返回了空内容，已自动跳过」告警）。
                        #   硬顶通道上新策略：role 帧后静默窗满 → 判 empty 当场换人
                        #   （客户端尚未收到 200、零感知）；静默窗统一升 BIG 档
                        #   （25/28s 仍 < 30s 硬顶，换人必然发生在 curl(28) 之前）。
                        #   urllib 通道无此硬顶，维持「交付 + pump 宽松 idle」保护慢思考。
                        _cffi_hard_cap = bool(_host_needs_cffi(
                            (load_models().get(used) or {}).get("url", "")))
                        _big_win = _cffi_hard_cap or (used in REASONING_MODELS)
                        while True:
                            _left = _peek_deadline - time.time()
                            if _left < 1:
                                break
                            # 首读等满整个 peek 窗（旧语义：慢首字节模型不误杀，如 WAF
                            #   后建立连接 7-15s 才吐首字节）；已有字节后分流：
                            #   静默等待期等满档期（20s/8s），持有期确认读用 5s 短窗
                            #   （EOF=空响应无缝换人 / 静默=按信号分档，见下）
                            if not _got_bytes:
                                _sub_tmo = int(_left) + 1
                            elif _silence_started:
                                _sub_tmo = max(5, int(_left) + 1)
                            else:
                                _sub_tmo = 5
                            if isinstance(body, _CffiStream):
                                # 🔴 2026-10-17 16:20 timeout 穿透 + 16:55 urllib 也包
                                #   _CffiStream：两条传输通道统一 pending 等队语义，
                                #   读超时不置 eof、数据不丢、不并发撞车
                                _chunk, _rsn = _read_with_deadline(
                                    lambda n, _t=_sub_tmo: _read_fn(n, _t), 256,
                                    _sub_tmo + 5)
                            elif hasattr(body, "read1") or hasattr(body, "read"):
                                _chunk, _rsn = _read_with_deadline(_read_fn, 256,
                                                                   _sub_tmo + 5)
                            else:
                                # 软着陆 str 内容等不可读 body：直接判故障换人/收尾
                                _chunk, _rsn = None, "error: body 不可读（%s）" % type(body).__name__
                            # 🔴 2026-10-17 17:00 区分「真 EOF」与「读超时无数据」：
                            #   _CffiStream.read1 读超时也返 b''（fill 的 reader 未归队、
                            #   未置 _eof）——先翻译成 timeout 语义走下方静默分档，否则
                            #   slowstart 型「role 帧后静默→等 content」会被误判 EOF
                            #   换人（慢思考误杀回归实证）
                            if _chunk == b"" and isinstance(body, _CffiStream) \
                                    and not body._eof:
                                _chunk, _rsn = None, "timeout: %ds" % _sub_tmo
                            if _chunk is None:
                                if _rsn.startswith("error"):
                                    _perr = _rsn
                                    break
                                if _got_bytes:
                                    if not _silence_started:
                                        # 🔴 2026-10-17 16:40 首现静默按信号分档设窗：
                                        #   · reasoning 帧后静默（思考流中断）——端点异常
                                        #     签名（DeepSeek-V4-Flash@AMD 9/9 空流实证、
                                        #     glm-4.5-flash reasoning245字/content2字），
                                        #     等 REASONING_SILENCE_S（20s，与 WIDE idle
                                        #     对齐）；窗内来新 reasoning 帧则续等
                                        #   · role 帧后静默（思考尚未开始流式输出）——慢思考
                                        #     起步（glm-5.2 型思考停顿 30-40s，铁律16），
                                        #     短窗 SILENCE_CONFIRM_S（8s）后交付 pump，
                                        #     由泵流宽松 idle（REASONING 45s）接管
                                        # 🔴 2026-10-18 20:30 推理模型分档：27B 级大模型
                                        #   思考停顿常超 20s（11:43 误杀实证），且 cffi 通道
                                        #   libcurl 30s 硬顶——BIG 档 28s/25s 卡在硬顶前，
                                        #   保证换人发生在客户端看到 200 之前
                                        _silence_started = True
                                        if _rc > 0:
                                            # 🔴 2026-12-18 A 方案（萧康拍板）：思考帧流出后静默分支
                                            #   按通道三档取窗——根治 urllib 推理模型「纯思考无正文」误杀。
                                            #   · cffi 通道（libcurl 30s 硬顶）：REASONING_SILENCE_S_BIG(28s)，
                                            #     必须 <30s 保证换人发生在 curl:(28) 掐断之前。
                                            #   · urllib 推理模型：REASONING_SILENCE_S_URLLIB(45s)——sensenova
                                            #     双雄走 urllib 无硬顶，旧 28s 属 cffi 规则误伤（11:05-11:08
                                            #     事故 84% 空流来源），放宽到 45s 与 STREAM_IDLE_TIMEOUT_REASONING 对齐。
                                            #   · urllib 非推理模型：REASONING_SILENCE_S(20s)，维持原档。
                                            if _cffi_hard_cap:
                                                _silence_win = REASONING_SILENCE_S_BIG
                                            elif used in REASONING_MODELS:
                                                _silence_win = REASONING_SILENCE_S_URLLIB
                                            else:
                                                _silence_win = REASONING_SILENCE_S
                                        else:
                                            _silence_win = (SILENCE_CONFIRM_S_BIG
                                                            if _big_win
                                                            else SILENCE_CONFIRM_S)
                                        _peek_deadline = min(time.time() + _silence_win,
                                                             overall_deadline - 1)
                                        continue
                                    # 静默窗满（或持有到期经此出口）：_rc>0=端点异常
                                    # （走下方故障分类 empty 换人）；_rc=0=慢思考起步
                                    # （走下方交付条件，pump 宽松 idle 接管）
                                    break
                                break
                            if not _chunk:
                                _eof = True
                                break
                            _got_bytes = True
                            if _first_byte_t is None:
                                _first_byte_t = time.time()
                            _peek_buf += _chunk
                            _acc += _dec.decode(_chunk)
                            # 只解析完整帧（\n\n 分隔），残尾留到下轮防半行截断
                            if "\n\n" in _acc:
                                _parts = _acc.split("\n\n")
                                _acc = _parts.pop()
                                _batch = "\n\n".join(_parts)
                                _c2, _t2, _r2, _e2 = _sse_content_delta(_batch)
                                _cc += _c2; _ht = _ht or _t2; _rc += _r2
                                if _e2 and not _er:
                                    _er_msg = _batch[:150].replace("\n", " ")
                                _er = _er or _e2
                            if _cc > 0 or _ht or _er:
                                break
                            if _rc > 0:
                                # 🔴 2026-10-17 仅 reasoning 信号 → 有界持有（不立即交付）：
                                #   DeepSeek-V4-Flash 实证"思考帧发完即 EOF、content 0 字符"，
                                #   旧逻辑 rc>0 即放行 → 客户端先收 200 再收空回复，用户必须重发。
                                #   持有期等到：content/工具调用（放行）｜EOF（判 empty 无缝换人）｜
                                #   静默 5s 或持有到期（慢思考保护，交付让泵流宽松超时接管）。
                                #   持有窗同时受总预算 overall_deadline 约束，不超支。
                                # 🔴 2026-12-25 12:35 根治「持续流式思考被误判 empty」：
                                #   旧版只要出现一次 5s 读等待超时就把 _silence_started 置 True 且
                                #   **永不复位** → 之后即便 reasoning 帧源源不断涌来，持有窗到点时
                                #   仍按「_rc>0 且 _silence_started=True = 思考流中断(端点异常)」
                                #   判 empty → sensenova-6.8-flash / -lite 被熔断 119s → 视觉池
                                #   全灭（12-25 10:01/10:38/11:03 三连，日志「cc=0 rc=4146..5360
                                #   data行=386 超时有字节无有效信号」实锤）。
                                #   正解：静默态下又收到 reasoning 帧 = 流仍在推进 → 退出静默态，
                                #   并从此刻重新起算持有窗（12s）——到期走「慢思考交付 pump 接管」
                                #   而非判故障；真正断流的模型静默窗内无新帧，仍按 empty 换人。
                                _recovered_from_silence = _silence_started
                                _silence_started = False
                                if not _reasoning_hold:
                                    _reasoning_hold = True
                                    _peek_deadline = min(time.time() + REASONING_PEEK_HOLD_S,
                                                         overall_deadline - 1)
                                elif _recovered_from_silence:
                                    _peek_deadline = min(time.time() + REASONING_PEEK_HOLD_S,
                                                         overall_deadline - 1)
                        # ---- peek 结论分类（统一出口）----
                        # 🔴 2026-10-17 16:40 交付条件（EOF 一律换人，静默分档）：
                        #   · _cc>0/_ht            ：有效内容/工具调用 → 放行
                        #   · _rc>0 未静默          ：持有期 reasoning 帧流着到期（longthink
                        #                           型慢思考）→ 交付，pump 宽松 idle 接管
                        #   · _rc>0 静默过          ：思考流中断=端点异常 → 不交付，落故障
                        #                           分类 empty 无缝换人（DeepSeek-V4-Flash@AMD）
                        #   · _rc=0 静默过          ：role 帧后慢思考起步 → 交付，pump 接管
                        # 🔴 2026-10-18 21:30 例外：cffi 通道（libcurl 30s 硬顶）上
                        #   「_rc=0 静默过」不再交付——pump idle（30/45s）必然被 curl(28)
                        #   抢先，交付=客户端先收 200 再收空内容告警（agnes-3.0-flash 六连死
                        #   实证）。改为落故障分类 empty，在 peek 阶段就地换人（零感知）。
                        #   BIG 静默窗（25s）已给足慢起步机会，且 < 30s 硬顶保证换人在
                        #   curl(28) 之前发生；urllib 通道无硬顶，维持交付语义。
                        if _cc > 0 or _ht \
                                or (_rc > 0 and not _eof and not _silence_started) \
                                or (_silence_started and _rc == 0
                                    and not _cffi_hard_cap):
                            # 有效信号到达（或 role 帧后静默=慢思考）→ 交付；
                            # 首块即 EOF 时补 [DONE]，防客户端 SSE 解析器认为流"未完成"而卡住
                            first = _peek_buf
                            if _eof and b"[DONE]" not in _peek_buf:
                                first = _peek_buf + b"data: [DONE]\n\n"
                            first_success = True
                            # 🔴 2026-10-16 19:30 流式 TTFT 补记（建连→首字节真实耗时，
                            #   而非首 content 耗时——否则慢思考模型 TTFT 全失真）
                            _metrics_update_ttft(
                                used, (_first_byte_t or time.time()) - _peek_t0)
                            # 🔴 2026-10-18 21:30 交付诊断日志：静默死亡请求（之后无任何
                            #   日志）曾无法定位死于 peek 还是 pump——打一行交付标记，此后
                            #   若无「🚰 泵流开始」即可断定死在 send_response/write
                            #   （客户端已断开，traceback 被启动器 DEVNULL 吞掉）。
                            log("📤 peek 交付@%s（%d字节 cc=%d rc=%d ht=%s eof=%s 静默=%s）"
                                % (used, len(_peek_buf), _cc, _rc, _ht, _eof,
                                   _silence_started))
                            break
                        # ---- 以下均为故障：按类型 mark_fail + 重试 dispatch 或软着陆 ----
                        if _er:
                            _fk, _why = "server", "SSE error 帧（%s）" % (_er_msg or "(error)")
                        elif _eof and not _peek_buf:
                            _fk, _why = "net", "建连后立即 EOF（零字节）"
                        elif _eof and _peek_buf.lstrip()[:1] == b"<":
                            _fk, _why = "hijack", "响应是 HTML 拦截页（%d字节）" % len(_peek_buf)
                        elif _eof:
                            _fk, _why = "empty", "EOF 但无有效帧（%d字节）" % len(_peek_buf)
                        elif _peek_buf and _peek_buf.lstrip()[:1] == b"<":
                            _fk, _why = "hijack", "响应是 HTML 拦截页（%d字节）" % len(_peek_buf)
                        elif _peek_buf:
                            # 🔴 2026-10-18 20:30 日志防误导：旧文案"无有效信号"不打印
                            #   _rc/_cc 实际值——reasoning 帧后静默窗满（_rc>0）也落此分支，
                            #   显示"无信号"会误导排查方向（Qwen3.8-27B 11:43 实证）。
                            #   现补真实计数 + data 行数 + 样本，一箭三雕：
                            #   定位帧格式问题 / 空帧轰炸 / 思考停顿误杀
                            _dl = _peek_buf.count(b"data:")
                            _fk, _why = "empty", "超时有字节无有效信号（%d字节 data行=%d cc=%d rc=%d ht=%s er=%s%s）" % (
                                len(_peek_buf), _dl, _cc, _rc, _ht, _er,
                                " 样本=%s" % _peek_buf[:200].decode("utf-8", "replace").replace("\n", "\\n")[:150]
                                if len(_peek_buf) > 4096 else "")
                        elif _perr:
                            _fk, _why = "net", "读取异常 %s" % _perr
                        else:
                            _fk, _why = "net", "首块超时 %ds（建连后静默）" % peek_timeout
                        log("⚠️ 流首块无效@%s -> %s（%s）-> %s"
                            % (used, _fk, _why, "重试 dispatch" if _attempt < 2 else "软着陆"))
                        mark_fail(used, _fk)
                        _stats["fails"] += 1
                        _stats["switches"] += 1
                        overall_excluded.add(used)
                        if _attempt < 2:
                            try:
                                body.close()
                            except Exception:
                                pass
                            # 重试 dispatch：排除已故障模型，沿用 overall_deadline
                            status, body, used = dispatch(
                                payload, excluded=overall_excluded,
                                deadline_override=overall_deadline,
                                task_type=_task_type, capability=_capability)
                            continue
                        # 🔴 2026-10-20 自动重开：内层 3 候选全失败，若还有重开轮则 break 退内层
                        #   交给外层重开；仅最后一圈才软着陆。
                        if _round < ROUTER_RESTART_ROUNDS:
                            log("⚠️ 流首块无效@%s -> %s（%s）-> 内层耗尽，将进行第 %d 次重开（共 %d 次）"
                                % (used, _fk, _why, _round + 1, ROUTER_RESTART_ROUNDS))
                            break
                        synth = {
                            "model": used, "choices": [{"message": {"content":
                                "⚠️ 中继：连续多个模型返回无效响应（空流/错误帧/静默），已自动跳过。请重发即可。"}}],
                        }
                        self._send_sse_from_text(json.dumps(synth, ensure_ascii=False), used)
                        return
                    except Exception as e:
                        log("流首块读取失败@%s: %s" % (used, e))
                        overall_excluded.add(used)
                        if _attempt < 2:
                            try:
                                body.close()
                            except Exception:
                                pass
                            status, body, used = dispatch(
                                payload, excluded=overall_excluded,
                                deadline_override=overall_deadline,
                                task_type=_task_type, capability=_capability)
                            continue
                        break
                # ---- 内层候选循环结束（仍在自动重开外层循环内）----
                if first_success:
                    sniff = (first or b"").lstrip()[:24].lower()
                    if sniff.startswith(b"<!doctype") or sniff.startswith(b"<html") or sniff.startswith(b"<head"):
                        log("⚠️ 流式响应实为 HTML 拦截页@%s -> 标记 hijack（排除后准备自动重开）" % used)
                        mark_fail(used, "hijack")
                        overall_excluded.add(used)
                        first_success = False
                        if _round < ROUTER_RESTART_ROUNDS:
                            log("🔄 拦截页模型已排除，将进行第 %d 次重开（共 %d 次）" % (_round + 1, ROUTER_RESTART_ROUNDS))
                            continue
                        used_final_synth = ("⚠️ 中继：该模型网关返回了拦截页（非真实回复），已自动跳过。请稍后重发。", used)
                    else:
                        break
                if _round < ROUTER_RESTART_ROUNDS:
                    log("🔄 中继：第 %d/%d 轮未取到有效首块，准备自动重开" % (_round + 1, 1 + ROUTER_RESTART_ROUNDS))
                    continue
                if used_final_synth is None:
                    used_final_synth = ("⚠️ 中继：全部候选建连后迟迟不吐字（疑似网关静默），已自动跳过。请重发即可。", used)
            # ---- 自动重开外层循环结束 ----
            if not first_success:
                _txt, _mu = used_final_synth or ("⚠️ 中继：全部候选建连后迟迟不吐字（疑似网关静默），已自动跳过。请重发即可。", used)
                synth = {
                    "model": _mu, "choices": [{"message": {"content": _txt}}],
                }
                self._send_sse_from_text(json.dumps(synth, ensure_ascii=False), _mu)
                return
            # 正常流：把上游 SSE 原样泵给调用方
            self.send_response(status if 200 <= status < 300 else 200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True   # 泵完即关，明确标记流结束，避免客户端空等
            _req_t0 = time.time()   # 🔴 2026-10-21 续流总时长基准（540s 硬闸）
            # 🔴 2026-11-03 视觉请求续流额度 2→4：视觉任务 token 量/思考链更长，
            #   单条 240s 硬顶砍断后需要更多续流兜底（纯文本维持 2 次防文本流拖死）。
            _is_visual_req = analyze_payload(payload)["has_multimodal"]
            _cont_left = ROUTER_STREAM_CONTINUE_MAX_VISUAL if _is_visual_req else ROUTER_STREAM_CONTINUE_MAX
            if _is_visual_req:
                log("🖼 视觉请求续流额度放宽 %d -> %d"
                    % (ROUTER_STREAM_CONTINUE_MAX, ROUTER_STREAM_CONTINUE_MAX_VISUAL))
            _cont_used = 0
            _splice_failed = False  # 🔴 2026-12-18 接驳后新流首帧即败 标记（假完成根因）
            _cont_texts = []        # 已交付 content 文本（续流请求携带）
            _reason_texts = []      # 已交付 reasoning_content（推理模型思考中途中断的证据）
            while True:
                got_first = False
                terminated_by = ""
                pump_start = time.time()   # 🔴 2026-10-16 预置：finally 里记砍断耗时要用，防未进 try 就引用
                # 🔴 2026-10-17 10:00 流式 content 累计（空响应检测）：逐帧统计
                #   delta.content 字符数；自然 EOF 时 <2 字符且无 tool_calls → 判空响应。
                #   抓住"合法 SSE 帧（role+[DONE]）但零内容"型假流（poolside 实测）。
                _sse_buf = b""
                _content_chars = 0
                _has_tools = False
                _saw_error = False   # 🔴 2026-10-17 10:20 泵流期见到 SSE error 帧（poolside 型 200+错误帧）
                _saw_done = False    # 🔴 2026-10-18 21:30 [DONE] 追踪（截断检测，见下方 EOF 分支）
                _done_scan = b""     # 滚动窗口（防 [DONE] 跨 chunk 边界漏记）
                try:
                    if first:
                        self.wfile.write(first)
                        got_first = True
                        _txt0 = first.decode("utf-8", "replace")
                        _cc0, _ht0, _rc0, _er0 = _sse_content_delta(_txt0)
                        _t0 = _sse_collect_text(_txt0)
                        if _t0:
                            _cont_texts.append(_t0)
                        _tr0 = _sse_collect_text(_txt0, field="reasoning")
                        if _tr0:
                            _reason_texts.append(_tr0)
                        _content_chars += _cc0
                        _has_tools = _has_tools or _ht0
                        _saw_error = _saw_error or _er0
                        if b"[DONE]" in first:
                            _saw_done = True
                    pump_start = time.time()
                    # 🔴 2026-10-19 20:50 累计静默计时基准：单次读无数据 ≠ 流死了
                    #   （curl read timeout / peek 遗留 pending 短窗超时都只是"这次没等到"），
                    #   按「距最后有效数据的累计时长」判定 idle（铁律 16：推理停顿 30-150s 常态）
                    _last_data_t = time.time()
                    # 🔴 2026-10-18 21:30 泵流开始标记：与「📤 peek 交付」配对，静默死亡
                    #   请求（两标记之间有断档）即可定位死在 send_response/首写
                    log("🚰 泵流开始@%s（首块 %d 字节）" % (used, len(first or b"")))
                    while True:
                        # 🔴 2026-10-05：泵流两重守护 ——
                        #   ① 硬顶：整条流超过 STREAM_HARD_CEILING 秒即收尾（防超长拖死）
                        #   ② 空闲：相邻块间隔超过阈值即判定上游静默，收尾
                        #       · 首块未到（got_first=False）用严格超时（防建连后静默）
                        #       · 首块已到（got_first=True）用宽松超时（模型已开始推理，给足思考时间）
                        # 🔴 2026-10-13 12:10 假完成根治：有首块时统一用 WIDE（30s），不用 FAST（20s）
                        #   根因：got_first=True 说明模型已开始推理，后续停顿是正常的思考间隙
                        #   旧逻辑：多任务+有首块+非推理模型 → FAST=20s → 模型思考中被误判超时
                        #   新逻辑：有首块 → 推理模型用 REASONING(45s)，其他用 WIDE(30s)
                        #   只有无首块时才用 FAST（防建连后网络静默）
                        # 🔴 2026-10-19 13:30 硬顶分档：推理模型 240s（慢思考+长输出
                        #   完整回复 200s+ 常态，120s 平砍已误杀 4 次——含用户截图那次
                        #   Qwen3.8-Flash-Next 复杂任务 121s 仍在流）；其余维持 120s。
                        _ceiling = (STREAM_HARD_CEILING_REASONING
                                    if used in REASONING_MODELS
                                    else STREAM_HARD_CEILING)
                        if time.time() - pump_start > _ceiling:
                            log("⏱ 流式硬顶 %ds 到@%s -> 主动收尾" % (_ceiling, used))
                            terminated_by = "ceiling"
                            break
                        if not got_first:
                            # 无首块 - 严格（防建连后网络静默）
                            if _active_tasks >= MULTI_TASK_THRESHOLD:
                                idle_lim = STREAM_IDLE_TIMEOUT_FAST  # 20s 多任务快速检测
                            else:
                                idle_lim = STREAM_IDLE_TIMEOUT  # 25s 单任务
                        else:
                            # 有首块 - 宽容（模型已开始推理，停顿是正常的思考间隙）
                            if used in REASONING_MODELS:
                                idle_lim = STREAM_IDLE_TIMEOUT_REASONING  # 45s 推理模型
                            else:
                                idle_lim = STREAM_IDLE_TIMEOUT_WIDE  # 30s 统一宽档
                        # 🔴 2026-10-17 16:55 读路径统一：curl_cffi 与 urllib 流式响应
                        #   都已包 _CffiStream（fill 锁 + pending 等队 + slot 实例化，
                        #   数据不丢）；裸 read1/read 仅作防御，str（软着陆）直接收尾
                        _pread = getattr(body, "read1", None)
                        if isinstance(body, _CffiStream):
                            chunk, _r = _read_with_deadline(
                                lambda n, _t=idle_lim: _pread(n, timeout=_t),
                                4096, idle_lim + 5)
                        elif hasattr(body, "read"):
                            chunk, _r = _read_with_deadline(body.read, 4096, idle_lim)
                        else:
                            chunk, _r = b"", "soft-landing 内容直出"
                        if chunk is None:
                            # 🔴 2026-10-19 20:50 单次读无数据 ≠ 中断：累计静默未到
                            #   idle_lim 就 continue 续等（可能是 peek 遗留 pending 的
                            #   短窗超时，连接未死、模型还在思考）
                            if time.time() - _last_data_t <= idle_lim:
                                continue
                            log("⏳ 流式空闲 %ds 无数据@%s (got_first=%s active=%d reason=%s) -> 判定上游静默，收尾"
                                % (idle_lim, used, got_first, _active_tasks, _r))
                            terminated_by = "idle"
                            break
                        if not chunk:
                            # 🔴 2026-10-17 17:00 区分「真 EOF」与「读超时」：
                            #   _CffiStream.read 超时返 b'' 且未置 _eof（reader 未归队）
                            #   ——按 idle 收尾（单次读上限已到），不当成泵完
                            if isinstance(body, _CffiStream) and not body._eof:
                                # 🔴 2026-10-19 20:50 同上：单次读超时不当场中断，
                                #   累计静默 > idle_lim 才收尾（续等机制，治 sensenova
                                #   20:28:06 型「37s pending 超时被当 EOF 假截断」）
                                if time.time() - _last_data_t <= idle_lim:
                                    continue
                                log("⏳ 流式空闲 %ds 无数据@%s (got_first=%s active=%d reason=read-timeout) -> 判定上游静默，收尾"
                                    % (idle_lim, used, got_first, _active_tasks))
                                terminated_by = "idle"
                                break
                            # 🔴 2026-10-16 19:30 自然 EOF=正常泵完，补记端到端时长
                            #   （dispatch 侧的 mark_ok elapsed 只是建连时间，慢性子流式模型
                            #     会靠这个 dur 记录沉底）
                            _metrics_update_dur(used, time.time() - pump_start)
                            # 🔴 2026-10-17 10:00 空响应判定：帧合法（过了 peek 假流检测）
                            #   但全程零 content —— 前端收到空回复显示"未知错误暂无响应"。
                            if _content_chars < 2 and not _has_tools:
                                log("⚠️ %s 流式空响应：泵完但 content 累计 %d 字符（无 tool_calls）"
                                    " -> 判 empty 熔断" % (used, _content_chars))
                                terminated_by = "empty"
                            elif not _saw_done:
                                # 🔴 2026-10-18 21:30 截断判定：自然 EOF 但全程没见过
                                #   [DONE] = 流被上游硬切（cffi curl(28) 静默死亡型：
                                #   agnes-3.0-flash 20:56/21:01 实证——role+部分 content
                                #   后 30s 静默被 libcurl LOW_SPEED 砍断，泵流走到自然 EOF、
                                #   content≥2 逃过旧空响应检测 → 无 [DONE]、无熔断、无日志，
                                #   客户端 SSE 解析器干等"未完成" → 前端报错/重试堆积）。
                                #   处理：判 stream_idle 熔断 + 补发 [DONE] + 明确告知中断。
                                log("⚠️ %s 流被截断：EOF 但全程无 [DONE]（content %d 字符）"
                                    " -> 判 stream_idle 熔断 + 补发 [DONE]"
                                    % (used, _content_chars))
                                terminated_by = "truncated"
                            break
                        got_first = True
                        self.wfile.write(chunk)
                        self.wfile.flush()
                        _last_data_t = time.time()   # 🔴 2026-10-19 20:50 累计静默基准刷新
                        # 🔴 2026-10-18 21:30 [DONE] 滚动窗口追踪（跨 chunk 边界安全）
                        _done_scan = (_done_scan + chunk)[-16:]
                        if b"[DONE]" in _done_scan:
                            _saw_done = True
                        # 🔴 2026-10-17 10:00 逐帧累计 content（只解析完整行，半行留缓冲）
                        _sse_buf += chunk
                        if b"\n" in _sse_buf:
                            _parts = _sse_buf.split(b"\n")
                            _sse_buf = _parts.pop()
                            _txt1 = b"\n".join(_parts).decode("utf-8", "replace")
                            _cc, _ht, _rc, _er = _sse_content_delta(_txt1)
                            _tc = _sse_collect_text(_txt1)
                            if _tc:
                                _cont_texts.append(_tc)
                            _trc = _sse_collect_text(_txt1, field="reasoning")
                            if _trc:
                                _reason_texts.append(_trc)
                            _content_chars += _cc
                            _has_tools = _has_tools or _ht
                            _saw_error = _saw_error or _er
                except Exception as e:
                    log("流中断@%s: %s" % (used, e))
                    terminated_by = "error"
                    if not got_first:
                        _splice_failed = True   # 🔴 2026-12-18 接驳后首帧即败（客户端断连）
                finally:
                    # 🔴 2026-10-06 12:44 关键修复：非正常收尾（idle/ceiling）必须熔断模型！
                    #   旧逻辑只补 [DONE] 让客户端"以为成功"，但正文被截断 → 任务卡住不推进。
                    #   多任务场景下更致命：每个卡住的 sensenova 请求都占线程 45s，堆积后
                    #   所有后续请求都要排队等 → WorkBuddy 看到"一堆任务同时不动"。
                    #   现在 idle/ceiling 即标记 stream_idle 冷却（60s 起指数翻倍），
                    #   后续请求直接绕开该模型走下一个候选。
                    if terminated_by in ("idle", "ceiling", "truncated"):
                        try:
                            # 🔴 2026-10-16 13:30 把砍断前的在途耗时记入 dur EWMA：
                            #   慢性子 120s ceiling 砍断不再"无惩罚"，砍一次即沉底
                            _stream_elapsed = time.time() - pump_start
                            mark_fail(used, "stream_idle", elapsed=_stream_elapsed)
                            log("🔁 %s 流式中断(%s) -> 熔断冷却换人（在途 %.0fs 计入慢惩罚）"
                                % (used, terminated_by, _stream_elapsed))
                        except Exception as e_mark:
                            log("标记 stream_idle 失败@%s: %s" % (used, e_mark))
                    elif terminated_by == "empty":
                        # 🔴 2026-10-17 10:00 流式空响应：帧合法但零 content。
                        #   熔断 [empty]（渐进冷却）+ dur 记账，让该模型快速沉底。
                        # 🔴 2026-10-17 10:20 若泵流期见到 SSE error 帧（poolside 型
                        #   200+{"error":...}），按 server 熔断更准（计入厂商聚合）。
                        try:
                            mark_fail(used, "server" if _saw_error else "empty",
                                      elapsed=time.time() - pump_start)
                        except Exception as e_mark:
                            log("标记 empty 失败@%s: %s" % (used, e_mark))

                # ---- 续流判定：truncated/idle/ceiling 时自动重新 dispatch，新流拼进
                #   同一条客户端 SSE（tool_call 断片不可续，保持原收尾提示）。
                #   🔴 2026-10-22 双模式：旧版只看已交付正文（≥16字符），推理模型在
                #   thinking 阶段被砍时正文恒为 0，全部被静默跳过（实证：11:32 DeepSeek
                #   2462字符截断、11:17/12:06 sensenova idle、11:34 Qwen ceiling）。
                #   现分两路（"empty" 只在 reanswer 路可达——正文恒为 0 走不到 splice）：
                #     · splice   ：正文 ≥2 字符 → 携带正文 + "从中断处续写"
                #     · reanswer ：正文为空但已交付 reasoning ≥50 字符 → 重新作答
                #   每次不续都留"⏸ 续流跳过"日志说明原因，不再静默跳过。
                _cont_mode = ""
                if (terminated_by in ("truncated", "idle", "ceiling", "empty")
                        and got_first and not _saw_error and not _splice_failed
                        and _cont_left > 0 and time.time() - _req_t0 < 540):
                    _has_partial = len("".join(_cont_texts))
                    _has_reason = len("".join(_reason_texts))
                    if _has_tools:
                        log("⏸ 续流跳过@%s（含 tool_calls，断片不可续，原因=%s）"
                            % (used, terminated_by))
                    elif _has_partial >= 2:
                        _cont_mode = "splice"
                    elif _has_reason >= 50:
                        _cont_mode = "reanswer"
                    else:
                        log("⏸ 续流跳过@%s（已交付过少：正文 %d / 思考 %d 字符，原因=%s）"
                            % (used, _has_partial, _has_reason, terminated_by))
                _cont_will = False
                if _cont_mode and _cont_left > 0:
                    _cont_left -= 1
                    _cont_used += 1   # 发起即计数：成功失败都算一次续传尝试
                    _partial = "".join(_cont_texts)
                    _partial_reason = "".join(_reason_texts)
                    _cp = dict(payload) if isinstance(payload, dict) else {}
                    _cm = list(_cp.get("messages") or [])
                    if _cont_mode == "splice":
                        _cm.append({"role": "assistant", "content": _partial})
                        _cm.append({"role": "user", "content":
                                    "上面的回复因网络中断没有输出完。请从中断处直接无缝续写剩余内容："
                                    "不要重复已有内容，不要重新开头，不要任何说明，直接续写。"})
                    else:
                        _cm.append({"role": "user", "content":
                                    "（系统说明：上一次回复在思考阶段被网络中断，尚未输出结论。"
                                    "请重新作答，直接给出完整的最终答案，不要重复思考过程。）"})
                    _cp["messages"] = _cm
                    log("🔗 续流启动@%s（模式=%s，正文 %d 字符/思考 %d 字符，原因=%s，剩余额度 %d）"
                        % (used, _cont_mode, len(_partial), len(_partial_reason),
                           terminated_by, _cont_left))
                    # 🔴 2026-12-19 修复「假换人」：旧代码日志写"-> 换人"却直接走收尾，
                    #   dispatch 只拿一个候选，首块空头即放弃，剩余续流额度白白浪费
                    #   （实证 10:45 sensenova 空头后还剩 1 次额度就收尾、11:21/32/37/44 同死法）。
                    #   现：一次续流（额度 _cont_left 已扣 1，不重复扣）内最多试 _CONT_CAND_MAX 个候选，
                    #   空头/不可用候选加入本地 excluded 让 dispatch 真避开，全部失败才走收尾提示。
                    _cont_cand_tries = 0
                    _CONT_CAND_MAX = 4
                    _cont_excluded = set(overall_excluded or ())
                    while True:
                        _cont_cand_tries += 1
                        _cu = None
                        _cb = None
                        _ok = False
                        try:
                            _cs, _cb, _cu = dispatch(_cp, excluded=_cont_excluded,
                                                     deadline_override=time.time() + 60,
                                                     task_type=_task_type, capability=_capability)
                            _ok = hasattr(_cb, "read") and 200 <= _cs < 300
                            if _ok:
                                _cfirst = b""
                                try:
                                    if isinstance(_cb, _CffiStream):
                                        _cpread = getattr(_cb, "read1", None)
                                        _cfirst, _cr = _read_with_deadline(
                                            lambda n, _t=15: _cpread(n, timeout=_t), 4096, 20)
                                    else:
                                        _cfirst, _cr = _read_with_deadline(_cb.read, 4096, 20)
                                except Exception:
                                    _cfirst = b""
                                _ce0, _ct0, _crr0, _cerr = _sse_content_delta(
                                    (_cfirst or b"").decode("utf-8", "replace"))
                                _csniff = (_cfirst or b"").lstrip()[:24].lower()
                                _empty_first = bool(_cfirst) and (not _cerr) and (not _ct0) and (_ce0 == 0) and (_crr0 == 0)
                                if (not _cfirst or _cerr
                                        or _csniff.startswith(b"<!doctype")
                                        or _csniff.startswith(b"<html")
                                        or _csniff.startswith(b"<head")
                                        or _empty_first):
                                    _ok = False
                                    if _empty_first:
                                        log("⚠️ 续流空头候选@%s（首块 %d 字节无 content/无 tool/无 reasoning）-> 换人重试 %d/%d"
                                            % (_cu, len(_cfirst), _cont_cand_tries, _CONT_CAND_MAX))
                        except Exception as _cex:
                            _ok = False
                            log("⚠️ 续流异常@%s: %s -> 换人重试 %d/%d"
                                % (_cu or used, _cex, _cont_cand_tries, _CONT_CAND_MAX))
                        if _ok:
                            _cont_will = True
                            try:
                                body.close()
                            except Exception:
                                pass
                            first = _cfirst
                            body = _cb
                            used = _cu
                            got_first = False
                            terminated_by = ""
                            pump_start = time.time()
                            _sse_buf = b""
                            _content_chars = 0
                            _has_tools = False
                            _saw_error = False
                            _saw_done = False
                            _done_scan = b""
                            log("🔗 续流接驳成功@%s（第 %d 个候选，新首块 %d 字节）"
                                % (_cu, _cont_cand_tries, len(_cfirst)))
                            break
                        # 候选不可用：排除它再换；候选次数用尽或总时长到 540s 才真正收尾
                        try:
                            if _cb is not None:
                                _cb.close()
                        except Exception:
                            pass
                        if _cu:
                            _cont_excluded.add(_cu)
                        if (_cont_cand_tries >= _CONT_CAND_MAX
                                or time.time() - _req_t0 >= 540):
                            log("⚠️ 续流 %d 个候选均不可用（末位=%s）-> 走收尾提示"
                                % (_cont_cand_tries, _cu or used))
                            break
                if _cont_will:
                    continue

                # 🔴 2026-10-05 修复：非正常收尾（idle/ceiling/error）时必须主动补发一个"完成 chunk + [DONE]"，
                #   否则 OpenAI 客户端解析器认为流"未完成" -> 表现为"任务卡住不推进"。
                #   正常收尾（读到空 chunk = 上游自然结束）通常已含 [DONE]，无需重复。
                # 🔴 2026-10-17 10:00 empty 也补发：空响应场景客户端必须看到明确提示，
                #   而不是无声收到零内容显示"未知错误暂无响应"。
                # 🔴 2026-10-18 21:30 truncated 也补发：curl(28) 砍断的流必须补
                #   [DONE]（客户端解析器一直在等结束标志）+ 明确告知"回复被中断"。
                if terminated_by in ("idle", "ceiling", "error", "empty",
                                     "truncated") and (got_first or _splice_failed):
                    try:
                        if terminated_by == "empty":
                            _notice_txt = " ⚠️ [中继] 该模型返回了空内容，已自动跳过，请重发即可。"
                        elif terminated_by == "truncated":
                            _notice_txt = " ⚠️ [中继] 该模型回复被中断（未收到结束标志），已自动跳过，请重发即可。"
                        else:
                            _notice_txt = " ⚠️ [中继] 上游流中断，已保留已完成部分。"
                        _cont_suffix = (("（已自动续传 %d 次仍未完成，建议重发）" % _cont_used)
                                         if _cont_used else "")
                        # 🔴 2026-12-18 tool_call 闭合帧：本流已交付 tool_calls 片段（_has_tools）
                        #   却因截断/断连收尾时，必须补 finish_reason="tool_calls" 的闭合帧，
                        #   而非 finish_reason="stop"。否则客户端（WorkBuddy）拿到未闭合的
                        #   tool_calls 块 + 结束标志 -> 误判「Stream ended mid-tool-call」假完成。
                        _close_finish = "tool_calls" if _has_tools else "stop"
                        notice = json.dumps({
                            "model": used,
                            "choices": [{
                                "index": 0,
                                "delta": {"content": _notice_txt + _cont_suffix},
                                "finish_reason": _close_finish,
                            }],
                        }, ensure_ascii=False)
                        self.wfile.write(("data: %s\n\ndata: [DONE]\n\n" % notice).encode("utf-8"))
                        self.wfile.flush()
                        log("🔚 已补发 [DONE] 收尾（原因=%s，模型=%s）" % (terminated_by, used))
                    except Exception as e2:
                        log("补发 DONE 失败@%s: %s" % (used, e2))
                break
        elif stream:
            # 请求了流式，但拿到的是兜底/错误 JSON（字符串）-> 包装成 SSE，避免"无响应"
            log("响应(SSE兜底) status=%s model=%s" % (status, used))
            self._send_sse_from_text(body, used)
        else:
            log("响应 status=%s model=%s" % (status, used))
            self._send(status, body)


def _port_already_served() -> bool:
    """启动前探测端口是否已有健康实例在服务，是则返回 True（调用方应退出）。

    🔴 2026-10-17 13:11 实证：Windows 上 ThreadingHTTPServer 默认
       allow_reuse_address=1（SO_REUSEADDR），两个进程可同时 LISTEN 同一端口，
       入连接被随机分发 → 新旧代码随机服务 + .failover_health.json 双写损坏 +
       日志交错。当天 13:11 旧看门狗"重启"就实际叠成了双实例（3968+39576）。
       对策：任何启动路径（看门狗/手动/Startup vbs）先探 /health，
       已有实例能应答 → 本实例立即退出，从根上杜绝叠罗汉。
    """
    try:
        req = urllib.request.Request("http://127.0.0.1:%d/health" % PORT, method="GET")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=2) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
            pid = (data.get("router") or {}).get("pid")
            log("⛔ 启动中止：127.0.0.1:%d 已有实例在服务（PID=%s），本实例退出防叠罗汉"
                % (PORT, pid))
            return True
    except Exception:
        return False


def main():
    # 🔴 2026-12-24 10:15 修复：_PROMO_DAILY_PERSIST 必须在 main 内声明 global，
    #   否则下方 `_PROMO_DAILY_PERSIST = True` 只是 main 的局部变量 → 模块全局恒为 False
    #   → _promo_daily_save_locked() 永远跳过写盘 → 额度计数只在内存涨、重启即归零
    #   → 已用尽的免费模型「复活」继续撞额度（有转积分真扣钱风险）。
    global _PROMO_DAILY_PERSIST
    # 🔴 2026-10-17 双实例防护第一关：端口已被健康实例占用则直接退出
    if _port_already_served():
        return
    # 🔴 2026-10-10 20:35 启动自检（失败会打警告但不阻塞启动）
    _startup_self_check()
    # 先把落盘的熔断记录捞回来：登录自启/重启后不会"复活第一枪"再去撞已欠费模型
    restored = _load_health()
    _dead_catalog_load()     # 🔴 2026-12-24 通道二：恢复 404/410 下架墓碑（跨天不复活）
    _promo_daily_load()      # 🔴 2026-12-24：限免额度计数跨重启恢复（防重复消耗/误计费）
    _PROMO_DAILY_PERSIST = True   # 仅服务实例开放写盘；离线 import/诊断永不覆盖生产计数
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    log("failover_router 启动: http://127.0.0.1:%d/v1/chat/completions  队列目录=%s  PID=%d 已恢复熔断记录=%d条"
        % (PORT, QUEUE_DIR, os.getpid(), restored))
    log("代理策略=直连绕过 | 单请求超时=%ds | 总预算=%ds | 断网连击=%d | 出网探针=%s"
        % (REQ_TIMEOUT, ROUTER_BUDGET, NET_BREAK_THRESHOLD, "通" if gateway_alive() else "不通"))
    log("并发护栏：全局=%d 厂商=%d 单模型=%d | Payload 上限=%dMB"
        % (MAX_GLOBAL_CONCURRENT, MAX_PER_VENDOR, MAX_CONCURRENT_PER_MODEL, MAX_PAYLOAD_BYTES // 1024 // 1024))
    if HAS_CFFI:
        log("传输层=urllib + curl_cffi | 浏览器指纹=%s | WAF 域名走指纹=%s"
            % (_cffi_impersonate(), ",".join(CFFI_HOSTS) or "(无)"))
    else:
        log("⚠️ curl_cffi 未安装：被 WAF 按指纹拦截的域名（如 AMD）将不可用。"
            "装法：<venv>/Scripts/python.exe -m pip install curl_cffi")
    # 🔴 2026-10-10 20:35 后台守护线程：日志/队列/备份/磁盘 周期清理
    _start_maintenance_daemon()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("手动停止")


# ==================== 🔴 2026-10-10 20:35 可靠性硬化套件 ====================

def _startup_self_check():
    """启动自检：依赖/端口/磁盘/关键文件，出问题打警告但不阻塞启动。"""
    import shutil
    # 1) 关键文件
    for p in (MODELS_FILE,):
        if not os.path.exists(p):
            print("[SELF-CHECK] ❌ 缺失关键文件：%s" % p)
    # 2) 磁盘空间（<500MB 告警）
    try:
        disk = shutil.disk_usage(os.path.dirname(LOG_FILE) or ".")
        free_mb = disk.free // (1024 * 1024)
        if free_mb < 500:
            print("[SELF-CHECK] ⚠️ 磁盘剩余 %d MB (<500MB)，日志/队列写入可能失败" % free_mb)
    except Exception:
        pass
    # 3) 目录可写
    for d in (QUEUE_DIR, os.path.dirname(HEALTH_FILE) or "."):
        try:
            test_file = os.path.join(d, ".write_test_%d" % os.getpid())
            with open(test_file, "w") as f:
                f.write("ok")
            os.remove(test_file)
        except Exception as e:
            print("[SELF-CHECK] ⚠️ 目录不可写 %s: %s" % (d, e))
    # 3.5) 🔴 P0-3 幽灵条目双向校验（引用存在性）
    try:
        ghosts = ghost_entries()
        if ghosts:
            print("[SELF-CHECK] ❌ 幽灵条目 %d 个（梯队/兜底链引用但 models.json 缺失 → 静默跳过=路由空洞）：%s"
                  % (len(ghosts), "; ".join("%s@%s" % (g[0], g[1]) for g in ghosts[:12])))
        else:
            print("[SELF-CHECK] ✅ 模型引用一致性：梯队/兜底链 ↔ models.json，0 幽灵条目")
    except Exception as e:
        print("[SELF-CHECK] ⚠️ 幽灵条目校验失败: %s" % e)
    # 4) 队列目录存在
    if not os.path.isdir(QUEUE_DIR):
        try:
            os.makedirs(QUEUE_DIR, exist_ok=True)
            print("[SELF-CHECK] 已创建队列目录：%s" % QUEUE_DIR)
        except Exception as e:
            print("[SELF-CHECK] ⚠️ 无法创建队列目录 %s: %s" % (QUEUE_DIR, e))


def _cleanup_queue_expired(max_age_h=72):
    """清理队列：>72h 的 .json 归档到 _done，_done 里 >7d 的直接删。"""
    if not os.path.isdir(QUEUE_DIR):
        return
    import shutil
    now = time.time()
    max_age_s = max_age_h * 3600
    done_dir = os.path.join(QUEUE_DIR, "_done")
    try:
        os.makedirs(done_dir, exist_ok=True)
    except Exception:
        return
    # 归档过期队列
    moved = 0
    for fname in os.listdir(QUEUE_DIR):
        if not fname.startswith("task_") or not fname.endswith(".json"):
            continue
        fpath = os.path.join(QUEUE_DIR, fname)
        try:
            if os.path.isfile(fpath) and (now - os.path.getmtime(fpath)) > max_age_s:
                dst = os.path.join(done_dir, fname)
                if not os.path.exists(dst):
                    os.replace(fpath, dst)
                    moved += 1
        except Exception:
            continue
    # 清理 _done 里 >7d 的
    removed = 0
    for fname in os.listdir(done_dir):
        fpath = os.path.join(done_dir, fname)
        try:
            if os.path.isfile(fpath) and (now - os.path.getmtime(fpath)) > 7 * 3600 * 24:
                os.remove(fpath)
                removed += 1
        except Exception:
            continue
    if moved or removed:
        print("[GC-QUEUE] 归档 %d 个过期队列，清理 %d 个 done 文件" % (moved, removed))


def _cleanup_backups(keep=5):
    """只保留最近 N 个 failover_router.py.bak_* 备份，删除更老的。"""
    import glob
    base = os.path.dirname(os.path.abspath(__file__))
    baks = sorted(glob.glob(os.path.join(base, "failover_router.py.bak_*")),
                  key=os.path.getmtime, reverse=True)
    if len(baks) <= keep:
        return
    removed = 0
    for bak in baks[keep:]:
        try:
            os.remove(bak)
            removed += 1
        except Exception:
            continue
    if removed:
        print("[GC-BACKUP] 保留最近 %d 个备份，删除 %d 个老备份" % (keep, removed))


def _check_disk_and_trim():
    """磁盘 <1GB 时主动压缩：清 done 队列（>24h）+ 备份（保留 3 个）。"""
    import shutil
    try:
        disk = shutil.disk_usage(os.path.dirname(LOG_FILE) or ".")
        free_mb = disk.free // (1024 * 1024)
        if free_mb < 1000:
            print("[GC-DISK] 磁盘剩余 %d MB，触发紧急清理" % free_mb)
            _cleanup_queue_expired(max_age_h=24)
            _cleanup_backups(keep=3)
    except Exception:
        pass


def _catalog_extract_ids(j):
    """兼容各家 /v1/models 返回形态：{"data":[...]} / {"models":[...]} / 顶层数组。"""
    out = set()
    if isinstance(j, list):
        for x in j:
            if isinstance(x, dict) and x.get("id"):
                out.add(str(x["id"]))
    elif isinstance(j, dict):
        for k in ("data", "models"):
            v = j.get(k)
            if isinstance(v, list):
                for x in v:
                    if isinstance(x, dict) and x.get("id"):
                        out.add(str(x["id"]))
                return out
        if j.get("id"):
            out.add(str(j["id"]))
    return out


def catalog_probe(models=None, report_path=None, persist=None):
    """通道二②：主动探测动态目录厂商 /v1/models，产出漂移报告 + 销墓碑。

    ⚠️ 边界铁律：只读探测、只写报告、只销墓碑；**绝不自动增删 models.json 或梯队**
    （新上架模型必须先按铁律 31/34 查官方价格页 + 实测免费 + 人工确认，防误扣费）。
    任何单厂商异常都被吞掉，不影响主路由调度。
    """
    models = models if models is not None else load_models()
    if persist is None:
        persist = _PROMO_DAILY_PERSIST
    report_path = report_path or CATALOG_FILE
    by_host = {}
    for mid, m in models.items():
        if not isinstance(m, dict) or not m.get("apiKey"):
            continue
        host = _model_host(mid, models)
        if host in CATALOG_DYNAMIC_HOSTS:
            by_host.setdefault(host, []).append(mid)
    report = {"ts": datetime.now().isoformat(timespec="seconds"), "hosts": {}}
    changed = []
    for host, mids in by_host.items():
        rec = {"status": "skip", "upstream_count": 0, "local_count": len(mids),
               "missing_upstream": sorted(mids), "new_upstream": [], "revived": []}
        try:
            src = models[mids[0]]
            url = src.get("url") or ""
            base = re.sub(r"/v1/chat/completions.*$", "", url)
            if base == url:
                rec["status"] = "no_catalog_url"
            else:
                cat_url = base + "/v1/models"
                req = urllib.request.Request(
                    cat_url, headers={"Authorization": "Bearer " + str(src["apiKey"]),
                                      "Accept": "application/json"})
                if HAS_CFFI and _host_needs_cffi(host):
                    import curl_cffi.requests as _cr
                    _r = _cr.get(cat_url, headers=dict(req.headers),
                                 impersonate=_cffi_impersonate(),
                                 proxies=CFFI_NO_PROXY, timeout=5, verify=False)
                    j = _r.json()
                else:
                    with NO_PROXY_OPENER.open(req, timeout=5) as _r:
                        j = json.loads(_r.read().decode("utf-8", "replace"))
                upstream = _catalog_extract_ids(j)
                local = set(mids)
                rec.update({"status": "ok", "upstream_count": len(upstream),
                            "missing_upstream": sorted(local - upstream),
                            "new_upstream": sorted(upstream - local)[:30]})
                # 通道二③：墓碑 id 在上游重现 → 自动销碑复活
                revived = sorted([mid for mid in _dead_catalog
                                  if _dead_catalog[mid].get("host") == host and mid in upstream])
                if revived:
                    for mid in revived:
                        _dead_catalog_revive(mid)
                        with _state_lock:
                            _h = _health.get(mid)
                            if isinstance(_h, dict) and _h.get("kind") == "dead":
                                _h["until"] = 0
                                _h["fails"] = 0
                                _h["kind"] = ""
                    _save_health()
                    log("♻️ 目录回归复活：%s 在 %s /v1/models 重现 → 销墓碑 + 清 dead 冷却"
                        % (", ".join(revived[:8]), host))
                rec["revived"] = revived
        except Exception as e:
            rec["status"] = "error:%s" % type(e).__name__
        report["hosts"][host] = rec
        # 无变化不刷日志（指纹 = 状态 + 关键差异）
        fp = (rec["status"], tuple(rec["missing_upstream"]),
              tuple(rec["new_upstream"]), tuple(rec["revived"]))
        if _LAST_CATALOG_REPORT.get(host) != fp:
            _LAST_CATALOG_REPORT[host] = fp
            changed.append((host, rec))
    if persist:
        try:
            _atomic_json_write(report_path, report)
        except Exception as e:
            log("⚠️ 目录漂移报告落盘失败: %s" % e)
    for host, rec in changed:
        if rec["status"] == "ok":
            log("📇 目录漂移 %s：上游 %d / 本地 %d | 下架候选 %d | 新上架候选 %d（只报告不自动接入）%s"
                % (host, rec["upstream_count"], rec["local_count"],
                   len(rec["missing_upstream"]), len(rec["new_upstream"]),
                   (" | 复活 " + ",".join(rec["revived"])) if rec["revived"] else ""))
        else:
            log("📇 目录探测 %s：%s（不影响路由）" % (host, rec["status"]))
    return report


def _watchdog_pid_alive(pid) -> bool:
    """Windows 判断进程是否存在（OpenProcess 查询，零信号副作用）。"""
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0:
        return False
    try:
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32 = ctypes.windll.kernel32
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if h:
            kernel32.CloseHandle(h)
            return True
        return False
    except Exception:
        return False


def _ensure_watchdog_alive():
    """看门狗互监：watchdog.pid 记录的进程不在就重新拉起（WMI 派生，脱离本进程 Job Object）。

    🔴 2026-10-17 事故根因：watchdog（pythonw 无窗口）自身静默死亡且无任何日志，
       中继从此无人监护——崩了没人拉、代码变更没人重启、hang 没人杀。
       路由是关键路径（前端流量持续证明它活着），由它每 60s 复核看门狗。
       watchdog 启动即抢全局单实例互斥锁，重复拉起不会叠罗汉（抢不到锁的静默退出）。
    """
    try:
        pid = None
        try:
            with open(WATCHDOG_PID_FILE, "r", encoding="utf-8") as f:
                pid = int((f.read() or "0").strip())
        except Exception:
            pid = None
        if pid and _watchdog_pid_alive(pid):
            return
        import subprocess as _sp
        _here = os.path.dirname(os.path.abspath(__file__))
        _wd_py = os.path.join(_here, "watchdog.py")
        ps = (
            "$p = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
            "-Arguments @{CommandLine='\"C:\\Python314\\pythonw.exe\" \""
            + _wd_py + "\"';CurrentDirectory='" + _here + "'}; $p.ProcessId"
        )
        r = _sp.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                    capture_output=True, text=True, timeout=60,
                    creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0x08000000))  # 🔴 2026-12-20 无窗化：防互监拉 watchdog 时弹黑框
        out = (r.stdout or "").strip().splitlines()
        new_pid = int(out[-1].strip()) if out and out[-1].strip().isdigit() else None
        log("🔧 看门狗互监：检测到看门狗不在（记录 pid=%s），已重新拉起 PID=%s" % (pid, new_pid))
    except Exception as e:
        log("🔧 看门狗互监异常（不影响主流程）: %s" % e)


def _start_maintenance_daemon(interval_s=1800):
    """后台守护线程：60s tick —— 看门狗互监 + 每 30 分钟 GC（队列归档/备份清理/磁盘监控）。"""
    # 🔴 2026-12-22 方案C（萧康拍板·A+B 双管）：
    #   A 真实探活：每 30s 打 1 个 max_tokens=1 的轻量请求，确认候选池里
    #     "真有模型能响应"。旧版只看 candidates() 非空（纯内存），但 quota/dead
    #     锁当日末时候选池一直"非空"却全灭 → 唤醒信号永远不写 → 任务卡死。
    #     现在只在"最近发生过全灭"时(_AWAKE_PROBE_ACTIVE)才打真实请求，平时零开销。
    #   B 每日解锁：跨天 0 点后清 quota/dead/auth 当日末锁 + 厂商熔断，额度重置
    #     后模型立刻回池（health_ok 只惰性判 until，够不到主动清厂商聚合表）。
    _prev_nonempty = [False]
    _awake_probe_lock = threading.Lock()

    def _probe_live():
        """真实探活：从候选池挑 1 个模型打 max_tokens=1 请求，确认真能响应。
        返回 (是否真有可用, 候选数)。只在有候选时打，零候选直接 False。"""
        try:
            c = list(candidates(0, False, skip_weak=False))
        except Exception as _e_p:
            log("⚠️ 唤醒探测异常: %s" % _e_p)
            return False, 0
        if not c:
            return False, 0
        # 门控：仅"最近发生过全灭"时才打真实请求；平时纯内存判断（零上游开销）
        _now = time.time()
        if (_now - _AWAKE_EPISODE_TS[0]) > _AWAKE_EPISODE_WINDOW:
            return True, len(c)   # 近期无全灭 → 候选非空即视为健康，不打真实请求
        # 节流：距上次真实探活 < ROUTER_AWAKE_PROBE_S 则复用上次结果，不重复打
        if _AWAKE_PROBE_LAST[0] and (_now - _AWAKE_PROBE_LAST[0]) < ROUTER_AWAKE_PROBE_S:
            return _AWAKE_REAL_OK[0], len(c)
        _AWAKE_PROBE_LAST[0] = _now
        # 打轻量请求：探测用最小 payload，non-stream，超时 10s
        _probe_payload = {"messages": [{"role": "user", "content": "ping"}],
                          "stream": False, "max_tokens": 1}
        for _cand in c[:3]:   # 最多试 3 个，避免探活本身拖太久
            _mid = _cand.get("id")
            if not _mid:
                continue
            try:
                _st, _body, _err = do_request(_cand, dict(_probe_payload), False,
                                              timeout=10, precheck=True)
                if _err is None and 200 <= _st < 300:
                    _AWAKE_REAL_OK[0] = True
                    return True, len(c)
            except Exception as _e_pr:
                log("⚠️ 真实探活 %s 异常: %s" % (_mid, _e_pr))
                continue
        _AWAKE_REAL_OK[0] = False
        return False, len(c)

    def _daily_unlock():
        """每日 0 点解锁：清 quota/dead/auth 当日末锁 + 厂商熔断，写盘。
        health_ok 只惰性判 until<=now，但厂商聚合/_VENDOR_AUTH 表需要主动清。
        🔴 2026-12-23 11:38 根治：判据改为磁盘持久化日期（.daily_unlock_date）。
        文件缺失时只登记今天并跳过解锁——宁可少解一次，绝不误清当日额度锁。"""
        _today = datetime.now().strftime("%Y-%m-%d")
        try:
            _last = open(_DAILY_UNLOCK_FILE, encoding="utf-8").read().strip() \
                if os.path.isfile(_DAILY_UNLOCK_FILE) else ""
        except Exception:
            _last = ""
        if _last == _today:
            _DAILY_UNLOCK_DATE[0] = _today
            return
        # 首次部署/文件丢失：只登记今天，不做全量解锁，避免重启误解锁当日额度锁
        if not _last:
            try:
                with open(_DAILY_UNLOCK_FILE, "w", encoding="utf-8") as _f:
                    _f.write(_today)
                _DAILY_UNLOCK_DATE[0] = _today
            except Exception as _e_uw:
                log("⚠️ 每日解锁日期落盘失败: %s" % _e_uw)
                return
            log("🌅 每日解锁日期初始化=%s（跳过解锁，保护当日额度锁）" % _today)
            return
        # 真跨天：先落盘日期，再清锁（避免清了锁却没记住日期、重启后再清一次）
        try:
            with open(_DAILY_UNLOCK_FILE, "w", encoding="utf-8") as _f:
                _f.write(_today)
        except Exception as _e_uw:
            log("⚠️ 每日解锁日期落盘失败，本次跳过解锁: %s" % _e_uw)
            return
        _DAILY_UNLOCK_DATE[0] = _today
        _freed = []
        with _state_lock:
            for _mid, _h in list(_health.items()):
                if not isinstance(_h, dict):
                    continue
                if _h.get("kind") in ("quota", "quota_account", "quota_model", "dead", "auth") and (_h.get("until") or 0) > time.time():
                    _h["until"] = 0
                    _h["fails"] = 0
                    _h["kind"] = ""
                    _freed.append(_mid)
            _VENDOR_COOLDOWN.clear()
            _VENDOR_AUTH_COOLDOWN.clear()
            # 兼容历史切片回归（只抽取 _daily_unlock 函数体，不含新全局）
            if "_VENDOR_HALFOPEN" in globals():
                _VENDOR_HALFOPEN.clear()
        if _freed:
            _save_health()
        log("🌅 每日解锁：清 %d 个 quota/dead/auth 当日末锁 + 厂商熔断 → %s"
            % (len(_freed), ", ".join(_freed[:8])))

    def _loop():
        tick = 0
        # 通道二②：启动后 30s 做首次目录探测，之后每 CATALOG_PROBE_INTERVAL_S（默认 30min）
        _catalog_next_ts = time.time() + 30
        while True:
            try:
                time.sleep(30)
                tick += 1
                # 动态目录漂移探测（只读报告 + 销墓碑，绝不自动改 models.json）
                if time.time() >= _catalog_next_ts:
                    _catalog_next_ts = time.time() + CATALOG_PROBE_INTERVAL_S
                    try:
                        catalog_probe()
                    except Exception as _e_cp:
                        log("⚠️ 目录漂移探测异常（不影响主流程）: %s" % _e_cp)
                # 看门狗互监（每 60s = 每 2 个 tick）
                if tick % 2 == 0:
                    _ensure_watchdog_alive()
                # B 每日解锁：每个 tick 检查日期，跨天自动执行（0 点后首个 tick）
                try:
                    _daily_unlock()
                except Exception as _e_du:
                    log("⚠️ 每日解锁异常（不影响主流程）: %s" % _e_du)
                # A 真实探活唤醒：每个 tick = 30s 探一次
                try:
                    _live_ok, _cnt = _probe_live()
                    if _live_ok and not _prev_nonempty[0]:
                        # 上 tick 全灭 → 本 tick 真有模型响应：翻转瞬间写唤醒信号
                        with _awake_probe_lock:
                            _AWAKE_SIGNAL[0] = True
                            _AWAKE_SIGNAL[1] = time.time()
                        log("🌅 真实探活：候选池由灭转活（%d 候选，探活 200）→ 写唤醒信号" % _cnt)
                    _prev_nonempty[0] = _live_ok
                except Exception as _e_awk:
                    log("⚠️ 唤醒探测异常（不影响主流程）: %s" % _e_awk)
                if tick * 30 >= interval_s:
                    tick = 0
                    _cleanup_queue_expired()
                    _cleanup_backups()
                    _check_disk_and_trim()
            except Exception as e:
                print("[GC] 守护线程异常: %s" % e)
                time.sleep(30)
    t = threading.Thread(target=_loop, name="router-maintenance", daemon=True)
    t.start()
    # 启动时立刻做一次 GC（不等 30 分钟）
    try:
        _cleanup_queue_expired()
        _cleanup_backups()
        _check_disk_and_trim()
        print("[GC] 启动时首次清理完成")
    except Exception as e:
        print("[GC] 启动清理异常: %s" % e)


if __name__ == "__main__":
    main()
