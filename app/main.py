"""收发室投递 API（v2：寄件点 + 印号袋身份）。

业务规则：
- 袋的自然标识是（寄件点 sender_code，标签印号 printed_no，如 "018"）；
  两个寄件点都印 018 是两个不同袋，可分开投递。
- 柜员录入寄件点和印号并办首单：POST /api/bags（袋 + 首张投递单同一事务）。
- 此后二选一（本服务两种都支持）：
  * 加贴收发室号 room_sticker_no，凭新贴号重开/查袋（POST /api/bags/{bag_no}/stickers，
    POST /api/deliveries 带 room_sticker_no，GET /api/bags/by-sticker）；
  * 保留原标签，每次报寄件点+印号（POST /api/deliveries 带 sender_code/printed_no，
    GET /api/bags/by-label）。原袋号 bag_no 始终可用。
- 同一寄件点的同一印号只认一袋（部分唯一索引 + BEGIN IMMEDIATE 保证争用安全）；
  各袋独立换单；每袋最多签收一次。
- 原 SQLite 卷旧袋启动时自动补登为 bags 骨架，可凭原袋号办理；
  POST /api/bags/backfill 补记寄件点+印号后，按新标识可找到原投递单、换单链与回执。
- 补记与新袋开单争用同一标识时，先提交的一方取得该号，另一方 409 且回滚、原记录保留。
- 保留 v1 全部能力：部门门牌登记、门牌整批互换（重号整批退回、hold/force、改址撤单重开）、
  核门牌签收与幂等回执。
"""
from __future__ import annotations

import secrets
import sqlite3
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, status
from fastapi.responses import JSONResponse

from . import database as db
from .errors import ApiConflict, register_exception_handlers
from .schemas import (
    AffectedDelivery,
    BagCreate,
    BagCreateResponse,
    BagBackfill,
    BagHistory,
    BagOut,
    DeptDoorItem,
    DeptOut,
    DeptRegister,
    DeliveryCreate,
    DeliveryOut,
    DoorChangePreview,
    DoorChangeRequest,
    DoorChangeResult,
    ReceiptOut,
    SenderCreate,
    SenderOut,
    SignRequest,
    SignResponse,
    StickerAttach,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="院系收发室投递 API（寄件点+印号版）",
    description=(
        "两个寄件点同印 018 也能分开投递：录入寄件点与印号办首单；"
        "可加贴收发室号凭新号重开/查袋，或保留原标签每次报寄件点+印号；"
        "旧 SQLite 卷袋可补记寄件点，补记与新袋争用同号先办成者得。"
        "同时保留部门门牌登记、整批互换改址、签收回执全流程。"
    ),
    version="2.0.0",
    lifespan=lifespan,
)
register_exception_handlers(app)


# ---------------- 工具函数 ----------------


def _gen_no(prefix: str) -> str:
    return f"{prefix}{db.now_iso()[2:8]}{secrets.token_hex(4).upper()}"


def _gen_bag_no() -> str:
    return f"BAG-{secrets.token_hex(4).upper()}"


def _bag_to_out(row: sqlite3.Row) -> BagOut:
    return BagOut(
        id=row["id"],
        bag_no=row["bag_no"],
        sender_code=row["sender_code"],
        printed_no=row["printed_no"],
        room_sticker_no=row["room_sticker_no"],
        origin=row["origin"],
        note=row["note"],
        created_at=row["created_at"],
        backfilled_at=row["backfilled_at"],
    )


def _bag_identity(conn, bag_no: str) -> tuple[Optional[str], Optional[str], Optional[str]]:
    r = conn.execute(
        "SELECT sender_code, printed_no, room_sticker_no FROM bags WHERE bag_no = ?",
        (bag_no,),
    ).fetchone()
    if r is None:
        return None, None, None
    return r["sender_code"], r["printed_no"], r["room_sticker_no"]


def _row_to_delivery(conn, row) -> DeliveryOut:
    sup_no = None
    if row["superseded_by"] is not None:
        cur = conn.execute(
            "SELECT tracking_no FROM deliveries WHERE id = ?", (row["superseded_by"],)
        ).fetchone()
        sup_no = cur["tracking_no"] if cur else None
    sender_code, printed_no, sticker = _bag_identity(conn, row["bag_no"])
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
        sender_code=sender_code,
        printed_no=printed_no,
        room_sticker_no=sticker,
    )


def _row_to_dept(row) -> DeptOut:
    return DeptOut(code=row["code"], name=row["name"], door=row["door"], updated_at=row["updated_at"])


def _row_to_sender(row) -> SenderOut:
    return SenderOut(code=row["code"], name=row["name"], created_at=row["created_at"])


def _row_to_receipt(conn, row) -> ReceiptOut:
    sender_code, printed_no, sticker = _bag_identity(conn, row["bag_no"])
    return ReceiptOut(
        receipt_no=row["receipt_no"],
        tracking_no=row["tracking_no"],
        bag_no=row["bag_no"],
        dept_code=row["dept_code"],
        door_on_slip=row["door_on_slip"],
        actual_door=row["actual_door"],
        signed_at=row["signed_at"],
        sender_code=sender_code,
        printed_no=printed_no,
        room_sticker_no=sticker,
    )


def _get_bag_by_label(conn, sender_code: str, printed_no: str):
    return conn.execute(
        "SELECT * FROM bags WHERE sender_code = ? AND printed_no = ?",
        (sender_code, printed_no),
    ).fetchone()


def _ensure_sender(conn, code: str, name: str, ts: str) -> None:
    exists = conn.execute("SELECT 1 FROM senders WHERE code = ?", (code,)).fetchone()
    if not exists:
        conn.execute(
            "INSERT INTO senders (code, name, created_at) VALUES (?, ?, ?)",
            (code, name or code, ts),
        )


def _bag_history(conn, bag: sqlite3.Row) -> BagHistory:
    """一个袋的全部投递单（含撤销链）与最新回执，附带三种身份标识。"""
    rows = conn.execute(
        "SELECT * FROM deliveries WHERE bag_no = ? ORDER BY id", (bag["bag_no"],)
    ).fetchall()
    receipt = conn.execute(
        "SELECT r.*, d.tracking_no FROM receipts r JOIN deliveries d ON d.id = r.delivery_id "
        "WHERE r.bag_no = ? ORDER BY r.id DESC LIMIT 1",
        (bag["bag_no"],),
    ).fetchone()
    return BagHistory(
        bag_no=bag["bag_no"],
        sender_code=bag["sender_code"],
        printed_no=bag["printed_no"],
        room_sticker_no=bag["room_sticker_no"],
        origin=bag["origin"],
        created_at=bag["created_at"],
        backfilled_at=bag["backfilled_at"],
        deliveries=[_row_to_delivery(conn, r) for r in rows],
        latest_receipt=_row_to_receipt(conn, receipt) if receipt else None,
    )


def _label_conflict_message(sender_code: str, printed_no: str, owner: sqlite3.Row) -> str:
    return (
        f"寄件点 {sender_code} 的印号 {printed_no} 已对应袋 {owner['bag_no']}"
        f"（来源 {owner['origin']}）；同一寄件点的同一印号只认一袋，"
        "争用该号时先办成的一方取得，本次请求冲突，已有记录保留不变"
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
            f"""SELECT d.tracking_no, d.bag_no, d.dept_code, d.door_on_slip, d.status, d.created_at,
                       b.sender_code AS b_sender, b.printed_no AS b_printed,
                       b.room_sticker_no AS b_sticker
                  FROM deliveries d
                  LEFT JOIN bags b ON b.bag_no = d.bag_no
                 WHERE d.status = 'active' AND d.dept_code IN ({placeholders})""",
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
                        sender_code=r["b_sender"],
                        printed_no=r["b_printed"],
                        room_sticker_no=r["b_sticker"],
                    )
                )
    return unknown, sorted(set(duplicates)), affected, resulting


# ---------------- 根路径 ----------------


@app.get("/", tags=["meta"])
def root():
    return {
        "service": "mailroom-delivery-api",
        "version": app.version,
        "docs": "/docs",
        "features": ["sender+printed_no bag identity", "room sticker alias", "legacy backfill", "door changes"],
        "status": "ok",
    }


# ---------------- 寄件点 ----------------


@app.post("/api/senders", response_model=SenderOut, status_code=status.HTTP_201_CREATED, tags=["senders"])
def register_sender(payload: SenderCreate):
    """登记寄件点（code 唯一）。新袋录入时也会自动登记未知寄件点。"""
    with db.transaction() as conn:
        exists = conn.execute("SELECT 1 FROM senders WHERE code = ?", (payload.code,)).fetchone()
        if exists:
            raise ApiConflict(
                f"寄件点 {payload.code} 已登记（{payload.name}）",
                reason="sender_exists",
                sender_code=payload.code,
            )
        ts = db.now_iso()
        conn.execute(
            "INSERT INTO senders (code, name, created_at) VALUES (?, ?, ?)",
            (payload.code, payload.name, ts),
        )
        row = conn.execute("SELECT * FROM senders WHERE code = ?", (payload.code,)).fetchone()
        return _row_to_sender(row)


@app.get("/api/senders", response_model=list[SenderOut], tags=["senders"])
def list_senders():
    conn = db.get_conn()
    try:
        rows = conn.execute("SELECT * FROM senders ORDER BY code").fetchall()
        return [_row_to_sender(r) for r in rows]
    finally:
        conn.close()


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
            if a.sender_code and a.printed_no:
                reopen_hint = f"请凭寄件点 {a.sender_code} 印号 {a.printed_no} 或原袋号 {a.bag_no} 重开"
            elif a.room_sticker_no:
                reopen_hint = f"请凭收发室号 {a.room_sticker_no} 或原袋号 {a.bag_no} 重开"
            else:
                reopen_hint = f"请凭原袋号 {a.bag_no} 重开"
            conn.execute(
                """UPDATE deliveries
                   SET status = 'cancelled', cancelled_at = ?,
                       cancel_reason = ?
                 WHERE tracking_no = ? AND status = 'active'""",
                (
                    ts,
                    f"部门 {a.dept_code} 门牌由 {a.door_on_slip} 变更为 {new_door}，旧单撤销，{reopen_hint}",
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
            f"已改址 {len(payload.changes)} 个部门，撤销旧单 {len(cancelled_nos)} 张，可按袋标识重开"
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


# ---------------- 文件袋身份：新袋首单 / 补记 / 贴号 / 查袋 ----------------


@app.post("/api/bags", response_model=BagCreateResponse, status_code=status.HTTP_201_CREATED, tags=["bags"])
def create_bag(payload: BagCreate):
    """柜员录入寄件点和印号：登记新袋；给了 dept_code 则同事务办首单。

    同一（寄件点, 印号）已存在袋时返回 409（争用失败方，不写任何数据）。
    """
    with db.transaction() as conn:
        ts = db.now_iso()

        owner = _get_bag_by_label(conn, payload.sender_code, payload.printed_no)
        if owner is not None:
            raise ApiConflict(
                _label_conflict_message(payload.sender_code, payload.printed_no, owner),
                reason="label_taken",
                sender_code=payload.sender_code,
                printed_no=payload.printed_no,
                existing_bag_no=owner["bag_no"],
                existing_origin=owner["origin"],
            )

        dept = None
        if payload.dept_code:
            dept = conn.execute(
                "SELECT * FROM departments WHERE code = ?", (payload.dept_code,)
            ).fetchone()
            if not dept:
                raise HTTPException(
                    status.HTTP_404_NOT_FOUND,
                    f"收件部门 {payload.dept_code} 未登记，请先 POST /api/departments",
                )

        _ensure_sender(conn, payload.sender_code, payload.sender_name or payload.sender_code, ts)

        bag_no = _gen_bag_no()
        bag_id = None
        for _attempt in range(3):
            try:
                cur = conn.execute(
                    """INSERT INTO bags (bag_no, sender_code, printed_no, origin, note, created_at)
                       VALUES (?, ?, ?, 'new', ?, ?)""",
                    (bag_no, payload.sender_code, payload.printed_no, payload.note, ts),
                )
                bag_id = cur.lastrowid
                break
            except sqlite3.IntegrityError as exc:  # 并发争用或袋号随机碰撞
                msg = str(exc)
                if "bags.bag_no" in msg:
                    bag_no = _gen_bag_no()
                    continue
                # 自然键唯一索引被并发事务抢先取得
                winner = _get_bag_by_label(conn, payload.sender_code, payload.printed_no)
                raise ApiConflict(
                    _label_conflict_message(
                        payload.sender_code,
                        payload.printed_no,
                        winner or {"bag_no": bag_no, "origin": "new"},
                    ),
                    reason="label_taken_race",
                    sender_code=payload.sender_code,
                    printed_no=payload.printed_no,
                    existing_bag_no=winner["bag_no"] if winner else None,
                ) from exc

        delivery_out: Optional[DeliveryOut] = None
        if dept is not None:
            tracking_no = _gen_no("DN")
            dcur = conn.execute(
                """INSERT INTO deliveries (tracking_no, bag_no, dept_code, door_on_slip, status, created_at)
                   VALUES (?, ?, ?, ?, 'active', ?)""",
                (tracking_no, bag_no, dept["code"], dept["door"], ts),
            )
            drow = conn.execute("SELECT * FROM deliveries WHERE id = ?", (dcur.lastrowid,)).fetchone()
            delivery_out = _row_to_delivery(conn, drow)

        brow = conn.execute("SELECT * FROM bags WHERE id = ?", (bag_id,)).fetchone()
        bag_out = _bag_to_out(brow)
        message = (
            f"已录入寄件点 {payload.sender_code} 印号 {payload.printed_no}，"
            f"新袋 {bag_no} 与首单 {delivery_out.tracking_no if delivery_out else ''} 已办好"
            if delivery_out
            else f"已录入寄件点 {payload.sender_code} 印号 {payload.printed_no}，新袋 {bag_no} 已登记；"
                 "尚未开首单，请 POST /api/deliveries 办理"
        )
        return BagCreateResponse(message=message, bag=bag_out, delivery=delivery_out)


@app.post("/api/bags/backfill", response_model=BagOut, tags=["bags"])
def backfill_bag(payload: BagBackfill):
    """原 SQLite 卷旧袋补记寄件点和印号。

    凭原袋号定位旧袋（其投递单/换单链/回执原样保留）；补记后即可按
    （寄件点, 印号）查到同一袋。与新袋开单争用同一标识时，先提交者得，
    失败方 409 回滚、原记录保留。
    """
    with db.transaction() as conn:
        ts = db.now_iso()
        bag = conn.execute("SELECT * FROM bags WHERE bag_no = ?", (payload.bag_no,)).fetchone()
        if bag is None:
            legacy_delivery = conn.execute(
                "SELECT 1 FROM deliveries WHERE bag_no = ? LIMIT 1", (payload.bag_no,)
            ).fetchone()
            if not legacy_delivery:
                raise HTTPException(
                    status.HTTP_404_NOT_FOUND,
                    f"原袋号 {payload.bag_no} 不存在：卷中没有该袋的任何记录，无法补记",
                )
            cur = conn.execute(
                "INSERT INTO bags (bag_no, origin, created_at) VALUES (?, 'legacy', ?)",
                (payload.bag_no, ts),
            )
            bag = conn.execute("SELECT * FROM bags WHERE id = ?", (cur.lastrowid,)).fetchone()

        # 同一补记重复提交：幂等返回
        if bag["sender_code"] == payload.sender_code and bag["printed_no"] == payload.printed_no:
            return _bag_to_out(bag)

        if bag["sender_code"] is not None or bag["printed_no"] is not None:
            raise ApiConflict(
                f"原袋号 {payload.bag_no} 已补记为寄件点 {bag['sender_code']} 印号 {bag['printed_no']}，"
                "一个原袋只能补记一次标识；如需更正请联系管理员",
                reason="bag_already_backfilled",
                bag_no=payload.bag_no,
                existing_sender_code=bag["sender_code"],
                existing_printed_no=bag["printed_no"],
            )

        owner = _get_bag_by_label(conn, payload.sender_code, payload.printed_no)
        if owner is not None and owner["id"] != bag["id"]:
            raise ApiConflict(
                f"补记冲突：{_label_conflict_message(payload.sender_code, payload.printed_no, owner)}"
                f" 原袋 {payload.bag_no} 的补记未生效，原有投递单/换单记录/回执全部保留",
                reason="label_taken",
                sender_code=payload.sender_code,
                printed_no=payload.printed_no,
                bag_no=payload.bag_no,
                existing_bag_no=owner["bag_no"],
                existing_origin=owner["origin"],
            )

        _ensure_sender(conn, payload.sender_code, payload.sender_name or payload.sender_code, ts)
        try:
            conn.execute(
                """UPDATE bags
                      SET sender_code = ?, printed_no = ?, origin = 'backfill', backfilled_at = ?
                    WHERE id = ?""",
                (payload.sender_code, payload.printed_no, ts, bag["id"]),
            )
        except sqlite3.IntegrityError as exc:
            winner = _get_bag_by_label(conn, payload.sender_code, payload.printed_no)
            raise ApiConflict(
                f"补记冲突（并发争用）：{_label_conflict_message(payload.sender_code, payload.printed_no, winner or bag)}"
                f" 原袋 {payload.bag_no} 记录保留",
                reason="label_taken_race",
                sender_code=payload.sender_code,
                printed_no=payload.printed_no,
                bag_no=payload.bag_no,
                existing_bag_no=winner["bag_no"] if winner else None,
            ) from exc

        row = conn.execute("SELECT * FROM bags WHERE id = ?", (bag["id"],)).fetchone()
        return _bag_to_out(row)


@app.post("/api/bags/{bag_no}/stickers", response_model=BagOut, tags=["bags"])
def attach_sticker(bag_no: str, payload: StickerAttach):
    """给袋加贴收发室号（每袋至多一个；贴后可凭新贴号重开和查袋）。"""
    with db.transaction() as conn:
        bag = conn.execute("SELECT * FROM bags WHERE bag_no = ?", (bag_no,)).fetchone()
        if bag is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"袋号 {bag_no} 不存在")

        if bag["room_sticker_no"] == payload.room_sticker_no:
            return _bag_to_out(bag)  # 重复贴同号幂等
        if bag["room_sticker_no"] is not None:
            raise ApiConflict(
                f"袋 {bag_no} 已加贴收发室号 {bag['room_sticker_no']}，不能改贴为 {payload.room_sticker_no}",
                reason="sticker_already_attached",
                bag_no=bag_no,
                existing_sticker_no=bag["room_sticker_no"],
            )

        owner = conn.execute(
            "SELECT bag_no FROM bags WHERE room_sticker_no = ?", (payload.room_sticker_no,)
        ).fetchone()
        if owner is not None:
            raise ApiConflict(
                f"收发室号 {payload.room_sticker_no} 已贴在袋 {owner['bag_no']} 上，贴号必须唯一",
                reason="sticker_taken",
                room_sticker_no=payload.room_sticker_no,
                existing_bag_no=owner["bag_no"],
            )

        try:
            conn.execute(
                "UPDATE bags SET room_sticker_no = ? WHERE id = ?",
                (payload.room_sticker_no, bag["id"]),
            )
        except sqlite3.IntegrityError as exc:
            raise ApiConflict(
                f"收发室号 {payload.room_sticker_no} 已被其他袋抢先贴用，本次加贴未生效",
                reason="sticker_taken_race",
                room_sticker_no=payload.room_sticker_no,
            ) from exc

        row = conn.execute("SELECT * FROM bags WHERE id = ?", (bag["id"],)).fetchone()
        return _bag_to_out(row)


@app.get("/api/bags", response_model=list[BagOut], tags=["bags"])
def list_bags(
    sender_code: Optional[str] = Query(None),
    printed_no: Optional[str] = Query(None),
    room_sticker_no: Optional[str] = Query(None),
    origin: Optional[str] = Query(None),
):
    """袋身份登记列表，可按寄件点/印号/贴号/来源过滤。"""
    sql = "SELECT * FROM bags WHERE 1=1"
    params: list = []
    if sender_code:
        sql += " AND sender_code = ?"
        params.append(sender_code.strip())
    if printed_no:
        sql += " AND printed_no = ?"
        params.append(printed_no.strip())
    if room_sticker_no:
        sql += " AND room_sticker_no = ?"
        params.append(room_sticker_no.strip())
    if origin:
        if origin not in ("new", "backfill", "legacy", "direct"):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "origin 只能是 new/backfill/legacy/direct")
        sql += " AND origin = ?"
        params.append(origin)
    sql += " ORDER BY id"
    conn = db.get_conn()
    try:
        rows = conn.execute(sql, params).fetchall()
        return [_bag_to_out(r) for r in rows]
    finally:
        conn.close()


@app.get("/api/bags/by-label", response_model=BagHistory, tags=["bags"])
def get_bag_by_label(
    sender_code: str = Query(..., min_length=1, description="寄件点编码"),
    printed_no: str = Query(..., min_length=1, description="标签印号，如 018"),
):
    """保留原标签方式：按 寄件点+印号 查袋的全部投递单、换单链与最新回执。"""
    conn = db.get_conn()
    try:
        bag = _get_bag_by_label(conn, sender_code.strip(), printed_no.strip())
        if bag is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                f"未找到寄件点 {sender_code} 印号 {printed_no} 的袋；新袋首单请先 POST /api/bags",
            )
        return _bag_history(conn, bag)
    finally:
        conn.close()


@app.get("/api/bags/by-sticker", response_model=BagHistory, tags=["bags"])
def get_bag_by_sticker(room_sticker_no: str = Query(..., min_length=1)):
    """加贴方式：按收发室贴号查袋的全部投递单、换单链与最新回执。"""
    conn = db.get_conn()
    try:
        bag = conn.execute(
            "SELECT * FROM bags WHERE room_sticker_no = ?", (room_sticker_no.strip(),)
        ).fetchone()
        if bag is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                f"未找到收发室号 {room_sticker_no} 对应的袋",
            )
        return _bag_history(conn, bag)
    finally:
        conn.close()


@app.get("/api/bags/{bag_no}", response_model=BagHistory, tags=["bags"])
def get_bag_history(bag_no: str):
    """按原袋号（旧卷袋号/系统内部袋号）查一个袋的全部投递单与最新回执。"""
    conn = db.get_conn()
    try:
        bag = conn.execute("SELECT * FROM bags WHERE bag_no = ?", (bag_no,)).fetchone()
        if bag is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"袋号 {bag_no} 不存在")
        return _bag_history(conn, bag)
    finally:
        conn.close()


# ---------------- 投递单 ----------------


def _resolve_bag_for_delivery(conn, payload: DeliveryCreate) -> sqlite3.Row:
    """按请求携带的标识解析唯一袋；旧版只给 bag_no 的调用保持兼容（自动补登 direct 袋）。"""
    if payload.bag_no:
        bag = conn.execute("SELECT * FROM bags WHERE bag_no = ?", (payload.bag_no,)).fetchone()
        if bag is None:
            ts = db.now_iso()
            conn.execute(
                "INSERT INTO bags (bag_no, origin, created_at) VALUES (?, 'direct', ?)",
                (payload.bag_no, ts),
            )
            bag = conn.execute("SELECT * FROM bags WHERE bag_no = ?", (payload.bag_no,)).fetchone()
        return bag

    if payload.room_sticker_no:
        bag = conn.execute(
            "SELECT * FROM bags WHERE room_sticker_no = ?", (payload.room_sticker_no,)
        ).fetchone()
        if bag is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                f"收发室号 {payload.room_sticker_no} 未找到对应袋，请核对贴号或改用寄件点+印号",
            )
        return bag

    bag = _get_bag_by_label(conn, payload.sender_code or "", payload.printed_no or "")
    if bag is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            f"寄件点 {payload.sender_code} 印号 {payload.printed_no} 尚无登记袋；"
            "新袋首单请先调用 POST /api/bags 录入寄件点和印号",
        )
    return bag


@app.post("/api/deliveries", response_model=DeliveryOut, status_code=status.HTTP_201_CREATED, tags=["deliveries"])
def create_delivery(payload: DeliveryCreate):
    """开单/改址后重开。可用原袋号、寄件点+印号、或收发室贴号定位袋。

    单上快照部门当前门牌；同袋已有未签收单或已签收单均拒绝（409，每袋只签收一次）。
    """
    with db.transaction() as conn:
        dept = conn.execute("SELECT * FROM departments WHERE code = ?", (payload.dept_code,)).fetchone()
        if not dept:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"收件部门 {payload.dept_code} 未登记")

        bag = _resolve_bag_for_delivery(conn, payload)
        bag_no = bag["bag_no"]

        active = conn.execute(
            "SELECT tracking_no FROM deliveries WHERE bag_no = ? AND status = 'active'",
            (bag_no,),
        ).fetchone()
        if active:
            raise ApiConflict(
                f"袋 {bag_no}（寄件点 {bag['sender_code']} 印号 {bag['printed_no']}）"
                f"已有未签收投递单 {active['tracking_no']}，不能重复开单",
                reason="active_slip_exists",
                bag_no=bag_no,
                active_tracking_no=active["tracking_no"],
            )
        signed = conn.execute(
            "SELECT tracking_no FROM deliveries WHERE bag_no = ? AND status = 'signed'",
            (bag_no,),
        ).fetchone()
        if signed:
            raise ApiConflict(
                f"袋 {bag_no}（寄件点 {bag['sender_code']} 印号 {bag['printed_no']}）"
                f"已签收（投递单 {signed['tracking_no']}），每袋只签收一次",
                reason="bag_already_signed",
                bag_no=bag_no,
                signed_tracking_no=signed["tracking_no"],
            )

        ts = db.now_iso()
        tracking_no = _gen_no("DN")
        conn.execute(
            """INSERT INTO deliveries (tracking_no, bag_no, dept_code, door_on_slip, status, created_at)
               VALUES (?, ?, ?, ?, 'active', ?)""",
            (tracking_no, bag_no, payload.dept_code, dept["door"], ts),
        )
        new_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        # 关联被撤销的历史单，便于追溯“改址后凭标识重开”
        conn.execute(
            "UPDATE deliveries SET superseded_by = ? WHERE bag_no = ? AND status = 'cancelled'",
            (new_id, bag_no),
        )
        row = conn.execute("SELECT * FROM deliveries WHERE id = ?", (new_id,)).fetchone()
        return _row_to_delivery(conn, row)


@app.get("/api/deliveries", response_model=list[DeliveryOut], tags=["deliveries"])
def list_deliveries(
    status_filter: Optional[str] = Query(None, alias="status"),
    dept_code: Optional[str] = None,
    bag_no: Optional[str] = None,
    sender_code: Optional[str] = None,
    printed_no: Optional[str] = None,
    room_sticker_no: Optional[str] = None,
):
    """投递单列表；除原有 status/dept_code 过滤外，可按袋的三种标识过滤。"""
    sql = "SELECT d.* FROM deliveries d"
    params: list = []
    joins = False
    if sender_code or printed_no or room_sticker_no:
        sql += " JOIN bags b ON b.bag_no = d.bag_no"
        joins = True
    where = []
    if status_filter:
        if status_filter not in ("active", "signed", "cancelled"):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "status 只能是 active/signed/cancelled")
        where.append("d.status = ?")
        params.append(status_filter)
    if dept_code:
        where.append("d.dept_code = ?")
        params.append(dept_code)
    if bag_no:
        where.append("d.bag_no = ?")
        params.append(bag_no)
    if sender_code:
        where.append("b.sender_code = ?")
        params.append(sender_code.strip())
    if printed_no:
        where.append("b.printed_no = ?")
        params.append(printed_no.strip())
    if room_sticker_no:
        where.append("b.room_sticker_no = ?")
        params.append(room_sticker_no.strip())
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY d.id"
    conn = db.get_conn()
    try:
        rows = conn.execute(sql, params).fetchall()
        return [_row_to_delivery(conn, r) for r in rows]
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
                f"投递单 {payload.tracking_no} 已撤销，不能签收；请凭袋标识（原袋号 {d['bag_no']}）重开新单",
            )

        if d["status"] == "signed":
            r = conn.execute(
                "SELECT r.*, dl.tracking_no FROM receipts r JOIN deliveries dl ON dl.id = r.delivery_id "
                "WHERE r.delivery_id = ?",
                (d["id"],),
            ).fetchone()
            return SignResponse(result="already_signed", receipt=_row_to_receipt(conn, r))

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
        return SignResponse(result="signed", receipt=_row_to_receipt(conn, r))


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
        return _row_to_receipt(conn, r)
    finally:
        conn.close()
