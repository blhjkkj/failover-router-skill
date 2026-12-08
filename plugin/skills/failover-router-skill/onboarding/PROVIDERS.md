# 厂商注册与申请 API Key 指南

> 目标：用最少步骤拿到**免费可用的 OpenAI 兼容 API Key**。每个厂商独立申请，key 互不通用。
> 中继的底气来自"多厂商"，建议至少注册 2-3 家。

---

## ⚠️ 通用铁律（申请前必读）

1. **免费 ≠ 永久免费**。厂商随时改政策，别囤 key，用到再申。
2. **"限免"标识不可信**：接入前**读清单原文 + 直连实测**（`curl` 打一次 `/chat/completions`，返回 200 才算数）。
3. **区分 key 类型**：很多平台有"免费 API Key"和"订阅/编程工具 Key"两种，**前者才是标准 API 用的**（详见各家）。
4. **免费层限流严**：通常 1 并发 / ~1 req/s。中继的多模型轮转正好分摊压力。

---

## 1. 智谱 GLM（国内注册最顺）

| 项 | 内容 |
|----|------|
| 注册 | https://open.bigmodel.cn （手机号） |
| 免费模型 | `glm-4.7-flash`（永久免费，200K 上下文） |
| 端点 | `https://open.bigmodel.cn/api/paas/v4` |
| 拿 key | 控制台 → API Keys → 新建 |

**🔴 头号坑**：国际站 z.ai 默认生成的是 **Coding Plan Key**（$18-168/月，Claude Code 专用），**不是免费 API key**。
- 症状：一律 `401 token expired or incorrect`
- 判据：`curl https://api.z.ai/api/paas/v4/chat/completions` 返 **200** 才是有效 Free API Key
- 国内站 bigmodel.cn 无此坑

---

## 2. 硅基流动 SiliconFlow（注册顺、模型多）

| 项 | 内容 |
|----|------|
| 注册 | https://cloud.siliconflow.cn （手机号/邮箱） |
| 免费模型 | `Qwen/Qwen3-8B` 等（注册送额度 + 部分永久免费） |
| 端点 | `https://api.siliconflow.cn/v1` |
| 拿 key | 控制台 → API 密钥 → 新建 |

**坑**：`id` 必须带命名空间，如 `Qwen/Qwen3-8B`；裸名 `qwen3-8b` 会 `400 Model does not exist`。

---

## 3. 火山方舟（字节，额度充足）

| 项 | 内容 |
|----|------|
| 注册 | https://console.volcengine.com/ark （手机号/抖音） |
| 免费模型 | `Doubao-seed-2-1-pro`、DeepSeek 系（注册送免费额度，部分永久免费） |
| 端点 | `https://ark.cn-beijing.volces.com/api/v3` |
| 拿 key | 控制台 → API Key 管理 → 创建 |

**坑**：模型名常带 `ep-xxxx` 推理接入点 ID，需先创建"接入点"拿到完整 model id。

---

## 4. 商汤日日新（稳定、质量高）

| 项 | 内容 |
|----|------|
| 注册 | https://console.sensenova.cn （手机号） |
| 免费模型 | `sensenova-6.8-flash-lite` 等（T0 级，吞吐高） |
| 端点 | `https://token.sensenova.cn/v1` |
| 拿 key | 控制台 → API Key |

**坑**：免费层限流较严，适合中继里的高优先梯队，不适合单发高频。

---

## 5. DeepSeek（官方）

| 项 | 内容 |
|----|------|
| 注册 | https://platform.deepseek.com |
| 免费模型 | 以官方当期公告为准（历史上 deepseek-chat 有免费活动） |
| 端点 | `https://api.deepseek.com/v1` |
| 拿 key | 控制台 → API Keys |

---

## 6. 讯飞星火

| 项 | 内容 |
|----|------|
| 注册 | https://xinghuo.xfyun.cn |
| 端点 | `https://spark-api-open.xf-yun.com/v1` |
| 拿 key | 控制台 → 服务接口认证信息 |

---

## 7. NVIDIA NIM（国际，需外网）

| 项 | 内容 |
|----|------|
| 注册 | https://build.nvidia.com （邮箱/Google/GitHub） |
| 免费模型 | `llama-11b` 等（~0.7s 响应，$1/day 免费层） |
| 端点 | `https://integrate.api.nvidia.com/v1` |
| 拿 key | 控制台 → API Key |

**坑**：$1/day 免费层按日重置；429 当天不恢复，次日再看。

---

## 8. Z.ai 国际（邮箱即可）

| 项 | 内容 |
|----|------|
| 注册 | https://z.ai （邮箱/Google/GitHub，无需信用卡） |
| 免费模型 | `glm-4.5-flash` 等 |
| 端点 | `https://api.z.ai/api/paas/v4` |
| 拿 key | 控制台 → API Keys → **选 Free API Key**（别选 Coding Plan） |

---

## 申请后自测（必做）

用 curl 直连验证 key 有效 + 记下真实模型名：

```bash
curl -s https://api.example.com/v1/chat/completions \
  -H "Authorization: Bearer 你的KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"真实模型名","messages":[{"role":"user","content":"ping"}]}'
```

- **返回 200** → 有效，可进 `models.json`
- **401/403** → key 错或类型错（查上文各坑）
- **400 invalid_model** → `id` 不是真实模型名
- **429** → 免费层限流/额度，确认是"限流"还是"当日已用尽"

---

## 下一步

拿到 key 后，运行 `onboarding/key_setup.py` 交互式写入配置，或手动把模型条目加进 `templates/models.template.json`。
