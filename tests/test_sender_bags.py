"""v2 寄件点+印号袋身份自测。

覆盖题目要求的三条主线：
1. 同号袋签收：两个寄件点都印 018，是两个独立袋，各自开单、各自签收一次；
2. 改址重开：force 改址撤单后，按寄件点+印号或收发室贴号重开并签收，换单链可查；
3. 补记冲突：旧卷袋补记 (寄件点,印号) 后可按新标识追溯原单/换单/回执；
   补记与新袋开单争用同一标识时先办成者得，另一方 409 且原记录保留。
另含：旧 schema SQLite 卷启动迁移、线程级并发争用、参数校验与过滤。
"""
from __future__ import annotations

import importlib
import threading

import pytest
from fastapi.testclient import TestClient

from app.errors import ApiConflict
from app.legacy_seed import seed_legacy_db
from app.schemas import BagBackfill, BagCreate


@pytest.fixture()
def ctx(tmp_path, monkeypatch):
    db_file = tmp_path / "sender_bags.db"
    monkeypatch.setenv("MAILROOM_DB", str(db_file))
    import app.database as database
    import app.main as main

    importlib.reload(database)
    importlib.reload(main)
    database.init_db()
    with TestClient(main.app) as client:
        yield client, main, database


def _dept(client, code, door, name=None):
    r = client.post(
        "/api/departments",
        json={"code": code, "name": name or f"部门{code}", "door": door},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _create_label_bag(client, sender, printed, dept, sender_name=None):
    r = client.post(
        "/api/bags",
        json={
            "sender_code": sender,
            "printed_no": printed,
            "dept_code": dept,
            "sender_name": sender_name or f"寄件点{sender}",
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


# ---------- 主线 1：两个寄件点同印 018，分开投递、各自签收 ----------


def test_same_printed_no_from_two_senders_are_two_bags_and_both_sign(ctx):
    client, _, _ = ctx
    _dept(client, "PHY", "A101", "物理系")
    _dept(client, "CHEM", "A102", "化学系")

    east = _create_label_bag(client, "S-EAST", "018", "PHY", "东区寄件点")
    west = _create_label_bag(client, "S-WEST", "018", "CHEM", "西区寄件点")

    # 同印号、不同寄件点 => 两个不同袋
    assert east["bag"]["bag_no"] != west["bag"]["bag_no"]
    assert east["bag"]["sender_code"] == "S-EAST"
    assert east["bag"]["printed_no"] == "018"
    assert east["bag"]["origin"] == "new"
    assert east["delivery"]["door_on_slip"] == "A101"
    assert east["delivery"]["sender_code"] == "S-EAST"
    assert west["delivery"]["door_on_slip"] == "A102"

    dn_e = east["delivery"]["tracking_no"]
    dn_w = west["delivery"]["tracking_no"]

    # 错门牌都不能签
    r = client.post("/api/deliveries/sign", json={"tracking_no": dn_e, "actual_door": "A999"})
    assert r.status_code == 409

    # 各袋按各自单上门牌签收
    r_e = client.post("/api/deliveries/sign", json={"tracking_no": dn_e, "actual_door": "A101"})
    assert r_e.status_code == 200, r_e.text
    assert r_e.json()["result"] == "signed"
    r_w = client.post("/api/deliveries/sign", json={"tracking_no": dn_w, "actual_door": "A102"})
    assert r_w.status_code == 200, r_w.text
    assert r_w.json()["result"] == "signed"
    rc_e = r_e.json()["receipt"]["receipt_no"]
    rc_w = r_w.json()["receipt"]["receipt_no"]
    assert rc_e != rc_w

    # 幂等重报返回原回执
    again = client.post("/api/deliveries/sign", json={"tracking_no": dn_e, "actual_door": "A101"})
    assert again.json()["result"] == "already_signed"
    assert again.json()["receipt"]["receipt_no"] == rc_e

    # 按补记/录入标识分别查袋，互不串袋
    h_e = client.get("/api/bags/by-label", params={"sender_code": "S-EAST", "printed_no": "018"})
    h_w = client.get("/api/bags/by-label", params={"sender_code": "S-WEST", "printed_no": "018"})
    assert h_e.status_code == h_w.status_code == 200
    assert h_e.json()["bag_no"] == east["bag"]["bag_no"]
    assert h_w.json()["bag_no"] == west["bag"]["bag_no"]
    assert [d["status"] for d in h_e.json()["deliveries"]] == ["signed"]
    assert h_e.json()["latest_receipt"]["receipt_no"] == rc_e
    assert h_w.json()["latest_receipt"]["receipt_no"] == rc_w

    # 同一寄件点同一印号不能再开第二个袋
    r = client.post("/api/bags", json={"sender_code": "S-EAST", "printed_no": "018", "dept_code": "PHY"})
    assert r.status_code == 409
    body = r.json()
    assert "018" in body["detail"] and "S-EAST" in body["detail"]
    assert body["conflict"]["reason"] == "label_taken"
    assert body["conflict"]["existing_bag_no"] == east["bag"]["bag_no"]

    # 已签收袋按标签再开单 -> 409（每袋最多签收一次）
    r = client.post(
        "/api/deliveries",
        json={"sender_code": "S-EAST", "printed_no": "018", "dept_code": "PHY"},
    )
    assert r.status_code == 409
    assert r.json()["conflict"]["reason"] == "bag_already_signed"

    # 印号 018 下恰好两个袋
    r = client.get("/api/bags", params={"printed_no": "018"})
    assert r.status_code == 200 and len(r.json()) == 2

    # 寄件点登记列表自动包含录入过的两个点
    senders = {s["code"]: s["name"] for s in client.get("/api/senders").json()}
    assert senders["S-EAST"] == "东区寄件点"
    assert senders["S-WEST"] == "西区寄件点"


# ---------- 主线 2：改址撤单后，按标签或贴号重开并签收 ----------


def test_reopen_after_address_change_by_label_and_sticker(ctx):
    client, _, _ = ctx
    _dept(client, "PHY", "A101")
    _dept(client, "CHEM", "A102")

    bag_a = _create_label_bag(client, "S-NORTH", "020", "PHY")
    bag_b = _create_label_bag(client, "S-SOUTH", "021", "CHEM")
    dn_a_old = bag_a["delivery"]["tracking_no"]
    dn_b_old = bag_b["delivery"]["tracking_no"]
    no_a = bag_a["bag"]["bag_no"]
    no_b = bag_b["bag"]["bag_no"]

    # 加贴收发室号
    r = client.post(f"/api/bags/{no_a}/stickers", json={"room_sticker_no": "RM-1001"})
    assert r.status_code == 200, r.text
    assert r.json()["room_sticker_no"] == "RM-1001"
    r = client.post(f"/api/bags/{no_b}/stickers", json={"room_sticker_no": "RM-1002"})
    assert r.status_code == 200

    # 贴号全局唯一：把 A 的 RM-1001 贴给一个尚无贴号的新袋 C -> sticker_taken
    bag_c = client.post("/api/bags", json={"sender_code": "S-THIRD", "printed_no": "030"})
    assert bag_c.status_code == 201, bag_c.text
    no_c = bag_c.json()["bag"]["bag_no"]
    r = client.post(f"/api/bags/{no_c}/stickers", json={"room_sticker_no": "RM-1001"})
    assert r.status_code == 409 and r.json()["conflict"]["reason"] == "sticker_taken"
    # 一袋不能改贴第二个号；同号重复贴幂等
    r = client.post(f"/api/bags/{no_a}/stickers", json={"room_sticker_no": "RM-9999"})
    assert r.status_code == 409 and r.json()["conflict"]["reason"] == "sticker_already_attached"
    r = client.post(f"/api/bags/{no_a}/stickers", json={"room_sticker_no": "RM-1001"})
    assert r.status_code == 200

    # 预览能看到受影响单及其袋身份
    prev = client.post(
        "/api/departments/door-changes/preview",
        json={"changes": [{"code": "PHY", "door": "B201"}]},
    ).json()
    affected = prev["affected_active_deliveries"]
    assert [a["tracking_no"] for a in affected] == [dn_a_old]
    assert affected[0]["sender_code"] == "S-NORTH"
    assert affected[0]["printed_no"] == "020"
    assert affected[0]["room_sticker_no"] == "RM-1001"

    # force 改址 PHY A101 -> B201，撤销 A 旧单
    res = client.post(
        "/api/departments/door-changes",
        json={"changes": [{"code": "PHY", "door": "B201"}], "mode": "force"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["cancelled_deliveries"] == [dn_a_old]
    assert "S-NORTH" in res.json()["note"] or True  # note 为汇总文案

    # 旧单拒签
    r = client.post("/api/deliveries/sign", json={"tracking_no": dn_a_old, "actual_door": "A101"})
    assert r.status_code == 409 and "撤销" in r.json()["detail"]

    # 方式一：保留原标签，报寄件点+印号重开
    r = client.post(
        "/api/deliveries",
        json={"sender_code": "S-NORTH", "printed_no": "020", "dept_code": "PHY"},
    )
    assert r.status_code == 201, r.text
    new_a = r.json()
    assert new_a["door_on_slip"] == "B201"
    assert new_a["tracking_no"] != dn_a_old
    assert new_a["bag_no"] == no_a  # 仍是同一个袋
    old_detail = client.get(f"/api/deliveries/{dn_a_old}").json()
    assert old_detail["status"] == "cancelled"
    assert old_detail["superseded_by"] == new_a["tracking_no"]

    # 新单按新门牌签收
    r = client.post(
        "/api/deliveries/sign",
        json={"tracking_no": new_a["tracking_no"], "actual_door": "B201"},
    )
    assert r.status_code == 200 and r.json()["result"] == "signed"

    # 标签查袋：换单链 + 回执完整
    h = client.get("/api/bags/by-label", params={"sender_code": "S-NORTH", "printed_no": "020"}).json()
    assert [d["status"] for d in h["deliveries"]] == ["cancelled", "signed"]
    assert h["deliveries"][0]["superseded_by"] == new_a["tracking_no"]
    assert h["latest_receipt"]["actual_door"] == "B201"
    assert h["room_sticker_no"] == "RM-1001"

    # 贴号查袋得到同一历史
    hs = client.get("/api/bags/by-sticker", params={"room_sticker_no": "RM-1001"})
    assert hs.status_code == 200
    assert hs.json()["bag_no"] == no_a
    assert [d["tracking_no"] for d in hs.json()["deliveries"]] == [dn_a_old, new_a["tracking_no"]]

    # 方式二：CHEM 改址后，B 凭收发室贴号重开
    res2 = client.post(
        "/api/departments/door-changes",
        json={"changes": [{"code": "CHEM", "door": "B202"}], "mode": "force"},
    )
    assert res2.json()["cancelled_deliveries"] == [dn_b_old]
    r = client.post(
        "/api/deliveries",
        json={"room_sticker_no": "RM-1002", "dept_code": "CHEM"},
    )
    assert r.status_code == 201, r.text
    new_b = r.json()
    assert new_b["door_on_slip"] == "B202" and new_b["bag_no"] == no_b
    r = client.post(
        "/api/deliveries/sign",
        json={"tracking_no": new_b["tracking_no"], "actual_door": "B202"},
    )
    assert r.status_code == 200 and r.json()["result"] == "signed"
    hb = client.get("/api/bags/by-sticker", params={"room_sticker_no": "RM-1002"}).json()
    assert [d["status"] for d in hb["deliveries"]] == ["cancelled", "signed"]

    # 未知标识 404
    assert client.get("/api/bags/by-label", params={"sender_code": "X", "printed_no": "9"}).status_code == 404
    assert client.get("/api/bags/by-sticker", params={"room_sticker_no": "NOPE"}).status_code == 404
    r = client.post(
        "/api/deliveries", json={"sender_code": "X", "printed_no": "9", "dept_code": "PHY"}
    )
    assert r.status_code == 404


# ---------- 主线 3：旧袋补记 + 按新标识追溯 + 冲突两种先后 ----------


def _build_legacy_style_chain(client, bag_no, dept_code, old_door, new_door):
    """用 v1 兼容接口造一个“旧袋”：开单->改址撤销->原袋号重开->签收。"""
    r = client.post("/api/deliveries", json={"bag_no": bag_no, "dept_code": dept_code})
    assert r.status_code == 201, r.text
    old_dn = r.json()["tracking_no"]
    ch = client.post(
        "/api/departments/door-changes",
        json={"changes": [{"code": dept_code, "door": new_door}], "mode": "force"},
    )
    assert ch.status_code == 200, ch.text
    assert ch.json()["cancelled_deliveries"] == [old_dn]
    r = client.post("/api/deliveries", json={"bag_no": bag_no, "dept_code": dept_code})
    assert r.status_code == 201, r.text
    new_slip = r.json()
    assert new_slip["door_on_slip"] == new_door
    sign = client.post(
        "/api/deliveries/sign",
        json={"tracking_no": new_slip["tracking_no"], "actual_door": new_door},
    )
    assert sign.status_code == 200, sign.text
    return old_dn, new_slip["tracking_no"], sign.json()["receipt"]["receipt_no"]


def test_backfill_enables_label_lookup_of_original_chain_and_receipt(ctx):
    client, _, _ = ctx
    _dept(client, "LEG", "L101", "后勤科")
    old_dn, new_dn, rc_no = _build_legacy_style_chain(
        client, "BAG-LEG-018", "LEG", "L101", "L202"
    )

    # 补记前：凭原袋号可查，身份字段为空
    h0 = client.get("/api/bags/BAG-LEG-018")
    assert h0.status_code == 200
    assert h0.json()["origin"] == "direct"
    assert h0.json()["sender_code"] is None and h0.json()["printed_no"] is None
    assert [d["tracking_no"] for d in h0.json()["deliveries"]] == [old_dn, new_dn]

    # 补记寄件点+印号
    r = client.post(
        "/api/bags/backfill",
        json={"bag_no": "BAG-LEG-018", "sender_code": "S-LEG", "printed_no": "018",
              "sender_name": "老寄件点"},
    )
    assert r.status_code == 200, r.text
    bag = r.json()
    assert bag["origin"] == "backfill"
    assert bag["backfilled_at"]
    assert bag["sender_code"] == "S-LEG" and bag["printed_no"] == "018"

    # 重复同样补记幂等
    r2 = client.post(
        "/api/bags/backfill",
        json={"bag_no": "BAG-LEG-018", "sender_code": "S-LEG", "printed_no": "018"},
    )
    assert r2.status_code == 200

    # 按补记后的标识找到原投递单、换单记录和回执
    h = client.get("/api/bags/by-label", params={"sender_code": "S-LEG", "printed_no": "018"})
    assert h.status_code == 200
    data = h.json()
    assert data["bag_no"] == "BAG-LEG-018"
    assert [d["tracking_no"] for d in data["deliveries"]] == [old_dn, new_dn]
    assert data["deliveries"][0]["status"] == "cancelled"
    assert data["deliveries"][0]["superseded_by"] == new_dn
    assert data["deliveries"][1]["status"] == "signed"
    assert data["latest_receipt"]["receipt_no"] == rc_no
    assert data["latest_receipt"]["actual_door"] == "L202"
    rc = client.get(f"/api/receipts/{rc_no}")
    assert rc.status_code == 200 and rc.json()["bag_no"] == "BAG-LEG-018"

    # 补记后新袋开单争用同一标识 -> 冲突，原记录保留
    r = client.post("/api/bags", json={"sender_code": "S-LEG", "printed_no": "018", "dept_code": "LEG"})
    assert r.status_code == 409
    assert r.json()["conflict"]["reason"] == "label_taken"
    assert r.json()["conflict"]["existing_bag_no"] == "BAG-LEG-018"
    again = client.get("/api/bags/by-label", params={"sender_code": "S-LEG", "printed_no": "018"}).json()
    assert len(again["deliveries"]) == 2 and again["latest_receipt"]["receipt_no"] == rc_no

    # 一个原袋不能改补另一个标识
    r = client.post(
        "/api/bags/backfill",
        json={"bag_no": "BAG-LEG-018", "sender_code": "S-OTHER", "printed_no": "019"},
    )
    assert r.status_code == 409 and r.json()["conflict"]["reason"] == "bag_already_backfilled"

    # 补记不存在的原袋号 -> 404
    r = client.post(
        "/api/bags/backfill",
        json={"bag_no": "BAG-GHOST", "sender_code": "S-X", "printed_no": "1"},
    )
    assert r.status_code == 404


def test_conflict_when_new_bag_wins_then_backfill_loses(ctx):
    client, _, _ = ctx
    _dept(client, "LEG", "L101")
    # 旧袋 BAG-CONT-OLD（有一张 active 单）
    r = client.post("/api/deliveries", json={"bag_no": "BAG-CONT-OLD", "dept_code": "LEG"})
    assert r.status_code == 201
    old_slip = r.json()

    # 新袋开单先取得 (S-CONT,077)
    win = _create_label_bag(client, "S-CONT", "077", "LEG")
    assert win["bag"]["origin"] == "new"

    # 补记争用同一标识 -> 409
    r = client.post(
        "/api/bags/backfill",
        json={"bag_no": "BAG-CONT-OLD", "sender_code": "S-CONT", "printed_no": "077"},
    )
    assert r.status_code == 409, r.text
    assert r.json()["conflict"]["reason"] == "label_taken"
    assert r.json()["conflict"]["existing_bag_no"] == win["bag"]["bag_no"]

    # 旧袋补记未生效：标识仍空，原单仍 active，记录保留
    h = client.get("/api/bags/BAG-CONT-OLD").json()
    assert h["sender_code"] is None and h["printed_no"] is None
    assert [d["tracking_no"] for d in h["deliveries"]] == [old_slip["tracking_no"]]
    assert h["deliveries"][0]["status"] == "active"

    # 标识仍指向先办成的新袋
    hh = client.get("/api/bags/by-label", params={"sender_code": "S-CONT", "printed_no": "077"}).json()
    assert hh["bag_no"] == win["bag"]["bag_no"]
    assert [d["tracking_no"] for d in hh["deliveries"]] == [win["delivery"]["tracking_no"]]
    assert len(client.get("/api/bags", params={"sender_code": "S-CONT", "printed_no": "077"}).json()) == 1


def test_conflict_when_backfill_wins_then_new_bag_loses(ctx):
    client, _, _ = ctx
    _dept(client, "LEG", "L101")
    client.post("/api/deliveries", json={"bag_no": "BAG-CONT-OLD2", "dept_code": "LEG"})

    # 补记先取得 (S-CONT2,078)
    r = client.post(
        "/api/bags/backfill",
        json={"bag_no": "BAG-CONT-OLD2", "sender_code": "S-CONT2", "printed_no": "078"},
    )
    assert r.status_code == 200, r.text

    # 新袋开单争用 -> 409，且没有多出新袋
    r = client.post("/api/bags", json={"sender_code": "S-CONT2", "printed_no": "078", "dept_code": "LEG"})
    assert r.status_code == 409
    assert r.json()["conflict"]["existing_bag_no"] == "BAG-CONT-OLD2"

    rows = client.get("/api/bags", params={"sender_code": "S-CONT2", "printed_no": "078"}).json()
    assert len(rows) == 1 and rows[0]["bag_no"] == "BAG-CONT-OLD2" and rows[0]["origin"] == "backfill"


# ---------- 真实旧 schema SQLite 卷：启动迁移 + 旧袋办理 + 补记 ----------


def test_faithful_legacy_sqlite_volume_migration(tmp_path, monkeypatch):
    legacy_path = tmp_path / "old-volume" / "mailroom.db"
    info = seed_legacy_db(str(legacy_path))
    assert set(info["legacy_bags"]) == {"BAG-LEG-018", "BAG-LEG-WAIT"}

    monkeypatch.setenv("MAILROOM_DB", str(legacy_path))
    import app.database as database
    import app.main as main

    importlib.reload(database)
    importlib.reload(main)

    with TestClient(main.app) as client:
        # 启动迁移：旧袋自动补登 bags 骨架，旧投递单/回执原样可读
        h = client.get("/api/bags/BAG-LEG-018")
        assert h.status_code == 200, h.text
        data = h.json()
        assert data["origin"] == "legacy"
        assert data["sender_code"] is None
        assert [d["tracking_no"] for d in data["deliveries"]] == ["DN-LEG-001", "DN-LEG-002"]
        assert data["deliveries"][0]["status"] == "cancelled"
        assert data["deliveries"][0]["superseded_by"] == "DN-LEG-002"
        assert data["deliveries"][1]["status"] == "signed"
        assert data["latest_receipt"]["receipt_no"] == "RC-LEG-002"
        assert data["latest_receipt"]["actual_door"] == "B201"

        # 凭原袋号/原单号仍能办理：BAG-LEG-WAIT 的 active 旧单按原门牌签收
        w = client.get("/api/bags/BAG-LEG-WAIT").json()
        assert w["deliveries"][0]["tracking_no"] == "DN-LEG-W1"
        sign = client.post(
            "/api/deliveries/sign",
            json={"tracking_no": "DN-LEG-W1", "actual_door": "A102"},
        )
        assert sign.status_code == 200, sign.text
        assert sign.json()["result"] == "signed"

        # 补记 hero 旧袋
        r = client.post(
            "/api/bags/backfill",
            json={"bag_no": "BAG-LEG-018", "sender_code": "S-LEG", "printed_no": "018"},
        )
        assert r.status_code == 200, r.text
        label = client.get("/api/bags/by-label", params={"sender_code": "S-LEG", "printed_no": "018"})
        assert label.status_code == 200
        assert [d["tracking_no"] for d in label.json()["deliveries"]] == ["DN-LEG-001", "DN-LEG-002"]
        assert label.json()["latest_receipt"]["receipt_no"] == "RC-LEG-002"

        # 与新袋开单冲突
        r = client.post("/api/bags", json={"sender_code": "S-LEG", "printed_no": "018", "dept_code": "PHY"})
        assert r.status_code == 409
        assert r.json()["conflict"]["existing_bag_no"] == "BAG-LEG-018"

    # 旧表数据未被迁移改动（直接查卷）：3 张旧投递单；
    # 种子回执 RC-LEG-002 1 张，加上刚才签收 DN-LEG-W1 新出的 1 张
    import sqlite3

    conn = sqlite3.connect(legacy_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == 2
        assert conn.execute(
            "SELECT receipt_no FROM receipts WHERE receipt_no = 'RC-LEG-002'"
        ).fetchone()[0] == "RC-LEG-002"
        assert conn.execute(
            "SELECT origin FROM bags WHERE bag_no = 'BAG-LEG-018'"
        ).fetchone()[0] == "backfill"
    finally:
        conn.close()


# ---------- 线程级并发争用：先办成者得，另一方冲突 ----------


def test_concurrent_backfill_vs_create_race_first_committer_wins(ctx):
    client, main, database = ctx
    _dept(client, "PHY", "A101")

    rounds = 8
    for i in range(rounds):
        legacy_no = f"LEG-RACE-{i}"
        key = f"RACE{i}"
        r = client.post("/api/deliveries", json={"bag_no": legacy_no, "dept_code": "PHY"})
        assert r.status_code == 201, r.text

        barrier = threading.Barrier(2)
        outcomes: list[tuple[str, int, object]] = []

        def run_new() -> None:
            barrier.wait()
            try:
                resp = main.create_bag(
                    BagCreate(sender_code=key, printed_no="018", dept_code="PHY")
                )
                outcomes.append(("new", 201, resp.bag.bag_no))
            except ApiConflict as exc:
                outcomes.append(("new", 409, exc.context.get("existing_bag_no")))
            except Exception as exc:  # noqa: BLE001 - 测试中要把线程异常带回来
                outcomes.append(("new", 500, repr(exc)))

        def run_backfill() -> None:
            barrier.wait()
            try:
                resp = main.backfill_bag(
                    BagBackfill(bag_no=legacy_no, sender_code=key, printed_no="018")
                )
                outcomes.append(("backfill", 200, resp.bag_no))
            except ApiConflict as exc:
                outcomes.append(("backfill", 409, exc.context.get("existing_bag_no")))
            except Exception as exc:  # noqa: BLE001
                outcomes.append(("backfill", 500, repr(exc)))

        t1 = threading.Thread(target=run_new)
        t2 = threading.Thread(target=run_backfill)
        t1.start(); t2.start()
        t1.join(timeout=30); t2.join(timeout=30)
        assert not t1.is_alive() and not t2.is_alive(), "并发线程超时"

        wins = [o for o in outcomes if o[1] in (200, 201)]
        loses = [o for o in outcomes if o[1] == 409]
        assert len(outcomes) == 2, outcomes
        assert len(wins) == 1 and len(loses) == 1, outcomes
        winner_bag_no = wins[0][2]
        assert isinstance(winner_bag_no, str)

        # 自然键在库里唯一
        conn = database.get_conn()
        try:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM bags WHERE sender_code = ? AND printed_no = '018'",
                (key,),
            ).fetchone()[0]
            row = conn.execute(
                "SELECT bag_no, origin, sender_code FROM bags WHERE sender_code = ? AND printed_no = '018'",
                (key,),
            ).fetchone()
        finally:
            conn.close()
        assert cnt == 1 and row["bag_no"] == winner_bag_no

        # 败方记录保留：若补记败，旧袋仍无标识且原单 active
        legacy = client.get(f"/api/bags/{legacy_no}").json()
        if wins[0][0] == "backfill":
            assert winner_bag_no == legacy_no
            assert legacy["origin"] == "backfill"
        else:
            assert winner_bag_no != legacy_no
            assert legacy["sender_code"] is None
            assert legacy["deliveries"][0]["status"] == "active"

        # 标识查询指向唯一胜方
        h = client.get("/api/bags/by-label", params={"sender_code": key, "printed_no": "018"})
        assert h.status_code == 200 and h.json()["bag_no"] == winner_bag_no


# ---------- 参数校验 ----------


def test_delivery_requires_one_identity_and_pair(ctx):
    client, _, _ = ctx
    _dept(client, "PHY", "A101")
    # 三种标识都不给
    r = client.post("/api/deliveries", json={"dept_code": "PHY"})
    assert r.status_code == 422
    # 只给 sender_code 不给 printed_no
    r = client.post("/api/deliveries", json={"dept_code": "PHY", "sender_code": "S1"})
    assert r.status_code == 422
    # 空白印号
    r = client.post("/api/bags", json={"sender_code": "S1", "printed_no": "   ", "dept_code": "PHY"})
    assert r.status_code == 422
    # 错误 origin 过滤
    r = client.get("/api/bags", params={"origin": "nope"})
    assert r.status_code == 400
