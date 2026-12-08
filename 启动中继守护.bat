@echo off
chcp 65001 >nul
title 启动中继守护
setlocal EnableExtensions EnableDelayedExpansion EnableDelayedExpansion

REM ============================================================
REM  一键启动/恢复模型接入中继（双击即可）
REM
REM  作用：拉起第二层哨兵 + 看门狗，二者会级联把路由起在 8788。
REM  看门狗与哨兵各自带全局单例锁（CreateMutexW），已存活时会静默
REM  退出，所以这个文件可以随便重复双击，不会产生重复进程。
REM
REM  守护层级：
REM    计划任务 RouterSentryBootstrap(3min)  →  哨兵(60s)
REM      →  看门狗(10s)  →  路由 failover_router.py :8788
REM ============================================================

rem 🔧 2026-12-08 skill 化：PY 支持环境变量覆盖；STARTUP 用 %APPDATA% 推导；BDDIR 用 %~dp0 推导（去尾斜杠）。
set PY=C:\Python314\python.exe
if defined ROUTER_PYTHON set PY=%ROUTER_PYTHON%
set STARTUP=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup
for %%i in ("%~dp0.") do set BDDIR=%%~fi

echo ============================================================
echo  启动中继守护
echo ============================================================
echo.

if not exist "%PY%" (
    echo [失败] 找不到 Python: %PY%
    goto :end
)
if not exist "%BDDIR%\failover_router.py" (
    echo [失败] 找不到 failover_router.py
    goto :end
)

echo [1/3] 拉起看门狗（负责路由 8788 + 代码变更热更）...
"%PY%" "%STARTUP%\start_watchdog.pyw"
echo        完成

echo [2/3] 拉起第二层哨兵（负责看门狗）...
"%PY%" "%STARTUP%\start_sentry.pyw"
echo        完成

echo [3/3] 等待路由上线...
set N=0
:loop
if %N% GEQ 18 (
    echo.
    echo [超时] 180 秒内路由未上线。
    echo        常见原因：8788 被其他程序占用，或代码语法错误。
    echo        排查：先看 %BDDIR%\watchdog.log，再看 _router_child_err.log
    goto :end
)
timeout /t 10 /nobreak >nul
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
echo  守护状态观察:
echo    %BDDIR%\watchdog.log      看门狗（心跳每 10 秒）
echo    %BDDIR%\sentry.log        哨兵（判定每 60 秒）
echo    %BDDIR%\failover_router.log  路由（请求与换模型）
echo.
echo  [建议] 首次使用请再双击「安装第二层哨兵计划任务.bat」，
echo          装好计划任务后即使常驻进程被杀，3 分钟内自动恢复。
echo ============================================================

:end
endlocal
pause
