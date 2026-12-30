@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul
title Seedance 全自动视频工坊
cd /d "%~dp0"

set "RT_DIR=%~dp0.runtime"
set "PY_DIR=%RT_DIR%\python"
set "NODE_DIR=%RT_DIR%\node"
set "PY_EXE="

:: 1. 查找系统 Python 3.10+ 或本地便携版 Python
for %%P in (python.exe) do (
    where %%P >nul 2>&1 && (
        for /f "tokens=2 delims= " %%V in ('python --version 2^>^&1') do (
            for /f "tokens=1,2 delims=." %%A in ("%%V") do (
                if %%A GEQ 3 if %%B GEQ 10 set "PY_EXE=python"
            )
        )
    )
)
if not defined PY_EXE if exist "%PY_DIR%\python.exe" set "PY_EXE=%PY_DIR%\python.exe"

if not defined PY_EXE (
    echo [环境准备 1/4] 未检测到 Python 3.10+，正在自动下载免安装便携 Python 3.12...
    if not exist "%PY_DIR%" mkdir "%PY_DIR%"
    powershell -NoProfile -ExecutionPolicy Bypass -Command ^
      "$ProgressPreference='SilentlyContinue'; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; " ^
      "Invoke-WebRequest -Uri 'https://www.python.org/ftp/python/3.12.8/python-3.12.8-embed-amd64.zip' -OutFile '%RT_DIR%\py.zip'; " ^
      "Expand-Archive -Path '%RT_DIR%\py.zip' -DestinationPath '%PY_DIR%' -Force; Remove-Item '%RT_DIR%\py.zip' -Force; " ^
      "$pth = Get-ChildItem '%PY_DIR%\python*._pth' | Select-Object -First 1; " ^
      "if ($pth) { (Get-Content $pth.FullName) -replace '#import site','import site' | Set-Content $pth.FullName }; " ^
      "Invoke-WebRequest -Uri 'https://bootstrap.pypa.io/get-pip.py' -OutFile '%RT_DIR%\get-pip.py'"
    if not exist "%PY_DIR%\python.exe" (
        echo [错误] 自动下载 Python 失败，请检查网络连接或手动安装 Python 3.10+。
        pause
        exit /b 1
    )
    "%PY_DIR%\python.exe" "%RT_DIR%\get-pip.py" --no-warn-script-location
    del /q "%RT_DIR%\get-pip.py" 2>nul
    set "PY_EXE=%PY_DIR%\python.exe"
)

:: 2. 检查 Node.js（用于剪映 MCP 1080P 桥接）
where npx >nul 2>&1
if errorlevel 1 (
    if not exist "%NODE_DIR%\npx.cmd" (
        echo [环境准备 2/4] 未检测到 Node.js，正在自动下载免安装便携 Node.js...
        if not exist "%NODE_DIR%" mkdir "%NODE_DIR%"
        powershell -NoProfile -ExecutionPolicy Bypass -Command ^
          "$ProgressPreference='SilentlyContinue'; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; " ^
          "Invoke-WebRequest -Uri 'https://nodejs.org/dist/v22.14.0/node-v22.14.0-win-x64.zip' -OutFile '%RT_DIR%\node.zip'; " ^
          "Expand-Archive -Path '%RT_DIR%\node.zip' -DestinationPath '%RT_DIR%' -Force; Remove-Item '%RT_DIR%\node.zip' -Force; " ^
          "Get-ChildItem '%RT_DIR%\node-v*-win-x64\*' | Move-Item -Destination '%NODE_DIR%' -Force; " ^
          "Remove-Item '%RT_DIR%\node-v*-win-x64' -Recurse -Force -ErrorAction SilentlyContinue"
    )
    if exist "%NODE_DIR%\npx.cmd" set "PATH=%NODE_DIR%;%PATH%"
)

:: 3. 安装 Python 依赖（含内置 FFmpeg：imageio-ffmpeg）
if "%PY_EXE%"=="python" (
    if not exist ".venv\Scripts\python.exe" (
        echo [环境准备 3/4] 首次运行，正在创建 Python 虚拟环境...
        python -m venv .venv
    )
    set "RUN_PY=%~dp0.venv\Scripts\python.exe"
) else (
    set "PATH=%PY_DIR%;%PY_DIR%\Scripts;%PATH%"
    set "RUN_PY=%PY_EXE%"
)

echo [环境准备 4/4] 检查并安装运行依赖（含内置 FFmpeg）...
"%RUN_PY%" -m pip install -q --no-warn-script-location -r requirements.txt

echo.
echo [启动成功] 正在打开 Seedance 全自动视频工坊：http://127.0.0.1:8799
start "" "http://127.0.0.1:8799"
"%RUN_PY%" -m uvicorn backend.main:app --host 127.0.0.1 --port 8799
pause
