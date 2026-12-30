#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"

if [ ! -d ".venv" ]; then
  echo "[1/3] 首次运行，正在创建 Python 虚拟环境..."
  python3 -m venv .venv
fi

echo "[2/3] 检查并安装依赖..."
source .venv/bin/activate
pip install -q -r requirements.txt

echo "[3/3] 正在启动 Seedance 全自动视频工坊..."
(sleep 1.5 && (open "http://127.0.0.1:8799" 2>/dev/null || xdg-open "http://127.0.0.1:8799" 2>/dev/null || true)) &
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8799
