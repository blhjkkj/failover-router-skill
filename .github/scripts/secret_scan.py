#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CI 门禁：扫描所有 git tracked 文件，命中疑似厂商 API Key 即失败。

与 D:/WorkBuddy/模型接入/push_router_to_github.py 的 SECRET_PAT 保持同步。
"""
import os
import re
import subprocess
import sys

SECRET_PAT = re.compile(
    r"sk-[A-Za-z0-9]{16,}"
    r"|pk-[A-Za-z0-9]{20,}"
    r"|ak_[A-Za-z0-9]{20,}"
    r"|api[_-]?key\s*[:=]\s*['\"][A-Za-z0-9_-]{16,}"
    r"|AKID[A-Za-z0-9]{10,}"
    r"|Bearer\s+[A-Za-z0-9._-]{20,}", re.I)


def main():
    files = subprocess.check_output(["git", "ls-files", "-z"]).decode("utf-8", "replace").split("\0")
    files = [f for f in files if f and os.path.isfile(f)]
    hits = []
    for f in files:
        try:
            with open(f, "r", encoding="utf-8", errors="replace") as fh:
                for i, line in enumerate(fh, 1):
                    if SECRET_PAT.search(line):
                        hits.append(f"{f}:{i}: {line.strip()[:80]}")
        except OSError:
            pass
    print(f"密钥扫描：{len(files)} 个 tracked 文件，命中 {len(hits)} 处")
    for h in hits[:20]:
        print("  ! " + h)
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
