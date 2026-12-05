"""Pydantic 请求/响应模型。"""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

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


# ---------- 投递单 ----------


class DeliveryCreate(BaseModel):
    bag_no: str = Field(..., min_length=1, max_length=64, description="文件袋袋号")
    dept_code: str = Field(..., min_length=1, max_length=64, description="收件部门编码")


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


class SignResponse(BaseModel):
    result: Literal["signed", "already_signed"]
    receipt: ReceiptOut


class ErrorOut(BaseModel):
    detail: str
