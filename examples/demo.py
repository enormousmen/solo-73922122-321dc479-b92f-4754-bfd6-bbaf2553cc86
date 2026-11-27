#!/usr/bin/env python3
"""端到端演示 + 冒烟断言（仅用 Python 标准库）。

依次演示：
  0. 预置局域网 / 原前缀 / 基线 RA
  1. 新路由安装：暂停 -> 禁止完成 -> 恢复 -> 报错失败 -> 沿用原配置
  2. 跨换代发送：换代前排队 RA，换代后 flush，发送时采用新首选前缀，
     旧前缀只通告剩余有效期
  3. 旧路由到期：推进虚拟时钟到承诺最晚时刻，旧源地址撤路，新源地址不受影响

用法：
  python3 examples/demo.py                      # 默认 http://127.0.0.1:8000
  BASE_URL=http://127.0.0.1:18080 python3 examples/demo.py
  python3 examples/demo.py --base-url http://renumber-drill:8000
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any

OLD = "2001:db8:10:1::/64"
NEW = "2001:db8:20:2::/64"
OLD_HOST = "2001:db8:10:1::23"
NEW_HOST = "2001:db8:20:2::1234"
ALPHA = "uplink-alpha"
BETA = "uplink-beta"
USUAL_VALID = 86_400


class Api:
    def __init__(self, base_url: str) -> None:
        self.base = base_url.rstrip("/")

    def call(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def wait_ready(self, tries: int = 40) -> None:
        for i in range(tries):
            try:
                with urllib.request.urlopen(self.base + "/healthz", timeout=3) as r:
                    if r.status == 200:
                        return
            except OSError:
                pass
            print(f"  ...等待 API 启动（{i + 1}/{tries}）")
            time.sleep(1)
        raise SystemExit(f"API 在 {self.base}/healthz 不可用")


PASS = 0
FAIL = 0
_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _paint(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _COLOR else text


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  {_paint('32', '[PASS]')} {name}")
    else:
        FAIL += 1
        print(f"  {_paint('31', '[FAIL]')} {name}  {detail}")


def show(title: str, value: Any) -> None:
    print(f"\n--- {title} ---")
    print(json.dumps(value, ensure_ascii=False, indent=2))


def brief_ra(ra: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": ra["id"],
        "sent_at": ra["sent_at"],
        "queued_at": ra.get("queued_at"),
        "queue_wait_seconds": ra.get("queue_wait_seconds"),
        "generation": ra["generation"],
        "preferred_prefix": ra["preferred_prefix"],
        "prefixes": [
            {
                "prefix": p["prefix"],
                "recommended": p["recommended"],
                "capped": p["capped"],
                "valid_lifetime_seconds": p["valid_lifetime_seconds"],
                "preferred_lifetime_seconds": p["preferred_lifetime_seconds"],
                "valid_until": p["valid_until"],
            }
            for p in ra["prefixes"]
        ],
    }


def section(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--base-url",
        default=os.environ.get("BASE_URL", "http://127.0.0.1:8000"),
    )
    args = parser.parse_args()
    api = Api(args.base_url)
    api.wait_ready()
    print(f"API 已就绪：{args.base_url}")

    # ------------------------------------------------------------------ #
    section("场景 0：预置局域网、原前缀与基线 RA")
    # ------------------------------------------------------------------ #
    _, state = api.call("POST", "/api/demo/reset")
    _, state = api.call("GET", "/api/state")
    show(
        "预置信息",
        {
            "lan": state["lan"]["name"],
            "original_prefix": state["lan"]["original_prefix"],
            "original_uplink": state["lan"]["original_uplink"],
            "virtual_clock": state["clock"]["now_iso"],
            "baseline_deadline": state["original_prefix_deadline"],
            "routes": state["routes"],
        },
    )
    _, q = api.call("GET", f"/api/routes/query?source={OLD_HOST}")
    check("终端旧址走原上联 uplink-alpha", q["uplink"] == ALPHA, str(q))

    # ------------------------------------------------------------------ #
    section("场景 1：新路由安装可暂停 / 报错；失败后沿用原配置")
    # ------------------------------------------------------------------ #
    status, resp = api.call(
        "POST",
        "/api/renumbering",
        {
            "new_prefix": NEW,
            "new_uplink": BETA,
            "valid_lifetime_seconds": 7200,
            "preferred_lifetime_seconds": 3600,
            "note": "演练-安装失败",
        },
    )
    oid = resp["order"]["id"]
    check("提交新 /64 工单返回 201", status == 201, str(resp))

    _, resp = api.call("POST", f"/api/renumbering/{oid}/pause")
    check("pause 后状态为 paused", resp["order"]["status"] == "paused")

    status, resp = api.call("POST", f"/api/renumbering/{oid}/complete")
    check(
        "暂停状态下 complete 被 409 拒绝",
        status == 409 and resp["error"]["code"] == "install_paused",
        str(resp),
    )

    _, q = api.call("GET", f"/api/routes/query?source={NEW_HOST}")
    check("暂停期间新址查询为 install_paused 且无上联", q["uplink"] is None)

    _, resp = api.call("POST", f"/api/renumbering/{oid}/resume")
    check("resume 后回到 installing", resp["order"]["status"] == "installing")

    status, resp = api.call(
        "POST",
        f"/api/renumbering/{oid}/fail",
        {"reason": "模拟：新上联 B 的 IPv6 PD 协商超时"},
    )
    check("fail 后工单状态 failed", resp["order"]["status"] == "failed")

    _, ra_resp = api.call("POST", "/api/ra/send", {"note": "安装失败后发 RA"})
    ra = ra_resp["advertisement"]
    show("失败后实际发出的 RA（应仍只有原前缀、完整有效期）", brief_ra(ra))
    check("失败后 RA 仍是第 1 代", ra["generation"] == 1)
    check("RA 只含原前缀", [p["prefix"] for p in ra["prefixes"]] == [OLD])
    check(
        "原前缀照常通告完整 86400s",
        ra["prefixes"][0]["valid_lifetime_seconds"] == USUAL_VALID,
    )

    _, qold = api.call("GET", f"/api/routes/query?source={OLD_HOST}")
    _, qnew = api.call("GET", f"/api/routes/query?source={NEW_HOST}")
    show("源地址查询", {"old": qold, "new_candidate": qnew})
    check("旧址仍走 alpha", qold["disposition"] == "forward" and qold["uplink"] == ALPHA)
    check(
        "新址为 install_failed 且无上联",
        qnew["disposition"] == "install_failed" and qnew["uplink"] is None,
    )

    # ------------------------------------------------------------------ #
    section("场景 2：跨换代发送 —— 换代前排队，换代后才实际发送")
    # ------------------------------------------------------------------ #
    api.call("POST", "/api/demo/reset")
    api.call("POST", "/api/clock/advance", {"to": 60})
    _, qresp = api.call("POST", "/api/ra/queue", {"note": "这条在换代前排队，换代后才发"})
    qid = qresp["queued"][0]["id"]
    print(f"已在 t=60s 排队 {qid}")

    _, resp = api.call(
        "POST",
        "/api/renumbering",
        {"new_prefix": NEW, "new_uplink": BETA, "valid_lifetime_seconds": 7200},
    )
    oid = resp["order"]["id"]
    api.call("POST", "/api/clock/advance", {"to": 120})
    api.call("POST", f"/api/renumbering/{oid}/complete")
    api.call("POST", "/api/clock/advance", {"to": 200})

    _, queue = api.call("GET", "/api/ra/queue")
    check(
        "换代后队列里仍是 t=60 排入的同一条",
        queue["queue_length"] == 1 and queue["queued"][0]["id"] == qid,
    )

    _, flushed = api.call("POST", "/api/ra/flush")
    ra = flushed["sent"][0]
    show("跨换代实际发出的 RA", brief_ra(ra))
    check("实际发送时采用换代后的新首选前缀", ra["preferred_prefix"] == NEW)
    check("RA 属于第 2 代", ra["generation"] == 2)
    check("记录了排队->发送等待 140s", ra["queue_wait_seconds"] == 140)
    entries = {p["prefix"]: p for p in ra["prefixes"]}
    check("同时附带旧前缀", OLD in entries)
    check(
        "旧前缀 preferred-lifetime=0（不推荐）",
        entries[OLD]["preferred_lifetime_seconds"] == 0,
    )
    check(
        "旧前缀最多通告剩余有效期 86400-200=86200s",
        entries[OLD]["valid_lifetime_seconds"] == USUAL_VALID - 200,
        str(entries[OLD]),
    )
    check(
        "旧前缀 valid_until 仍等于基线承诺的 86400（不被截断通告延长）",
        entries[OLD]["valid_until"] == USUAL_VALID,
    )

    # ------------------------------------------------------------------ #
    section("场景 3：旧路由到承诺最晚时刻撤回")
    # ------------------------------------------------------------------ #
    api.call("POST", "/api/demo/reset")
    _, resp = api.call(
        "POST",
        "/api/renumbering",
        {"new_prefix": NEW, "new_uplink": BETA, "valid_lifetime_seconds": 7200},
    )
    oid = resp["order"]["id"]
    api.call("POST", "/api/clock/advance", {"to": 10})
    api.call("POST", f"/api/renumbering/{oid}/complete")

    _, q = api.call("GET", f"/api/routes/query?source={OLD_HOST}")
    check("换代刚完成：旧地址 retained 走 alpha，剩余 86390s", q["remaining_seconds"] == 86390)

    # 到期前 60s 发一条 RA，旧前缀只能拿到 60s 的截断寿命
    api.call("POST", "/api/clock/advance", {"to": USUAL_VALID - 60})
    _, ra_resp = api.call("POST", "/api/ra/send")
    old_entry = next(p for p in ra_resp["advertisement"]["prefixes"] if p["prefix"] == OLD)
    check("到期前 60s 的 RA 中旧前缀寿命被截为 60s", old_entry["valid_lifetime_seconds"] == 60)

    _, adv = api.call("POST", "/api/clock/advance", {"to": USUAL_VALID})
    check(
        "时钟到达 86400s 时撤回旧前缀路由",
        OLD in adv["withdrawn_prefixes"],
        str(adv.get("withdrawn_prefixes")),
    )

    _, qold = api.call("GET", f"/api/routes/query?source={OLD_HOST}")
    _, qnew = api.call("GET", f"/api/routes/query?source={NEW_HOST}")
    show("到期后的源地址查询", {"old_source": qold, "new_source": qnew})
    check(
        "旧源地址 disposition=withdrawn 且 uplink=null",
        qold["disposition"] == "withdrawn" and qold["uplink"] is None,
    )
    check(
        "新源地址仍经 uplink-beta 转发", qnew["disposition"] == "forward" and qnew["uplink"] == BETA
    )

    _, ra_resp = api.call("POST", "/api/ra/send")
    check(
        "撤路后 RA 不再包含旧前缀",
        all(p["prefix"] != OLD for p in ra_resp["advertisement"]["prefixes"]),
    )

    _, events = api.call("GET", "/api/events")
    withdrawals = [e for e in events["events"] if e["type"] == "route_withdrawn"]
    check("事件流中恰有一条 route_withdrawn", len(withdrawals) == 1)

    # ------------------------------------------------------------------ #
    print("\n" + "#" * 78)
    print(f"演示完成：{PASS} 项断言通过，{FAIL} 项失败")
    print("#" * 78)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
