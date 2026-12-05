"""SQLite 数据层：寄件点、文件袋身份、门牌、投递单、回执。

身份模型（v2）：
- 旧版只有 deliveries.bag_no（原袋号）。v2 引入 bags 登记表：
  * bag_no 为稳定内部袋号，deliveries.bag_no 始终引用它（旧数据原样保留）；
  * (sender_code, printed_no) 是“寄件点 + 标签印号”自然键，部分唯一索引保证
    同一寄件点的同一印号只认一袋（两个寄件点都印 018 是两个不同袋）；
  * room_sticker_no 为收发室加贴号，可选、全局唯一。
- init_db 会把原 SQLite 卷里已有的 deliveries.bag_no 自动补登为 legacy bags 行
  （sender/printed 暂空），之后可通过 /api/bags/backfill 补记寄件点与印号。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

DB_PATH = os.environ.get("MAILROOM_DB", "/data/mailroom.db")


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


@contextmanager
def transaction():
    """写事务：BEGIN IMMEDIATE 避免并发写冲突，异常自动回滚。"""
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS senders (
    code         TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bags (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    bag_no            TEXT NOT NULL UNIQUE,
    sender_code       TEXT,
    printed_no        TEXT,
    room_sticker_no   TEXT UNIQUE,
    origin            TEXT NOT NULL DEFAULT 'direct'
                      CHECK (origin IN ('new','backfill','legacy','direct')),
    note              TEXT,
    created_at        TEXT NOT NULL,
    backfilled_at     TEXT
);

-- 同一寄件点的同一印号只认一袋（NULL 不参与，旧袋补记前可暂缺标识）
CREATE UNIQUE INDEX IF NOT EXISTS ux_bag_sender_printed
    ON bags(sender_code, printed_no)
    WHERE sender_code IS NOT NULL AND printed_no IS NOT NULL;

CREATE INDEX IF NOT EXISTS ix_bags_sender ON bags(sender_code);
CREATE INDEX IF NOT EXISTS ix_bags_printed ON bags(printed_no);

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

-- 每个文件袋最多保留一张未终结（active）的投递单
CREATE UNIQUE INDEX IF NOT EXISTS ux_bag_active
    ON deliveries(bag_no) WHERE status = 'active';

-- 每个文件袋最多签收一次
CREATE UNIQUE INDEX IF NOT EXISTS ux_bag_signed
    ON deliveries(bag_no) WHERE status = 'signed';

CREATE INDEX IF NOT EXISTS ix_deliveries_bag ON deliveries(bag_no);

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

CREATE INDEX IF NOT EXISTS ix_receipts_bag ON receipts(bag_no);
"""


def _migrate_legacy_bags(conn: sqlite3.Connection) -> int:
    """把旧卷投递单里出现过、但 bags 登记表没有的原袋号补登为 legacy 袋。

    返回新补登的袋数。只插入身份骨架（bag_no + origin=legacy），
    寄件点/印号留给补记接口；原 deliveries/receipts 一行不动。
    """
    ts = _utcnow_iso()
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO bags (bag_no, origin, created_at)
        SELECT DISTINCT d.bag_no, 'legacy', ?
          FROM deliveries d
         WHERE d.bag_no IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM bags b WHERE b.bag_no = d.bag_no)
        """,
        (ts,),
    )
    return cur.rowcount


def init_db() -> None:
    conn = get_conn()
    try:
        conn.executescript(SCHEMA_SQL)
        conn.commit()
        migrated = _migrate_legacy_bags(conn)
        if migrated:
            conn.commit()
    finally:
        conn.close()


def now_iso() -> str:
    return _utcnow_iso()
