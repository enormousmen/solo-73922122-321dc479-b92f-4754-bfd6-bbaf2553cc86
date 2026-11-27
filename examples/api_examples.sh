#!/usr/bin/env bash
# IPv6 前缀换代演练 —— curl API 示例
#
# 用法：
#   ./examples/api_examples.sh
#   BASE_URL=http://127.0.0.1:18080 ./examples/api_examples.sh
#
# 脚本会顺序跑一遍：预置状态 -> 安装失败 -> 跨换代排队发送 -> 旧路由到期。
# 不加 set -e：部分调用就是要演示 4xx。

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
JQ="python3 -m json.tool --no-ensure-ascii"

line() { printf '\n\033[1;36m### %s\033[0m\n' "$1"; }
run() {
  # run "说明" METHOD PATH [JSON_BODY]
  local title="$1" method="$2" path="$3" body="${4:-}"
  line "$title"
  if [ -n "$body" ]; then
    echo "\$ curl -X $method $BASE_URL$path -d '$body'"
    curl -sS -X "$method" "$BASE_URL$path" \
      -H 'Content-Type: application/json' -d "$body" | $JQ
  else
    echo "\$ curl -X $method '$BASE_URL$path'"
    curl -sS -X "$method" "$BASE_URL$path" | $JQ
  fi
}

echo "目标服务：$BASE_URL"

line "健康检查"
curl -sS "$BASE_URL/healthz" | $JQ

run "0. 重置为预置状态（局域网 2001:db8:10:1::/64，原上联 uplink-alpha）" \
  POST /api/demo/reset

run "查看完整演练状态（节选由 json.tool 全量打印）" GET /api/state

run "按源地址查询出站上联：旧址终端 2001:db8:10:1::23" \
  GET "/api/routes/query?source=2001:db8:10:1::23"

# ---------------------------------------------------------------------------
line "场景 1：提交新 /64 + 新上联 + 通告有效时长，然后暂停 / 恢复 / 报错"
run "提交换代工单" POST /api/renumbering \
  '{"new_prefix":"2001:db8:20:2::/64","new_uplink":"uplink-beta",
    "valid_lifetime_seconds":7200,"preferred_lifetime_seconds":3600}'

run "暂停安装" POST /api/renumbering/rn-1/pause
run "暂停时尝试完成（预期 409 install_paused）" POST /api/renumbering/rn-1/complete
run "恢复安装" POST /api/renumbering/rn-1/resume
run "上报安装失败" POST /api/renumbering/rn-1/fail \
  '{"reason":"模拟：新上联 B 的 IPv6 PD 协商超时"}'

run "失败后发送 RA：仍只通告原前缀、完整 86400s" POST /api/ra/send \
  '{"note":"安装失败后的 RA"}'
run "旧址仍走原上联" GET "/api/routes/query?source=2001:db8:10:1::23"
run "新址候选路由失败、无上联" GET "/api/routes/query?source=2001:db8:20:2::1234"

# ---------------------------------------------------------------------------
line "场景 2：跨换代发送（重置后：先排队，再换代，最后 flush）"
run "重置" POST /api/demo/reset
run "时钟到 t=60" POST /api/clock/advance '{"to":60}'
run "换代前先排队一条 RA" POST /api/ra/queue \
  '{"note":"换代前排队，发送时再选首选前缀"}'
run "提交新工单" POST /api/renumbering \
  '{"new_prefix":"2001:db8:20:2::/64","new_uplink":"uplink-beta",
    "valid_lifetime_seconds":7200}'
run "时钟到 t=120" POST /api/clock/advance '{"to":120}'
run "新路由安装完成 -> 换代" POST /api/renumbering/rn-1/complete
run "时钟到 t=200" POST /api/clock/advance '{"to":200}'
run "查看队列（仍是 t=60 那条）" GET /api/ra/queue
run "实际发送队列：新前缀全额、旧前缀截断为 86200s" POST /api/ra/flush

# ---------------------------------------------------------------------------
line "场景 3：推进到旧前缀承诺最晚时刻 86400s，旧路由撤回"
run "重置" POST /api/demo/reset
run "提交新工单" POST /api/renumbering \
  '{"new_prefix":"2001:db8:20:2::/64","new_uplink":"uplink-beta",
    "valid_lifetime_seconds":7200}'
run "时钟到 t=10 并完成换代" POST /api/clock/advance '{"to":10}'
run "完成安装" POST /api/renumbering/rn-1/complete
run "时钟到 86340（截止前 60s）" POST /api/clock/advance '{"to":86340}'
run "此时发 RA：旧前缀最多通告 60s" POST /api/ra/send
run "时钟推进到 86400：触发 route_withdrawn" POST /api/clock/advance '{"to":86400}'
run "旧源地址：withdrawn、uplink=null" \
  GET "/api/routes/query?source=2001:db8:10:1::23"
run "新源地址：仍走 uplink-beta" \
  GET "/api/routes/query?source=2001:db8:20:2::1234"
run "查看事件流" GET /api/events

line "完成。交互式文档：$BASE_URL/docs"
