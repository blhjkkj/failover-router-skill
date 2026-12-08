@echo off
chcp 65001 >nul
title 启动中继守护
setlocal EnableExtensions EnableDelayedExpansion

REM ============================================================
REM  一键启动/恢复模型接入中继（双击即可）
REM
REM  🔧 2026-12-08 小白化改造（修掉两个致命坑）：
REM    ① 老版依赖 %STARTUP%\start_watchdog.pyw / start_sentry.pyw，
REM       但这俩文件只在萧康本机 Startup 目录，skill 包里没有 →
REM       别人双击必失败。现改为直接从本目录拉 sentry.py / watchdog.py。
REM    ② Python 路径硬编码 C:\Python314 → 改为自动探测（py/python + 常见安装位）。
REM
REM  看门狗与哨兵各自带全局单例锁（CreateMutexW），已存活时静默退出，
REM  所以这个文件可以随便重复双击，不会产生重复进程。
REM ============================================================

for %%i in ("%~dp0.") do set BDDIR=%%~fi
set SCRIPTS=%BDDIR%\scripts

echo ============================================================
echo  启动中继守护
echo ============================================================
echo.

REM ---------- 自动探测 Python ----------
set "PY="
where py >nul 2>&1 && (
    for /f "tokens=*" %%p in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%p"
)
if not defined PY (
    where python >nul 2>&1 && (
        for /f "tokens=*" %%p in ('python -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%p"
    )
)
if not defined PY (
    for %%c in (
        "%LOCALAPPDATA%\Programs\Python\Python314\python.exe"
        "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
        "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
        "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
        "%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
        "C:\Python314\python.exe"
        "C:\Python313\python.exe"
        "C:\Python312\python.exe"
        "C:\Python311\python.exe"
        "C:\Python310\python.exe"
        "C:\Program Files\Python314\python.exe"
        "C:\Program Files\Python313\python.exe"
        "C:\Program Files\Python312\python.exe"
        "C:\Program Files\Python311\python.exe"
        "C:\Program Files\Python310\python.exe"
        "%BDDIR%\..\..\binaries\python\envs\default\Scripts\python.exe"
    ) do (
        if not defined PY if exist %%c set "PY=%%~c"
    )
)

if not defined PY (
    echo [失败] 没找到 Python 3。
    echo.
    echo   请先安装 Python 3.10 或更高版本：
    echo     https://www.python.org/downloads/
    echo   安装时务必勾选 "Add Python to PATH"。
    echo   或双击同目录「一键上手.bat」用向导引导安装。
    goto :end
)

if not exist "%SCRIPTS%\failover_router.py" (
    echo [失败] 找不到 %SCRIPTS%\failover_router.py
    echo   请确认本 bat 与 scripts\ 目录在同一文件夹。
    goto :end
)

echo [检测到 Python]: %PY%
"%PY%" --version
echo.

rem 优先 pythonw.exe（无窗口常驻），找不到就用 python.exe
set "PYW=%PY%"
if exist "%PY%..\pythonw.exe" set "PYW=%PY%..\pythonw.exe"

echo [1/3] 拉起第二层哨兵（负责看门狗，会 bootstrap 派生路由）...
"%PY%" "%SCRIPTS%\sentry.py" --bootstrap
echo        完成

echo [2/3] 拉起看门狗（负责路由 8788 + 代码变更热更）...
start "" "%PYW%" "%SCRIPTS%\watchdog.py"
echo        完成

echo [3/3] 等待路由上线...
set N=0
:loop
if %N% GEQ 36 (
    echo.
    echo [超时] 180 秒内路由未上线。
    echo        常见原因：8788 被其他程序占用，或代码语法错误，或未配任何模型。
    echo        排查：先看 %SCRIPTS%\watchdog.log，再看 _router_stderr.log
    goto :end
)
timeout /t 5 /nobreak >nul
set /a N+=1
curl -s -m 4 http://127.0.0.1:8788/health >nul 2>&1
if not errorlevel 1 (
    echo        第 !N! 次探测成功，路由已上线
    goto :ok
)
echo        ... 第 !N! 次探测，路由未就绪

goto :loop

:ok
echo.
echo ============================================================
echo  中继已上线：http://127.0.0.1:8788/v1/chat/completions
echo ============================================================
echo.
echo  在 WorkBuddy 聊天模型下拉框选「自愈中继(8788·全模型兜底)」即可。
echo.
echo  [建议] 首次使用请再双击「安装第二层哨兵计划任务.bat」，
echo          装好计划任务后即使常驻进程被杀，3 分钟内自动恢复。
echo.
echo  守护状态观察:
echo    %SCRIPTS%\watchdog.log           看门狗（心跳每 10 秒）
echo    %SCRIPTS%\sentry.log             哨兵（判定每 60 秒）
echo    %SCRIPTS%\failover_router.log    路由（请求与换模型）
echo ============================================================

:end
endlocal
pause