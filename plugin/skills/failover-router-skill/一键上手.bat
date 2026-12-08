@echo off
chcp 65001 >nul
title 免费智能体 · 一键上手向导
setlocal EnableExtensions

REM ============================================================
REM  小白入口 —— 双击即用
REM
REM  自动探测 Python（不再硬编码 C:\Python314），然后拉起交互式向导：
REM    选厂商 → 粘 Key → 自动测试+写配置+起中继
REM  修掉了老 bat 的两个致命坑：
REM    ① 不依赖 %STARTUP%\start_*.pyw（skill 包里没有）
REM    ② 不硬编码 Python 路径（自动探测 py/python/python3 + 常见安装位）
REM ============================================================

rem 脚本所在目录（含末尾反斜杠的父目录推导）
for %%i in ("%~dp0.") do set BDDIR=%%~fi

echo ============================================================
echo   免费智能体 · 一键上手向导
echo ============================================================
echo.

REM ---------- 自动探测 Python ----------
set "PYEXE="
rem ① py 启动器（Windows 官方 Python 自带，最稳）
where py >nul 2>&1 && (
    for /f "tokens=*" %%p in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do set "PYEXE=%%p"
)
rem ② PATH 里的 python
if not defined PYEXE (
    where python >nul 2>&1 && (
        for /f "tokens=*" %%p in ('python -c "import sys;print(sys.executable)" 2^>nul') do set "PYEXE=%%p"
    )
)
rem ③ 常见安装位（WorkBuddy 内置 Python 优先，再试系统常见）
if not defined PYEXE (
    for %%c in (
        "%APPDATA%\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
        "%USERPROFILE%\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
        "C:\Python314\python.exe"
        "C:\Python313\python.exe"
        "C:\Python312\python.exe"
        "C:\Python311\python.exe"
        "C:\Python310\python.exe"
        "C:\Program Files\Python314\python.exe"
        "C:\Program Files\Python313\python.exe"
        "C:\Program Files\Python312\python.exe"
    ) do (
        if not defined PYEXE if exist %%c set "PYEXE=%%~c"
    )
)

if not defined PYEXE (
    echo [失败] 没找到 Python 3。
    echo.
    echo   请先安装 Python 3.10 或更高版本：
    echo     https://www.python.org/downloads/
    echo   安装时务必勾选 "Add Python to PATH"。
    echo   装好后重新双击本文件即可。
    goto :end
)

echo [1/2] 检测到 Python: %PYEXE%
"%PYEXE%" --version
echo.

if not exist "%BDDIR%\onboarding\setup_wizard.py" (
    echo [失败] 找不到 onboarding\setup_wizard.py，目录不完整。
    goto :end
)

echo [2/2] 启动向导...
echo.
"%PYEXE%" "%BDDIR%\onboarding\setup_wizard.py"

:end
echo.
pause
endlocal