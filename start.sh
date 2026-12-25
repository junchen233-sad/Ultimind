#!/usr/bin/env bash
# 启动 Ultimind 本地服务（在 WSL 中运行；浏览器打开 http://127.0.0.1:8765）
set -euo pipefail
cd "$(dirname "$0")"
export PATH="$HOME/.local/bin:$PATH"
exec uv run uvicorn app.main:app --host "${ULTIMIND_HOST:-127.0.0.1}" --port "${ULTIMIND_PORT:-8765}"
