#!/usr/bin/env bash
# SheetMate：释放前后端端口 → 安装后端依赖 → 复用或构建前端静态文件 → 启动后端
set -euo pipefail
cd "$(dirname "$0")"
ROOT="$(pwd)"
PYTHON="$ROOT/backend/.venv/bin/python"

trap 'echo "启动失败（第 $LINENO 行），请检查上方错误。" >&2' ERR

echo "=== SheetMate ==="

# 1. 配置与端口。只读取 PORT 和 FRONTEND_DIST，不将 .env 当成 shell 脚本执行。
if [ ! -f .env ]; then
  cp .env.example .env
  echo "已生成 .env；模型服务请在登录后的「设置」页配置"
fi

read_env_var() {
  local key="$1" file="$2"
  [ -f "$file" ] || return 1
  awk -v key="$key" '
    $0 ~ "^[[:space:]]*(export[[:space:]]+)?" key "[[:space:]]*=" {
      sub(/^[^=]*=[[:space:]]*/, "")
      sub(/\r$/, "")
      if ($0 ~ /^"/) { sub(/^"/, ""); sub(/".*/, "") }
      else if ($0 ~ /^\047/) { sub(/^\047/, ""); sub(/\047.*/, "") }
      else { sub(/(^|[[:space:]]+)#.*/, ""); sub(/[[:space:]]+$/, "") }
      value = $0; found = 1
    }
    END { if (found) print value; else exit 1 }
  ' "$file"
}

trim_ws() {
  local value="$1"
  value="${value#"${value%%[![:space:]]*}"}"
  value="${value%"${value##*[![:space:]]}"}"
  printf '%s' "$value"
}

if [ "${PORT+x}" = x ]; then
  PORT="${PORT:-8000}"
elif configured_port="$(read_env_var PORT "$ROOT/.env")"; then
  PORT="${configured_port:-8000}"
elif configured_port="$(read_env_var PORT "$ROOT/backend/.env")"; then
  PORT="${configured_port:-8000}"
else
  PORT=8000
fi
if ! PORT="$(awk -v port="$PORT" 'BEGIN {
  gsub(/^[[:space:]]+|[[:space:]]+$/, "", port)
  if (port == "") port = 8000
  number = port + 0
  if (port !~ /^[0-9]+$/ || number < 1 || number > 65535) exit 1
  printf "%d", number
}')"; then
  echo "PORT 必须是 1 到 65535 之间的整数，请检查配置。" >&2
  exit 1
fi
export PORT

command -v lsof >/dev/null 2>&1 || { echo "请先安装 lsof，用于释放启动端口。" >&2; exit 1; }
free_port() {
  local port="$1" pids pid attempt
  pids="$(lsof -nP -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null || true)"
  if [ -n "$pids" ]; then
    echo "结束占用端口 $port 的进程：$(echo "$pids" | tr '\n' ' ')"
    for pid in $pids; do kill -KILL "$pid" 2>/dev/null || true; done
  fi
  for attempt in {1..30}; do
    if ! lsof -nP -tiTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; then
      echo "端口 $port 已释放"
      return 0
    fi
    sleep 0.1
  done
  echo "无法释放端口 ${port}，请检查进程权限。" >&2
  return 1
}
ports_ready=true
free_port "$PORT" || ports_ready=false
free_port 5173 || ports_ready=false
[ "$ports_ready" = true ] || exit 1

# 2. 用已有的 backend/.venv 安装依赖。
cd "$ROOT/backend"
if [ ! -x "$PYTHON" ]; then
  echo "未找到项目虚拟环境：$PYTHON" >&2
  exit 1
fi
"$PYTHON" -c 'import sys; assert sys.version_info >= (3, 10), sys.version'
echo "安装后端依赖…"
if ! "$PYTHON" -m pip --version >/dev/null 2>&1; then
  "$PYTHON" -m ensurepip --upgrade
fi
"$PYTHON" -m pip install --disable-pip-version-check -r "$ROOT/backend/requirements.txt"

# 3. 优先使用已编译的前端静态文件；没有时才安装依赖并自行编译前端。
has_static_frontend() {
  local dir="$1" first
  [ -f "$dir/index.html" ] && [ -s "$dir/index.html" ] && [ -d "$dir/assets" ] || return 1
  for first in "$dir/assets"/*; do
    if [ -e "$first" ]; then
      return 0
    fi
  done
  return 1
}

DEFAULT_FRONTEND_DIST="$ROOT/frontend/dist"
if [ "${FRONTEND_DIST+x}" = x ]; then
  configured_frontend_dist="$FRONTEND_DIST"
elif configured_frontend_dist="$(read_env_var FRONTEND_DIST "$ROOT/.env")"; then
  :
elif configured_frontend_dist="$(read_env_var FRONTEND_DIST "$ROOT/backend/.env")"; then
  :
else
  configured_frontend_dist=""
fi
configured_frontend_dist="$(trim_ws "$configured_frontend_dist")"

RESOLVED_FRONTEND_DIST=""
if [ -n "$configured_frontend_dist" ]; then
  if [[ "$configured_frontend_dist" = /* ]]; then
    if has_static_frontend "$configured_frontend_dist"; then
      RESOLVED_FRONTEND_DIST="$configured_frontend_dist"
    fi
  else
    if has_static_frontend "$ROOT/backend/$configured_frontend_dist"; then
      RESOLVED_FRONTEND_DIST="$ROOT/backend/$configured_frontend_dist"
    elif has_static_frontend "$ROOT/$configured_frontend_dist"; then
      RESOLVED_FRONTEND_DIST="$ROOT/$configured_frontend_dist"
    fi
  fi
fi

if [ -n "$RESOLVED_FRONTEND_DIST" ]; then
  echo "检测到已编译的前端静态文件（${RESOLVED_FRONTEND_DIST}），直接使用静态文件启动（跳过前端编译）。"
  export FRONTEND_DIST="$RESOLVED_FRONTEND_DIST"
elif has_static_frontend "$DEFAULT_FRONTEND_DIST"; then
  if [ -n "$configured_frontend_dist" ]; then
    echo "未在 FRONTEND_DIST（${configured_frontend_dist}）找到已编译的前端静态文件，改用 ${DEFAULT_FRONTEND_DIST} 启动（跳过前端编译）。"
  else
    echo "检测到已编译的前端静态文件（${DEFAULT_FRONTEND_DIST}），直接使用静态文件启动（跳过前端编译）。"
  fi
  export FRONTEND_DIST="$DEFAULT_FRONTEND_DIST"
else
  if [ -n "$configured_frontend_dist" ]; then
    echo "未在 FRONTEND_DIST（${configured_frontend_dist}）或 frontend/dist 找到已编译的前端静态文件，开始自行编译前端…"
  else
    echo "未找到已编译的前端静态文件（${DEFAULT_FRONTEND_DIST}），开始自行编译前端…"
  fi
  command -v node >/dev/null 2>&1 || { echo "请先安装 Node.js 20+。" >&2; exit 1; }
  command -v npm >/dev/null 2>&1 || { echo "未找到 npm，请检查 Node.js 安装。" >&2; exit 1; }
  cd "$ROOT/frontend"
  echo "安装前端依赖…"
  npm install --no-audit --no-fund
  echo "构建前端…"
  npm run build
  if ! has_static_frontend "$DEFAULT_FRONTEND_DIST"; then
    echo "前端构建完成，但未在 ${DEFAULT_FRONTEND_DIST} 找到有效的静态文件（index.html 和 assets/）。" >&2
    exit 1
  fi
  export FRONTEND_DIST="$DEFAULT_FRONTEND_DIST"
fi

# 4. 启动
cd "$ROOT/backend"
echo ""
echo "打开 http://127.0.0.1:$PORT   默认管理员 admin / admin123   （Ctrl+C 停止）"
echo ""
exec "$PYTHON" -m sheetmate
