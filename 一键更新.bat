@echo off
chcp 65001 >nul
setlocal
title 自愈中继 - 一键更新免费模型
echo.
echo  ============================================================
echo    自愈中继 - 一键更新（接入即用 + 扫描最新免费模型）
echo  ============================================================
echo.

:: ---- 自动探测 Python（三层）----
set "PY="
where py >nul 2>&1 && (for /f "delims=" %%i in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%i")
if not defined PY (where python >nul 2>&1 && for /f "delims=" %%i in ('python -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%i")
if not defined PY (
    for %%p in (
        "%APPDATA%\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
        "C:\Python314\python.exe"
        "C:\Python313\python.exe"
        "C:\Python312\python.exe"
        "C:\Python311\python.exe"
        "C:\Python310\python.exe"
    ) do (
        if not defined PY if exist %%p set "PY=%%p"
    )
)
if not defined PY (
    echo  [X] 未检测到 Python。请先安装：https://www.python.org/downloads/
    echo      安装时务必勾选 "Add Python to PATH"，装好后重新双击本文件。
    echo.
    pause
    exit /b 1
)

:: ---- 跑统一入口 intake.py（体检→起服务→扫描接入）----
echo  [1/1] 运行 intake.py（已配置则扫描更新，未配置则引导申请）...
echo.
"%PY%" "%~dp0onboarding\intake.py"
echo.
echo  ============================================================
echo    完成。中继 127.0.0.1:8788 可用，模型池已更新至当下状态。
echo    WorkBuddy 聊天模型下拉选「自愈中继(8788·全模型兜底)」即可。
echo  ============================================================
echo.
pause
