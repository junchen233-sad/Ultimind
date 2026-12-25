#!/usr/bin/env bash
# Ultimind 本地服务管理脚本：start / stop / restart / status / log
# 供图形启动器（项目根目录的「Ultimind 启动器.hta」）与命令行共用。
# 只操作 8765 端口的 Ultimind 服务（真实库 data/ultimind.db），不碰测试服务。
# 结果写到 data/launcher-state.txt（第 1 行毫秒时间戳、第 2 行 ok/err、其后为中文说明），
# 服务输出（含启动日志）写到 data/launcher.log。
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${ULTIMIND_PORT:-8765}"
HOST="${ULTIMIND_HOST:-127.0.0.1}"
STATE_DIR="$ROOT/data"
RESULT_FILE="$STATE_DIR/launcher-state.txt"
LOG_FILE="$STATE_DIR/launcher.log"
PID_FILE="$STATE_DIR/launcher.pid"
PATTERN="uvicorn app.main:app .*--port ${PORT}"
mkdir -p "$STATE_DIR"

write_result() {  # $1=ok|err  $2=说明
  [ "${SUPPRESS_RESULT:-0}" = "1" ] && return 0
  local ts
  ts="$(date +%s%3N)"
  printf '%s\n%s\n%s\n' "$ts" "$1" "$2" > "$RESULT_FILE"
}

find_pids() {
  pgrep -f "$PATTERN" 2>/dev/null || true
}

http_status() {
  curl -fsS -m 2 "http://${HOST}:${PORT}/api/status" 2>/dev/null || true
}

wait_up() {  # 最多 25 秒等 /api/status 有响应
  local i
  for i in $(seq 1 50); do
    if [ -n "$(http_status)" ]; then return 0; fi
    sleep 0.5
  done
  return 1
}

do_start() {
  local pids
  pids="$(find_pids)"
  if [ -n "$pids" ]; then
    write_result ok "服务已经在运行（PID $(echo $pids | tr '\n' ' ')），无需重复启动。"
    return 0
  fi
  if [ ! -x "$ROOT/start.sh" ]; then
    write_result err "找不到可执行的 start.sh：$ROOT/start.sh"
    return 1
  fi
  : > "$LOG_FILE"
  echo "[$(date '+%F %T')] 启动 Ultimind（端口 $PORT）…" >> "$LOG_FILE"
  cd "$ROOT" || { write_result err "找不到项目目录：$ROOT"; return 1; }
  nohup ./start.sh >> "$LOG_FILE" 2>&1 < /dev/null &
  echo $! > "$PID_FILE"
  if wait_up; then
    write_result ok "服务已启动（PID $(find_pids | tr '\n' ' ')），地址 http://${HOST}:${PORT}"
    return 0
  fi
  local tail_txt
  tail_txt="$(tail -n 6 "$LOG_FILE" 2>/dev/null | tr '\n' ' ')"
  write_result err "启动超时：服务没有在 25 秒内响应。日志末尾：${tail_txt:-（空）}"
  return 1
}

do_stop() {
  local pids i
  pids="$(find_pids)"
  if [ -z "$pids" ]; then
    rm -f "$PID_FILE"
    write_result ok "服务本来就没有在运行。"
    return 0
  fi
  kill $pids 2>/dev/null || true
  for i in $(seq 1 16); do
    sleep 0.5
    [ -z "$(find_pids)" ] && break
  done
  if [ -n "$(find_pids)" ]; then
    kill -9 $(find_pids) 2>/dev/null || true
    sleep 0.5
  fi
  rm -f "$PID_FILE"
  if [ -n "$(find_pids)" ]; then
    write_result err "停止失败：仍有进程在运行（PID $(find_pids | tr '\n' ' ')）。"
    return 1
  fi
  echo "[$(date '+%F %T')] 服务已停止" >> "$LOG_FILE"
  write_result ok "服务已停止。"
  return 0
}

do_status() {
  local pids st
  pids="$(find_pids)"
  st="$(http_status)"
  if [ -n "$pids" ] && [ -n "$st" ]; then
    write_result ok "运行中（PID $(echo $pids | tr '\n' ' ')）· $st"
  elif [ -n "$pids" ]; then
    write_result err "进程存在（PID $(echo $pids | tr '\n' ' ')）但接口没有响应，可能还在启动中。"
  else
    write_result ok "未运行"
  fi
}

case "${1:-status}" in
  start) do_start ;;
  stop) do_stop ;;
  restart) SUPPRESS_RESULT=1 do_stop; do_start ;;
  status) do_status ;;
  log) tail -n 60 "$LOG_FILE" 2>/dev/null || true ;;
  *)
    echo "用法: $0 {start|stop|restart|status|log}" >&2
    exit 2
    ;;
esac
