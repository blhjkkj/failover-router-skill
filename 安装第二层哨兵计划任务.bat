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
REM  🔧 2026-12-08 小白化改造：
REM    ① Python 路径不再硬编码 C:\Python314 → 自动探测。
REM    ② 路径错位修复：sentry.py / watchdog.py 在 scripts\ 子目录，
REM       老写法 %~dp0sentry.py 指到 skill 根目录会找不到 → 改 %~dp0scripts\。
REM
REM  🔴 2026-10-22 全天实测：这是守护体系唯一真正兜底层。计划任务由
REM     svchost.exe 持有，不受会话回收影响。哨兵带单例锁，高频触发安全。
REM  🔴 注册方式坑：schtasks /SC MINUTE 会报密码校验失败；必须用
REM     Register-ScheduledTask（-Once + RepetitionInterval + [TimeSpan]::Zero）。
REM  卸载：powershell -NoProfile -Command "Unregister-ScheduledTask -TaskName RouterSentryBootstrap -Confirm:0"
REM ============================================================

set TASKNAME=RouterSentryBootstrap
for %%i in ("%~dp0.") do set SENTRY_DIR=%%~fi
set SENTRY_DIR=%SENTRY_DIR%\scripts
set SENTRY=%SENTRY_DIR%\sentry.py

echo ============================================================
echo  第二层哨兵计划任务安装
echo ============================================================
echo.

REM ---------- 自动探测 Python（优先 pythonw，无窗口） ----------
set "PYW="
where py >nul 2>&1 && (
    for /f "tokens=*" %%p in ('py -3 -c "import sys,os;e=sys.executable;p=os.path.join(os.path.dirname(e),\"pythonw.exe\");print(p if os.path.exists(p) else e)" 2^>nul') do set "PYW=%%p"
)
if not defined PYW (
    where python >nul 2>&1 && (
        for /f "tokens=*" %%p in ('python -c "import sys,os;e=sys.executable;p=os.path.join(os.path.dirname(e),\"pythonw.exe\");print(p if os.path.exists(p) else e)" 2^>nul') do set "PYW=%%p"
    )
)
if not defined PYW (
    for %%c in (
        "%LOCALAPPDATA%\Programs\Python\Python314\pythonw.exe"
        "%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe"
        "%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe"
        "%LOCALAPPDATA%\Programs\Python\Python311\pythonw.exe"
        "%LOCALAPPDATA%\Programs\Python\Python310\pythonw.exe"
        "C:\Python314\pythonw.exe"
        "C:\Python313\pythonw.exe"
        "C:\Python312\pythonw.exe"
        "C:\Python311\pythonw.exe"
        "C:\Python310\pythonw.exe"
        "C:\Program Files\Python314\pythonw.exe"
        "C:\Program Files\Python313\pythonw.exe"
        "C:\Program Files\Python312\pythonw.exe"
        "C:\Program Files\Python311\pythonw.exe"
        "C:\Program Files\Python310\pythonw.exe"
        "%APPDATA%\.workbuddy\binaries\python\envs\default\Scripts\pythonw.exe"
    ) do (
        if not defined PYW if exist %%c set "PYW=%%~c"
    )
)

if not defined PYW (
    echo [失败] 没找到 Python 3。
    echo   请先安装 Python 3.10+（https://www.python.org/downloads/ ，勾选 Add to PATH）。
    goto :end
)
if not exist "%SENTRY%" (
    echo [失败] 找不到哨兵脚本: %SENTRY%
    echo   请确认本 bat 与 scripts\sentry.py 在同一目录树。
    goto :end
)
if not exist "%SENTRY_DIR%\watchdog.py" (
    echo [失败] 找不到 %SENTRY_DIR%\watchdog.py
    goto :end
)

echo [检测到 Python]: %PYW%
echo.

echo [1/3] 注册计划任务: 每 3 分钟 bootstrap 一次...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$a = New-ScheduledTaskAction -Execute '%PYW%' -Argument '\"%SENTRY%\" --bootstrap' -WorkingDirectory '%SENTRY_DIR%';" ^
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