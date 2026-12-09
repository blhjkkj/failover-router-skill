@echo off
chcp 65001 >nul
title 安装定时自愈计划任务（模型池保鲜+中继保活）
setlocal EnableExtensions

REM ============================================================
REM  定时自愈 —— Windows 计划任务注册器（双击即用，无需管理员）
REM
REM  作用：每 30 分钟静默跑一次 onboarding\auto_heal.py（pythonw 无窗口）：
REM        ① 轻量体检：中继 8788 在线？离线则复用 watchdog 拉起
REM        ② 智能判定：距上次深度扫描 >6h 或 可用模型 <5 条 才触发
REM        ③ 深度扫描：调 intake.py 全量实测接入新模型（写入即热生效）
REM
REM  对用户零干扰：后台跑、不开窗口、不在你等回答时做扫描。
REM
REM  🔧 Python 路径自动探测（不硬编码），复用哨兵安装器的稳妥写法。
REM  🔴 注册坑：schtasks /SC MINUTE 会报密码校验失败；必须用
REM     Register-ScheduledTask（-Once + RepetitionInterval + [TimeSpan]::Zero）。
REM  卸载：powershell -NoProfile -Command "Unregister-ScheduledTask -TaskName RouterAutoHeal -Confirm:0"
REM ============================================================

set TASKNAME=RouterAutoHeal
for %%i in ("%~dp0.") do set SKILL_DIR=%%~fi
set HEAL=%SKILL_DIR%\onboarding\auto_heal.py

echo ============================================================
echo  定时自愈计划任务安装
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
        "%ProgramFiles%\Python314\pythonw.exe"
        "%ProgramFiles%\Python313\pythonw.exe"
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
if not exist "%HEAL%" (
    echo [失败] 找不到自愈脚本: %HEAL%
    echo   请确认本 bat 与 onboarding\auto_heal.py 在同一目录树。
    goto :end
)

echo [检测到 Python]: %PYW%
echo [自愈脚本]: %HEAL%
echo.

echo [1/2] 注册计划任务: 每 30 分钟自愈一次...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$a = New-ScheduledTaskAction -Execute '%PYW%' -Argument '\"%HEAL%\"' -WorkingDirectory '%SKILL_DIR%';" ^
  "$t = New-ScheduledTaskTrigger -Once -At (Get-Date).AddSeconds(15) -RepetitionInterval (New-TimeSpan -Minutes 30);" ^
  "$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero);" ^
  "$o = New-ScheduledTask -Action $a -Trigger $t -Settings $s -Description 'Failover router auto-heal: model pool refresh + relay keepalive every 30 min';" ^
  "Unregister-ScheduledTask -TaskName '%TASKNAME%' -Confirm:0 -ErrorAction SilentlyContinue;" ^
  "Register-ScheduledTask -TaskName '%TASKNAME%' -InputObject $o -Force | Out-Null;" ^
  "Start-ScheduledTask -TaskName '%TASKNAME%';" ^
  "Start-Sleep -Seconds 4;" ^
  "Get-ScheduledTaskInfo -TaskName '%TASKNAME%' | Select-Object LastRunTime, LastTaskResult, NextRunTime | Format-List"

echo [2/2] 检查任务状态...
powershell -NoProfile -Command ^
  "$i = Get-ScheduledTaskInfo -TaskName '%TASKNAME%' -ErrorAction SilentlyContinue;" ^
  "if (-not $i) { Write-Host '  [失败] 任务未注册成功' }" ^
  "elseif ($i.LastTaskResult -ne 0) { Write-Host ('  [警告] LastTaskResult=' + $i.LastTaskResult + '（首次跑未完成，稍后会自动重试）') }" ^
  "else { Write-Host '  [成功] 任务已注册并成功运行过一次（LastTaskResult=0）' }"

echo.
echo ============================================================
echo  自愈后的守护结构
echo ============================================================
echo   定时自愈(30min)  →  模型池保鲜 + 中继保活  ← 本次新增
echo   计划任务(3min)   →  哨兵 sentry.py(60s 判定)
echo                        →  看门狗 watchdog.py(10s 心跳)
echo                        →  路由 failover_router.py :8788
echo.
echo  智能策略（对用户零干扰）:
echo    - 每 30 分钟仅轻量体检（health + 数模型），几乎零开销
echo    - 仅当 距上次深度扫描 ^>6h 或 可用模型 ^<5 条 才全量扫描接入
echo    - 全程 pythonw 无窗口，不打断你的对话
echo.
echo  日志与状态:
echo    %SKILL_DIR%\auto_heal.log              自愈记录（5MB 轮转）
echo    %%USERPROFILE%%\.workbuddy\auto_heal_state.json   上次扫描时间
echo.
echo  [手动触发] python onboarding\auto_heal.py --force
echo  [只读体检] python onboarding\auto_heal.py --check
echo  [卸载] powershell -NoProfile -Command "Unregister-ScheduledTask -TaskName RouterAutoHeal -Confirm:0"
echo ============================================================
echo.

:end
endlocal
pause
