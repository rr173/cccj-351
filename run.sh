#!/usr/bin/env bash
# 启动课堂演算服务。依赖默认装在项目本地 .pylibs（环境无 pip 时的引导位置）。
set -euo pipefail
cd "$(dirname "$0")"

export PYTHONPATH="$PWD/.pylibs:$PWD:${PYTHONPATH:-}"
export FRACTION_LAB_DB="${FRACTION_LAB_DB:-$PWD/data/fraction_lab.db}"
PORT="${PORT:-8000}"

if [ ! -d .pylibs/fastapi ]; then
  echo "未找到 .pylibs 依赖，请先安装：python3 -m pip install --target=.pylibs -r requirements.txt" >&2
  exit 1
fi

exec python3 -m uvicorn fraction_lab.main:app --host 0.0.0.0 --port "$PORT"
