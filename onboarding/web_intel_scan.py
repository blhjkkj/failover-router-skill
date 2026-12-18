#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
web_intel_scan.py —— 免费模型「情报站巡检」（全网搜索班底）
====================================================================
背景（2026-12-14 萧康拍板 A）：03:00 定时链路的 intake 只扫「已有 key 厂商目录」，
  去情报站找「还没接的新渠道」这一步没人跑。本脚本补上这个环节：

    抓取四个公开情报源 → 解析免费渠道卡片（渠道名/模型/额度/链接）
    → 对照本机 models.json 已知 vendor 去重
    → 产出「新渠道情报」markdown（~/.workbuddy/模型变更日志/web_intel_YYYY-MM-DD.md）

设计边界（与 failover-router 防扣费铁律一致）：
    - 只读网页 + 只写情报 md，**绝不**自动把新渠道写进 models.json / 改 auto_intake。
      新渠道是否接入 = 萧康看情报 md 后人工拍板（申请 key → 写 key → intake 实测）。
    - 🔴 2026-12-18 萧康拍板 A+（去重根治 + 防扣费门禁）：
      ① 已接入渠道按「中英别名双向」去重（models.json 的 vendor 是英文，情报站卡片是中文，
         此前双向对不上导致七牛/讯飞/美团等已接入渠道天天混进待决策名单）；
      ② 「免费」≠「不扣费」——命中按量计费/单价/资源包/欠费/超出收费的卡片一律挂
         ⚠️计费待核实 门禁 + 单列「💰 计费核实清单」，接入前须官方定价页原文核实
         免费额度是模型级还是账户级、额度用完是否自动转按量扣费（百度千帆被扣近 30 元教训）；
      ③ 已切断渠道（千帆/百炼·欠费封禁）标 ⛔ 备查但**不硬屏蔽**——真免费仍可推荐，重开须先核实计费。
    - 单源失败（超时/被墙/断连）只记跳过，不崩整条链（供 auto_heal 后台静默调用）。
    - 直连不走系统代理（斩代理铁律）；User-Agent 常规浏览器。

情报源（按优先级）：
    1. https://token-fbi.com/                    免费额度情报站（每日巡检，卡片含模型+额度+链接）
    2. https://tokenmost.com/free-ai-api.html    免费 API 额度对比（按 30 天可用量排名）
    3. https://aitujian.cn/free-ai-api.html      AI 图鉴免费 API 总表（逐条核验日期）
    4. GitHub raw free-models.md（备用，国内网络常断连 → 失败自动跳过）

用法：
    python web_intel_scan.py             # 全源抓取 + 产情报 md
    python web_intel_scan.py --dry-run   # 只打印，不落盘
"""
import html as _html
import json
import os
import re
import sys
import time
import urllib.request
import urllib.error

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SKILL_DIR = os.path.dirname(SCRIPT_DIR)

# ---- 情报源（备用源失败不影响主输出）----
SOURCES = [
    {"name": "TokenFBI", "url": "https://token-fbi.com/", "kind": "cards",
     "desc": "免费额度情报站 · 每日巡检（卡片=渠道/模型/额度/领取链接）"},
    {"name": "TokenMost", "url": "https://tokenmost.com/free-ai-api.html", "kind": "cards",
     "desc": "免费 API 额度对比 · 按 30 天可用量排名"},
    {"name": "AITujian", "url": "https://aitujian.cn/free-ai-api.html", "kind": "cards",
     "desc": "AI 图鉴免费 AI API 总表 · 逐条核验日期"},
    # 备用源：国内网络到 GitHub 常 10054 断连，失败即跳过（不阻断）
    # 🔴 2026-12-17 镜像回退（实测 25 端点 22 通 + gh-proxy.com 0.74s / ghproxy.net 22.8s 可用）：
    #    raw.githubusercontent.com 直连必挂 → 按实测速度排序的国内镜像逐个尝试，命中即用；
    #    jsDelivr / kkgithub 实测不稳（保留作末位回退），均失败才记跳过。
    {"name": "GitHub-FreeToken",
     "url": "https://raw.githubusercontent.com/konglong87/free-AI-free-token/main/docs/free-models.md",
     "mirrors": [
         "https://gh-proxy.com/https://raw.githubusercontent.com/konglong87/free-AI-free-token/main/docs/free-models.md",
         "https://ghproxy.net/https://raw.githubusercontent.com/konglong87/free-AI-free-token/main/docs/free-models.md",
         "https://cdn.jsdelivr.net/gh/konglong87/free-AI-free-token@main/docs/free-models.md",
         "https://raw.kkgithub.com/konglong87/free-AI-free-token/main/docs/free-models.md",
     ],
     "kind": "markdown",
     "desc": "free-AI-free-token 开源清单（markdown 表格，备用源·国内镜像回退）"},
]

TIMEOUT = 20
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

# ---- 已知渠道指纹：models.json vendor 标签 + 情报源里高频出现的渠道名 → 归一化匹配词
# 命中任一 = 该渠道「本机已覆盖/已知」，不进新渠道清单（仍进「已知渠道速览」备查）
KNOWN_VENDOR_HINTS = [
    "siliconflow", "硅基", "nvidia", "amd", "tokenhub", "tencent", "腾讯",
    "qianfan", "百度", "千帆", "dashscope", "百炼", "阿里", "通义", "千问",
    "volcengine", "火山", "方舟", "doubao", "豆包", "智谱", "z.ai", "zai",
    "bigmodel", "商汤", "sensenum", "sensenova",
    "openrouter", "groq",  # 情报站常客，登记进已知（暂不接但已知晓，避免每日刷屏）
    # 🔴 2026-12-18 修（去重漏排根治·萧康拍板 A+）：models.json 的 vendor 是英文标签，
    #   情报站卡片名是中文，双向对不上 → 已接入渠道天天混进「待决策」名单。
    #   此处补齐「中文名 + 英文 id 别名」双向，命中任一即归「已知渠道」，不重复推送。
    "七牛", "qiniu", "qnaigc", "conatus",
    "讯飞", "xunfei", "xfyun", "spark", "星火",
    "美团", "meituan", "longcat",
    "阶跃", "stepfun",
]

# ⛔ 已切断渠道（欠费封禁/主动停用，已移出 models.json 池）→ 不进可接名单，只在「已知渠道」标 ⛔ 备查。
#   萧康口径（2026-12-18）：**不硬切断推送**——若某渠道确有真正免费模型，仍要推荐；
#   但必须先摸清计费规则、确认不扣费。此处标注的是「历史上因欠费/扣费已切断」的渠道，
#   出现时一律加 ⛔ 标记 + 提示「重开须先核实计费口径」，绝不静默推送。
CUTOFF_VENDORS = {
    "qianfan": "百度千帆（12-17 账号级欠费封禁 account_overdue，已移出池）",
    "千帆": "百度千帆（12-17 账号级欠费封禁 account_overdue，已移出池）",
    "百度": "百度千帆（12-17 账号级欠费封禁 account_overdue，已移出池）",
    # 🔴 2026-12-18：阿里云百炼**已解除切断**（萧康结清欠费 + 已开「用完即停」+
    #   确认 qwen4-max / qwen4-35b-a3b 两条有额度 → 按白名单单点准入接回）。
    #   故 dashscope/百炼/阿里/通义 已从此表移除，不再标 ⛔；
    #   但仍留在 HYBRID_BILLING 表里标 ⚡（混合计费风险依旧，新模型须先核实额度）。
}


def cutoff_reason(name):
    """渠道名命中「已切断」表 → 返回切断原因；否则 None。"""
    low = str(name).lower()
    for k, why in CUTOFF_VENDORS.items():
        if k in low or k in str(name):
            return why
    return None


# ⚡ 混合计费平台（免费额度 + 按量付费共存，额度用完自动转扣费）
#   萧康口径（2026-12-18）：此类平台**不主动实测**（避免在欠费账户上扣费），
#   推送时标 ⚡ + 提示"需先在控制台核实免费额度模型清单，确认有免费额度再接"。
#   与 CUTOFF_VENDORS（已切断）的区别：混合平台本身没有欠费/封禁，只是计费模式混合。
#   🔴 百炼官方一手源（help.aliyun.com/model-studio/new-free-quota，2026-12-18 核实）关键口径：
#      · 免费额度 = **单模型级** 100 万 Token，各模型独立、不互通（快照版本也算独立模型）
#      · 有效期 90 天（开通/模型发布/申请通过三者较晚起算），不用也计时，到期作废不补发
#      · 仅华北2（北京）地域有额度；仅抵扣实时推理（Batch/调优/部署不抵扣）
#      · 须用通用 sk- 密钥（sk-sp 专属密钥不消耗免费额度）
#      · 🔴 **「免费额度用完即停」默认关闭** → 额度耗尽后自动转按量扣费（这是被扣 30 元的真凶）
#        开启后额度耗尽返回 403 AllocationQuota.FreeTierOnly，**不扣费**。接入前必须先在控制台开启。
#      · 官方已下架免费额度 385 个模型（qwen-max/plus/turbo/flash 系、deepseek-v3.2/v4-pro、
#        kimi-k3、qwen3.7-max/flash、qwen3.8-max-0902 等）——别再按旧攻略接这些。
HYBRID_BILLING = {
    # 🔴 2026-12-18 更新：百炼已开「用完即停」并接回 2 条（dashscope/qwen4-max、
    #   dashscope/qwen4-35b-a3b）。⚡ 仍保留——新模型接入前照样要先核实额度条。
    "dashscope": "阿里云百炼（混合计费：单模型 100 万 Token/90 天；已开「用完即停」，额度耗尽 403 不扣费；12-18 已接回 qwen4-max / qwen4-35b-a3b，其余模型须先核实额度）",
    "百炼": "阿里云百炼（混合计费：单模型 100 万 Token/90 天；已开「用完即停」，额度耗尽 403 不扣费；12-18 已接回 qwen4-max / qwen4-35b-a3b，其余模型须先核实额度）",
    "阿里": "阿里云百炼（混合计费：单模型 100 万 Token/90 天；已开「用完即停」，额度耗尽 403 不扣费；12-18 已接回 qwen4-max / qwen4-35b-a3b，其余模型须先核实额度）",
    "通义": "阿里云百炼（混合计费：单模型 100 万 Token/90 天；已开「用完即停」，额度耗尽 403 不扣费；12-18 已接回 qwen4-max / qwen4-35b-a3b，其余模型须先核实额度）",
    "qianfan": "百度千帆（混合计费：部分模型有免费额度，超出按量扣费）",
    "千帆": "百度千帆（混合计费：部分模型有免费额度，超出按量扣费）",
    "百度": "百度千帆（混合计费：部分模型有免费额度，超出按量扣费）",
}

def hybrid_billing_note(name):
    """渠道名命中「混合计费」表 → 返回计费说明；否则 None。"""
    low = str(name).lower()
    for k, why in HYBRID_BILLING.items():
        if k in low or k in str(name):
            return why
    return None


def known_out_dir():
    try:
        mf = os.environ.get("ROUTER_MODELS_FILE") or os.path.join(
            os.path.expanduser("~"), ".workbuddy", "models.json")
        return os.path.dirname(mf)
    except Exception:
        return os.path.expanduser("~")


def load_known_vendors():
    """models.json 全部 vendor 标签 + 内置已知提示词 → 小写集合（去重用）。"""
    base = {h.lower() for h in KNOWN_VENDOR_HINTS}
    try:
        mf = os.environ.get("ROUTER_MODELS_FILE") or os.path.join(
            os.path.expanduser("~"), ".workbuddy", "models.json")
        if os.path.exists(mf):
            raw = json.load(open(mf, encoding="utf-8"))
            models = raw.get("models", raw) if isinstance(raw, dict) else raw
            for m in models:
                v = str(m.get("vendor", "")).lower()
                if v and v not in ("", "local"):
                    base.add(v)
    except Exception:
        pass
    return base


def is_known_channel(name, known):
    low = name.lower()
    for k in known:
        if k and (k in low or k in name):
            return True
    return False


# ============================================================ 国内可直连判据（2026-12-16 萧康拍板 B 规则 · 2026-12-17 精确化）
# 口径：「国内」= 国内可稳定直连、不需要翻墙；「适合个人」= 个人手机号即可实名；
#       「免费」= 免费/限免额度；「可接入路由」= OpenAI 兼容 HTTP chat 端点。
# 判定顺序：CN_STRONG 强命中 → 国内可接（reason=None）；CN_WEAK 弱命中且无海外指纹 →
#       国内待验（reason="需实测"）；CN_FOREIGN_FINGERPRINT 命中 → 移入「海外渠道」桶；
#       都不命中 → 推定海外（reason="无法确认国内可直连"）。
# 🔴 2026-12-17 精确化（萧康拍板「国内直连可达，这个才是我想要的」）：
#   ① 判据改**实测台账驱动**：onboarding/cn_reach_measured.json 是「国内直连可达」的唯一事实源，
#      reachable → 「🔵 海外渠道·国内直连可达」（进可接名单）；limited → 「⚠️ 可达但受限」（不主推）；
#      blocked → 「❌ 需翻墙」（不进名单）。新增渠道只改数据不改代码。
#   ② 模型名（deepseek/kimi/glm 等）从 CN_STRONG 拆出为弱指纹 CN_MODEL_HINTS：
#      仅模型名命中（渠道主体为海外平台）→ 不再误归「🟢 国内可接」，走「🔵 海外直连可达」或「❌ 海外」判据。
CN_STRONG = re.compile(
    r"(联通云|中国联通|中国移动|中移|移动云|元景|yuanjing|雄安|xiongan|xatokenhub|美团|longcat|long-cat|"
    r"云知声|unisound|科大讯飞|讯飞|xfyun|iflytek|spark|xingchen|"
    r"商汤|sensenova|turing|腾讯|tencent|阿里云|通义|百炼|dashscope|魔搭|modelscope|"
    r"百度|文心|ernie|千帆|qianfan|智谱|zhipu|glm[-0-9]|kimi|月之暗面|minimax|百川|baichuan|"
    r"小米|mimo|deepseek|零一万物|ling[ _-]?ai|阶跃|step[ _-]?fun|siliconflow|硅基|"
    r"stepfun|tongyi|qwen|千问|火山|volcengine|ark\.cn|豆包|doubao|hy[-_]?mt2|hy[-_]?mt|"
    r"tokenhub|coze|扣子|baidu|deepin|统信|xinhao|芯号|海格|higer|中电信|天翼|云盘|移动云盘|"
    r"七牛|qiniu|qnaigc|conatus|云工场|cloudwise)"
    , re.I)
CN_FOREIGN_FINGERPRINT = re.compile(
    r"(google|anthropic|openai|meta\.|mistral|cohere|cerebras|samba?nova|fireworks|"
    r"together|stability|assembly|ai21|openart|adaloz|perplexity|langchain|hugging|"
    r"modal\.dev|modal\.com|hyperbolic|deepinfra|"
    r"nvidia|intel|ibm|amazon|aws|bedrock|cloudflare|ibm watsonx|watsonx|groq|"
    r"scaleway|scaledown|digitalocean|gcp|azure|vertex ai|ollama|"
    r"openrouter|open-code|openclaw|"
    r"zcode|vikasit|regolo|dreamprompting|trae\.|poe\.|figma|"
    r"sandbase|orca[-_]?router|numes|dahl\.ai|dahl\b|sarvam|free[-_ ]?model\b|"
    r"runcrate|candyai|kimi[-_ ]?api|packy|packet\.ai|gpt[-_ ]?4o[-_ ]?(free|api)|"
    r"chatgpt|perplexity|suno|midjourney|runway)", re.I)
# 🔴 2026-12-17 海外渠道「国内直连可达」判据 —— 改为**实测台账驱动**（萧康拍板：
#    「国内直连可达，这个才是我想要的」）。原正则猜法（CN_FOREIGN_DIRECT）已废弃：
#    猜出来的标签不可信，且新渠道要改代码；现统一读同目录 cn_reach_measured.json，
#    台账 = 唯一事实源，新增渠道只改数据不改代码（铁律#34：可达性必须来自实测）。
REACH_TABLE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "cn_reach_measured.json")
_REACH_CACHE = {"loaded": False, "reachable": [], "limited": [], "blocked": [],
                "measured_at": "", "ok": False}


def _norm_key(s):
    """归一化渠道名/域名，供台账模糊匹配：小写 + 非字母数字一律换成 _（保留词边界，
    防止 freemodel.dev 黏成 freemodeldev 造成误配）。"""
    return re.sub(r"[^a-z0-9]+", "_", (s or "").lower()).strip("_")


def _key_hit(k, blob):
    """台账键在归一化 blob 中按「_」边界精确命中（防 freemodel 误配 free_models）。"""
    return bool(re.search(r"(?:^|_)" + re.escape(k) + r"(?:_|$)", blob))


def _load_reach_table():
    """加载实测台账（幂等，进程内只读一次）。台账缺失/损坏时全表空 → 退回正则旧路径。"""
    if _REACH_CACHE["loaded"]:
        return _REACH_CACHE
    _REACH_CACHE["loaded"] = True
    try:
        with open(REACH_TABLE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        for e in data.get("entries", []):
            v = e.get("verdict")
            if v not in ("reachable", "limited", "blocked"):
                continue
            keys = set()
            for fld in ("name", "host"):
                raw = e.get(fld, "")
                if not raw:
                    continue
                k = _norm_key(raw)          # 带词边界（Token_Harbor）
                k2 = re.sub(r"[_]", "", k)  # 去下划线变体（tokenharbor，防「Token Harbor」漏配）
                for kk in (k, k2):
                    if len(kk) >= 4:  # 太短易误命中（如 amd/gcp）
                        keys.add(kk)
            if keys:
                _REACH_CACHE[v].append((keys, e))
        _REACH_CACHE["measured_at"] = data.get("measured_at", "")
        _REACH_CACHE["ok"] = True
    except Exception as e:
        print("  [warn] 实测台账加载失败（%s），退回正则判据: %s" % (REACH_TABLE_FILE, e))
    return _REACH_CACHE


def reach_verdict(c):
    """按实测台账返回 (verdict, note, measured_at)；未登记 → (None, "", "")。
    匹配对象：渠道名 + detail 里的域名/主体，取最长命中优先（避免 'ai' 这类短串误配）。"""
    t = _load_reach_table()
    if not t["ok"]:
        return None, "", ""
    blob = _norm_key(c.get("name", ""))
    blob_raw = (c.get("name", "") or "").lower()
    best = (None, "", 0)  # (verdict, note, 命中键长度)
    for v in ("reachable", "limited", "blocked"):
        for keys, e in t[v]:
            for k in keys:
                if k.isascii():
                    if not _key_hit(k, blob):
                        continue
                else:  # 中文键（元景/七牛等）走子串匹配
                    if k not in blob_raw:
                        continue
                if len(k) > best[2]:
                    best = (v, e.get("note", ""), len(k))
    if best[0]:
        return best[0], best[1], t["measured_at"]
    return None, "", ""


# 模型名降权（2026-12-17 拍板）：detail/models 里出现的模型名不再单独作为「国内主体」证据。
# 旧版 CN_STRONG 把 deepseek/kimi/glm 等模型名混进国内主体指纹——海外渠道代理国内模型（如
# Cloudflare 代理 deepseek）会被误归「🟢 国内可接」；现改：模型名仅命中 CN_MODEL_HINTS（弱指纹），
# 渠道主体命中 CN_STRONG 才算国内可接；仅模型名命中 → 待验（须实测直连）。
CN_MODEL_HINTS = re.compile(r"(deepseek|kimi|glm[-\d]|ernie|qwen|doubao|longcat)", re.I)


def _foreign_fingerprint(c):
    blob = c.get("name", "") + " " + c.get("detail", "") + " " + " ".join(c.get("models", []))
    return bool(CN_FOREIGN_FINGERPRINT.search(blob))


def _foreign_direct_reachable(c):
    """海外主体，但实测国内直连可达（读 cn_reach_measured.json 的 reachable 项）。"""
    v, _, _ = reach_verdict(c)
    return v == "reachable"


# 无主体判据的通用文案特征（如「1 个免费模型可调用」这类聚合站套话）→ 一律不推，进「海外/不推荐」桶
GENERIC_JUNK_RE = re.compile(r"(\d+\s*个免费模型|免费模型可调用|可用模型数\s*[:：]?\s*\d+)", re.I)


def domestic_rating(c):
    """返回 (domestic, reason)：domestic 为「可接」「海外可达」「受限」「待验」「不可接」五档之一。
    🔴 判定顺序（2026-12-17 二修 · 实测台账优先）：**先查实测，再谈指纹**——
      ⓪ 命中 cn_reach_measured.json：reachable → 海外可达（🔵 国内直连可达）；
         limited → 受限（⚠️ 端点通但不可用，单列不主推）；blocked → 不可接（❌ 需翻墙）；
      ① 渠道名命中海外通用指纹（CN_FOREIGN_FINGERPRINT）→ 不可接（主体海外，代理国内模型也不算国内）；
      ② 名称+口径命中国内强指纹 CN_STRONG → 可接（🟢 国内可接）；
      ③ 仅模型名命中弱指纹 CN_MODEL_HINTS（渠道主体无强指纹）→ 待验（须实测）；
      ④ 通用套话 → 不可接；⑤ 兜底 → 待验（须实测）。"""
    name = c.get("name", "")
    blob = name + " " + c.get("detail", "") + " " + " ".join(c.get("models", []))
    if re.fullmatch(r"[\d\W_]{1,3}", name.strip()):
        return "不可接", "解析错位条目（名称非渠道主体），丢弃"
    # ⓪ 实测台账优先（唯一事实源）
    verdict, note, mdate = reach_verdict(c)
    if verdict == "reachable":
        return "海外可达", "海外渠道·国内直连可达（实测 %s 端点通%s）" % (
            mdate, "｜" + note if note else "")
    if verdict == "limited":
        return "受限", "实测端点可达但受限：%s" % (note or "条件不满足")
    if verdict == "blocked":
        return "不可接", "实测国内直连不通（%s）%s" % (mdate, "：" + note if note else "")
    if CN_FOREIGN_FINGERPRINT.search(name):
        return "不可接", "渠道主体为海外平台（国内直连需翻墙），即便代理国内模型也不适合进路由"
    if GENERIC_JUNK_RE.search(c.get("detail", "")) and not c.get("models"):
        return "待验", "口径仅「N 个免费模型可调用」通用套话，无具体模型与额度，须实测"
    if CN_STRONG.search(blob):
        return "可接", None
    if _foreign_fingerprint(c):
        return "不可接", "海外平台，国内直连需翻墙，不适合进路由"
    if GENERIC_JUNK_RE.search(blob):
        return "不可接", "聚合站通用条目（无渠道主体），无法确认国内直连与个人实名口径，不进主推"
    return "待验", "无法确认国内可稳定直连，需实测 chat 端点"


def classify(c, known):
    """五桶：domestic=国内可接/待验新渠道（含🔵海外渠道·国内直连可达）/
    foreign=海外渠道(不推荐进路由) / observe=观望区·下架（仅备查）/
    skip=非大模型 API 额度（VPS/学生认证/IDE 等）/ known=本机已覆盖。
    🔴 2026-12-16 萧康拍板 B：推送清单主推「国内可稳定直连（不需翻墙）· 适合个人 ·
    免费 · 可接路由」的模型；其余渠道照样推送，但每条必须写明不建议接入的理由。
    🔴 2026-12-17 精确化：海外渠道但国内直连可达（CN_FOREIGN_DIRECT 清单）→ 进 domestic 桶
      但标签「🔵 海外渠道·国内直连可达」，注明海外主体、须申请 key 后实测计费口径再入路由。"""
    d = c.get("detail", "") + " " + " ".join(c.get("models", []))
    if "观望" in d or "下架" in d or "非模型额度" in d:
        return "observe"
    if NON_API_HINT.search(d):
        return "skip"
    if is_known_channel(c["name"], known):
        return "known"
    dom, reason = domestic_rating(c)
    c["domestic"] = dom
    c["domestic_reason"] = reason
    if dom == "不可接":
        return "foreign"
    if dom == "受限":
        # 端点实测通但条件不满足（要绑卡/屏蔽大陆/限速极严）→ 单列 foreign 桶并写明原因，
        # 绝不进可接名单（铁律：绝不绑卡、绝不接屏蔽大陆渠道）。
        return "foreign"
    if dom == "海外可达":
        # 国内直连可达的海外渠道 → 进可接名单（domestic 桶），标签「🔵 海外渠道·国内直连可达」
        return "domestic"
    if dom == "待验":
        # 2026-12-16 修：待验 ≠ 主推。没有国内强指纹的条目一律单列「待验」栏，
        # 绝不混进主推（否则 TokenMost/AITujian 的通用套话条目会污染主推栏）。
        return "pending"
    return "domestic"


# ============================================================ 主流程
def run(dry_run=False):
    known = load_known_vendors()
    today = time.strftime("%Y-%m-%d")
    report_lines = [
        "# 免费模型情报巡检 %s" % today,
        "",
        "> 全网搜索班底（web_intel_scan 自动产出）：以下为**情报站**里出现的免费渠道，",
        "> 对照本机 models.json 去重后的**新渠道/新口径**清单。",
        "> 📌 **推送口径（2026-12-16 萧康拍板 B · 2026-12-17 精确化）**：可接名单 = **国内可稳定直连（不需翻墙）· 适合个人 · 免费 · 可接路由**；",
        "> 其中 🟢 **国内可接** = 国内厂商主体；🔵 **海外·直连可达** = 海外渠道但国内不翻墙实测可通（仍须申请 key 后实测计费口径）；",
        "> 其余渠道照常推送，但每条附「不推荐接入」理由，仅供备查。",
        "> ⚠️ **口径核验声明（铁律#34，2026-12-17 起）**：本文件所有「免费额度/每日额度/有效期/上下文/输出上限」口径",
        "> 均来自第三方情报站原文，**未经官方一手源核实**。其中「每日/每天/刷新/重置/限时 N 天」类**高风险口径**",
        "> 已在文末「⚠️ 口径核验清单」单列，**接入前必须先按官方 changelog/FAQ/定价页原文核实**，禁止直接采信。",
        "> 💰 **防扣费门禁（2026-12-18 起）**：情报站的「免费」**不等于不扣费**。命中「按量计费/单价/资源包/欠费/超出收费」",
        "> 等计费细则的卡片已挂 ⚠️**计费待核实** 标签并单列文末「💰 计费核实清单」——接入前必须确认：免费额度是",
        "> **模型级还是账户级**、额度用完**是否自动转按量扣费**、单价多少、是否需绑卡，四条全过才可接入。",
        "> （教训：百度千帆卡片写「新用户免费」，实际免费额度是模型级，混入无额度模型即按量计费，被扣近 30 元。）",
        "> 🟢 已接入渠道（含七牛/讯飞/美团/火山方舟等）已按中英别名去重，**不再重复出现在待决策名单**；",
        "> ⛔ 已切断渠道（千帆/百炼·欠费封禁）在「已知渠道速览」标 ⛔ 备查，**不硬屏蔽**——若确有真免费模型，仍可推荐，但重开须先核实计费。",
        "> ⚠️ 本文件只作参考，**不自动接入**——是否申请 key / 加进白名单由萧康拍板。",
        "",
    ]
    high_risk_notes = []  # 高风险口径卡片（仅标注提醒，不改变五桶分类）
    payment_notes = []    # 🔴 2026-12-18 计费风险卡片（挂 ⚠️ 门禁，接入前须官方核实计费）
    for src in SOURCES:
        is_md = src["kind"] == "markdown"
        ok, text, used = fetch(src["url"], mirrors=src.get("mirrors"),
                               min_len=500 if is_md else 200)
        # markdown 源防空响应：内容不含表格行（|）视为错误页/空壳，换镜像或记失败
        if ok and is_md and "|" not in text:
            ok, text, used = False, "内容不含表格行(疑似错误页)", src["url"]
        if not ok:
            report_lines += ["## %s" % src["name"], "⚠️ 抓取失败（%s）——本轮跳过。" % text, ""]
            print("  ⚠️ [%s] 抓取失败: %s" % (src["name"], text[:60]))
            continue
        src_used = "" if used == src["url"] else "｜🔁 经镜像: %s" % used
        if src["kind"] == "cards":
            txt = strip_tags(text)
            cards = parse_cards(txt)
        else:
            cards = parse_markdown_table(text)
        fresh, pending, observe, known_hits, skipped, foreign = [], [], [], [], [], []
        for c in cards:
            b = classify(c, known)
            {"domestic": fresh, "pending": pending, "observe": observe, "known": known_hits,
             "skip": skipped, "foreign": foreign}[b].append(c)
            if is_high_risk_quota(c):  # 仅标注提醒，不改变分类
                high_risk_notes.append((src["name"], c))
            pr = payment_risk(c)
            if pr:  # 命中计费疑点 → 挂门禁（不改变分类，只加标注）
                c["_payment_risk"] = pr[1]
                c["_payment_level"] = pr[0]
                payment_notes.append((src["name"], c))
        report_lines += [
            "## %s" % src["name"],
            "- 来源：%s（%s）%s" % (src["url"], src["desc"], src_used),
            "- 卡片总数：%d ｜ 🟢 **主推·国内可接（待决策）：%d** ｜ ⏳ 待验（无主体指纹，需实测）：%d ｜ 🟡 海外/不推荐（附理由）：%d ｜ 观望/下架（备查）：%d ｜ 已知渠道：%d ｜ 非 API 已过滤：%d"
            % (len(cards), len(fresh), len(pending), len(foreign), len(observe), len(known_hits), len(skipped)),
            "",
            "### 🟢 可接名单：国内可稳定直连 · 适合个人 · 免费 · 可接路由（需萧康决策是否申请 key）",
            "- 标签说明：`[🟢 国内可接]`=国内厂商主体；`[🔵 海外·直连可达]`=海外渠道但国内不翻墙实测可通（须实测计费口径后再入路由）。",
        ]
        if fresh:
            for c in fresh:
                models = "、".join(c["models"]) if c.get("models") else ""
                # 2026-12-17 精确化：主推栏内区分 🟢 国内可接 / 🔵 海外渠道·国内直连可达
                tag = "🔵 海外·直连可达" if c.get("domestic") == "海外可达" else "🟢 国内可接"
                line = "- **%s** [%s]" % (c["name"], tag)
                # 🔴 2026-12-18 计费核实门禁：命中计费疑点 → 标 ⚠️，接入前必须官方核实（防千帆式扣费）
                if c.get("_payment_risk"):
                    if c.get("_payment_level") == "hard":
                        line += " ｜ ⚠️**计费待核实·按量计费疑点**（命中「%s」→ 申请前须查官方定价页原文，确认免费额度是模型级还是账户级、额度用完是否按量扣费、单价多少）" % c["_payment_risk"]
                    else:
                        line += " ｜ ⚠️**计费待核实·额度型疑点**（命中「%s」→ 卡片只说赠送/额度，未说明用完是否自动转按量扣费，须官方核实）" % c["_payment_risk"]
                if c.get("domestic_reason"):
                    line += " ｜ %s" % c["domestic_reason"]
                if models:
                    line += " ｜ 模型: %s" % models
                if c.get("detail"):
                    line += " ｜ 口径: %s" % re.sub(r"\s+", " ", c["detail"])[:140]
                report_lines.append(line)
        else:
            report_lines.append("- （本轮无主推新渠道）")
        report_lines.append("")
        if pending:
            report_lines += [
                "### ⏳ 待验（无国内主体指纹，须实测 chat 直连才可考虑 · 不进主推）",
                "- 共 %d 条，只列前 20 条；多为聚合站通用条目或无法确认主体，实测通过前不申请。" % len(pending),
            ]
            seen_p = set()
            for c in pending[:20]:
                key = c["name"].lower()
                if key in seen_p:
                    continue
                seen_p.add(key)
                models = "、".join(c["models"]) if c.get("models") else ""
                line = "- %s" % c["name"]
                if models:
                    line += " ｜ 模型: %s" % models
                if c.get("detail"):
                    line += " ｜ %s" % re.sub(r"\s+", " ", c["detail"])[:100]
                report_lines.append(line)
            report_lines.append("")
        if foreign:
            report_lines += [
                "### 🟡 其他渠道（推送备查 · 不建议接入，附理由）",
                "- 共 %d 条；能申请 key，但按「国内可直连·个人·免费·可接路由」口径**不推荐接入**，理由如下。" % len(foreign),
            ]
            seen_f = set()
            for c in foreign:
                key = c["name"].lower()
                if key in seen_f:
                    continue
                seen_f.add(key)
                models = "、".join(c["models"]) if c.get("models") else ""
                # 2026-12-17 二修：实测「受限」档（端点通但绑卡/屏蔽大陆/限速极严）单列 ⚠️，区别于「❌ 不可接」
                if c.get("domestic") == "受限":
                    line = "- **%s** ｜ ⚠️ 可达但受限（不主推）：%s" % (c["name"], c.get("domestic_reason") or "条件不满足")
                else:
                    line = "- **%s** ｜ ⛔ 不推荐：%s" % (c["name"], c.get("domestic_reason") or "海外平台，国内直连需翻墙")
                if models:
                    line += " ｜ 模型: %s" % models
                if c.get("detail"):
                    line += " ｜ 口径: %s" % re.sub(r"\s+", " ", c["detail"])[:120]
                report_lines.append(line)
            report_lines.append("")
        if observe:
            report_lines += ["### ⚠️ 观望区 / 已下架（仅备查，来源站已判定不稳）",
                             "- 共 %d 条，只列前 25 条；不再视为申请候选。" % len(observe)]
            seen_obs = set()
            for c in observe[:25]:
                key = c["name"].lower()
                if key in seen_obs:
                    continue
                seen_obs.add(key)
                reason = re.sub(r"\s+", " ", c.get("detail", ""))[:120]
                report_lines.append("- %s ｜ %s" % (c["name"], reason))
            report_lines.append("")
        if known_hits:
            report_lines.append("### 已知渠道速览（不重复提醒）")
            seen_k = set()
            for c in known_hits:
                key = c["name"].lower()
                if key in seen_k:
                    continue
                seen_k.add(key)
                # 🔴 2026-12-18：已切断渠道标 ⛔；⚡ 混合计费平台另标（两者可同时命中，合成一行不重复措辞）
                cr = cutoff_reason(c["name"])
                hb = hybrid_billing_note(c["name"])
                marks = []
                if cr:
                    marks.append("⛔")
                if hb:
                    marks.append("⚡")
                if marks:
                    parts = []
                    if cr:
                        parts.append("已切断·仅供备查 → %s" % cr)
                    if hb:
                        parts.append("混合计费 → %s；接入前须先查官方免费额度模型清单 + 开启「用完即停」，不主动实测" % hb)
                    line = "- %s **%s**（%s）" % ("".join(marks), c["name"], " ｜ ".join(parts))
                else:
                    line = "- %s" % c["name"]
                if c.get("detail"):
                    line += " ｜ %s" % re.sub(r"\s+", " ", c["detail"])[:100]
                report_lines.append(line)
            report_lines.append("")
        if skipped:
            report_lines += ["### ❌ 非 API 模型（已过滤，不申请）",
                             "- 共 %d 条，只列前 25 条；非 HTTP API 跳过申请。" % len(skipped)]
            seen_skip = set()
            for c in skipped[:25]:
                key = c["name"].lower()
                if key in seen_skip:
                    continue
                seen_skip.add(key)
                reason = re.sub(r"\s+", " ", c.get("detail", ""))[:120]
                report_lines.append("- %s ｜ %s" % (c["name"], reason))
            report_lines.append("")
        print("  [%s] 卡片 %d · 主推国内 %d · 待验 %d · 海外不推荐 %d · 观望/下架 %d · 已知 %d · 非API过滤 %d" % (
            src["name"], len(cards), len(fresh), len(pending), len(foreign), len(observe), len(known_hits), len(skipped)))

    # 🔴 2026-12-17 口径核验（铁律#34）：文末单列高风险口径清单，防止「每日 N 万」被直接采信（LongCat 事故）
    if high_risk_notes:
        report_lines += [
            "---",
            "## ⚠️ 口径核验清单（高风险口径 · 接入前必须官方一手源核实）",
            "- 命中「每日/每天/刷新/重置/限时 N 天」类口径的卡片共 **%d** 条。" % len(high_risk_notes),
            "- 🔴 **铁律#34**：此类数字**禁止直接采信**，接入前必须先查官方 changelog/FAQ/定价页原文核实，",
            "  并确认①模型是否仍在役②机制属哪个模型/哪期内测。历史事故：`web_intel_2026-12-17.md` 第115行",
            "  「LongCat 每日 5000 万」实为 2026-05-29 已停服的 Flash-Lite 旧口径。",
            "",
        ]
        seen_hr = set()
        for sname, c in high_risk_notes:
            key = (sname, c["name"].lower())
            if key in seen_hr:
                continue
            seen_hr.add(key)
            models = "、".join(c["models"]) if c.get("models") else ""
            line = "- **%s** ｜ %s" % (c["name"], sname)
            if models:
                line += " ｜ 模型: %s" % models
            if c.get("detail"):
                line += " ｜ 口径: %s" % re.sub(r"\s+", " ", c["detail"])[:120]
            report_lines.append(line)
        report_lines.append("")

    # 🔴 2026-12-18 计费核实清单（防扣费·萧康拍板 A+）：文末单列所有命中计费细则的卡片，
    #   接入前必须先按官方定价页原文核实——免费额度是模型级还是账户级？额度用完是否按量扣费？
    #   历史事故：百度千帆卡片写「新用户免费」，实际免费额度是模型级，白名单混入无额度模型即按量计费，
    #   累计被扣近 30 元后账号级欠费封禁（403 account_overdue）。
    if payment_notes:
        n_hard = sum(1 for _, c in payment_notes if c.get("_payment_level") == "hard")
        n_soft = len(payment_notes) - n_hard
        report_lines += [
            "---",
            "## 💰 计费核实清单（⚠️ 防扣费门禁 · 接入前必须官方定价页原文核实）",
            "- 命中计费疑点的卡片共 **%d** 条（🔴 确定按量计费 %d 条 ｜ 🟡 额度型疑点 %d 条）。" % (len(payment_notes), n_hard, n_soft),
            "- 🔴 **萧康铁律（2026-12-18）**：情报站的「免费」二字**不等于不扣费**。接入前必须逐条核实：",
            "  ① 免费额度是**模型级**还是**账户级**？② 额度用完后**是否自动转按量扣费**（有无额度用尽即停的开关）？",
            "  ③ 单价多少？④ 是否需绑卡？——四条全部确认「不扣费」才可接入。",
            "  **百度千帆已被扣近 30 元**（模型级免费额度混入按量计费模型→欠费封禁），这是血的教训。",
            "",
        ]
        seen_pm = set()
        for sname, c in payment_notes:
            key = (sname, c["name"].lower())
            if key in seen_pm:
                continue
            seen_pm.add(key)
            models = "、".join(c["models"]) if c.get("models") else ""
            lvl = "🔴 按量疑点" if c.get("_payment_level") == "hard" else "🟡 额度疑点"
            line = "- %s **%s** ｜ %s ｜ 命中: `%s`" % (lvl, c["name"], sname, c.get("_payment_risk", ""))
            if models:
                line += " ｜ 模型: %s" % models
            if c.get("detail"):
                line += " ｜ 口径: %s" % re.sub(r"\s+", " ", c["detail"])[:120]
            report_lines.append(line)
        report_lines.append("")

    md = "\n".join(report_lines)
    print("  情报 md 共 %d 行" % len(report_lines))
    if dry_run:
        print("  [DRY-RUN] 未落盘")
        return None
    out_dir = os.path.join(known_out_dir(), "模型变更日志")
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, "web_intel_%s.md" % today)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(md)
    print("  ✅ 情报已落盘 → %s" % out_path)
    return out_path


# ============================================================ 抓取
def fetch(url, timeout=TIMEOUT, mirrors=None, min_len=200):
    """直连（斩代理）抓取，返回 (ok, text, used_url)。
    🔴 2026-12-17 镜像回退：主源失败（超时/被墙/断连）→ 按序尝试 mirrors 备用镜像，
    命中即用；全部失败才记跳过。min_len：防空响应/错误页判据（过短视为失败，换镜像）。
    """
    urls = [url] + list(mirrors or [])
    last_err = ""
    for u in urls:
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(u, headers=HEADERS)
        try:
            with op.open(req, timeout=timeout) as r:
                raw = r.read()
                if len(raw) < min_len:  # 防空响应/错误页（如 GitHub 404 页、CDN 拒绝对话）
                    last_err = "空/过短响应(%dB)" % len(raw)
                    continue
                return True, raw.decode("utf-8", "replace"), u
        except urllib.error.HTTPError as e:
            last_err = "HTTP %d" % e.code
            continue
        except Exception as e:
            last_err = "%s: %s" % (type(e).__name__, str(e)[:80])
            continue
    return False, last_err, url


def strip_tags(page):
    t = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", page, flags=re.I)
    t = re.sub(r"<br\s*/?>", "\n", t, flags=re.I)
    t = re.sub(r"<[^>]+>", "|", t)
    t = _html.unescape(t)
    t = re.sub(r"\|+", "|", t)
    t = re.sub(r"\n\s*\|\s*", " | ", t)
    return t


# ============================================================ 卡片解析
# token-fbi / tokenmost / aitujian 卡片形如：
#   |标签组|渠道名|模型串|额度描述|...链接...|   （渠道名=首块非标签文本）
# 策略：对清洗后文本按「|」切块，找形如「渠道名 + 后续含额度/模型描述」的连续块。
CARD_TAG_WORDS = {"全部", "大模型 API", "AI 编程/工具", "长期免费", "限时活动",
                  "注册赠送", "工具", "免费层", "免费大模型", "⭐ 站长推荐",
                  "前往", "点击领取 →", "查看领取入口 ↗", "领取", "注册即用",
                  "app", "api", "dev", "gpu", "student", "vps", "deploy"}
QUOTA_HINT = re.compile(r"(免费|限免|赠|token|积分|次\s*/\s*(天|日|月)|额度|¥\s*0|\$0|0\s*元|白嫖|永久|有效期|清零|重置)", re.I)
# 🔴 2026-12-17 口径核验（铁律#34）：高风险口径 = 「每日/每天/刷新/重置/限时 N 天」类。
#   这些是事故重灾区（LongCat「每日 5000 万」实为已下线 Flash-Lite 旧口径），
#   命中 = 接入前必须先官方一手源核实，禁止直接采信。仅作「标注提醒」，不改变五桶分类。
HIGH_RISK_QUOTA = re.compile(
    r"(每日|每天|每日\s*\d|每天\s*\d|/\s*(天|日|月)|每\s*天|刷新|重置|清零|次日|凌晨|"
    r"限时\s*\d+\s*(天|日|月)|有效期\s*\d+\s*(天|日|月)|"
    r"\d+\s*(万|亿)\s*(tokens?|t)\s*(/\s*|每|每天|每日)|"
    r"(tokens?|t)\s*/\s*(天|日|月)|次\s*/\s*(天|日|月))", re.I)


def is_high_risk_quota(c):
    """命中高风险口径（每日/刷新/限时 N 天等）→ True。接入前须官方一手源核实。"""
    blob = c.get("detail", "") + " " + " ".join(c.get("models", []))
    return bool(HIGH_RISK_QUOTA.search(blob))


# 🔴 2026-12-18 计费核实门禁（萧康拍板 A+ · 百度千帆被扣近 30 元事故驱动）
#   事故复盘：千帆卡片写「新用户免费额度」，实际免费额度是**模型级**——白名单里混入
#   无免费额度的模型，实测即按量计费（¥0.002/千token），账户余额被扣到负 → 403 account_overdue。
#   情报站卡片天然只写「免费」，**从不写计费细则**，所以每条可接卡片都必须挂门禁：
#   命中「按量/计费/资源包/充值/欠费/小数单价(¥0.002)/元每千token」等计费特征 → 标 ⚠️，
#   接入前必须先查官方定价页原文核实，禁止直接采信「免费」二字。
PAYMENT_RISK = re.compile(
    r"(按量|计费|后付费|预付费|资源包|充值|欠费|余额|扣费|扣款|代金券|优惠券|"
    r"试用期|试用\s*\d+\s*天|超出.{0,8}(收费|按量|计费)|超额.{0,8}(收费|按量|计费)|"
    r"[¥￥]\s*0?\.\d+|"                               # ¥0.002 小数单价 = 按量计费铁证（¥0/¥0.0 不命中）
    r"[¥￥]\s*[1-9]\d*|"                              # 非零金额（¥1/¥0.5 起；¥0 归豁免）
    r"[1-9]\d*(\.\d+)?\s*元\s*/\s*(千|百万|万|[kKmM]|千\s*tokens?|M\s*tokens?)|"  # 非零单价（0元/免费不命中）
    r"元\s*每\s*(千|百万|万)|"
    r"(tokens?|t)\s*/\s*元)", re.I)

# 🔴 额度型软信号：卡片只写「赠送/新用户/体验/绑卡」，**没说用完怎么办**——
#   这正是千帆的坑：写「赠送 100 万 tokens」，实际是模型级额度，用完自动转按量扣费。
#   命中软信号 → 不是「确定扣费」，而是「额度型·用完是否扣费未知」，同样必须官方核实。
PAYMENT_SOFT = re.compile(
    r"(赠送|注册即送|即送|免费额度|免费\s*\d+\s*(万|亿)?\s*(tokens?|t)|体验金|"
    r"绑卡|绑定.{0,4}(卡|信用卡)|信用卡|银行卡|实名认证|需实名|预付费)", re.I)


def payment_risk(c):
    """计费风险检测，返回 (level, keyword)：
      - "hard"（确定按量计费/单价/资源包/欠费/超出收费）→ 一定按量扣费，必须官方核实；
      - "soft"（赠送/新用户/体验/绑卡等额度型信号）→ 用完是否自动转按量未知，同样须核实；
      - None → 无计费特征，或卡片明确承诺「永久免费/长期免费/0元」。
    注意：情报站不写计费细则，无命中 ≠ 一定免费；命中 = 一定有计费疑点。
    🔴 2026-12-18 二修：卡片明确写「永久免费/长期免费/免费使用/0 元」→ 视为明确承诺，
      不再打 soft 疑点（否则「永久免费 100 万/天」这种真免费也会被误标）。
      但 hard（按量/单价/超出收费/资源包）优先，永久免费 + 超出按量 = 仍按量。"""
    blob = c.get("detail", "") + " " + " ".join(c.get("models", []))
    m = PAYMENT_RISK.search(blob)
    if m:
        return "hard", m.group(0)
    if re.search(r"永久免费|长期免费|终身免费|免费使用|0\s*元|\$0\b", blob, re.I):
        return None
    m = PAYMENT_SOFT.search(blob)
    if m:
        return "soft", m.group(0)
    return None
MODEL_ID_HINT = re.compile(
    r"(glm[-\w.]*|qwen[-\w.]*|deepseek[-\w.]*|doubao[-\w.]*|kimi[-\w.]*|llama[-\w.]*|"
    r"nemotron[-\w.]*|ernie[-\w.]*|gpt-oss[-\w.]*|gemma[-\w.]*|spark[-\w.]*)", re.I)
# 非大模型 API 额度（VPS/算力/学生认证/IDE 订阅/图片视频工具）——不进"新渠道"候选：
# 本机模型池只吃模型 API，这些对我们没用，混进来只是噪音（萧康"不白忙"原则）。
NON_API_HINT = re.compile(
    r"(vps|学生|教师|教育邮箱|\.edu|GPU|算力|核时|Notebook|沙箱|codespaces|cloud shell|"
    r"colab|kaggle|modal|云电脑|域名|部署|免费层：|补全|订阅|积分/月|免费 GPU|"
         r"沙箱环境|云开发|边缘计算|函数|静态站|Postgres|存储|容器|VPS"
         r"|免费档$|：免费档$|app 免费版|图像|音乐|语音|海报|PPT|网页生成|浏览器|"
         r"云额度|terminal|终端|Linux|Startups|Activate|代金券)")


def parse_cards(txt):
    """粗解析卡片：返回 [{name, detail, models}]。
    渠道名 = 块序列里第一个「非标签、2-40 字、不含额度词」的块；其后 1-2 块为模型串/额度描述。
    🔴 2026-12-14 降噪：① 垃圾名直接拒（复核/核验日期、表头、FAQ、散文碎片）；
    ② 核验/复核型垃圾名若 detail 里有「查看领取入口 ↗ <真实渠道>」则抢救出真实渠道名；
    ③ 纯域名型 detail（token.taiha.cn ↗）不单独算额度证据，须有模型串才保留。"""
    blocks = [b.strip() for b in txt.split("|")]
    junk = re.compile(  # 🔴 2026-12-14 修：旧版 ^(复核… 括号未闭合→编译炸；改「每分支自带 ^」+ 总括号配平
        r"(^复核\s*\d{4}-\d{2}-\d{2}|^核验\s*\d{4}-\d{2}-\d{2}|^待复核|^下架原因|^Q\d+|"
        r"^服务商$|^说明$|^入口$|^api$|^月度汇总|^本页数据|^查看一次性|^查看领取|"
        r"^长期有效$|^新用户有效$|^实时更新$|^常见问题$|^按使用场景|^热门横向对比|"
        r"^按使用场景与工具$|^一次性 API 资源包$|^内置模型网关$|^按调用次数$|^无条件领取$|"
        r"^项、|^项，|^项覆盖|^按热门模型|^平台目录$|^有条件领取$|^观望原因|^按模型|^按厂商|"
        r"^免费 AI API 额度总表$|^领取攻略$|^如何领取|更新于\s*\d{4}|[？?？]{2,}$|[？?？]$|"
        r"纳闷|怎么办|靠不靠谱|能用吗|赚了几千|^AI图鉴$)"
    )
    domain_only = re.compile(r"^[a-z0-9\.\-]+\.[a-z]{2,}(?:\s*↗)?$", re.I)
    rescue = re.compile(r"查看领取入口\s*↗\s*([A-Za-z0-9][\w\.\-·]*|\u4e00-\u9fff[\u4e00-\u9fff\w·\.\-]*)")
    cards = []
    seen = set()
    i = 0
    while i < len(blocks):
        b = blocks[i]
        if (2 <= len(b) <= 30 and not QUOTA_HINT.search(b)
                and not MODEL_ID_HINT.search(b) and b not in CARD_TAG_WORDS
                and not b.startswith("http") and "·" not in b and not junk.search(b)
                and "，" not in b and "。" not in b and "、" not in b[:4]):
            # 候选渠道名：向后看 2 块，必须含额度描述或模型串才算卡片
            detail_blocks, j = [], i + 1
            while j < min(i + 4, len(blocks)) and j <= i + 3:
                d = blocks[j]
                if not d or len(d) > 400:
                    break
                detail_blocks.append(d)
                j += 1
                if QUOTA_HINT.search(d) and j - i >= 2:
                    break
            detail = " ".join(detail_blocks)
            models = [m.lower() for m in MODEL_ID_HINT.findall(detail)]
            detail_is_domain = all(domain_only.match(x) or not x for x in detail_blocks)
            if QUOTA_HINT.search(detail) and not detail_is_domain or models:
                cards.append({
                    "name": b,
                    "detail": detail[:300],
                    "models": sorted(set(models))[:12],
                })
                i = j
                continue
        # 垃圾名抢救：「核验/复核 日期」块的真实渠道藏在 detail 的「查看领取入口 ↗ X」里
        if junk.search(b) and b[:2] in ("复核", "核验", "待复"):
            m2 = None
            j = i + 1
            while j < min(i + 5, len(blocks)):
                m2 = rescue.search(blocks[j])
                if m2:
                    break
                j += 1
            if m2:
                real = m2.group(1).strip()
                quota = " ".join(blocks[i + 1:j + 1])
                models = [m.lower() for m in MODEL_ID_HINT.findall(quota)]
                if 2 <= len(real) <= 40 and real not in seen:
                    seen.add(real)
                    cards.append({"name": real, "detail": quota[:300],
                                 "models": sorted(set(models))[:12]})
        i += 1
    # 按渠道名去重（同渠道多卡片保留第一条）
    out, names = [], set()
    for c in cards:
        key = c["name"].lower()
        if key not in names:
            names.add(key)
            out.append(c)
    return out


def parse_markdown_table(txt):
    """GitHub free-models.md：表格行 | 平台 | 免费模型 | 模型ID | 限额 | 门槛 |。
    🔴 2026-12-17 修（既有 bug）：models 原为字符串，下游 `"、".join()` 逐字符拆开（q、i、n、i、u...）。
    现拆成列表（按 ,、;| 和空白，保留 / 路径分隔），与 parse_cards 输出结构一致。"""
    out = []
    for ln in txt.splitlines():
        if not ln.startswith("|") or ln.strip().startswith("|--") or ln.strip().startswith("| -"):
            continue
        cells = [c.strip() for c in ln.strip().strip("|").split("|")]
        if len(cells) >= 3 and cells[0] not in ("平台", "渠道"):
            models_raw = cells[1][:200] if len(cells) > 1 else ""
            models = [m.lower() for m in re.split(r"[,、;|\s]+", models_raw)
                      if m and len(m) > 1]
            out.append({"name": cells[0], "detail": cells[-1][:120], "models": models})
    return out


if __name__ == "__main__":
    print("=" * 58)
    print("  免费模型情报巡检（web_intel_scan）")
    print("=" * 58)
    run(dry_run=("--dry-run" in sys.argv))
