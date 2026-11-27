#!/usr/bin/env bash
# 本地（非 Docker）模式下供 checkpoint_demo.sh 使用的重启辅助脚本。
#
# 受沙箱/权限限制时，旧 uvicorn 进程可能无法接收信号；本脚本改为在
# 新端口（默认端口 +1）起一个 *全新* 的 uvicorn 进程，并挂同一份持久
# 检查点目录——与“容器重建后挂载同一持久卷”等价。演示脚本随后会把
# BASE_URL 切到新端口继续断言。
#
# 输入环境变量：
#   BASE_URL            当前服务地址，如 http://127.0.0.1:8000
#   CHECKPOINT_DIR      持久检查点目录（必填）
#   LOCAL_RESTART_DIR   新进程的日志/PID 目录（默认 /tmp/ipv6-drill-restart）
#
# 输出（stdout 最后一行）：NEW_BASE_URL=http://127.0.0.1:<新端口>

set -u

: "${CHECKPOINT_DIR:?请先设置 CHECKPOINT_DIR}"
BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
LOCAL_RESTART_DIR="${LOCAL_RESTART_DIR:-/tmp/ipv6-drill-restart}"
mkdir -p "$LOCAL_RESTART_DIR"

OLD_PORT="${BASE_URL##*:}"
NEW_PORT=$((OLD_PORT + 1))

# 尽量优雅停止旧进程；没有权限也不影响新端口起新进程。
if [ -f "$LOCAL_RESTART_DIR/uvicorn.pid" ]; then
  kill -TERM "$(cat "$LOCAL_RESTART_DIR/uvicorn.pid")" 2>/dev/null || true
fi

# 等新端口空闲（最多 10s）
for _ in $(seq 1 20); do
  python3 -c "import socket,sys; s=socket.socket(); sys.exit(0 if s.connect_ex(('127.0.0.1', $NEW_PORT)) != 0 else 1)" && break
  sleep 0.5
done

CHECKPOINT_DIR="$CHECKPOINT_DIR" CHECKPOINT_AUTO_RESTORE=true \
  nohup python3 -m uvicorn app.main:app --host 127.0.0.1 --port "$NEW_PORT" \
  >"$LOCAL_RESTART_DIR/uvicorn-$NEW_PORT.log" 2>&1 &
echo $! > "$LOCAL_RESTART_DIR/uvicorn.pid"

for _ in $(seq 1 40); do
  if curl -sS -m 1 "http://127.0.0.1:$NEW_PORT/healthz" >/dev/null 2>&1; then
    echo "NEW_BASE_URL=http://127.0.0.1:$NEW_PORT"
    exit 0
  fi
  sleep 0.5
done
echo "新服务未在 20s 内就绪，见 $LOCAL_RESTART_DIR/uvicorn-$NEW_PORT.log" >&2
exit 1
