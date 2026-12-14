# ---- Stage 1: 构建前端静态资源 ----
FROM node:20-alpine AS frontend-builder
WORKDIR /app/frontend
COPY frontend/package.json frontend/package-lock.json* ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# ---- Stage 2: 后端运行时 ----
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8000 \
    PYTHONPATH=/app/backend \
    FRONTEND_DIST=/app/frontend/dist \
    SCRIPT_SANDBOX_MODE=auto

# 安装 bubblewrap（普通容器/特权允许时可用）与 curl（健康检查）
RUN apt-get update && \
    apt-get install -y --no-install-recommends bubblewrap curl ca-certificates && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# SheetMate 脚本执行器固定要求使用 backend/.venv 内的 Python 解释器
COPY backend/requirements.txt /app/backend/requirements.txt
RUN python -m venv /app/backend/.venv && \
    /app/backend/.venv/bin/pip install --no-cache-dir --upgrade pip && \
    /app/backend/.venv/bin/pip install --no-cache-dir -r /app/backend/requirements.txt

COPY backend/ /app/backend/
COPY .env.example /app/.env.example
COPY --from=frontend-builder /app/frontend/dist /app/frontend/dist

RUN useradd -m -u 1000 -s /usr/sbin/nologin sheetmate && \
    mkdir -p /app/backend/data && \
    chown -R sheetmate:sheetmate /app/backend/data

USER sheetmate
WORKDIR /app/backend
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/api/health || exit 1

CMD ["/app/backend/.venv/bin/python", "-m", "sheetmate"]
