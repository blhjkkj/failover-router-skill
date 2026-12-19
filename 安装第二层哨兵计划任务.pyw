"""第二层哨兵计划任务安装器（零窗口 · 双击无任何可见 UI）
后台静默注册/更新 RouterSentryBootstrap 计划任务，本进程立即退出，用户零感知。
结果写入 sentry.log.boot，可事后查阅。
"""
import os
import sys
import subprocess
from datetime import datetime

ROUTER_DIR = os.path.dirname(os.path.abspath(__file__))
SENTRY_PY = os.path.join(ROUTER_DIR, "sentry.py")
LOG_FILE = os.path.join(ROUTER_DIR, "sentry.log.boot")
TASK_NAME = "RouterSentryBootstrap"


def _pick_pythonw():
    for p in (
        r"C:\Python314\pythonw.exe",
        os.path.join(os.path.dirname(sys.executable or "pythonw"), "pythonw.exe"),
        "pythonw",
    ):
        if p in ("pythonw",) or os.path.exists(p):
            return p
    return "pythonw"


def _log(msg):
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write("%s - %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def main():
    if not os.path.exists(SENTRY_PY):
        _log("❌ 找不到 sentry.py: %s" % SENTRY_PY)
        return
    pyw = _pick_pythonw()

    # 后台静默注册计划任务（powershell 结果写日志，不跳窗口）
    ps_cmd = (
        "$a = New-ScheduledTaskAction -Execute '%s' -Argument '\"%s\" --bootstrap' -WorkingDirectory '%s'; "
        "$t = New-ScheduledTaskTrigger -Once -At (Get-Date).AddSeconds(5) -RepetitionInterval (New-TimeSpan -Minutes 3); "
        "$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero); "
        "$o = New-ScheduledTask -Action $a -Trigger $t -Settings $s -Description 'RouterSentry bootstrap every 3 min'; "
        "Unregister-ScheduledTask -TaskName '%s' -Confirm:0 -ErrorAction SilentlyContinue; "
        "Register-ScheduledTask -TaskName '%s' -InputObject $o -Force | Out-Null; "
        "Start-ScheduledTask -TaskName '%s'; "
        "Start-Sleep -Seconds 3; "
        "$i = Get-ScheduledTaskInfo -TaskName '%s' -ErrorAction SilentlyContinue; "
        "if ($i) { ('注册成功 LastTaskResult=' + $i.LastTaskResult + ' NextRun=' + $i.NextRunTime) | Out-File -Append '%s' -Encoding utf8 } "
        "else { '注册失败' | Out-File -Append '%s' -Encoding utf8 }"
    ) % (pyw, SENTRY_PY, ROUTER_DIR,
         TASK_NAME, TASK_NAME, TASK_NAME, TASK_NAME, LOG_FILE, LOG_FILE)

    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-Command", ps_cmd],
            capture_output=True, text=True, timeout=30,
            creationflags=0x08000000,  # CREATE_NO_WINDOW
        )
        _log("📌 计划任务注册/更新完成（详见 sentry.log.boot 末行）")
    except Exception as e:
        _log("❌ 计划任务注册异常: %s" % e)


if __name__ == "__main__":
    main()
