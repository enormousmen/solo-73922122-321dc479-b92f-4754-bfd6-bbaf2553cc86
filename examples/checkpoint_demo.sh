#!/usr/bin/env bash
# IPv6 前缀换代演练 —— 检查点保存 / 重启后恢复 演示
#
# 演示时间线：
#   1. 重置演练，构造“值班员暂停新路由安装”的中途进度：
#      推进虚拟时钟、发出过 RA（旧前缀承诺被推后）、工单安装到一半暂停、
#      还有一条 RA 在待发队列里；
#   2. POST /api/checkpoint 保存检查点（只保留最近一份保存成功的）；
#   3. 重启服务（默认 docker compose restart api，可用 RESTART_CMD 覆盖）；
#   4. 服务启动时自动从持久卷上的检查点恢复；
#   5. 断言时钟/工单安装进度/路由/已发 RA/待发队列全部回到保存点；
#   6. 从保存的进度继续：resume -> 推进时钟自动完成安装 -> flush 待发 RA，
#      验证旧路期限仍按已发 RA 的承诺计算、待发 RA 在发送时才选前缀。
#
# 用法：
#   ./examples/checkpoint_demo.sh                         # 默认 docker compose restart api
#   BASE_URL=http://127.0.0.1:8000 ./examples/checkpoint_demo.sh
#
#   本地进程模式（无 Docker；用全新进程+同一持久检查点目录模拟容器重建）：
#     CHECKPOINT_DIR=./data/checkpoints RESTART_MODE=local \
#       ./examples/checkpoint_demo.sh
#
#   自定义重启命令（stdout 可输出 NEW_BASE_URL=... 以切换服务地址）：
#     RESTART_CMD='pkill -f uvicorn; sleep 1; nohup python3 -m uvicorn app.main:app &' \
#       ./examples/checkpoint_demo.sh
#
# 不加 set -e：断言失败会累计计数并在结尾汇总。

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
RESTART_MODE="${RESTART_MODE:-docker}"
if [ "$RESTART_MODE" = "local" ]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  RESTART_CMD="bash $SCRIPT_DIR/local_restart.sh"
else
  RESTART_CMD="${RESTART_CMD:-docker compose restart api}"
fi
JQ="python3 -m json.tool --no-ensure-ascii"

PASS=0
FAIL=0

line() { printf '\n\033[1;36m### %s\033[0m\n' "$1"; }

api() {
  # api METHOD PATH [JSON_BODY] -> 原样输出响应体
  local method="$1" path="$2" body="${3:-}"
  if [ -n "$body" ]; then
    curl -sS -X "$method" "$BASE_URL$path" \
      -H 'Content-Type: application/json' -d "$body"
  else
    curl -sS -X "$method" "$BASE_URL$path"
  fi
}

# assert_eq NAME EXPECTED ACTUAL
assert_eq() {
  local name="$1" expected="$2" actual="$3"
  if [ "$expected" = "$actual" ]; then
    PASS=$((PASS + 1)); printf '  \033[32m[PASS]\033[0m %s\n' "$name"
  else
    FAIL=$((FAIL + 1)); printf '  \033[31m[FAIL]\033[0m %s  expected=%s actual=%s\n' "$name" "$expected" "$actual"
  fi
}

# jget JSON_PATH  (JSON 经 stdin 传入；路径形如 clock.now_seconds / ra_queue.0.id)
jget() {
  python3 -c '
import json, sys
path = sys.argv[1].split(".")
value = json.load(sys.stdin)
for key in path:
    value = value[int(key)] if key.lstrip("-").isdigit() else value[key]
print("" if value is None else value)
' "$1"
}

wait_healthy() {
  local i
  for i in $(seq 1 40); do
    if curl -sS -m 2 "$BASE_URL/healthz" >/dev/null 2>&1; then return 0; fi
    printf '  ...等待服务启动（%s/40）\n' "$i"
    sleep 1
  done
  echo "服务未在 40s 内恢复"; exit 1
}

echo "目标服务：$BASE_URL"
echo "重启命令：$RESTART_CMD"

# ---------------------------------------------------------------------------
line "1. 重置并构造暂停安装的中途进度"
api POST /api/demo/reset >/dev/null
api POST /api/clock/advance '{"to":100}' >/dev/null
# t=100 发一条照常 RA：旧前缀承诺截止被推到 100+86400=86500
api POST /api/ra/send '{"note":"保存前已发的照常 RA"}' >/dev/null
ORDER_ID=$(api POST /api/renumbering '{"new_prefix":"2001:db8:20:2::/64","new_uplink":"uplink-beta","valid_lifetime_seconds":7200,"install_delay_seconds":1000}' | jget order.id)
echo "工单 $ORDER_ID 已提交（install_delay=1000s）"
api POST /api/clock/advance '{"seconds":20}' >/dev/null   # 安装累计 20/1000
api POST "/api/renumbering/$ORDER_ID/pause" >/dev/null
api POST /api/clock/advance '{"seconds":50}' >/dev/null   # 暂停期间不计安装量
api POST /api/ra/queue '{"note":"保存时仍在排队的 RA"}' >/dev/null

SNAP_STATE=$(api GET /api/state)
SAVED_NOW=$(jget clock.now_seconds <<<"$SNAP_STATE")
SAVED_ELAPSED=$(jget order.install_elapsed_seconds <<<"$SNAP_STATE")
SAVED_ORDER_STATUS=$(jget order.status <<<"$SNAP_STATE")
SAVED_ADS=$(python3 -c 'import json,sys; print(len(json.loads(sys.stdin.read())["advertisements_sent"]))' <<<"$SNAP_STATE")
SAVED_QUEUE=$(python3 -c 'import json,sys; print(len(json.loads(sys.stdin.read())["ra_queue"]))' <<<"$SNAP_STATE")
SAVED_DEADLINE=$(jget original_prefix_deadline <<<"$SNAP_STATE")
echo "保存点：now=$SAVED_NOW 工单=$SAVED_ORDER_STATUS 安装累计=$SAVED_ELAPSED 已发RA=$SAVED_ADS 待发=$SAVED_QUEUE 旧路deadline=$SAVED_DEADLINE"
assert_eq "保存点虚拟时钟为 170" 170 "$SAVED_NOW"
assert_eq "保存点工单处于 paused" paused "$SAVED_ORDER_STATUS"
assert_eq "暂停期间安装累计停在 20" 20 "$SAVED_ELAPSED"
assert_eq "已发 RA 为 2 条（基线+1）" 2 "$SAVED_ADS"
assert_eq "待发队列有 1 条" 1 "$SAVED_QUEUE"
assert_eq "旧前缀承诺截止为 86500" 86500 "$SAVED_DEADLINE"

# ---------------------------------------------------------------------------
line "2. 保存检查点（最近一份保存成功的会落到持久卷）"
SAVE_RESP=$(api POST /api/checkpoint '{"note":"值班员暂停新路由安装后的进度存档"}')
echo "$SAVE_RESP" | $JQ
assert_eq "保存成功 saved=true" True "$(jget saved <<<"$SAVE_RESP")"
assert_eq "快照序号为 1" 1 "$(jget snapshot_seq <<<"$SAVE_RESP")"

STATUS=$(api GET /api/checkpoint)
assert_eq "检查点状态 available=true" True "$(jget latest.available <<<"$STATUS")"
assert_eq "检查点备注已落盘" "值班员暂停新路由安装后的进度存档" "$(jget latest.note <<<"$STATUS")"

# 再故意把内存演练推进，制造“重启前内存已偏离保存点”的事实
api POST /api/clock/advance '{"seconds":999}' >/dev/null
DRIFTED_NOW=$(api GET /api/clock | jget now_seconds)
echo "保存后内存又推进到 now=$DRIFTED_NOW（重启后应回到 170，而不是 $DRIFTED_NOW）"

# ---------------------------------------------------------------------------
line "3. 重启服务：$RESTART_CMD"
RESTART_OUT=$(bash -c "$RESTART_CMD")
echo "$RESTART_OUT" | grep -v '^NEW_BASE_URL=' || true
# 本地模式的辅助脚本会起全新进程并通过 NEW_BASE_URL 告知新地址
NEW_URL=$(printf '%s\n' "$RESTART_OUT" | sed -n 's/^NEW_BASE_URL=//p' | tail -1)
if [ -n "$NEW_URL" ]; then
  echo "服务地址切换为：$NEW_URL"
  BASE_URL="$NEW_URL"
fi
wait_healthy
curl -sS "$BASE_URL/healthz" | $JQ

# ---------------------------------------------------------------------------
line "4. 校验启动自动恢复：回到保存点的同一状态"
RESTORED=$(api GET /api/state)
assert_eq "恢复后虚拟时钟回到保存点 170" 170 "$(jget clock.now_seconds <<<"$RESTORED")"
assert_eq "恢复后工单仍为 paused" paused "$(jget order.status <<<"$RESTORED")"
assert_eq "恢复后安装累计仍为 20" 20 "$(jget order.install_elapsed_seconds <<<"$RESTORED")"
assert_eq "恢复后工单 ID 不变" "$ORDER_ID" "$(jget order.id <<<"$RESTORED")"
assert_eq "已发 RA 完整恢复为 2 条" 2 "$(python3 -c 'import json,sys; print(len(json.loads(sys.stdin.read())["advertisements_sent"]))' <<<"$RESTORED")"
assert_eq "待发队列完整恢复为 1 条" 1 "$(python3 -c 'import json,sys; print(len(json.loads(sys.stdin.read())["ra_queue"]))' <<<"$RESTORED")"
assert_eq "旧前缀承诺截止仍为 86500" 86500 "$(jget original_prefix_deadline <<<"$RESTORED")"
QUEUED_AT=$(python3 -c 'import json,sys; print(json.loads(sys.stdin.read())["ra_queue"][0]["queued_at"])' <<<"$RESTORED")
assert_eq "待发 RA 保留 t=170 的排队时刻" 170 "$QUEUED_AT"

HEALTH=$(curl -sS "$BASE_URL/healthz")
assert_eq "healthz 记录启动自动恢复成功" True "$(python3 -c 'import json,sys; print(json.load(sys.stdin)["startup_restore"]["restored"])' <<<"$HEALTH")"

# 也可以显式再恢复一次（幂等：回到同一份检查点）
api POST /api/checkpoint/restore >/dev/null
assert_eq "显式 restore 后时钟仍为 170" 170 "$(api GET /api/clock | jget now_seconds)"

# ---------------------------------------------------------------------------
line "5. 从保存的进度继续安装直到换代"
api POST "/api/renumbering/$ORDER_ID/resume" >/dev/null
ADV=$(api POST /api/clock/advance '{"seconds":980}')   # 20+980=1000，自动就绪
assert_eq "推进后自动完成安装（cutover at t=1150）" 1150 "$(jget auto_completed_at <<<"$ADV")"
STATE=$(api GET /api/state)
assert_eq "工单状态变为 ready" ready "$(jget order.status <<<"$STATE")"
assert_eq "首选前缀切到新前缀" "2001:db8:20:2::/64" "$(jget preferred_prefix <<<"$STATE")"

line "6. flush 保存前排好的 RA：发送时才选前缀，旧路期限按已发 RA 承诺计算"
FLUSH=$(api POST /api/ra/flush)
RA_PREFIX=$(python3 -c 'import json,sys; ra=json.load(sys.stdin)["sent"][0]; print(ra["preferred_prefix"])' <<<"$FLUSH")
RA_GEN=$(python3 -c 'import json,sys; ra=json.load(sys.stdin)["sent"][0]; print(ra["generation"])' <<<"$FLUSH")
assert_eq "待发 RA 实际发送时采用新首选前缀" "2001:db8:20:2::/64" "$RA_PREFIX"
assert_eq "该 RA 属于第 2 代" 2 "$RA_GEN"
OLD_UNTIL=$(python3 -c '
import json,sys
ra=json.load(sys.stdin)["sent"][0]
old=[p for p in ra["prefixes"] if p["prefix"]=="2001:db8:10:1::/64"][0]
print(old["valid_until"])' <<<"$FLUSH")
assert_eq "旧前缀截断通告的 valid_until 仍等于承诺 86500" 86500 "$OLD_UNTIL"
assert_eq "flush 后队列为空" 0 "$(api GET /api/ra/queue | jget queue_length)"

# 走到承诺截止时刻，旧路撤回；新路不受影响
api POST /api/clock/advance '{"to":86500}' >/dev/null
Q_OLD=$(api GET "/api/routes/query?source=2001:db8:10:1::23")
Q_NEW=$(api GET "/api/routes/query?source=2001:db8:20:2::1234")
assert_eq "到期后旧源地址 withdrawn" withdrawn "$(jget disposition <<<"$Q_OLD")"
assert_eq "到期后旧源地址无上联" "" "$(jget uplink <<<"$Q_OLD")"
assert_eq "新源地址仍走 uplink-beta" uplink-beta "$(jget uplink <<<"$Q_NEW")"

# ---------------------------------------------------------------------------
printf '\n\033[1;35m检查点重启恢复演示完成：%s 项通过，%s 项失败\033[0m\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
