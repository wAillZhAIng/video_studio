#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"

PY_BIN=""
for cand in python3 python; do
  if command -v "$cand" >/dev/null 2>&1; then
    if "$cand" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" 2>/dev/null; then
      PY_BIN="$cand"
      break
    fi
  fi
done

if [ -z "$PY_BIN" ]; then
  echo "[错误] 请先安装 Python 3.10+（macOS 可执行 brew install python3）。"
  exit 1
fi

if [ ! -d ".venv" ]; then
  echo "[1/3] 首次运行，正在创建 Python 虚拟环境..."
  "$PY_BIN" -m venv .venv
fi

echo "[2/3] 检查并安装依赖（含内置 FFmpeg）..."
source .venv/bin/activate
pip install -q -r requirements.txt

echo "[3/3] 正在启动 Seedance 全自动视频工坊：http://127.0.0.1:8799"
(sleep 1.5 && (open "http://127.0.0.1:8799" 2>/dev/null || xdg-open "http://127.0.0.1:8799" 2>/dev/null || true)) &
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8799
