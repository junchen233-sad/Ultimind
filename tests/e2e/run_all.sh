#!/bin/bash
# 依次运行 tests/e2e 下的 e2e 脚本（默认 http://127.0.0.1:8766 的隔离测试服务）。
# 用法：
#   bash tests/e2e/run_all.sh e2e_step1.py e2e_step2.py e2e_step3.py e2e_step4.py
# 环境变量：
#   ULTIMIND_E2E_PYTHON  Python 解释器（默认 /tmp/pwvenv/bin/python，需含 playwright）
#   ULTIMIND_E2E_BASE    被测服务地址（默认 http://127.0.0.1:8766）
#   ULTIMIND_E2E_OUT     截图输出目录（默认 tests/e2e/shots）
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${ULTIMIND_E2E_PYTHON:-/tmp/pwvenv/bin/python}"
DEPS="/tmp/chromium-deps/root/usr/lib/x86_64-linux-gnu:/tmp/chromium-deps/root/lib/x86_64-linux-gnu"
if [ -d "/tmp/chromium-deps/root/usr/lib/x86_64-linux-gnu" ]; then
  export LD_LIBRARY_PATH="$DEPS${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi
mkdir -p "$HERE/logs" "$HERE/shots"
cd "$HERE"
FAILED=0
for s in "$@"; do
  echo "=== $s ==="
  name="${s%.py}"
  "$PY" "$s" > "logs/$name.log" 2>&1
  code=$?
  echo "exit=$code $(tail -1 "logs/$name.log")"
  grep -E "^FAIL|FAILED|Traceback" "logs/$name.log" | head -20
  [ "$code" -ne 0 ] && FAILED=1
done
exit "$FAILED"
