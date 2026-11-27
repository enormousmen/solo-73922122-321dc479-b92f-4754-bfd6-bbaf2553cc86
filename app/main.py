"""园区 IPv6 前缀换代本地演练 —— FastAPI 应用入口。

启动：
    uvicorn app.main:app --reload
然后打开 http://127.0.0.1:8000/docs 查看交互式 API 文档。

检查点（保存/恢复）
-------------------
- 检查点目录由环境变量 ``CHECKPOINT_DIR`` 指定，默认 ``./data/checkpoints``；
- 启动时若目录里存在检查点且 ``CHECKPOINT_AUTO_RESTORE`` 不为 ``0/false/no``，
  会自动恢复最近一次保存成功的演练进度；恢复失败不影响服务启动，演练
  从内存初始态照常运行（启动结果可在 ``GET /api/checkpoint`` 查看）。
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse

from .checkpoint import CheckpointManager
from .engine import DrillError, store
from .schemas import (
    CheckpointSaveRequest,
    ClockAdvanceRequest,
    FailRequest,
    QueueRequest,
    RenumberingRequest,
    SendRequest,
    SourceQuery,
)

logger = logging.getLogger("ipv6_renumber_drill")

_FALSE_TOKENS = {"0", "false", "no", "off"}


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in _FALSE_TOKENS


CHECKPOINT_DIR = os.environ.get("CHECKPOINT_DIR", "data/checkpoints")
checkpoints = CheckpointManager(CHECKPOINT_DIR)

# 记录启动时自动恢复的结果，供 GET /api/checkpoint 与 /healthz 观测。
startup_restore: dict[str, Any] = {"attempted": False, "restored": False, "error": None}


@asynccontextmanager
async def lifespan(_app: FastAPI) -> Any:
    # 启动：尝试从持久卷上的最近一份检查点自动恢复。
    startup_restore["attempted"] = _env_flag("CHECKPOINT_AUTO_RESTORE", True)
    if startup_restore["attempted"]:
        try:
            result = checkpoints.restore()
            startup_restore["restored"] = True
            startup_restore["snapshot_seq"] = result["snapshot_seq"]
            logger.info(
                "启动自动恢复检查点成功 snapshot_seq=%s",
                result.get("snapshot_seq"),
            )
        except DrillError as exc:
            # 文件不存在属于首次启动的正常情况；其余问题记日志，演练照常运行。
            startup_restore["error"] = {"code": exc.code, "message": exc.message}
            if exc.code != "checkpoint_not_found":
                logger.warning("启动自动恢复检查点失败，演练以初始态运行：%s", exc.message)
    yield


app = FastAPI(
    title="IPv6 前缀换代 / 旧地址延续出网演练",
    version="1.1.0",
    lifespan=lifespan,
    description=(
        "模拟园区接入路由器更换 IPv6 /64 前缀：\n\n"
        "- 预置局域网、原前缀、原上联与一条基线 RA；\n"
        "- 提交新 /64、新上联与通告有效时长；\n"
        "- 新路由安装可 pause / resume / fail / retry / complete；\n"
        "- 推进虚拟时钟、排队/发送 RA；\n"
        "- 按源地址查询出站上联；\n"
        "- 旧前缀沿原上联保留到已发 RA 承诺的最晚 valid_until，到期撤路；\n"
        "- 检查点保存/恢复：重启服务后从保存的同一进度继续（含时钟、工单、"
        "路由、已发 RA 与待发队列）。"
    ),
)


@app.exception_handler(DrillError)
async def drill_error_handler(_request: Any, exc: DrillError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": {
                "code": exc.code,
                "message": exc.message,
                "details": exc.details,
            }
        },
    )


# ---------------------------------------------------------------------- #
# 基础 / 总览
# ---------------------------------------------------------------------- #
@app.get("/", tags=["meta"])
def root() -> dict[str, Any]:
    return {
        "service": "ipv6-renumber-drill",
        "docs": "/docs",
        "health": "/healthz",
        "endpoints": {
            "full_state": "GET /api/state",
            "reset": "POST /api/demo/reset",
            "clock": "GET|POST /api/clock/advance",
            "submit_renumbering": "POST /api/renumbering",
            "install_controls": ("POST /api/renumbering/{id}/pause|resume|fail|complete|retry"),
            "queue_ra": "POST /api/ra/queue",
            "list_queue": "GET /api/ra/queue",
            "send_ra_now": "POST /api/ra/send",
            "flush_queue": "POST /api/ra/flush",
            "list_advertisements": "GET /api/advertisements",
            "query_by_source": "GET /api/routes/query?source=...",
            "query_by_source_post": "POST /api/routes/query",
            "routes": "GET /api/routes",
            "events": "GET /api/events",
            "checkpoint_save": "POST /api/checkpoint",
            "checkpoint_restore": "POST /api/checkpoint/restore",
            "checkpoint_status": "GET /api/checkpoint",
            "checkpoint_delete": "DELETE /api/checkpoint",
        },
    }


@app.get("/healthz", tags=["meta"])
def healthz() -> dict[str, Any]:
    return {
        "status": "ok",
        "virtual_now_seconds": store.now,
        "startup_restore": startup_restore,
        "checkpoint": checkpoints.latest(),
    }


@app.post("/api/demo/reset", tags=["drill"])
def reset_drill() -> dict[str, Any]:
    """恢复到预置局域网 + 原前缀 + 基线 RA 的初始状态。"""
    snapshot = store.reset()
    return {"reset": True, "state": snapshot}


@app.get("/api/state", tags=["drill"])
def full_state() -> dict[str, Any]:
    return store.snapshot()


# ---------------------------------------------------------------------- #
# 时钟
# ---------------------------------------------------------------------- #
@app.get("/api/clock", tags=["clock"])
def get_clock() -> dict[str, Any]:
    return store.clock_view()


@app.post("/api/clock/advance", tags=["clock"])
def advance_clock(req: ClockAdvanceRequest) -> dict[str, Any]:
    if req.seconds is None and req.to is None:
        raise DrillError(422, "missing_time", "必须提供 seconds 或 to")
    if req.seconds is not None and req.to is not None:
        raise DrillError(422, "ambiguous_time", "seconds 与 to 只能二选一")
    return store.advance_clock(seconds=req.seconds, to=req.to)


# ---------------------------------------------------------------------- #
# 局域网 / 路由 / 源地址查询
# ---------------------------------------------------------------------- #
@app.get("/api/lan", tags=["routes"])
def get_lan() -> dict[str, Any]:
    return store.lan


@app.get("/api/routes", tags=["routes"])
def list_routes() -> dict[str, Any]:
    store.process_due()
    return {
        "clock": store.clock_view(),
        "preferred_prefix": store.preferred_prefix,
        "routes": store.route_views(),
    }


@app.get("/api/routes/query", tags=["routes"])
def query_route_by_source(
    source: str = Query(..., description="IPv6 源地址", examples=["2001:db8:10:1::23"]),
) -> dict[str, Any]:
    return store.query_source(source)


@app.post("/api/routes/query", tags=["routes"])
def query_route_by_source_post(req: SourceQuery) -> dict[str, Any]:
    return store.query_source(req.source)


# ---------------------------------------------------------------------- #
# 换代工单 + 安装控制
# ---------------------------------------------------------------------- #
@app.post("/api/renumbering", status_code=201, tags=["renumbering"])
def submit_renumbering(req: RenumberingRequest) -> dict[str, Any]:
    order = store.submit_renumbering(
        new_prefix=req.new_prefix,
        new_uplink=req.new_uplink,
        valid_lifetime_seconds=req.valid_lifetime_seconds,
        preferred_lifetime_seconds=req.preferred_lifetime_seconds,
        install_delay_seconds=req.install_delay_seconds,
        note=req.note,
    )
    return {"order": order}


@app.get("/api/renumbering/current", tags=["renumbering"])
def current_renumbering() -> dict[str, Any]:
    if store.order is None:
        return {"order": None, "hint": "尚未提交换代工单，可 POST /api/renumbering"}
    return {"order": store.order}


@app.post("/api/renumbering/{order_id}/pause", tags=["renumbering"])
def pause(order_id: str) -> dict[str, Any]:
    return {"order": store.pause_install(order_id)}


@app.post("/api/renumbering/{order_id}/resume", tags=["renumbering"])
def resume(order_id: str) -> dict[str, Any]:
    return {"order": store.resume_install(order_id)}


@app.post("/api/renumbering/{order_id}/fail", tags=["renumbering"])
def fail(order_id: str, req: FailRequest | None = None) -> dict[str, Any]:
    reason = req.reason if req is not None else FailRequest().reason
    return {"order": store.fail_install(order_id, reason)}


@app.post("/api/renumbering/{order_id}/complete", tags=["renumbering"])
def complete(order_id: str) -> dict[str, Any]:
    order = store.complete_install(order_id)
    return {
        "order": order,
        "preferred_prefix": store.preferred_prefix,
        "original_prefix_deadline": store.promised_deadline(store.lan["original_prefix"]),
    }


@app.post("/api/renumbering/{order_id}/retry", tags=["renumbering"])
def retry(order_id: str) -> dict[str, Any]:
    return {"order": store.retry_install(order_id)}


# ---------------------------------------------------------------------- #
# RA 队列 / 发送 / 查询
# ---------------------------------------------------------------------- #
@app.post("/api/ra/queue", status_code=201, tags=["advertisements"])
def queue_ra(req: QueueRequest) -> dict[str, Any]:
    items = store.enqueue_advertisements(note=req.note, count=req.count)
    return {"queued": items, "queue_length": len(store.queue)}


@app.get("/api/ra/queue", tags=["advertisements"])
def get_queue() -> dict[str, Any]:
    return {
        "clock": store.clock_view(),
        "queue_length": len(store.queue),
        "queued": store.queue,
    }


@app.post("/api/ra/send", status_code=201, tags=["advertisements"])
def send_ra(req: SendRequest | None = None) -> dict[str, Any]:
    note = req.note if req is not None else None
    return {"advertisement": store.send_now(note=note)}


@app.post("/api/ra/flush", status_code=201, tags=["advertisements"])
def flush_ra() -> dict[str, Any]:
    return store.flush_queue()


@app.get("/api/advertisements", tags=["advertisements"])
def list_advertisements(
    since_sequence: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    items = [ra for ra in store.advertisements if ra["sequence"] > since_sequence]
    return {
        "count": len(items),
        "total_sent": len(store.advertisements),
        "advertisements": items,
    }


@app.get("/api/events", tags=["drill"])
def list_events(after_seq: int = Query(default=0, ge=0)) -> dict[str, Any]:
    items = [e for e in store.events if e["seq"] > after_seq]
    return {"count": len(items), "events": items}


# ---------------------------------------------------------------------- #
# 检查点：保存 / 恢复 / 状态 / 删除
# ---------------------------------------------------------------------- #
@app.post("/api/checkpoint", tags=["checkpoint"])
def save_checkpoint(req: CheckpointSaveRequest | None = None) -> dict[str, Any]:
    """保存当前演练进度（虚拟时钟、工单、路由、已发 RA、待发队列）。

    快照在状态锁内取得，磁盘写入在锁外完成，保存期间时钟推进和 RA
    发送不受阻塞；只保留最近一份保存成功的检查点。
    """
    note = req.note if req is not None else None
    result = checkpoints.save(note=note)
    result["startup_restore"] = startup_restore
    return result


@app.post("/api/checkpoint/restore", tags=["checkpoint"])
def restore_checkpoint() -> dict[str, Any]:
    """从最近一次保存成功的检查点恢复，当前内存演练整体回到保存点。

    检查点缺失/损坏/校验失败时返回 4xx/5xx 错误且当前演练照常运行。
    """
    return checkpoints.restore()


@app.get("/api/checkpoint", tags=["checkpoint"])
def checkpoint_status() -> dict[str, Any]:
    """查看最近保存成功的检查点元数据与启动自动恢复情况。"""
    return {
        "checkpoint_dir": checkpoints.directory,
        "latest": checkpoints.latest(),
        "startup_restore": startup_restore,
    }


@app.delete("/api/checkpoint", tags=["checkpoint"])
def delete_checkpoint() -> dict[str, Any]:
    """删除磁盘上的检查点文件（不影响当前内存中的演练）。"""
    return checkpoints.delete()


# 便于 `python -m app.main` 直接起服务
if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=False)
