@echo off
chcp 65001 >nul
title 安装第二层哨兵计划任务
setlocal EnableExtensions

REM ============================================================
REM  第二层哨兵 —— Windows 计划任务注册器（双击即用，无需管理员）
REM
REM  作用：每 3 分钟 bootstrap 一次。bootstrap 每次会：
REM        ① 自己跑一轮判定，直接保证 watchdog 在（常驻哨兵被杀时由它补位）
REM        ② 常驻哨兵不在 → 派生一个
REM
REM  🔴 2026-10-22 全天实测结论：这是整个守护体系的唯一真正兜底层。
REM     从 WorkBuddy 会话内派生的 pythonw 常驻进程会被反复回收，实测存活
REM     20s ~ 30min 不等（当天 8 次看门狗+路由双死）。计划任务由 svchost.exe
REM     持有，不受任何会话回收影响 —— 17:06 实测它独立完成整条恢复链。
REM     Startup 入口与常驻哨兵只是加速器（把恢复延迟从分钟级压到 60s）。
REM
REM  哨兵本身已带单例锁（Global\RouterSentrySecondLayer），所以高频触发
REM  完全安全：已有哨兵在跑时 bootstrap 只做一次 OpenMutexW 探测就退出。
REM  单次开销 = 一次 /health 探测 + 一次进程存活查询 + 一次锁探测。
REM
REM  🔴 注册方式踩过的两个坑（2026-10-22 实测）：
REM     ① 用 schtasks 的 /SC MINUTE /MO 3 会报密码校验/权限失败；
REM        改用 PowerShell 的 Register-ScheduledTask 原生命令，当前用户即可。
REM     ② New-ScheduledTaskTrigger -Daily 与 -At 参数集冲突会报错，
REM        且 ExecutionTimeLimit 设 (New-TimeSpan -Minutes 0) 会导致任务
REM        注册成功但从不运行（LastTaskResult=267009 SCHED_S_TASK_HAS_NOT_RUN）。
REM        正确写法见下面 PS 块：-Once + RepetitionInterval + [TimeSpan]::Zero。
REM
REM  卸载：powershell -NoProfile -Command "Unregister-ScheduledTask -TaskName RouterSentryBootstrap -Confirm:0"
REM ============================================================

set TASKNAME=RouterSentryBootstrap
rem 🔧 2026-12-08 skill 化：PY 支持环境变量覆盖；SENTRY/SENTRY_DIR 用 %~dp0 推导。
set PY=C:\Python314\pythonw.exe
if defined ROUTER_PYTHON set PY=%ROUTER_PYTHON%
set SENTRY=%~dp0sentry.py
for %%i in ("%~dp0.") do set SENTRY_DIR=%%~fi

echo ============================================================
echo  第二层哨兵计划任务安装
echo ============================================================
echo.

if not exist "%PY%" (
    echo [失败] 找不到 Python 解释器: %PY%
    echo        本脚本依赖系统 Python 3.14（C:\Python314）
    goto :end
)
if not exist "%SENTRY%" (
    echo [失败] 找不到哨兵脚本: %SENTRY%
    goto :end
)
if not exist "%SENTRY_DIR%\watchdog.py" (
    echo [失败] 找不到 watchdog.py，工作目录可能不对
    goto :end
)

echo [1/3] 注册计划任务: 每 3 分钟 bootstrap 一次...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$a = New-ScheduledTaskAction -Execute '%PY%' -Argument '\"%SENTRY%\" --bootstrap' -WorkingDirectory '%SENTRY_DIR%';" ^
  "$t = New-ScheduledTaskTrigger -Once -At (Get-Date).AddSeconds(5) -RepetitionInterval (New-TimeSpan -Minutes 3);" ^
  "$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero);" ^
  "$o = New-ScheduledTask -Action $a -Trigger $t -Settings $s -Description 'RouterSentry bootstrap every 3 min';" ^
  "Unregister-ScheduledTask -TaskName '%TASKNAME%' -Confirm:0 -ErrorAction SilentlyContinue;" ^
  "Register-ScheduledTask -TaskName '%TASKNAME%' -InputObject $o -Force | Out-Null;" ^
  "Start-ScheduledTask -TaskName '%TASKNAME%';" ^
  "Start-Sleep -Seconds 3;" ^
  "Get-ScheduledTaskInfo -TaskName '%TASKNAME%' | Select-Object LastRunTime, LastTaskResult, NextRunTime | Format-List"

echo.
echo [2/3] 检查任务状态...
powershell -NoProfile -Command ^
  "$i = Get-ScheduledTaskInfo -TaskName '%TASKNAME%' -ErrorAction SilentlyContinue;" ^
  "if (-not $i) { Write-Host '  [失败] 任务未注册成功' }" ^
  "elseif ($i.LastTaskResult -ne 0) { Write-Host ('  [警告] LastTaskResult=' + $i.LastTaskResult) }" ^
  "else { Write-Host '  [成功] 任务已注册并成功运行过一次（LastTaskResult=0）' }"

echo [3/3] 观察当前守护进程...
tasklist /FI "IMAGENAME eq pythonw.exe" 2>nul | findstr /I "pythonw.exe"

echo.
echo ============================================================
echo  守护结构
echo ============================================================
echo   计划任务(3min bootstrap)
echo        →  哨兵 sentry.py(60s 判定)
echo        →  看门狗 watchdog.py(10s 心跳)
echo        →  路由 failover_router.py :8788
echo
echo  哨兵只保证看门狗活着，绝不碰路由（避免两层看门狗抢 8788）。
echo  看门狗与哨兵各自带全局单例锁，重复触发不会产生重复进程。
echo.
echo  日志:
echo    %SENTRY_DIR%\sentry.log            哨兵判定与处置
echo    %SENTRY_DIR%\sentry.log.boot       bootstrap 派生记录
echo    %SENTRY_DIR%\watchdog.log          看门狗（心跳每 10 秒）
echo    %SENTRY_DIR%\failover_router.log   路由请求与换模型
echo ============================================================
echo.
echo  [可选] 若 8788 当前掉线，请双击同目录「启动中继守护.bat」立即恢复。
echo         即使不点，计划任务也会在 3 分钟内自动接管。
echo.

:end
endlocal
pause
