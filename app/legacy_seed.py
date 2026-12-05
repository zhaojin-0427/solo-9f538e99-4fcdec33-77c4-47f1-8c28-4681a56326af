"""构造“原 SQLite 卷”演示数据（v1 旧 schema）。

用于验证升级后的服务能读到旧卷里的旧袋：
- 只有 departments / deliveries / receipts 三张旧表与旧的部分唯一索引；
- BAG-LEG-018：经历过改址撤单→凭原袋号重开→签收+回执的完整换单链；
- BAG-LEG-WAIT：仍有一张 active 旧单，证明凭原袋号/单号仍能办理。

CLI:
    python -m app.legacy_seed /data/mailroom.db
也可被 pytest 直接 import：
    from app.legacy_seed import seed_legacy_db
"""
from __future__ import annotations

import os
import sqlite3
import sys

LEGACY_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS departments (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    code         TEXT NOT NULL UNIQUE,
    name         TEXT NOT NULL,
    door         TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS deliveries (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    tracking_no     TEXT NOT NULL UNIQUE,
    bag_no          TEXT NOT NULL,
    dept_code       TEXT NOT NULL,
    door_on_slip    TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active','signed','cancelled')),
    created_at      TEXT NOT NULL,
    signed_at       TEXT,
    cancelled_at    TEXT,
    cancel_reason   TEXT,
    superseded_by   INTEGER REFERENCES deliveries(id)
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_bag_active
    ON deliveries(bag_no) WHERE status = 'active';
CREATE UNIQUE INDEX IF NOT EXISTS ux_bag_signed
    ON deliveries(bag_no) WHERE status = 'signed';

CREATE TABLE IF NOT EXISTS receipts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_no      TEXT NOT NULL UNIQUE,
    delivery_id     INTEGER NOT NULL REFERENCES deliveries(id),
    bag_no          TEXT NOT NULL,
    dept_code       TEXT NOT NULL,
    door_on_slip    TEXT NOT NULL,
    actual_door     TEXT NOT NULL,
    signed_at       TEXT NOT NULL
);
"""

T_OLD = "2026-11-10T08:30:00.000000Z"
T_CANCEL = "2026-11-12T02:15:00.000000Z"
T_REOPEN = "2026-11-12T02:20:00.000000Z"
T_SIGN = "2026-11-12T09:05:00.000000Z"
T_WAIT = "2026-11-28T01:00:00.000000Z"


def seed_legacy_db(path: str) -> dict:
    """在 path 处创建一份旧版卷数据库并写入演示旧袋。返回关键袋号清单。"""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.executescript(LEGACY_SCHEMA_SQL)

        conn.execute(
            "INSERT INTO departments (code, name, door, updated_at) VALUES (?, ?, ?, ?)",
            ("PHY", "物理系", "B201", T_CANCEL),
        )
        conn.execute(
            "INSERT INTO departments (code, name, door, updated_at) VALUES (?, ?, ?, ?)",
            ("CHEM", "化学系", "A102", T_OLD),
        )

        # BAG-LEG-018：旧单（A101 门牌快照）因 PHY 改址 B201 被撤销
        conn.execute(
            """INSERT INTO deliveries
               (tracking_no, bag_no, dept_code, door_on_slip, status, created_at,
                cancelled_at, cancel_reason)
               VALUES (?, ?, 'PHY', 'A101', 'cancelled', ?, ?, ?)""",
            (
                "DN-LEG-001",
                "BAG-LEG-018",
                T_OLD,
                T_CANCEL,
                "部门 PHY 门牌由 A101 变更为 B201，旧单撤销，请凭原袋号 BAG-LEG-018 重开",
            ),
        )
        old_id = conn.execute(
            "SELECT id FROM deliveries WHERE tracking_no = 'DN-LEG-001'"
        ).fetchone()[0]

        # 凭原袋号重开的新单，快照新门牌 B201，并已签收、出回执
        conn.execute(
            """INSERT INTO deliveries
               (tracking_no, bag_no, dept_code, door_on_slip, status, created_at, signed_at)
               VALUES (?, ?, 'PHY', 'B201', 'signed', ?, ?)""",
            ("DN-LEG-002", "BAG-LEG-018", T_REOPEN, T_SIGN),
        )
        new_id = conn.execute(
            "SELECT id FROM deliveries WHERE tracking_no = 'DN-LEG-002'"
        ).fetchone()[0]
        conn.execute(
            "UPDATE deliveries SET superseded_by = ? WHERE id = ?", (new_id, old_id)
        )
        conn.execute(
            """INSERT INTO receipts
               (receipt_no, delivery_id, bag_no, dept_code, door_on_slip, actual_door, signed_at)
               VALUES (?, ?, 'BAG-LEG-018', 'PHY', 'B201', 'B201', ?)""",
            ("RC-LEG-002", new_id, T_SIGN),
        )

        # BAG-LEG-WAIT：仍在待签收的旧袋（CHEM 门牌 A102 未变）
        conn.execute(
            """INSERT INTO deliveries
               (tracking_no, bag_no, dept_code, door_on_slip, status, created_at)
               VALUES (?, ?, 'CHEM', 'A102', 'active', ?)""",
            ("DN-LEG-W1", "BAG-LEG-WAIT", T_WAIT),
        )

        conn.commit()
    finally:
        conn.close()

    return {
        "db": path,
        "legacy_bags": ["BAG-LEG-018", "BAG-LEG-WAIT"],
        "hero_chain": ["DN-LEG-001(cancelled)", "DN-LEG-002(signed)"],
        "receipt": "RC-LEG-002",
    }


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args:
        print("usage: python -m app.legacy_seed <sqlite_path>", file=sys.stderr)
        return 2
    info = seed_legacy_db(args[0])
    print("legacy volume seeded:", info)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
