#!/usr/bin/env bash
# 企业微信打卡数据 API 启动脚本

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# 避免外部注入的 LD_LIBRARY_PATH 覆盖系统库（会导致 sqlite3 加载失败）
unset LD_LIBRARY_PATH

# 凭据从 .env 读取（已在 .gitignore 中排除）
if [ -f "$SCRIPT_DIR/.env" ]; then
    set -a
    # shellcheck disable=SC1091
    . "$SCRIPT_DIR/.env"
    set +a
fi

PYTHON_CMD="$SCRIPT_DIR/venv/bin/python"
if [ ! -x "$PYTHON_CMD" ]; then
    echo "创建虚拟环境..."
    python3 -m venv "$SCRIPT_DIR/venv"
    "$SCRIPT_DIR/venv/bin/pip" install -q -i "${WECOM_PIP_MIRROR:-https://pypi.tuna.tsinghua.edu.cn/simple}" -r "$SCRIPT_DIR/requirements.txt"
fi

HOST=${API_HOST:-127.0.0.1}
PORT=${API_PORT:-28893}

export WECOM_ROOT_PATH=${WECOM_ROOT_PATH:-/wecom-attendance}

echo "Starting WeCom Attendance API on $HOST:$PORT (root_path=$WECOM_ROOT_PATH)"
exec "$PYTHON_CMD" -m uvicorn app.main:app --host "$HOST" --port "$PORT" --proxy-headers "$@"
