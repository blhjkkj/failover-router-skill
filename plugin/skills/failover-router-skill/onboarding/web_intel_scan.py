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
    {"name": "GitHub-FreeToken",
     "url": "https://raw.githubusercontent.com/konglong87/free-AI-free-token/main/docs/free-models.md",
     "kind": "markdown",
     "desc": "free-AI-free-token 开源清单（markdown 表格，备用源）"},
]

TIMEOUT = 20
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

# ---- 已知渠道指纹：models.json vendor 标签 + 情报源里高频出现的渠道名 → 归一化匹配词
# 命中任一 = 该渠道「本机已覆盖/已知」，不进新渠道清单（仍进「已知渠道速览」备查）
KNOWN_VENDOR_HINTS = [
    "siliconflow", "硅基", "nvidia", "amd", "tokenhub", "tencent", "腾讯",
    "qianfan", "百度", "百帆", "agnes", "dashscope", "百炼", "阿里", "通义", "千问办公",
    "volcengine", "火山", "智谱", "z.ai", "zai", "bigmodel", "商汤", "sensenum", "sensenova",
    "openrouter", "groq",  # 情报站常客，登记进已知（暂不接但已知晓，避免每日刷屏）
]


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


def classify(c, known):
    """四桶：fresh=新渠道待决策 / observe=观望区·下架（仅备查）/
    skip=非大模型 API 额度（VPS/学生认证/IDE 等，本机池用不上）/ known=本机已覆盖。"""
    d = c.get("detail", "") + " " + " ".join(c.get("models", []))
    if "观望" in d or "下架" in d or "非模型额度" in d:
        return "observe"
    if NON_API_HINT.search(d):
        return "skip"
    if is_known_channel(c["name"], known):
        return "known"
    return "fresh"


# ============================================================ 主流程
def run(dry_run=False):
    known = load_known_vendors()
    today = time.strftime("%Y-%m-%d")
    report_lines = [
        "# 免费模型情报巡检 %s" % today,
        "",
        "> 全网搜索班底（web_intel_scan 自动产出）：以下为**情报站**里出现的免费渠道，",
        "> 对照本机 models.json 去重后的**新渠道/新口径**清单。",
        "> ⚠️ 本文件只作参考，**不自动接入**——是否申请 key / 加进白名单由萧康拍板。",
        "",
    ]
    for src in SOURCES:
        ok, text = fetch(src["url"])
        if not ok:
            report_lines += ["## %s" % src["name"], "⚠️ 抓取失败（%s）——本轮跳过。" % text, ""]
            print("  ⚠️ [%s] 抓取失败: %s" % (src["name"], text[:60]))
            continue
        if src["kind"] == "cards":
            txt = strip_tags(text)
            cards = parse_cards(txt)
        else:
            cards = parse_markdown_table(text)
        fresh, observe, known_hits, skipped = [], [], [], []
        for c in cards:
            b = classify(c, known)
            {"fresh": fresh, "observe": observe, "known": known_hits, "skip": skipped}[b].append(c)
        report_lines += [
            "## %s" % src["name"],
            "- 来源：%s（%s）" % (src["url"], src["desc"]),
            "- 卡片总数：%d ｜ **新渠道（待决策）：%d** ｜ 观望/下架（备查）：%d ｜ 已知渠道：%d ｜ 非 API 已过滤：%d"
            % (len(cards), len(fresh), len(observe), len(known_hits), len(skipped)),
            "",
            "### ✅ 新渠道（需萧康决策是否申请）",
        ]
        if fresh:
            for c in fresh:
                models = "、".join(c["models"]) if c.get("models") else ""
                line = "- **%s**" % c["name"]
                if models:
                    line += " ｜ 模型: %s" % models
                if c.get("detail"):
                    line += " ｜ 口径: %s" % re.sub(r"\s+", " ", c["detail"])[:140]
                report_lines.append(line)
        else:
            report_lines.append("- （本轮无新渠道）")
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
        print("  [%s] 卡片 %d · 新渠道 %d · 观望/下架 %d · 已知 %d · 非API过滤 %d" % (
            src["name"], len(cards), len(fresh), len(observe), len(known_hits), len(skipped)))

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
def fetch(url, timeout=TIMEOUT):
    """直连（斩代理）抓取，返回 (ok, text)。"""
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with op.open(req, timeout=timeout) as r:
            raw = r.read()
            return True, raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return False, "HTTP %d" % e.code
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, str(e)[:80])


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
    """GitHub free-models.md：表格行 | 平台 | 免费模型 | 模型ID | 限额 | 门槛 |。"""
    out = []
    for ln in txt.splitlines():
        if not ln.startswith("|") or ln.strip().startswith("|--") or ln.strip().startswith("| -"):
            continue
        cells = [c.strip() for c in ln.strip().strip("|").split("|")]
        if len(cells) >= 3 and cells[0] not in ("平台", "渠道"):
            out.append({"name": cells[0], "detail": cells[-1][:120],
                        "models": cells[1][:200] if len(cells) > 1 else ""})
    return out


if __name__ == "__main__":
    print("=" * 58)
    print("  免费模型情报巡检（web_intel_scan）")
    print("=" * 58)
    run(dry_run=("--dry-run" in sys.argv))
