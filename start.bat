@echo off
chcp 65001 >nul
title Seedance 全自动视频工坊
cd /d "%~dp0"

if not exist ".venv" (
    echo [1/3] 首次运行，正在创建 Python 虚拟环境...
    python -m venv .venv
)

echo [2/3] 检查并安装依赖...
call .venv\Scripts\activate.bat
pip install -q -r requirements.txt

echo [3/3] 正在启动 Seedance 全自动视频工坊...
start "" "http://127.0.0.1:8799"
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8799
pause
