"""Pydantic 请求/响应模型。"""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

# ---------- 寄件点 ----------


class SenderCreate(BaseModel):
    code: str = Field(..., min_length=1, max_length=64, description="寄件点编码，唯一")
    name: str = Field(..., min_length=1, max_length=128, description="寄件点名称")

    @field_validator("code", "name")
    @classmethod
    def _strip_required(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("不能为空")
        return v


class SenderOut(BaseModel):
    code: str
    name: str
    created_at: str


# ---------- 部门 / 门牌 ----------


class DeptRegister(BaseModel):
    code: str = Field(..., min_length=1, max_length=64, description="部门编码，唯一")
    name: str = Field(..., min_length=1, max_length=128, description="部门名称")
    door: str = Field(..., min_length=1, max_length=64, description="当前门牌")


class DeptOut(BaseModel):
    code: str
    name: str
    door: str
    updated_at: str


class DeptDoorItem(BaseModel):
    code: str = Field(..., min_length=1)
    door: str = Field(..., min_length=1, max_length=64)


class DoorChangeRequest(BaseModel):
    changes: list[DeptDoorItem] = Field(..., min_length=1)
    mode: Literal["hold", "force"] = Field(
        "hold",
        description="hold=有受影响未签收单则整批暂缓；force=立即改址并撤销这些单",
    )


class AffectedDelivery(BaseModel):
    tracking_no: str
    bag_no: str
    dept_code: str
    door_on_slip: str
    status: str
    created_at: str
    # 袋身份（v2 新增，旧数据可能为空）
    sender_code: Optional[str] = None
    printed_no: Optional[str] = None
    room_sticker_no: Optional[str] = None


class DoorChangePreview(BaseModel):
    duplicates_after: list[str]
    unknown_departments: list[str]
    affected_active_deliveries: list[AffectedDelivery]
    can_apply: bool


class DoorChangeResult(BaseModel):
    applied: bool
    mode: Literal["hold", "force"]
    updated_departments: list[DeptOut]
    cancelled_deliveries: list[str]
    note: str


# ---------- 文件袋身份（寄件点 + 印号 / 收发室贴号 / 原袋号） ----------


class BagOut(BaseModel):
    id: int
    bag_no: str
    sender_code: Optional[str] = None
    printed_no: Optional[str] = None
    room_sticker_no: Optional[str] = None
    origin: Literal["new", "backfill", "legacy", "direct"]
    note: Optional[str] = None
    created_at: str
    backfilled_at: Optional[str] = None


class BagCreate(BaseModel):
    """柜员录入寄件点和印号，办新袋首单。dept_code 给定时同时开首张投递单。"""

    sender_code: str = Field(..., min_length=1, max_length=64, description="寄件点编码")
    printed_no: str = Field(..., min_length=1, max_length=64, description="标签印号，如 018")
    dept_code: Optional[str] = Field(None, min_length=1, max_length=64, description="收件部门；给定时办首单")
    sender_name: Optional[str] = Field(None, max_length=128, description="寄件点名称；新寄件点自动登记")
    note: Optional[str] = Field(None, max_length=256)

    @field_validator("sender_code", "printed_no")
    @classmethod
    def _strip_required(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("不能为空")
        return v

    @field_validator("dept_code", "sender_name", "note")
    @classmethod
    def _strip_optional(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        return v or None


class BagCreateResponse(BaseModel):
    message: str
    bag: BagOut
    delivery: Optional["DeliveryOut"] = None


class BagBackfill(BaseModel):
    """原 SQLite 卷旧袋补记寄件点与印号，凭原袋号定位。"""

    bag_no: str = Field(..., min_length=1, max_length=64, description="旧袋原袋号")
    sender_code: str = Field(..., min_length=1, max_length=64)
    printed_no: str = Field(..., min_length=1, max_length=64)
    sender_name: Optional[str] = Field(None, max_length=128)

    @field_validator("bag_no", "sender_code", "printed_no", "sender_name")
    @classmethod
    def _strip(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        if not v:
            raise ValueError("不能为空")
        return v


class StickerAttach(BaseModel):
    room_sticker_no: str = Field(..., min_length=1, max_length=64, description="收发室加贴号")

    @field_validator("room_sticker_no")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("不能为空")
        return v


class BagHistory(BaseModel):
    bag_no: str
    sender_code: Optional[str] = None
    printed_no: Optional[str] = None
    room_sticker_no: Optional[str] = None
    origin: Optional[str] = None
    created_at: Optional[str] = None
    backfilled_at: Optional[str] = None
    deliveries: list["DeliveryOut"]
    latest_receipt: Optional["ReceiptOut"] = None


# ---------- 投递单 ----------


class DeliveryCreate(BaseModel):
    """开单/重开。三种袋标识任选其一：

    - bag_no：原袋号（旧卷袋号或系统内部袋号，完全兼容旧调用）；
    - sender_code + printed_no：保留原标签，每次报寄件点和印号；
    - room_sticker_no：已加贴收发室号，凭新贴号办理。
    """

    dept_code: str = Field(..., min_length=1, max_length=64, description="收件部门编码")
    bag_no: Optional[str] = Field(None, min_length=1, max_length=64)
    sender_code: Optional[str] = Field(None, min_length=1, max_length=64)
    printed_no: Optional[str] = Field(None, min_length=1, max_length=64)
    room_sticker_no: Optional[str] = Field(None, min_length=1, max_length=64)

    @field_validator("dept_code")
    @classmethod
    def _strip_dept(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("收件部门不能为空")
        return v

    @field_validator("bag_no", "sender_code", "printed_no", "room_sticker_no")
    @classmethod
    def _strip_identity(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        return v or None

    @model_validator(mode="after")
    def _require_bag_identity(self) -> "DeliveryCreate":
        has_label = bool(self.sender_code and self.printed_no)
        if (self.sender_code or self.printed_no) and not has_label:
            raise ValueError("sender_code 与 printed_no 必须同时提供")
        if not (self.bag_no or self.room_sticker_no or has_label):
            raise ValueError("必须提供 bag_no、room_sticker_no 或 (sender_code+printed_no) 之一")
        return self


class DeliveryOut(BaseModel):
    tracking_no: str
    bag_no: str
    dept_code: str
    door_on_slip: str
    status: Literal["active", "signed", "cancelled"]
    created_at: str
    signed_at: Optional[str] = None
    cancelled_at: Optional[str] = None
    cancel_reason: Optional[str] = None
    superseded_by: Optional[str] = None
    # 袋身份（v2 新增，按 bag_no 关联 bags 表填充）
    sender_code: Optional[str] = None
    printed_no: Optional[str] = None
    room_sticker_no: Optional[str] = None


# ---------- 签收 / 回执 ----------


class SignRequest(BaseModel):
    tracking_no: str = Field(..., min_length=1)
    actual_door: str = Field(..., min_length=1, max_length=64, description="投递员实到门牌")


class ReceiptOut(BaseModel):
    receipt_no: str
    tracking_no: str
    bag_no: str
    dept_code: str
    door_on_slip: str
    actual_door: str
    signed_at: str
    # 袋身份（v2 新增，可选）
    sender_code: Optional[str] = None
    printed_no: Optional[str] = None
    room_sticker_no: Optional[str] = None


class SignResponse(BaseModel):
    result: Literal["signed", "already_signed"]
    receipt: ReceiptOut


class ErrorOut(BaseModel):
    detail: str


BagCreateResponse.model_rebuild()
BagHistory.model_rebuild()
