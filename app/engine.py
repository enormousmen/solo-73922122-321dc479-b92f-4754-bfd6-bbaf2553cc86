"""IPv6 前缀换代演练 —— 核心域逻辑（与 Web 框架无关）。

时间模型
--------
整个演练使用单调递增的 *虚拟时钟*（整数秒，起点 0），通过
``POST /api/clock/advance`` 推进。RA 中承诺的 ``valid_until``、旧路由
保留截止时刻等全部由虚拟时间计算，因此可以在几秒内演练 24 小时后的撤路。

核心不变量
----------
1. 新前缀路由未就绪（installing / paused / failed）时，RA 只照常通告原前缀。
2. 安装失败则首选前缀、出站上联全部维持原状。
3. 安装成功（cutover）后，RA 只 *推荐* 新前缀；旧前缀以
   preferred-lifetime=0（不推荐）+ 被截断的 valid-lifetime 附带通告。
4. 旧前缀的保留截止时刻 = 所有 *已发送* RA 中为该前缀承诺的最晚 valid_until。
5. 换代前排队、换代后才实际发出的 RA，以发送时刻的首选前缀为准。
6. 旧前缀在 RA 中最多通告 ``deadline - now`` 的剩余有效期，因此换代后的
   RA 不会再把承诺截止时刻向后推。
7. 虚拟时间到达截止时刻后，旧前缀路由撤回；旧源地址不再有出站上联，
   新前缀源地址仍走新上联。
"""

from __future__ import annotations

import copy
import ipaddress
import threading
from datetime import UTC, datetime, timedelta
from typing import Any

# 虚拟时钟 0 点对应的真实时间，仅用于输出易读的 ISO 时间。
EPOCH = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)

# ---- 预置局域网与原前缀 -------------------------------------------------
DEFAULT_LAN: dict[str, Any] = {
    "id": "lan-park",
    "name": "园区接入网段（本地演练）",
    "router_link_local": "fe80::1",
    # 文档保留段 2001:db8::/32 内的演练地址
    "original_prefix": "2001:db8:10:1::/64",
    "original_uplink": "uplink-alpha",
    "original_uplink_name": "原上联 / ISP-A",
    # “照常通告”时使用的有效期（秒）
    "usual_valid_lifetime_seconds": 86_400,  # 24h
    "usual_preferred_lifetime_seconds": 14_400,  # 4h
}

UINT32_MAX = 4_294_967_295  # RA PIO lifetime 是 32 位无符号整数


class DrillError(Exception):
    """带 HTTP 状态码的业务错误。"""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


def iso_at(virtual_seconds: int | float) -> str:
    """虚拟秒数 -> ISO8601 UTC 字符串。"""
    return (EPOCH + timedelta(seconds=int(virtual_seconds))).isoformat()


def normalize_v6_64(value: str) -> tuple[str, str | None]:
    """校验并规范化为 IPv6 /64 网络地址。

    返回 ``(canonical_prefix, warning)``；输入带主机位时给出 warning。
    """
    if not isinstance(value, str) or not value.strip():
        raise DrillError(422, "invalid_prefix", "new_prefix 必须是非空字符串")
    raw = value.strip()
    try:
        network = ipaddress.ip_network(raw, strict=False)
    except ValueError as exc:
        raise DrillError(422, "invalid_prefix", f"无法解析 IPv6 前缀 {raw!r}: {exc}") from exc
    if network.version != 6:
        raise DrillError(422, "not_ipv6", f"只支持 IPv6 /64，收到的是 IPv4: {raw}")
    if network.prefixlen != 64:
        raise DrillError(
            422,
            "not_slash_64",
            f"新前缀必须是 /64，收到 /{network.prefixlen}: {raw}",
            {"prefixlen": network.prefixlen},
        )
    canonical = network.compressed
    warning = None
    if "/" in raw:
        addr_part = raw.split("/", 1)[0]
        try:
            if ipaddress.IPv6Address(addr_part) != network.network_address:
                warning = f"提交值 {raw} 带有主机位，已规范化为网络地址 {canonical}"
        except ValueError:
            pass
    return canonical, warning


class DrillStore:
    """演练全部可变状态的容器；所有公共方法都在同一把 RLock 下执行。"""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.reset()

    # ------------------------------------------------------------------ #
    # 初始化 / 重置
    # ------------------------------------------------------------------ #
    def reset(self) -> dict[str, Any]:
        with self.lock:
            self.now: int = 0
            self.lan: dict[str, Any] = dict(DEFAULT_LAN)

            self.uplinks: dict[str, dict[str, Any]] = {
                DEFAULT_LAN["original_uplink"]: {
                    "id": DEFAULT_LAN["original_uplink"],
                    "name": DEFAULT_LAN["original_uplink_name"],
                    "role": "original",
                }
            }

            self.generation: int = 1
            self.preferred_prefix: str = self.lan["original_prefix"]
            self.cutover_at: int | None = None

            # prefix(canonical) -> 路由/前缀状态记录
            self.prefixes: dict[str, dict[str, Any]] = {
                self.lan["original_prefix"]: {
                    "prefix": self.lan["original_prefix"],
                    "uplink": self.lan["original_uplink"],
                    "role": "original",
                    # active | retained | withdrawn
                    # installing | paused | install_failed
                    "route_state": "active",
                    "generation": 1,
                    "order_id": None,
                }
            }

            self.order: dict[str, Any] | None = None
            self.orders: list[dict[str, Any]] = []
            self.queue: list[dict[str, Any]] = []
            self.advertisements: list[dict[str, Any]] = []
            self.events: list[dict[str, Any]] = []

            self._ad_seq = 0
            self._q_seq = 0
            self._order_seq = 0
            # 每次导出检查点快照都会单调 +1，用于并发保存时的新旧比较
            # （较早取的快照不能覆盖较晚已保存成功的一份）。
            self._snapshot_seq = 0

            self._seed_baseline_advertisement()
            self._event(
                "reset",
                "演练环境已重置：局域网与原前缀已预置，并存在一条 t=0 发出的基线 RA。",
            )
            return self.snapshot()

    def _seed_baseline_advertisement(self) -> None:
        """预置一条 t=0 已发出的“照常”RA。

        真实园区网里路由器本来就会周期性发 RA；有了它，原前缀在演练开始
        时就已有一个“最晚有效时刻”（usual_valid_lifetime 之后）的承诺。
        """
        valid = self.lan["usual_valid_lifetime_seconds"]
        pref = self.lan["usual_preferred_lifetime_seconds"]
        self._ad_seq += 1
        ra = {
            "id": f"ra-{self._ad_seq:04d}",
            "sequence": self._ad_seq,
            "baseline": True,
            "sent_at": 0,
            "sent_at_iso": iso_at(0),
            "queued_at": None,
            "queue_wait_seconds": None,
            "generation": 1,
            "preferred_prefix": self.lan["original_prefix"],
            "router_link_local": self.lan["router_link_local"],
            "prefixes": [
                {
                    "prefix": self.lan["original_prefix"],
                    "uplink": self.lan["original_uplink"],
                    "role": "original-preferred",
                    "recommended": True,
                    "capped": False,
                    "valid_lifetime_seconds": valid,
                    "preferred_lifetime_seconds": pref,
                    "valid_until": valid,
                    "valid_until_iso": iso_at(valid),
                }
            ],
            "note": "基线周期 RA（演练预置，视为 t=0 已发送）",
        }
        self.advertisements.append(ra)

    # ------------------------------------------------------------------ #
    # 事件
    # ------------------------------------------------------------------ #
    def _event(
        self,
        event_type: str,
        message: str,
        at: int | None = None,
        **data: Any,
    ) -> dict[str, Any]:
        ts = self.now if at is None else at
        event = {
            "seq": len(self.events) + 1,
            "type": event_type,
            "message": message,
            "at": ts,
            "at_iso": iso_at(ts),
            "processed_at": self.now if at is not None and at != self.now else None,
            **data,
        }
        if event["processed_at"] is None:
            event.pop("processed_at", None)
        self.events.append(event)
        return event

    # ------------------------------------------------------------------ #
    # 承诺期限 / 到期处理
    # ------------------------------------------------------------------ #
    def promised_deadline(self, prefix: str) -> int | None:
        """所有已发送 RA 为指定前缀承诺的最晚 valid_until。"""
        deadline: int | None = None
        for ra in self.advertisements:
            for entry in ra["prefixes"]:
                if entry["prefix"] != prefix:
                    continue
                until = entry.get("valid_until")
                if until is None:
                    continue
                deadline = until if deadline is None else max(deadline, until)
        return deadline

    def process_due(self) -> list[str]:
        """撤回所有已到承诺截止时刻的 retained 旧路由。返回状态发生变化的前缀。"""
        changed: list[str] = []
        for prefix, record in list(self.prefixes.items()):
            if record["route_state"] != "retained":
                continue
            deadline = self.promised_deadline(prefix)
            if deadline is not None and self.now < deadline:
                continue
            record["route_state"] = "withdrawn"
            changed.append(prefix)
            if deadline is None:
                self._event(
                    "route_withdrawn",
                    f"旧前缀 {prefix} 没有任何已发送 RA 承诺，"
                    f"在 {self.now}s 撤路，源地址改走的原上联 "
                    f"{record['uplink']} 已移除。",
                    at=self.now,
                    prefix=prefix,
                    uplink=record["uplink"],
                    deadline=None,
                )
            else:
                self._event(
                    "route_withdrawn",
                    f"已到旧前缀 {prefix} 的 RA 承诺最晚有效时刻 "
                    f"t={deadline}s，原上联 {record['uplink']} 的保留路由撤回。",
                    at=deadline,
                    processed_at=self.now if self.now != deadline else None,
                    prefix=prefix,
                    uplink=record["uplink"],
                    deadline=deadline,
                )
        return changed

    # ------------------------------------------------------------------ #
    # 虚拟时钟
    # ------------------------------------------------------------------ #
    def clock_view(self) -> dict[str, Any]:
        return {
            "now_seconds": self.now,
            "now_iso": iso_at(self.now),
            "epoch_iso": EPOCH.isoformat(),
        }

    def advance_clock(self, seconds: int | None = None, to: int | None = None) -> dict[str, Any]:
        with self.lock:
            event_count_before = len(self.events)
            if seconds is not None:
                if not isinstance(seconds, int) or isinstance(seconds, bool):
                    raise DrillError(422, "bad_seconds", "seconds 必须是正整数")
                if seconds <= 0:
                    raise DrillError(422, "bad_seconds", "seconds 必须 > 0")
                target = self.now + seconds
            else:
                if to is None or not isinstance(to, int) or isinstance(to, bool):
                    raise DrillError(422, "bad_to", "to 必须是非负整数")
                if to < self.now:
                    raise DrillError(
                        422,
                        "clock_monotonic",
                        f"虚拟时钟只能前进：目标 {to} 小于当前 {self.now}",
                    )
                target = to

            old_now = self.now
            delta = target - old_now
            completed_at: int | None = None

            order = self.order
            if (
                order is not None
                and order["status"] == "installing"
                and order.get("install_delay_seconds")
            ):
                delay = order["install_delay_seconds"]
                remaining_work = delay - order["install_elapsed_seconds"]
                if delta >= remaining_work:
                    completed_at = old_now + max(remaining_work, 0)
                    order["install_elapsed_seconds"] = delay
                    self.now = target
                    self._apply_cutover(at=completed_at)
                else:
                    order["install_elapsed_seconds"] += delta

            self.now = target
            self.process_due()

            new_events = self.events[event_count_before:]
            # 从本次调用产生的事件汇总撤路前缀：撤路可能发生在上面
            # _apply_cutover 内嵌的 process_due 中，不能只取最外层返回值。
            withdrawn: list[str] = []
            for event in new_events:
                prefix = event.get("prefix")
                if (
                    event["type"] == "route_withdrawn"
                    and prefix is not None
                    and prefix not in withdrawn
                ):
                    withdrawn.append(prefix)
            return {
                "clock": self.clock_view(),
                "advanced_seconds": delta,
                "auto_completed_at": completed_at,
                "withdrawn_prefixes": withdrawn,
                "events": new_events,
                "routes": self.route_views(),
            }

    # ------------------------------------------------------------------ #
    # 换代工单与安装状态机
    # ------------------------------------------------------------------ #
    def submit_renumbering(
        self,
        *,
        new_prefix: str,
        new_uplink: str,
        valid_lifetime_seconds: int,
        preferred_lifetime_seconds: int | None = None,
        install_delay_seconds: int | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        with self.lock:
            canonical, warning = normalize_v6_64(new_prefix)
            uplink = (new_uplink or "").strip()
            if not uplink:
                raise DrillError(422, "bad_uplink", "new_uplink 不能为空")
            if not (1 <= valid_lifetime_seconds <= UINT32_MAX):
                raise DrillError(
                    422,
                    "bad_lifetime",
                    "valid_lifetime_seconds 必须在 1..2^32-1 之间",
                )
            if preferred_lifetime_seconds is None:
                preferred_lifetime_seconds = min(14_400, valid_lifetime_seconds)
            if not (0 <= preferred_lifetime_seconds <= valid_lifetime_seconds):
                raise DrillError(
                    422,
                    "bad_preferred_lifetime",
                    "preferred_lifetime_seconds 必须满足 0 <= preferred <= valid",
                )
            if install_delay_seconds is not None and install_delay_seconds < 1:
                raise DrillError(422, "bad_install_delay", "install_delay_seconds 必须 >= 1")

            if canonical == self.lan["original_prefix"]:
                raise DrillError(
                    422,
                    "same_prefix",
                    "新前缀与当前原前缀相同，无需换代",
                )

            if self.order is not None and self.order["status"] in (
                "installing",
                "paused",
            ):
                raise DrillError(
                    409,
                    "order_active",
                    f"换代工单 {self.order['id']} 正在"
                    f"（{self.order['status']}），请先 complete/fail 或 reset",
                    {"order_id": self.order["id"], "status": self.order["status"]},
                )
            if self.order is not None and self.order["status"] == "ready":
                raise DrillError(
                    409,
                    "already_cutover",
                    "本演练已经完成一次换代；请 reset 后再开始新的演练",
                )

            # 上一张失败工单标记为被新工单取代；清掉它的候选路由表项。
            if self.order is not None and self.order["status"] == "failed":
                old = self.order
                old["superseded_by"] = f"rn-{self._order_seq + 1}"
                self.prefixes.pop(old["new_prefix"], None)

            if uplink not in self.uplinks:
                self.uplinks[uplink] = {
                    "id": uplink,
                    "name": uplink,
                    "role": "new",
                }

            self._order_seq += 1
            order = {
                "id": f"rn-{self._order_seq}",
                "new_prefix": canonical,
                "submitted_prefix": new_prefix.strip(),
                "host_bits_warning": warning,
                "new_uplink": uplink,
                "valid_lifetime_seconds": valid_lifetime_seconds,
                "preferred_lifetime_seconds": preferred_lifetime_seconds,
                "install_delay_seconds": install_delay_seconds,
                "install_elapsed_seconds": 0,
                "status": "installing",
                "error": None,
                "note": note,
                "submitted_at": self.now,
                "submitted_at_iso": iso_at(self.now),
                "paused_at": None,
                "failed_at": None,
                "ready_at": None,
            }
            self.order = order
            self.orders.append(order)

            self.prefixes[canonical] = {
                "prefix": canonical,
                "uplink": uplink,
                "role": "new",
                "route_state": "installing",
                "generation": 2,
                "order_id": order["id"],
            }

            self._event(
                "renumber_submitted",
                f"提交换代工单 {order['id']}：新前缀 {canonical} "
                f"经新上联 {uplink}，RA 有效时长 "
                f"{valid_lifetime_seconds}s；新路由安装中。",
                order_id=order["id"],
                new_prefix=canonical,
                new_uplink=uplink,
            )
            if warning:
                self._event("prefix_normalized", warning, order_id=order["id"])
            return order

    def _current_order(self, order_id: str) -> dict[str, Any]:
        if self.order is None:
            raise DrillError(404, "no_order", "当前没有换代工单")
        if self.order["id"] != order_id:
            raise DrillError(
                404,
                "order_not_current",
                f"工单 {order_id} 不是当前工单（当前 {self.order['id']}）",
            )
        return self.order

    def pause_install(self, order_id: str) -> dict[str, Any]:
        with self.lock:
            order = self._current_order(order_id)
            if order["status"] != "installing":
                raise DrillError(
                    409,
                    "bad_transition",
                    f"只有 installing 状态可以 pause，当前为 {order['status']}",
                )
            order["status"] = "paused"
            order["paused_at"] = self.now
            self.prefixes[order["new_prefix"]]["route_state"] = "paused"
            self._event(
                "install_paused",
                f"工单 {order_id} 的新路由安装已暂停；"
                "暂停期间虚拟时钟推进不计入安装耗时，RA 仍只通告原前缀。",
                order_id=order_id,
            )
            return order

    def resume_install(self, order_id: str) -> dict[str, Any]:
        with self.lock:
            order = self._current_order(order_id)
            if order["status"] != "paused":
                raise DrillError(
                    409,
                    "bad_transition",
                    f"只有 paused 状态可以 resume，当前为 {order['status']}",
                )
            order["status"] = "installing"
            order["paused_resumed_at"] = self.now
            self.prefixes[order["new_prefix"]]["route_state"] = "installing"
            self._event(
                "install_resumed",
                f"工单 {order_id} 已恢复安装。",
                order_id=order_id,
            )
            return order

    def fail_install(self, order_id: str, reason: str = "模拟：新路由安装失败") -> dict[str, Any]:
        with self.lock:
            order = self._current_order(order_id)
            if order["status"] not in ("installing", "paused"):
                raise DrillError(
                    409,
                    "bad_transition",
                    f"只有 installing/paused 状态可以上报失败，当前为 {order['status']}",
                )
            order["status"] = "failed"
            order["failed_at"] = self.now
            order["error"] = {"message": reason, "at": self.now, "at_iso": iso_at(self.now)}
            self.prefixes[order["new_prefix"]]["route_state"] = "install_failed"
            self._event(
                "install_failed",
                f"工单 {order_id} 安装失败：{reason}。沿用原配置：首选前缀与出站上联均不变。",
                order_id=order_id,
                reason=reason,
            )
            return order

    def complete_install(self, order_id: str) -> dict[str, Any]:
        with self.lock:
            order = self._current_order(order_id)
            if order["status"] == "paused":
                raise DrillError(
                    409,
                    "install_paused",
                    f"工单 {order_id} 已暂停；请先 resume 再 complete",
                )
            if order["status"] != "installing":
                raise DrillError(
                    409,
                    "bad_transition",
                    f"只有 installing 状态可以 complete，当前为 {order['status']}",
                )
            self._apply_cutover(at=self.now)
            return order

    def retry_install(self, order_id: str) -> dict[str, Any]:
        with self.lock:
            order = self._current_order(order_id)
            if order["status"] != "failed":
                raise DrillError(
                    409,
                    "bad_transition",
                    f"只有 failed 状态可以 retry，当前为 {order['status']}",
                )
            order["status"] = "installing"
            order["error"] = None
            order["failed_at"] = None
            order["install_elapsed_seconds"] = 0
            self.prefixes[order["new_prefix"]]["route_state"] = "installing"
            self._event(
                "install_retry",
                f"工单 {order_id} 重新进入安装。",
                order_id=order_id,
            )
            return order

    def _apply_cutover(self, at: int) -> None:
        """新路由就绪：切换首选前缀，旧路由进入 retained 保留期。"""
        order = self.order
        assert order is not None
        order["status"] = "ready"
        order["ready_at"] = at
        if order.get("install_delay_seconds"):
            order["install_elapsed_seconds"] = order["install_delay_seconds"]

        self.cutover_at = at
        self.generation = 2
        self.preferred_prefix = order["new_prefix"]

        self.prefixes[order["new_prefix"]]["route_state"] = "active"
        self.prefixes[self.lan["original_prefix"]]["route_state"] = "retained"

        deadline = self.promised_deadline(self.lan["original_prefix"])
        self._event(
            "cutover",
            f"新前缀 {order['new_prefix']} 经 {order['new_uplink']} 的路由就绪，"
            "此后 RA 只推荐新前缀；原前缀进入保留期，"
            + (
                f"最晚承诺有效时刻 t={deadline}s。"
                if deadline is not None
                else "但没有任何旧前缀 RA 承诺，立即到期。"
            ),
            at=at,
            processed_at=self.now if self.now != at else None,
            order_id=order["id"],
            new_prefix=order["new_prefix"],
            preferred_prefix=self.preferred_prefix,
            old_prefix_deadline=deadline,
        )
        self.process_due()

    # ------------------------------------------------------------------ #
    # RA 排队 / 发送
    # ------------------------------------------------------------------ #
    def enqueue_advertisements(
        self, note: str | None = None, count: int = 1
    ) -> list[dict[str, Any]]:
        with self.lock:
            if not (1 <= count <= 20):
                raise DrillError(422, "bad_count", "count 必须在 1..20 之间")
            items: list[dict[str, Any]] = []
            for i in range(count):
                self._q_seq += 1
                suffix = f" #{i + 1}/{count}" if count > 1 else ""
                item = {
                    "id": f"q-{self._q_seq}",
                    "queued_at": self.now,
                    "queued_at_iso": iso_at(self.now),
                    "note": (note or "排队的 RA") + suffix,
                }
                self.queue.append(item)
                items.append(item)
            self._event(
                "ra_queued",
                f"{count} 条 RA 已排队（当前队列长度 {len(self.queue)}）；"
                "实际发送时才确定通告哪个首选前缀。",
                count=count,
                queue_length=len(self.queue),
            )
            return items

    def _build_and_record_ra(
        self,
        *,
        note: str | None,
        queued: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.process_due()
        self._ad_seq += 1

        entries: list[dict[str, Any]]
        if self.cutover_at is None:
            # 路由就绪前（含安装中/暂停/失败）：照常只通告原前缀。
            valid = self.lan["usual_valid_lifetime_seconds"]
            pref = self.lan["usual_preferred_lifetime_seconds"]
            entries = [
                {
                    "prefix": self.lan["original_prefix"],
                    "uplink": self.lan["original_uplink"],
                    "role": "original-preferred",
                    "recommended": True,
                    "capped": False,
                    "valid_lifetime_seconds": valid,
                    "preferred_lifetime_seconds": pref,
                    "valid_until": self.now + valid,
                    "valid_until_iso": iso_at(self.now + valid),
                }
            ]
            preferred = self.lan["original_prefix"]
            generation = 1
            timing_note = "新路由未就绪，照常通告原前缀"
        else:
            assert self.order is not None
            order = self.order
            new_valid = order["valid_lifetime_seconds"]
            new_pref = order["preferred_lifetime_seconds"]
            entries = [
                {
                    "prefix": order["new_prefix"],
                    "uplink": order["new_uplink"],
                    "role": "new-preferred",
                    "recommended": True,
                    "capped": False,
                    "valid_lifetime_seconds": new_valid,
                    "preferred_lifetime_seconds": new_pref,
                    "valid_until": self.now + new_valid,
                    "valid_until_iso": iso_at(self.now + new_valid),
                }
            ]

            old_prefix = self.lan["original_prefix"]
            old_record = self.prefixes[old_prefix]
            deadline = self.promised_deadline(old_prefix)
            if old_record["route_state"] == "retained" and deadline is not None:
                remaining = deadline - self.now
                if remaining > 0:
                    # 旧前缀：不推荐（preferred=0），valid 最多为剩余有效期。
                    entries.append(
                        {
                            "prefix": old_prefix,
                            "uplink": self.lan["original_uplink"],
                            "role": "legacy-deprecated-capped",
                            "recommended": False,
                            "capped": True,
                            "cap_source": "min(配置值, 已发送RA承诺的最晚valid_until - now)",
                            "valid_lifetime_seconds": remaining,
                            "preferred_lifetime_seconds": 0,
                            "valid_until": deadline,
                            "valid_until_iso": iso_at(deadline),
                            "promised_deadline": deadline,
                        }
                    )
            preferred = order["new_prefix"]
            generation = 2
            timing_note = "已换代：只推荐新前缀，旧前缀按剩余有效期截断附带"

        ra = {
            "id": f"ra-{self._ad_seq:04d}",
            "sequence": self._ad_seq,
            "baseline": False,
            "sent_at": self.now,
            "sent_at_iso": iso_at(self.now),
            "queued_at": queued["queued_at"] if queued else None,
            "queue_wait_seconds": (self.now - queued["queued_at"] if queued else None),
            "queue_id": queued["id"] if queued else None,
            "generation": generation,
            "preferred_prefix": preferred,
            "router_link_local": self.lan["router_link_local"],
            "hop_limit": 64,
            "router_lifetime_seconds": 1800,
            "prefixes": entries,
            "timing_note": timing_note,
            "note": note,
        }
        self.advertisements.append(ra)
        self._event(
            "ra_sent",
            f"{ra['id']} 已发送（gen {generation}，首选 {preferred}）：{timing_note}",
            advertisement_id=ra["id"],
            preferred_prefix=preferred,
            queued=queued is not None,
        )
        return ra

    def send_now(self, note: str | None = None) -> dict[str, Any]:
        with self.lock:
            return self._build_and_record_ra(note=note)

    def flush_queue(self) -> dict[str, Any]:
        with self.lock:
            if not self.queue:
                return {"sent": [], "remaining_queue": 0}
            sent: list[dict[str, Any]] = []
            while self.queue:
                item = self.queue.pop(0)
                sent.append(self._build_and_record_ra(note=item["note"], queued=item))
            self._event(
                "ra_flushed",
                f"队列中的 {len(sent)} 条 RA 已按当前首选前缀实际发出。",
                count=len(sent),
            )
            return {"sent": sent, "remaining_queue": 0}

    # ------------------------------------------------------------------ #
    # 按源地址查询出站上联
    # ------------------------------------------------------------------ #
    def query_source(self, source: str) -> dict[str, Any]:
        with self.lock:
            try:
                addr = ipaddress.IPv6Address(source.strip())
            except (ValueError, AttributeError):
                raise DrillError(400, "invalid_source", f"不是合法的 IPv6 源地址: {source!r}")
            self.process_due()
            source_compressed = addr.compressed

            matches: list[tuple[int, str, dict[str, Any]]] = []
            for prefix, record in self.prefixes.items():
                network = ipaddress.IPv6Network(prefix)
                if addr in network:
                    matches.append((network.prefixlen, prefix, record))

            base = {
                "source": source_compressed,
                "queried_at": self.now,
                "queried_at_iso": iso_at(self.now),
            }
            if not matches:
                return {
                    **base,
                    "matched_prefix": None,
                    "uplink": None,
                    "route_state": None,
                    "disposition": "no_managed_route",
                    "reason": "源地址不属于任何预置/在途/已换代前缀，"
                    "演练路由表中没有对应出站策略。",
                }

            matches.sort(key=lambda item: item[0], reverse=True)
            _, matched_prefix, record = matches[0]
            state = record["route_state"]
            result: dict[str, Any] = {
                **base,
                "matched_prefix": matched_prefix,
                "uplink": record["uplink"],
                "route_state": state,
                "generation": record.get("generation"),
            }

            deadline = self.promised_deadline(matched_prefix)
            if deadline is not None:
                result["promised_valid_until"] = deadline
                result["remaining_seconds"] = max(0, deadline - self.now)

            if state in ("active", "retained"):
                result["disposition"] = "forward"
                if state == "retained":
                    result["reason"] = (
                        f"旧前缀仍在 RA 承诺有效期内，沿用原上联；最晚 t={deadline}s 撤路。"
                    )
                else:
                    result["reason"] = "路由已安装，按匹配前缀的上联转发。"
            elif state == "withdrawn":
                result["disposition"] = "withdrawn"
                result["uplink"] = None
                result["reason"] = (
                    "RA 承诺有效期已结束，旧前缀路由已撤回，该源地址在演练中已无出站上联。"
                )
            elif state == "installing":
                result["disposition"] = "install_in_progress"
                result["uplink"] = None
                result["reason"] = "新路由仍在安装，尚未转发出站。"
            elif state == "paused":
                result["disposition"] = "install_paused"
                result["uplink"] = None
                result["reason"] = "新路由安装已暂停，尚未转发出站。"
            elif state == "install_failed":
                result["disposition"] = "install_failed"
                result["uplink"] = None
                result["reason"] = "新路由安装失败，候选前缀没有可用路由；现网沿用原配置。"
            else:  # pragma: no cover - 防御性分支
                result["disposition"] = "unknown"
                result["uplink"] = None
                result["reason"] = f"未知路由状态 {state}"
            return result

    # ------------------------------------------------------------------ #
    # 视图 / 快照
    # ------------------------------------------------------------------ #
    def route_views(self) -> list[dict[str, Any]]:
        views: list[dict[str, Any]] = []
        for prefix, record in self.prefixes.items():
            view = dict(record)
            deadline = self.promised_deadline(prefix)
            if deadline is not None:
                view["promised_valid_until"] = deadline
                view["remaining_seconds"] = max(0, deadline - self.now)
            else:
                view["promised_valid_until"] = None
                view["remaining_seconds"] = None
            views.append(view)
        # 原前缀在前，其余按 generation / prefix
        views.sort(key=lambda v: (v.get("generation", 99), v["prefix"]))
        return views

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            self.process_due()
            old_deadline = self.promised_deadline(self.lan["original_prefix"])
            return {
                "clock": self.clock_view(),
                "lan": self.lan,
                "uplinks": list(self.uplinks.values()),
                "generation": self.generation,
                "preferred_prefix": self.preferred_prefix,
                "cutover_at": self.cutover_at,
                "original_prefix_deadline": old_deadline,
                "original_prefix_remaining_seconds": (
                    max(0, old_deadline - self.now) if old_deadline is not None else None
                ),
                "routes": self.route_views(),
                "order": self.order,
                "orders": self.orders,
                "ra_queue": self.queue,
                "advertisements_sent": self.advertisements,
                "events": self.events,
                "invariants": [
                    "新路由就绪前，RA 只通告原前缀",
                    "安装失败沿用原配置",
                    "换代后只推荐新前缀（旧前缀 preferred-lifetime=0）",
                    "旧前缀保留至已发 RA 承诺的最晚 valid_until",
                    "排队 RA 在实际发送时采用当时的首选前缀",
                    "旧前缀通告有效期不超过剩余有效期",
                    "到期撤路后旧源地址无上联，新源地址不受影响",
                ],
            }

    # ------------------------------------------------------------------ #
    # 检查点导出 / 恢复（内存内序列化，不做任何文件 I/O）
    # ------------------------------------------------------------------ #
    def export_checkpoint(self) -> dict[str, Any]:
        """在状态锁内取一份深拷贝快照并赋予单调的快照序号。

        只做内存拷贝与序号分配，快速释放状态锁；随后的磁盘写入由
        ``CheckpointManager`` 在锁外完成，因此保存期间时钟推进、发 RA
        等操作不会被文件读写阻塞。
        """
        with self.lock:
            self.process_due()
            self._snapshot_seq += 1
            snapshot_seq = self._snapshot_seq
            return {
                "schema_version": 1,
                "snapshot_seq": snapshot_seq,
                "state": {
                    "now": self.now,
                    "lan": copy.deepcopy(self.lan),
                    "uplinks": copy.deepcopy(self.uplinks),
                    "generation": self.generation,
                    "preferred_prefix": self.preferred_prefix,
                    "cutover_at": self.cutover_at,
                    "prefixes": copy.deepcopy(self.prefixes),
                    "order": copy.deepcopy(self.order),
                    "orders": copy.deepcopy(self.orders),
                    "queue": copy.deepcopy(self.queue),
                    "advertisements": copy.deepcopy(self.advertisements),
                    "events": copy.deepcopy(self.events),
                    "ad_seq": self._ad_seq,
                    "q_seq": self._q_seq,
                    "order_seq": self._order_seq,
                    "snapshot_seq": self._snapshot_seq,
                },
            }

    def load_checkpoint(self, payload: dict[str, Any]) -> dict[str, Any]:
        """用检查点快照整体替换当前演练状态（在状态锁内完成）。

        恢复后：
        - 虚拟时钟、工单安装进度、路由状态、已发 RA / 待发队列全部回到
          保存时的同一状态，可从该进度继续；
        - 旧路保留截止时刻仍由恢复回来的 *已发 RA* 承诺重新计算；
        - 待发队列里的 RA 仍在实际发送时才选首选前缀；
        - 自增序号（ra/q/order/snapshot）一并恢复，后续 ID 不会与
          已恢复记录冲突。
        """
        state = validate_checkpoint_state(payload)
        with self.lock:
            self.now = state["now"]
            self.lan = copy.deepcopy(state["lan"])
            self.uplinks = copy.deepcopy(state["uplinks"])
            self.generation = state["generation"]
            self.preferred_prefix = state["preferred_prefix"]
            self.cutover_at = state["cutover_at"]
            self.prefixes = copy.deepcopy(state["prefixes"])
            self.order = copy.deepcopy(state["order"])
            self.orders = copy.deepcopy(state["orders"])
            self.queue = copy.deepcopy(state["queue"])
            self.advertisements = copy.deepcopy(state["advertisements"])
            self.events = copy.deepcopy(state["events"])
            self._ad_seq = state["ad_seq"]
            self._q_seq = state["q_seq"]
            self._order_seq = state["order_seq"]
            # 恢复后序号只能向前，避免与已保存过的快照序号倒挂。
            self._snapshot_seq = max(self._snapshot_seq, state["snapshot_seq"])

            # 幂等兜底：若恢复点恰好落在截止时刻，补做一次到期处理。
            self.process_due()
            self._event(
                "checkpoint_restored",
                f"已从检查点恢复演练状态：虚拟时钟 t={self.now}s，"
                f"快照序号 {state['snapshot_seq']}，"
                f"已发 RA {len(self.advertisements)} 条、待发 {len(self.queue)} 条。",
                snapshot_seq=state["snapshot_seq"],
                restored_now=self.now,
            )
            return self.snapshot()


def _require_type(mapping: dict[str, Any], key: str, expected: type | tuple[type, ...]) -> Any:
    if key not in mapping:
        raise DrillError(
            500,
            "checkpoint_corrupt",
            f"检查点状态缺少必需字段 {key!r}",
            {"field": key},
        )
    value = mapping[key]
    # bool 是 int 的子类，需要显式排除。
    if not isinstance(value, expected) or (expected is int and isinstance(value, bool)):
        raise DrillError(
            500,
            "checkpoint_corrupt",
            f"检查点字段 {key!r} 类型不正确，期望 {expected}",
            {"field": key, "actual_type": type(value).__name__},
        )
    return value


def validate_checkpoint_state(payload: Any) -> dict[str, Any]:
    """校验检查点文档结构，返回其中的 state 字典；不合法抛 DrillError(500)。"""
    if not isinstance(payload, dict):
        raise DrillError(500, "checkpoint_corrupt", "检查点不是 JSON 对象")
    version = payload.get("schema_version")
    if version != 1:
        raise DrillError(
            500,
            "checkpoint_unsupported_version",
            f"不支持的检查点版本: {version!r}（本服务支持 schema_version=1）",
            {"schema_version": version},
        )
    state = payload.get("state")
    if not isinstance(state, dict):
        raise DrillError(500, "checkpoint_corrupt", "检查点缺少 state 对象")

    _require_type(state, "now", int)
    _require_type(state, "lan", dict)
    _require_type(state, "uplinks", dict)
    _require_type(state, "generation", int)
    _require_type(state, "preferred_prefix", str)
    if not isinstance(state.get("cutover_at"), (int, type(None))) or isinstance(
        state.get("cutover_at"), bool
    ):
        raise DrillError(500, "checkpoint_corrupt", "检查点字段 cutover_at 必须是整数或 null")
    _require_type(state, "prefixes", dict)
    if not isinstance(state.get("order"), (dict, type(None))):
        raise DrillError(500, "checkpoint_corrupt", "检查点字段 order 必须是对象或 null")
    _require_type(state, "orders", list)
    _require_type(state, "queue", list)
    _require_type(state, "advertisements", list)
    _require_type(state, "events", list)
    for key in ("ad_seq", "q_seq", "order_seq", "snapshot_seq"):
        _require_type(state, key, int)

    if state["now"] < 0 or min(state["ad_seq"], state["q_seq"], state["order_seq"]) < 0:
        raise DrillError(500, "checkpoint_corrupt", "检查点含负的时钟或自增序号")
    if state["snapshot_seq"] < 1:
        raise DrillError(500, "checkpoint_corrupt", "检查点 snapshot_seq 必须 >= 1")
    if state["lan"].get("original_prefix") not in state["prefixes"]:
        raise DrillError(
            500,
            "checkpoint_corrupt",
            "检查点中局域网原前缀在路由表里找不到对应记录",
        )
    return state


# 全局单例：uvicorn 单 worker + 线程锁即可满足本地演练。
store = DrillStore()
