"""请求体 Pydantic 模型（同时用于 OpenAPI /docs 文档）。"""

from __future__ import annotations

from pydantic import BaseModel, Field

from .engine import UINT32_MAX


class RenumberingRequest(BaseModel):
    new_prefix: str = Field(
        ...,
        description="新的 IPv6 前缀，必须是 /64（带主机位会被规范化并警告）",
        examples=["2001:db8:20:2::/64"],
    )
    new_uplink: str = Field(
        ...,
        min_length=1,
        description="新前缀对应的出站上联标识",
        examples=["uplink-beta"],
    )
    valid_lifetime_seconds: int = Field(
        ...,
        ge=1,
        le=UINT32_MAX,
        description="新前缀在 RA PIO 中的 Valid Lifetime（秒）",
        examples=[7200],
    )
    preferred_lifetime_seconds: int | None = Field(
        default=None,
        ge=0,
        le=UINT32_MAX,
        description="Preferred Lifetime；缺省取 min(14400, valid)",
        examples=[3600],
    )
    install_delay_seconds: int | None = Field(
        default=None,
        ge=1,
        description=(
            "可选：若设置，安装状态为 installing 且未暂停时，"
            "虚拟时钟推进将累计安装耗时，达到该秒数后自动就绪换代；"
            "不设置则用 /complete 显式完成。"
        ),
        examples=[30],
    )
    note: str | None = Field(default=None, description="工单备注")


class FailRequest(BaseModel):
    reason: str = Field(
        default="模拟：新路由安装失败",
        description="失败原因，会写入工单 error 与事件流",
    )


class ClockAdvanceRequest(BaseModel):
    seconds: int | None = Field(
        default=None, gt=0, description="向虚拟时钟增加的秒数（与 to 二选一）"
    )
    to: int | None = Field(
        default=None,
        ge=0,
        description="把虚拟时钟直接设置到该时刻（必须 >= 当前时刻，与 seconds 二选一）",
    )


class QueueRequest(BaseModel):
    note: str | None = Field(default="排队的 RA", description="备注")
    count: int = Field(default=1, ge=1, le=20, description="一次排队多少条（1..20）")


class SendRequest(BaseModel):
    note: str | None = Field(default=None, description="备注")


class SourceQuery(BaseModel):
    source: str = Field(
        ..., description="要查询出站上联的 IPv6 源地址", examples=["2001:db8:10:1::23"]
    )


class CheckpointSaveRequest(BaseModel):
    note: str | None = Field(
        default=None,
        max_length=500,
        description="本次检查点的备注（会随检查点元数据一并落盘）",
        examples=["值班员暂停新路由安装后的进度存档"],
    )
