#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键跑全部回归（不启动服务、隔离生产落盘文件）。

跑法：python tests/run_all.py
退出码：0 = 全部 ALL_PASS；1 = 有失败
"""
import glob
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CASES = sorted(glob.glob(os.path.join(HERE, "_test_*.py")))


def main():
    # 干净检出无用户配置时，自动指向零密钥 CI fixture（不覆盖用户已有配置）
    env = dict(os.environ)
    user_models = os.path.expanduser(os.path.join("~", ".workbuddy", "models.json"))
    fixture = os.path.join(HERE, "fixtures", "models.ci.json")
    if not env.get("ROUTER_MODELS_FILE") and not os.path.isfile(user_models):
        env["ROUTER_MODELS_FILE"] = fixture
        print("未发现用户 models.json，使用零密钥 CI fixture 跑回归")

    failed = []
    for path in CASES:
        name = os.path.basename(path)
        r = subprocess.run([sys.executable, path], cwd=ROOT, env=env,
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        tail = (r.stdout + r.stderr).strip().splitlines()
        verdict = tail[-1] if tail else "(no output)"
        print("%-42s %s  %s" % (name, "PASS" if r.returncode == 0 else "FAIL", verdict[:70]))
        if r.returncode != 0:
            failed.append(name)
    print("=" * 90)
    print("回归汇总：%d / %d 通过" % (len(CASES) - len(failed), len(CASES)))
    if failed:
        print("失败：" + ", ".join(failed))
        return 1
    print("✅ ALL_PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
