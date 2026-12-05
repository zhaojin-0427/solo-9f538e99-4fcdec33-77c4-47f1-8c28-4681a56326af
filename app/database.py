"""SQLite 数据层：门牌、投递单、回执。"""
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


def init_db() -> None:
    conn = get_conn()
    try:
        conn.executescript(
            """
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
        )
        conn.commit()
    finally:
        conn.close()


def now_iso() -> str:
    return _utcnow_iso()
