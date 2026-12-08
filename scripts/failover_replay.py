#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
failover_replay.py —— 重放中继"全灭兜底"入队的任务

当所有模型同时不可用时，中继会把「完整 payload + 上下文」存进 _failover_queue/。
网络/额度恢复后，跑本脚本即可把积压任务原样补跑（上下文一字不改）。

用法：
    python failover_replay.py            # 重放全部（成功则删除队列文件）
    python failover_replay.py --dry      # 只列出待重放任务，不执行
    python failover_replay.py --keep     # 重放但保留队列文件
    python failover_replay.py --max-age 24   # 超过 N 小时的任务直接归档不重放（默认 24）

🔴 2026-10-17 10:40 防呆（三个实测坑）：
    ① 结果只到 console：本脚本把 dispatch 结果 print 到stdout，**不会送回客户端**——
       客户端早在"全灭"时就收到了 200+[FAILOVER-QUEUED] 提示并翻篇。所以重放只适合
       人工抢救/对账，不能当"补发给用户"的机制。真正的"不间断"靠 dispatch 内的
       hold-and-retry（轮间休眠等冷却）+ peek 无缝换人，不靠队列重放。
    ② 超龄任务无意义：任务带完整对话上下文，但会话早已结束（实测积压 10 个全是
       15 小时前的旧会话），重放烧额度还没人看。默认 --max-age 24h 超龄直接归档。
    ③ 无守护进程：本脚本是一次性手动工具，没有任何进程自动跑它——别指望"网络恢复后
       自动补跑"。要自动恢复靠中继自身的候选轮转。
"""
import json
import os
import sys
import glob
import time

HERE = os.path.dirname(os.path.abspath(__file__))
QUEUE_DIR = os.path.join(HERE, "_failover_queue")
DONE_DIR = os.path.join(QUEUE_DIR, "_done")
ARCHIVE_DIR = os.path.join(QUEUE_DIR, "_archive")
sys.path.insert(0, HERE)
import failover_router as fr  # 复用同一套调度逻辑


def _max_age_hours():
    for i, a in enumerate(sys.argv):
        if a == "--max-age" and i + 1 < len(sys.argv):
            try:
                return float(sys.argv[i + 1])
            except ValueError:
                pass
    return 24.0


def main():
    dry = "--dry" in sys.argv
    keep = "--keep" in sys.argv
    max_age_h = _max_age_hours()
    files = sorted(glob.glob(os.path.join(QUEUE_DIR, "task_*.json")))
    if not files:
        print("✅ 队列为空，没有待重放任务")
        return
    print("发现 %d 个待重放任务（超 %gh 直接归档不重放）：\n" % (len(files), max_age_h))
    now = time.time()
    for i, path in enumerate(files, 1):
        try:
            job = json.load(open(path, encoding="utf-8"))
        except Exception as e:
            print("  %d) %s  ⚠️ 读取失败: %s" % (i, os.path.basename(path), e))
            continue
        # 🔴 2026-10-17 超龄归档：旧会话重放无意义
        try:
            job_ts = time.mktime(time.strptime(job.get("ts", "")[:19], "%Y-%m-%dT%H:%M:%S"))
        except Exception:
            job_ts = os.path.getmtime(path)
        age_h = (now - job_ts) / 3600.0
        if age_h > max_age_h:
            os.makedirs(ARCHIVE_DIR, exist_ok=True)
            os.replace(path, os.path.join(ARCHIVE_DIR, os.path.basename(path)))
            print("  %d) %s | %.1f 小时前 | 超龄 -> 已归档（不重放）"
                  % (i, os.path.basename(path), age_h))
            continue
        msgs = (job.get("payload") or {}).get("messages") or []
        preview = ""
        for m in reversed(msgs):
            if m.get("role") == "user":
                preview = str(m.get("content", ""))[:60].replace("\n", " ")
                break
        print("  %d) %s | %s | %d 条消息 | 最近错误: %s"
              % (i, os.path.basename(path), job.get("ts", "?")[:19], len(msgs), job.get("last_err", "?")[:50]))
        print("     最近一次提问: %s" % (preview or "(无)"))
        if dry:
            continue
        status, body, used = fr.dispatch(job["payload"])
        if used == "failover/exhausted":
            print("     ❌ 仍不可用，保留在队列")
            continue
        msg = ""
        try:
            msg = (json.loads(body)["choices"][0]["message"].get("content") or "")[:80]
        except Exception:
            pass
        print("     ✅ 重放成功 | 模型=%s（注意：结果只在本窗口，不会送回原客户端）" % used)
        print("        回复: %s" % msg.replace("\n", " "))
        if not keep:
            os.makedirs(DONE_DIR, exist_ok=True)
            os.replace(path, os.path.join(DONE_DIR, os.path.basename(path)))
            print("        已归档到 _done/")
        time.sleep(0.5)
    if dry:
        print("\n（--dry 模式：未执行）")


if __name__ == "__main__":
    main()
