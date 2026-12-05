"""收发室投递 API 端到端自测，覆盖题目全部业务规则。"""
from __future__ import annotations

import importlib
import os
import tempfile

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    monkeypatch.setenv("MAILROOM_DB", str(db_file))
    import app.database as database
    import app.main as main

    importlib.reload(database)
    importlib.reload(main)
    database.init_db()
    with TestClient(main.app) as c:
        yield c


def _dept(client, code, door, name=None):
    r = client.post(
        "/api/departments",
        json={"code": code, "name": name or f"部门{code}", "door": door},
    )
    assert r.status_code == 201, r.text
    return r.json()


# ---------- 门牌登记 ----------


def test_register_and_duplicate_door_rejected(client):
    _dept(client, "PHY", "A101")
    # 门牌全局唯一
    r = client.post("/api/departments", json={"code": "CHEM", "name": "化学", "door": "A101"})
    assert r.status_code == 409
    # 重复登记同部门
    r = client.post("/api/departments", json={"code": "PHY", "name": "物理", "door": "A999"})
    assert r.status_code == 409


# ---------- 开单 / 签收 / 回执 ----------


def test_open_sign_and_idempotent_receipt(client):
    _dept(client, "PHY", "A101")
    r = client.post("/api/deliveries", json={"bag_no": "BAG-1", "dept_code": "PHY"})
    assert r.status_code == 201
    slip = r.json()
    assert slip["door_on_slip"] == "A101"
    assert slip["status"] == "active"

    # 门牌不符，拒绝签收
    r = client.post(
        "/api/deliveries/sign",
        json={"tracking_no": slip["tracking_no"], "actual_door": "A102"},
    )
    assert r.status_code == 409
    assert "不一致" in r.json()["detail"]

    # 核对一致才签收
    r = client.post(
        "/api/deliveries/sign",
        json={"tracking_no": slip["tracking_no"], "actual_door": "A101"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["result"] == "signed"
    receipt = body["receipt"]
    assert receipt["door_on_slip"] == receipt["actual_door"] == "A101"

    # 重报已签单：幂等返回原回执
    r2 = client.post(
        "/api/deliveries/sign",
        json={"tracking_no": slip["tracking_no"], "actual_door": "A101"},
    )
    assert r2.status_code == 200
    body2 = r2.json()
    assert body2["result"] == "already_signed"
    assert body2["receipt"]["receipt_no"] == receipt["receipt_no"]

    # 回执可按号查询
    r = client.get(f"/api/receipts/{receipt['receipt_no']}")
    assert r.status_code == 200
    assert r.json()["bag_no"] == "BAG-1"

    # 每袋只签收一次：已签收袋不能再开单
    r = client.post("/api/deliveries", json={"bag_no": "BAG-1", "dept_code": "PHY"})
    assert r.status_code == 409


def test_duplicate_active_slip_for_bag_rejected(client):
    _dept(client, "PHY", "A101")
    assert client.post("/api/deliveries", json={"bag_no": "BAG-2", "dept_code": "PHY"}).status_code == 201
    r = client.post("/api/deliveries", json={"bag_no": "BAG-2", "dept_code": "PHY"})
    assert r.status_code == 409


# ---------- 整批互换：重号整批退回 ----------


def test_duplicate_after_change_rolls_back_whole_batch(client):
    _dept(client, "PHY", "A101")
    _dept(client, "CHEM", "A102")
    _dept(client, "BIO", "A103")
    r = client.post(
        "/api/departments/door-changes",
        json={"changes": [{"code": "PHY", "door": "A102"}, {"code": "CHEM", "door": "A102"}], "mode": "hold"},
    )
    assert r.status_code == 409
    assert "重号" in r.json()["detail"]
    # 整批退回：PHY 门牌保持不变
    depts = {d["code"]: d["door"] for d in client.get("/api/departments").json()}
    assert depts == {"PHY": "A101", "CHEM": "A102", "BIO": "A103"}

    # 未知部门同样整批退回
    r = client.post(
        "/api/departments/door-changes",
        json={"changes": [{"code": "PHY", "door": "B201"}, {"code": "GHOST", "door": "B202"}]},
    )
    assert r.status_code == 404
    depts = {d["code"]: d["door"] for d in client.get("/api/departments").json()}
    assert depts == {"PHY": "A101", "CHEM": "A102", "BIO": "A103"}


# ---------- hold 模式：列出受影响单并暂缓 ----------


def test_hold_mode_lists_affected_and_defers(client):
    _dept(client, "PHY", "A101")
    _dept(client, "CHEM", "A102")
    slip = client.post("/api/deliveries", json={"bag_no": "BAG-10", "dept_code": "PHY"}).json()

    # 预览列出受影响单
    r = client.post(
        "/api/departments/door-changes/preview",
        json={"changes": [{"code": "PHY", "door": "B201"}, {"code": "CHEM", "door": "B202"}]},
    )
    assert r.status_code == 200
    preview = r.json()
    assert preview["can_apply"] is True
    assert [a["tracking_no"] for a in preview["affected_active_deliveries"]] == [slip["tracking_no"]]

    # hold：暂缓，库不变
    r = client.post(
        "/api/departments/door-changes",
        json={"changes": [{"code": "PHY", "door": "B201"}], "mode": "hold"},
    )
    assert r.status_code == 409
    assert slip["tracking_no"] in r.text
    doors = {d["code"]: d["door"] for d in client.get("/api/departments").json()}
    assert doors == {"PHY": "A101", "CHEM": "A102"}
    # 暂缓期间旧单仍可按原门牌签收
    r = client.post(
        "/api/deliveries/sign",
        json={"tracking_no": slip["tracking_no"], "actual_door": "A101"},
    )
    assert r.status_code == 200 and r.json()["result"] == "signed"


# ---------- force 模式：改址 + 撤单 + 凭原袋号重开 ----------


def test_force_mode_cancels_and_reopen_flow(client):
    _dept(client, "PHY", "A101")
    _dept(client, "CHEM", "A102")
    old = client.post("/api/deliveries", json={"bag_no": "BAG-20", "dept_code": "PHY"}).json()

    r = client.post(
        "/api/departments/door-changes",
        json={"changes": [{"code": "PHY", "door": "B201"}, {"code": "CHEM", "door": "B202"}], "mode": "force"},
    )
    assert r.status_code == 200
    result = r.json()
    assert result["applied"] is True
    assert result["cancelled_deliveries"] == [old["tracking_no"]]

    # 部门门牌已变
    depts = {d["code"]: d["door"] for d in client.get("/api/departments").json()}
    assert depts["PHY"] == "B201"

    # 撤销的旧单不能签收
    r = client.post(
        "/api/deliveries/sign",
        json={"tracking_no": old["tracking_no"], "actual_door": "A101"},
    )
    assert r.status_code == 409 and "撤销" in r.json()["detail"]

    # 凭原袋号重开，新单快照新门牌
    r = client.post("/api/deliveries", json={"bag_no": "BAG-20", "dept_code": "PHY"})
    assert r.status_code == 201
    new_slip = r.json()
    assert new_slip["door_on_slip"] == "B201"
    assert new_slip["tracking_no"] != old["tracking_no"]

    # 旧单记录被新单关联（superseded_by）
    old_detail = client.get(f"/api/deliveries/{old['tracking_no']}").json()
    assert old_detail["status"] == "cancelled"
    assert old_detail["superseded_by"] == new_slip["tracking_no"]

    # 新单按新门牌签收
    r = client.post(
        "/api/deliveries/sign",
        json={"tracking_no": new_slip["tracking_no"], "actual_door": "B201"},
    )
    assert r.status_code == 200 and r.json()["result"] == "signed"

    # 袋号历史可追溯
    hist = client.get("/api/bags/BAG-20").json()
    assert [d["status"] for d in hist["deliveries"]] == ["cancelled", "signed"]
    assert hist["latest_receipt"]["actual_door"] == "B201"


# ---------- 门牌没变的单照常办；已签单改址后重报给原回执 ----------


def test_unchanged_door_slip_still_works_and_signed_slip_keeps_receipt(client):
    _dept(client, "PHY", "A101")
    _dept(client, "CHEM", "A102")
    # PHY 一张待签收、一张已签收
    active_slip = client.post("/api/deliveries", json={"bag_no": "BAG-30", "dept_code": "PHY"}).json()
    signed = client.post("/api/deliveries", json={"bag_no": "BAG-31", "dept_code": "PHY"}).json()
    sign_resp = client.post(
        "/api/deliveries/sign",
        json={"tracking_no": signed["tracking_no"], "actual_door": "A101"},
    ).json()

    # 只改 CHEM，PHY 门牌不变：PHY 的待签单不受影响，无撤单
    r = client.post(
        "/api/departments/door-changes",
        json={"changes": [{"code": "CHEM", "door": "B202"}], "mode": "force"},
    )
    assert r.status_code == 200
    assert r.json()["cancelled_deliveries"] == []

    # 门牌没变的待签单照常签收
    r = client.post(
        "/api/deliveries/sign",
        json={"tracking_no": active_slip["tracking_no"], "actual_door": "A101"},
    )
    assert r.status_code == 200 and r.json()["result"] == "signed"

    # 已签单在改址后重报，仍给原回执
    r = client.post(
        "/api/departments/door-changes",
        json={"changes": [{"code": "PHY", "door": "B201"}], "mode": "force"},
    )
    assert r.status_code == 200  # 已签单不受影响
    r = client.post(
        "/api/deliveries/sign",
        json={"tracking_no": signed["tracking_no"], "actual_door": "A101"},
    )
    assert r.status_code == 200
    assert r.json()["result"] == "already_signed"
    assert r.json()["receipt"]["receipt_no"] == sign_resp["receipt"]["receipt_no"]


# ---------- 整批互换（swap）场景 ----------


def test_swap_doors_between_two_departments(client):
    _dept(client, "PHY", "A101")
    _dept(client, "CHEM", "A102")
    r = client.post(
        "/api/departments/door-changes",
        json={"changes": [{"code": "PHY", "door": "A102"}, {"code": "CHEM", "door": "A101"}], "mode": "force"},
    )
    assert r.status_code == 200
    depts = {d["code"]: d["door"] for d in client.get("/api/departments").json()}
    assert depts == {"PHY": "A102", "CHEM": "A101"}


# ---------- 404 与列表过滤 ----------


def test_missing_entities_and_filters(client):
    assert client.post("/api/deliveries", json={"bag_no": "X", "dept_code": "NOPE"}).status_code == 404
    assert client.get("/api/deliveries/DNNOTEXIST").status_code == 404
    assert client.post(
        "/api/deliveries/sign", json={"tracking_no": "DNNOTEXIST", "actual_door": "A1"}
    ).status_code == 404

    _dept(client, "PHY", "A101")
    client.post("/api/deliveries", json={"bag_no": "BAG-9", "dept_code": "PHY"})
    r = client.get("/api/deliveries", params={"status": "active"})
    assert r.status_code == 200 and len(r.json()) == 1
    r = client.get("/api/deliveries", params={"status": "cancelled"})
    assert r.json() == []
    r = client.get("/api/deliveries", params={"status": "bad"})
    assert r.status_code == 400
