"""收发室投递 API。

业务规则：
- 收发室登记部门门牌（门牌全局唯一）。
- 凭袋号 + 收件部门开投递单，单上快照当前门牌。
- 投递员报单号 + 实到门牌，门牌核对一致才签收并出具回执。
- 门牌整批互换：改后出现重号则整批退回（不写库）。
- hold 模式：有“门牌将变且未签收”的单则暂缓改址；
  force 模式：立即改址并撤销这些单，凭原袋号重开。
- 撤销的旧单不能签收；门牌没变的单照常签收。
- 每袋只签收一次；改址后重报已签单仍返回原回执（签收接口幂等）。
"""
from __future__ import annotations

import secrets
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, status
from fastapi.responses import JSONResponse

from . import database as db
from .schemas import (
    AffectedDelivery,
    DeptDoorItem,
    DeptOut,
    DeptRegister,
    DeliveryCreate,
    DeliveryOut,
    DoorChangePreview,
    DoorChangeRequest,
    DoorChangeResult,
    ReceiptOut,
    SignRequest,
    SignResponse,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="院系收发室投递 API",
    description="部门门牌登记、投递单开单/签收/回执、门牌整批互换（含重号退回与改址撤单）",
    version="1.0.0",
    lifespan=lifespan,
)


# ---------------- 工具函数 ----------------


def _gen_no(prefix: str) -> str:
    return f"{prefix}{db.now_iso()[2:8]}{secrets.token_hex(4).upper()}"


def _row_to_delivery(conn, row) -> DeliveryOut:
    sup_no = None
    if row["superseded_by"] is not None:
        cur = conn.execute(
            "SELECT tracking_no FROM deliveries WHERE id = ?", (row["superseded_by"],)
        ).fetchone()
        sup_no = cur["tracking_no"] if cur else None
    return DeliveryOut(
        tracking_no=row["tracking_no"],
        bag_no=row["bag_no"],
        dept_code=row["dept_code"],
        door_on_slip=row["door_on_slip"],
        status=row["status"],
        created_at=row["created_at"],
        signed_at=row["signed_at"],
        cancelled_at=row["cancelled_at"],
        cancel_reason=row["cancel_reason"],
        superseded_by=sup_no,
    )


def _row_to_dept(row) -> DeptOut:
    return DeptOut(code=row["code"], name=row["name"], door=row["door"], updated_at=row["updated_at"])


def _row_to_receipt(row) -> ReceiptOut:
    return ReceiptOut(
        receipt_no=row["receipt_no"],
        tracking_no=row["tracking_no"],
        bag_no=row["bag_no"],
        dept_code=row["dept_code"],
        door_on_slip=row["door_on_slip"],
        actual_door=row["actual_door"],
        signed_at=row["signed_at"],
    )


def _preview_data(conn, changes: list[DeptDoorItem]):
    """计算改址预览：未知部门、改后重号、受影响的未签收单。纯读，不写库。"""
    codes = [c.code for c in changes]
    if len(codes) != len(set(codes)):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "changes 中存在重复的部门编码")

    dept_rows = conn.execute("SELECT code, name, door FROM departments").fetchall()
    door_map = {r["code"]: r["door"] for r in dept_rows}

    unknown = [c for c in codes if c not in door_map]

    new_door_of = {c.code: c.door for c in changes}
    resulting = {code: new_door_of.get(code, door) for code, door in door_map.items()}

    seen: dict[str, str] = {}
    duplicates: list[str] = []
    for code, door in resulting.items():
        if door in seen:
            duplicates.append(door)
        else:
            seen[door] = code

    placeholders = ",".join("?" for _ in codes) if codes else ""
    affected: list[AffectedDelivery] = []
    if codes:
        rows = conn.execute(
            f"""SELECT tracking_no, bag_no, dept_code, door_on_slip, status, created_at
                FROM deliveries
                WHERE status = 'active' AND dept_code IN ({placeholders})""",
            codes,
        ).fetchall()
        for r in rows:
            if new_door_of.get(r["dept_code"], r["door_on_slip"]) != r["door_on_slip"]:
                affected.append(
                    AffectedDelivery(
                        tracking_no=r["tracking_no"],
                        bag_no=r["bag_no"],
                        dept_code=r["dept_code"],
                        door_on_slip=r["door_on_slip"],
                        status=r["status"],
                        created_at=r["created_at"],
                    )
                )
    return unknown, sorted(set(duplicates)), affected, resulting


# ---------------- 根路径 ----------------


@app.get("/", tags=["meta"])
def root():
    return {"service": "mailroom-delivery-api", "docs": "/docs", "status": "ok"}


# ---------------- 部门 / 门牌 ----------------


@app.post("/api/departments", response_model=DeptOut, status_code=status.HTTP_201_CREATED, tags=["departments"])
def register_department(payload: DeptRegister):
    """登记部门及其门牌（新部门；门牌全局唯一）。"""
    with db.transaction() as conn:
        exists = conn.execute(
            "SELECT 1 FROM departments WHERE code = ?", (payload.code,)
        ).fetchone()
        if exists:
            raise HTTPException(status.HTTP_409_CONFLICT, f"部门 {payload.code} 已登记，请走门牌整批变更接口")
        dup = conn.execute("SELECT code FROM departments WHERE door = ?", (payload.door,)).fetchone()
        if dup:
            raise HTTPException(status.HTTP_409_CONFLICT, f"门牌 {payload.door} 已被部门 {dup['code']} 使用")
        ts = db.now_iso()
        conn.execute(
            "INSERT INTO departments (code, name, door, updated_at) VALUES (?, ?, ?, ?)",
            (payload.code, payload.name, payload.door, ts),
        )
        row = conn.execute("SELECT * FROM departments WHERE code = ?", (payload.code,)).fetchone()
        return _row_to_dept(row)


@app.get("/api/departments", response_model=list[DeptOut], tags=["departments"])
def list_departments():
    conn = db.get_conn()
    try:
        rows = conn.execute("SELECT * FROM departments ORDER BY code").fetchall()
        return [_row_to_dept(r) for r in rows]
    finally:
        conn.close()


@app.post("/api/departments/door-changes/preview", response_model=DoorChangePreview, tags=["departments"])
def preview_door_change(payload: DoorChangeRequest):
    """预览整批改址：会不会重号、会影响哪些未签收单。不写库。"""
    conn = db.get_conn()
    try:
        unknown, duplicates, affected, _ = _preview_data(conn, payload.changes)
        return DoorChangePreview(
            duplicates_after=duplicates,
            unknown_departments=unknown,
            affected_active_deliveries=affected,
            can_apply=not unknown and not duplicates,
        )
    finally:
        conn.close()


@app.post("/api/departments/door-changes", response_model=DoorChangeResult, tags=["departments"])
def apply_door_change(payload: DoorChangeRequest):
    """整批改址。重号整批退回；hold 遇未签收受影响单暂缓，force 撤单后改址。"""
    with db.transaction() as conn:
        unknown, duplicates, affected, resulting = _preview_data(conn, payload.changes)

        if unknown:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                f"以下部门未登记，整批退回：{', '.join(unknown)}",
            )
        if duplicates:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"改址后出现重号门牌 {duplicates}，整批退回，未做任何修改",
            )
        if affected and payload.mode == "hold":
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content={
                    "detail": {
                        "message": "存在门牌将变且尚未签收的投递单，整批暂缓；可先处理这些单，或用 force 模式改址并撤单",
                        "mode": "hold",
                        "affected_active_deliveries": [a.model_dump() for a in affected],
                    }
                },
            )

        cancelled_nos: list[str] = []
        ts = db.now_iso()
        for a in affected:
            new_door = next(c.door for c in payload.changes if c.code == a.dept_code)
            conn.execute(
                """UPDATE deliveries
                   SET status = 'cancelled', cancelled_at = ?,
                       cancel_reason = ?
                 WHERE tracking_no = ? AND status = 'active'""",
                (
                    ts,
                    f"部门 {a.dept_code} 门牌由 {a.door_on_slip} 变更为 {new_door}，旧单撤销，请凭原袋号 {a.bag_no} 重开",
                    a.tracking_no,
                ),
            )
            cancelled_nos.append(a.tracking_no)

        for c in payload.changes:
            conn.execute(
                "UPDATE departments SET door = ?, updated_at = ? WHERE code = ?",
                (c.door, ts, c.code),
            )

        updated_rows = conn.execute(
            f"SELECT * FROM departments WHERE code IN ({','.join('?' for _ in payload.changes)}) ORDER BY code",
            [c.code for c in payload.changes],
        ).fetchall()

        note = (
            f"已改址 {len(payload.changes)} 个部门，撤销旧单 {len(cancelled_nos)} 张，可凭原袋号重开"
            if cancelled_nos
            else f"已改址 {len(payload.changes)} 个部门，无受影响未签收单"
        )
        return DoorChangeResult(
            applied=True,
            mode=payload.mode,
            updated_departments=[_row_to_dept(r) for r in updated_rows],
            cancelled_deliveries=cancelled_nos,
            note=note,
        )


# ---------------- 投递单 ----------------


@app.post("/api/deliveries", response_model=DeliveryOut, status_code=status.HTTP_201_CREATED, tags=["deliveries"])
def create_delivery(payload: DeliveryCreate):
    """凭袋号和收件部门开单，单上快照部门当前门牌。"""
    with db.transaction() as conn:
        dept = conn.execute("SELECT * FROM departments WHERE code = ?", (payload.dept_code,)).fetchone()
        if not dept:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"收件部门 {payload.dept_code} 未登记")

        active = conn.execute(
            "SELECT tracking_no FROM deliveries WHERE bag_no = ? AND status = 'active'",
            (payload.bag_no,),
        ).fetchone()
        if active:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"袋号 {payload.bag_no} 已有未签收投递单 {active['tracking_no']}，不能重复开单",
            )
        signed = conn.execute(
            "SELECT tracking_no FROM deliveries WHERE bag_no = ? AND status = 'signed'",
            (payload.bag_no,),
        ).fetchone()
        if signed:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"袋号 {payload.bag_no} 已签收（投递单 {signed['tracking_no']}），每袋只签收一次",
            )

        ts = db.now_iso()
        tracking_no = _gen_no("DN")
        cur = conn.execute(
            """INSERT INTO deliveries (tracking_no, bag_no, dept_code, door_on_slip, status, created_at)
               VALUES (?, ?, ?, ?, 'active', ?)""",
            (tracking_no, payload.bag_no, payload.dept_code, dept["door"], ts),
        )
        new_id = cur.lastrowid
        # 关联被撤销的历史单，便于追溯“凭原袋号重开”
        conn.execute(
            "UPDATE deliveries SET superseded_by = ? WHERE bag_no = ? AND status = 'cancelled'",
            (new_id, payload.bag_no),
        )
        row = conn.execute("SELECT * FROM deliveries WHERE id = ?", (new_id,)).fetchone()
        return _row_to_delivery(conn, row)


@app.get("/api/deliveries", response_model=list[DeliveryOut], tags=["deliveries"])
def list_deliveries(
    status_filter: Optional[str] = Query(None, alias="status"),
    dept_code: Optional[str] = None,
):
    sql = "SELECT * FROM deliveries WHERE 1=1"
    params: list = []
    if status_filter:
        if status_filter not in ("active", "signed", "cancelled"):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "status 只能是 active/signed/cancelled")
        sql += " AND status = ?"
        params.append(status_filter)
    if dept_code:
        sql += " AND dept_code = ?"
        params.append(dept_code)
    sql += " ORDER BY id"
    conn = db.get_conn()
    try:
        return [_row_to_delivery(conn, r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


@app.get("/api/deliveries/{tracking_no}", response_model=DeliveryOut, tags=["deliveries"])
def get_delivery(tracking_no: str):
    conn = db.get_conn()
    try:
        row = conn.execute(
            "SELECT * FROM deliveries WHERE tracking_no = ?", (tracking_no,)
        ).fetchone()
        if not row:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"投递单 {tracking_no} 不存在")
        return _row_to_delivery(conn, row)
    finally:
        conn.close()


@app.get("/api/bags/{bag_no}", tags=["deliveries"])
def get_bag_history(bag_no: str):
    """一个袋号的全部投递单（含撤销历史）及最新回执。"""
    conn = db.get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM deliveries WHERE bag_no = ? ORDER BY id", (bag_no,)
        ).fetchall()
        if not rows:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"袋号 {bag_no} 没有任何投递单")
        receipt = conn.execute(
            "SELECT r.*, d.tracking_no FROM receipts r JOIN deliveries d ON d.id = r.delivery_id "
            "WHERE r.bag_no = ? ORDER BY r.id DESC LIMIT 1",
            (bag_no,),
        ).fetchone()
        return {
            "bag_no": bag_no,
            "deliveries": [_row_to_delivery(conn, r).model_dump() for r in rows],
            "latest_receipt": _row_to_receipt(receipt).model_dump() if receipt else None,
        }
    finally:
        conn.close()


# ---------------- 签收 / 回执 ----------------


@app.post("/api/deliveries/sign", response_model=SignResponse, tags=["signing"])
def sign_delivery(payload: SignRequest):
    """投递员报单号和实到门牌签收；已签单重报返回原回执（幂等）。"""
    with db.transaction() as conn:
        d = conn.execute(
            "SELECT * FROM deliveries WHERE tracking_no = ?", (payload.tracking_no,)
        ).fetchone()
        if not d:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"投递单 {payload.tracking_no} 不存在")

        if d["status"] == "cancelled":
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"投递单 {payload.tracking_no} 已撤销，不能签收；请凭原袋号 {d['bag_no']} 重开新单",
            )

        if d["status"] == "signed":
            r = conn.execute(
                "SELECT r.*, dl.tracking_no FROM receipts r JOIN deliveries dl ON dl.id = r.delivery_id "
                "WHERE r.delivery_id = ?",
                (d["id"],),
            ).fetchone()
            return SignResponse(result="already_signed", receipt=_row_to_receipt(r))

        # active：核对实到门牌与单上门牌
        if payload.actual_door != d["door_on_slip"]:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"实到门牌 {payload.actual_door} 与投递单门牌 {d['door_on_slip']} 不一致，拒绝签收",
            )

        ts = db.now_iso()
        receipt_no = _gen_no("RC")
        cur = conn.execute(
            """INSERT INTO receipts
               (receipt_no, delivery_id, bag_no, dept_code, door_on_slip, actual_door, signed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                receipt_no,
                d["id"],
                d["bag_no"],
                d["dept_code"],
                d["door_on_slip"],
                payload.actual_door,
                ts,
            ),
        )
        conn.execute(
            "UPDATE deliveries SET status = 'signed', signed_at = ? WHERE id = ?",
            (ts, d["id"]),
        )
        r = conn.execute(
            "SELECT r.*, dl.tracking_no FROM receipts r JOIN deliveries dl ON dl.id = r.delivery_id "
            "WHERE r.id = ?",
            (cur.lastrowid,),
        ).fetchone()
        return SignResponse(result="signed", receipt=_row_to_receipt(r))


@app.get("/api/receipts/{receipt_no}", response_model=ReceiptOut, tags=["signing"])
def get_receipt(receipt_no: str):
    conn = db.get_conn()
    try:
        r = conn.execute(
            "SELECT r.*, d.tracking_no FROM receipts r JOIN deliveries d ON d.id = r.delivery_id "
            "WHERE r.receipt_no = ?",
            (receipt_no,),
        ).fetchone()
        if not r:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"回执 {receipt_no} 不存在")
        return _row_to_receipt(r)
    finally:
        conn.close()
