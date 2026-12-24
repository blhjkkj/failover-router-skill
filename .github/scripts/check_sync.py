#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CI 门禁：守护「四副本 sha 对齐 + 内嵌层同步 + 运行态零入库」。

背景：2026-12-24 开源化收口时发现 4 份 failover_router.py 漂移 1683 行、
运行态 .bak/heartbeat 误入库；本门禁把人工纪律变成机器检查。
"""
import hashlib
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
NEST = os.path.join(ROOT, "plugin", "skills", "failover-router-skill")

ROUTER_COPIES = [
    os.path.join(ROOT, "failover_router.py"),
    os.path.join(ROOT, "scripts", "failover_router.py"),
    os.path.join(NEST, "scripts", "failover_router.py"),
]
SYNC_FILES = ["SKILL.md", "TROUBLESHOOTING.md", "README.md", "LICENSE",
              "requirements.txt", ".gitignore"]
SYNC_DIRS = ["onboarding", "scripts", "templates", "tests"]
RUNTIME_FILES = {
    "watchdog.heartbeat", ".failover_health.json", ".promo_daily.json",
    ".dead_catalog.json", ".catalog_drift.json",
}
RUNTIME_SUFFIX = (".log", ".pid", ".pyc", ".bak")


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def main():
    errors = []

    # 1. router 副本 sha 一致（生产为第 4 份，在 dev 机另行核对）
    digests = [sha(p) for p in ROUTER_COPIES if os.path.isfile(p)]
    if len(digests) != len(ROUTER_COPIES):
        errors.append("router 副本缺失")
    elif len(set(digests)) != 1:
        errors.append("router 副本 sha 不一致: " + ", ".join(d[:10] for d in digests))
    else:
        print(f"router 三副本一致: {digests[0][:16]}")

    # 2. 外层 → 内嵌层同步文件一致
    for fn in SYNC_FILES:
        a, b = os.path.join(ROOT, fn), os.path.join(NEST, fn)
        if os.path.isfile(a) and (not os.path.isfile(b) or sha(a) != sha(b)):
            errors.append(f"内嵌层不同步: {fn}")
    for d in SYNC_DIRS:
        src = os.path.join(ROOT, d)
        if not os.path.isdir(src):
            continue
        for r, _dirs, files in os.walk(src):
            rel = os.path.relpath(r, src)
            for fn in files:
                if fn in RUNTIME_FILES or fn.endswith(RUNTIME_SUFFIX):
                    continue
                a = os.path.join(r, fn)
                b = os.path.join(NEST, d, "" if rel == "." else rel, fn)
                if not os.path.isfile(b) or sha(a) != sha(b):
                    errors.append(f"内嵌层不同步: {os.path.relpath(a, ROOT)}")

    # 3. tracked 文件零运行态
    tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT)
    for raw in tracked.decode("utf-8", "replace").split("\0"):
        if not raw:
            continue
        fn = os.path.basename(raw)
        if fn in RUNTIME_FILES or fn.endswith(RUNTIME_SUFFIX):
            errors.append(f"运行态误入库: {raw}")

    if errors:
        print("❌ 一致性门禁失败：")
        for e in errors[:30]:
            print("  - " + e)
        return 1
    print("✅ 四副本/内嵌层一致，运行态零入库")
    return 0


if __name__ == "__main__":
    sys.exit(main())
