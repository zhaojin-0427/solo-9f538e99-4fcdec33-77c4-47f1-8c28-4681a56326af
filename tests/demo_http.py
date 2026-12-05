"""真实 HTTP 全流程演示与自测（仅用标准库）。

对一个已经启动的服务运行题目三条主线：
  A. 两个寄件点同印 018 -> 两个独立袋 -> 各自开单、各自签收；
  B. 门牌改址 force 撤单 -> 凭寄件点+印号 / 收发室贴号重开 -> 签收 -> 换单链可查；
  C. 旧袋补记寄件点+印号 -> 按新标识找到原投递单/换单记录/回执；
     补记与新袋开单争用同号 -> 先办成者得，败方 409 且原记录保留。

用法：
    python tests/demo_http.py                 # 默认 http://127.0.0.1:8000
    BASE=http://127.0.0.1:8000 python tests/demo_http.py
在 Docker Compose 的 demo profile 中由容器以 BASE=http://mailroom:8000 运行。

建议对全新数据库运行（compose: docker compose down -v 后 up）。
若服务的卷里已有 app.legacy_seed 写入的 BAG-LEG-018 旧卷数据，
脚本会额外校验“真实旧 schema 卷”的迁移、补记与冲突分支。
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

BASE = os.environ.get("BASE", "http://127.0.0.1:8000").rstrip("/")

failures: list[str] = []
checks = 0


def check(cond: bool, label: str) -> None:
    global checks
    checks += 1
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {label}")
    if not cond:
        failures.append(label)


def call(method: str, path: str, body=None, expect=None):
    url = BASE + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            code = r.status
            payload = json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        code = e.code
        raw = e.read() or b"null"
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"detail": raw.decode(errors="replace")}
    if expect is not None:
        check(code == expect, f"{method} {path} -> {code} (期望 {expect})")
    else:
        print(f"  -- {method} {path} -> {code}")
    return code, payload


def wait_ready(timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(BASE + "/", timeout=3) as r:
                if r.status == 200:
                    print(f"服务就绪：{BASE} ({json.loads(r.read())['service']})")
                    return
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.5)
    raise SystemExit(f"服务在 {timeout}s 内未就绪：{last}")


def section(title: str) -> None:
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def build_chain_via_legacy_api(bag_no: str, dept: str, old_door: str, new_door: str):
    """用 v1 兼容的 {bag_no, dept_code} 开单，再改址撤单、原袋号重开、签收。"""
    _, slip = call("POST", "/api/deliveries", {"bag_no": bag_no, "dept_code": dept}, 201)
    old_dn = slip["tracking_no"]
    _, ch = call(
        "POST", "/api/departments/door-changes",
        {"changes": [{"code": dept, "door": new_door}], "mode": "force"}, 200,
    )
    check(ch["cancelled_deliveries"] == [old_dn], f"{bag_no} 旧单 {old_dn} 被改址撤销")
    _, new_slip = call("POST", "/api/deliveries", {"bag_no": bag_no, "dept_code": dept}, 201)
    check(new_slip["door_on_slip"] == new_door, f"{bag_no} 重开新单快照新门牌 {new_door}")
    _, sign = call(
        "POST", "/api/deliveries/sign",
        {"tracking_no": new_slip["tracking_no"], "actual_door": new_door}, 200,
    )
    check(sign["result"] == "signed", f"{bag_no} 新单按 {new_door} 签收")
    return old_dn, new_slip["tracking_no"], sign["receipt"]["receipt_no"]


def main() -> int:
    wait_ready()

    # 探测是否为 legacy_seed 构造的真实旧卷
    code, legacy_hero = call("GET", "/api/bags/BAG-LEG-018")
    seeded_legacy = code == 200
    print(f"  检测旧卷种子 BAG-LEG-018：{'存在（迁移分支）' if seeded_legacy else '不存在（脚本内模拟旧袋）'}")

    # ---------------- 基础部门 ----------------
    section("准备：登记两个收件部门")
    call("POST", "/api/departments",
         {"code": "DEMO-PHY", "name": "演示物理系", "door": "D101"}, 201)
    call("POST", "/api/departments",
         {"code": "DEMO-CHEM", "name": "演示化学系", "door": "D102"}, 201)

    # ---------------- 主线 A：同印号 018，两个寄件点分开投递 ----------------
    section("A. 两个寄件点都送来印着 018 的袋子 —— 分开登记、分别签收")
    _, east = call("POST", "/api/bags", {
        "sender_code": "DEMO-EAST", "sender_name": "东区寄件点",
        "printed_no": "018", "dept_code": "DEMO-PHY",
    }, 201)
    _, west = call("POST", "/api/bags", {
        "sender_code": "DEMO-WEST", "sender_name": "西区寄件点",
        "printed_no": "018", "dept_code": "DEMO-CHEM",
    }, 201)
    check(east["bag"]["bag_no"] != west["bag"]["bag_no"],
          f"同印号不同寄件点 => 不同袋：{east['bag']['bag_no']} vs {west['bag']['bag_no']}")
    dn_e = east["delivery"]["tracking_no"]
    dn_w = west["delivery"]["tracking_no"]
    print(f"  东区(DEMO-EAST/018) 袋={east['bag']['bag_no']} 首单={dn_e} 门牌={east['delivery']['door_on_slip']}")
    print(f"  西区(DEMO-WEST/018) 袋={west['bag']['bag_no']} 首单={dn_w} 门牌={west['delivery']['door_on_slip']}")

    call("POST", "/api/deliveries/sign", {"tracking_no": dn_e, "actual_door": "D999"}, 409)
    _, sign_e = call("POST", "/api/deliveries/sign",
                     {"tracking_no": dn_e, "actual_door": "D101"}, 200)
    _, sign_w = call("POST", "/api/deliveries/sign",
                     {"tracking_no": dn_w, "actual_door": "D102"}, 200)
    check(sign_e["result"] == "signed" and sign_w["result"] == "signed", "两个 018 袋各自签收成功")
    rc_e, rc_w = sign_e["receipt"]["receipt_no"], sign_w["receipt"]["receipt_no"]
    check(rc_e != rc_w, f"回执互不相同：{rc_e} / {rc_w}")

    _, again = call("POST", "/api/deliveries/sign",
                    {"tracking_no": dn_e, "actual_door": "D101"}, 200)
    check(again["result"] == "already_signed" and again["receipt"]["receipt_no"] == rc_e,
          "已签收单重报幂等返回原回执")

    _, h_e = call("GET", "/api/bags/by-label?sender_code=DEMO-EAST&printed_no=018")
    _, h_w = call("GET", "/api/bags/by-label?sender_code=DEMO-WEST&printed_no=018")
    check(h_e["bag_no"] == east["bag"]["bag_no"] and h_e["latest_receipt"]["receipt_no"] == rc_e,
          "按 东区+018 查到东区袋与回执，不串袋")
    check(h_w["bag_no"] == west["bag"]["bag_no"] and h_w["latest_receipt"]["receipt_no"] == rc_w,
          "按 西区+018 查到西区袋与回执，不串袋")

    _, conflict = call("POST", "/api/bags",
                       {"sender_code": "DEMO-EAST", "printed_no": "018", "dept_code": "DEMO-PHY"}, 409)
    check(conflict.get("conflict", {}).get("reason") == "label_taken",
          "重复登记同一 寄件点+印号 => 409 label_taken")
    _, conflict2 = call("POST", "/api/deliveries",
                         {"sender_code": "DEMO-EAST", "printed_no": "018", "dept_code": "DEMO-PHY"}, 409)
    check(conflict2.get("conflict", {}).get("reason") == "bag_already_signed",
          "已签收的 018 袋不能再开单（每袋最多签收一次）")

    # ---------------- 主线 B：改址重开（标签 + 贴号两种方式） ----------------
    section("B. 改址重开：force 撤单后凭标签/贴号重开，换单链可查")
    _, north = call("POST", "/api/bags", {
        "sender_code": "DEMO-NORTH", "printed_no": "020", "dept_code": "DEMO-PHY",
    }, 201)
    _, south = call("POST", "/api/bags", {
        "sender_code": "DEMO-SOUTH", "printed_no": "021", "dept_code": "DEMO-CHEM",
    }, 201)
    no_n, dn_n_old = north["bag"]["bag_no"], north["delivery"]["tracking_no"]
    no_s, dn_s_old = south["bag"]["bag_no"], south["delivery"]["tracking_no"]
    call("POST", f"/api/bags/{no_n}/stickers", {"room_sticker_no": "DEMO-RM-001"}, 200)
    call("POST", f"/api/bags/{no_s}/stickers", {"room_sticker_no": "DEMO-RM-002"}, 200)
    _, dup_sticker = call("POST", f"/api/bags/{no_n}/stickers",
                          {"room_sticker_no": "DEMO-RM-002"}, 409)
    # no_n 已有 RM-001，贴 RM-002 会先命中“已贴号”保护；改用无贴号的新袋验证贴号唯一
    _, bare = call("POST", "/api/bags", {"sender_code": "DEMO-BARE", "printed_no": "030"}, 201)
    _, dup_sticker2 = call("POST", f"/api/bags/{bare['bag']['bag_no']}/stickers",
                           {"room_sticker_no": "DEMO-RM-001"}, 409)
    check(dup_sticker2.get("conflict", {}).get("reason") == "sticker_taken", "收发室贴号全局唯一")

    _, preview = call("POST", "/api/departments/door-changes/preview",
                      {"changes": [{"code": "DEMO-PHY", "door": "D201"}]}, 200)
    aff = [a["tracking_no"] for a in preview["affected_active_deliveries"]]
    check(dn_n_old in aff, f"预览列出受影响单 {dn_n_old}（含袋身份）")

    _, ch1 = call("POST", "/api/departments/door-changes",
                  {"changes": [{"code": "DEMO-PHY", "door": "D201"}], "mode": "force"}, 200)
    check(ch1["cancelled_deliveries"] == [dn_n_old], "DEMO-PHY 改址 D101->D201，旧单撤销")
    call("POST", "/api/deliveries/sign",
         {"tracking_no": dn_n_old, "actual_door": "D101"}, 409)

    # 方式一：保留原标签，每次报寄件点+印号重开
    _, reopen_n = call("POST", "/api/deliveries",
                       {"sender_code": "DEMO-NORTH", "printed_no": "020", "dept_code": "DEMO-PHY"}, 201)
    check(reopen_n["door_on_slip"] == "D201" and reopen_n["bag_no"] == no_n,
          "凭 寄件点+印号 重开：同袋、新单快照新门牌 D201")
    _, sign_n = call("POST", "/api/deliveries/sign",
                     {"tracking_no": reopen_n["tracking_no"], "actual_door": "D201"}, 200)
    check(sign_n["result"] == "signed", "重开新单按新门牌签收")
    _, hn = call("GET", "/api/bags/by-label?sender_code=DEMO-NORTH&printed_no=020")
    check([d["status"] for d in hn["deliveries"]] == ["cancelled", "signed"],
          "标签查袋：换单链 [cancelled, signed]")
    check(hn["deliveries"][0]["superseded_by"] == reopen_n["tracking_no"], "旧单 superseded_by 指向新单")
    check(hn["latest_receipt"]["actual_door"] == "D201", "最新回执为新门牌 D201")
    _, hn_sticker = call("GET", "/api/bags/by-sticker?room_sticker_no=DEMO-RM-001")
    check(hn_sticker["bag_no"] == no_n and
          [d["tracking_no"] for d in hn_sticker["deliveries"]] == [dn_n_old, reopen_n["tracking_no"]],
          "凭收发室贴号 DEMO-RM-001 查到同一换单链")

    # 方式二：DEMO-CHEM 改址后直接凭贴号重开
    _, ch2 = call("POST", "/api/departments/door-changes",
                  {"changes": [{"code": "DEMO-CHEM", "door": "D202"}], "mode": "force"}, 200)
    check(ch2["cancelled_deliveries"] == [dn_s_old], "DEMO-CHEM 改址 D102->D202，旧单撤销")
    _, reopen_s = call("POST", "/api/deliveries",
                        {"room_sticker_no": "DEMO-RM-002", "dept_code": "DEMO-CHEM"}, 201)
    check(reopen_s["door_on_slip"] == "D202" and reopen_s["bag_no"] == no_s,
          "凭收发室贴号 DEMO-RM-002 重开：同袋、新门牌 D202")
    call("POST", "/api/deliveries/sign",
         {"tracking_no": reopen_s["tracking_no"], "actual_door": "D202"}, 200)
    _, hs = call("GET", "/api/bags/by-sticker?room_sticker_no=DEMO-RM-002")
    check([d["status"] for d in hs["deliveries"]] == ["cancelled", "signed"],
          "贴号查袋：换单链 [cancelled, signed]")

    # ---------------- 主线 C：旧袋补记 + 冲突 ----------------
    section("C. 原 SQLite 卷旧袋补记寄件点；补记 vs 新袋开单争用同号")
    # 争用方向演示统一使用 DEMO-LEG 部门（两种分支都需要）
    call("POST", "/api/departments",
         {"code": "DEMO-LEG", "name": "演示旧袋科", "door": "L101"}, 201)
    if seeded_legacy:
        print("  -- 真实旧 schema 卷分支：校验 legacy_seed 写入的 BAG-LEG-018")
        check([d["tracking_no"] for d in legacy_hero["deliveries"]] == ["DN-LEG-001", "DN-LEG-002"],
              "迁移后旧袋原投递单/换单链仍在")
        check(legacy_hero["deliveries"][0]["status"] == "cancelled" and
              legacy_hero["deliveries"][0]["superseded_by"] == "DN-LEG-002",
              "旧换单链撤销关系保留")
        check(legacy_hero["latest_receipt"]["receipt_no"] == "RC-LEG-002", "旧回执可查")
        _, sign_wait = call("POST", "/api/deliveries/sign",
                            {"tracking_no": "DN-LEG-W1", "actual_door": "A102"}, 200)
        check(sign_wait["result"] == "signed", "旧卷待签袋凭原单号仍可签收")
        _, bf = call("POST", "/api/bags/backfill",
                     {"bag_no": "BAG-LEG-018", "sender_code": "S-LEG", "printed_no": "018"}, 200)
        check(bf["origin"] == "backfill", "BAG-LEG-018 补记成功，来源标记 backfill")
        _, hl = call("GET", "/api/bags/by-label?sender_code=S-LEG&printed_no=018")
        check([d["tracking_no"] for d in hl["deliveries"]] == ["DN-LEG-001", "DN-LEG-002"] and
              hl["latest_receipt"]["receipt_no"] == "RC-LEG-002",
              "按补记标识找到原投递单、换单记录和回执")
        _, cfl = call("POST", "/api/bags",
                      {"sender_code": "S-LEG", "printed_no": "018", "dept_code": "PHY"}, 409)
        check(cfl.get("conflict", {}).get("existing_bag_no") == "BAG-LEG-018",
              "补记已先取得 S-LEG/018，新袋开单报冲突且指向原袋")
    else:
        print("  -- 脚本内模拟旧卷：用 v1 兼容接口造一条带换单链的旧袋")
        old_dn, new_dn, rc_no = build_chain_via_legacy_api(
            "BAG-DEMO-LEG-018", "DEMO-LEG", "L101", "L202")
        _, bf = call("POST", "/api/bags/backfill",
                     {"bag_no": "BAG-DEMO-LEG-018", "sender_code": "DEMO-LEG-S",
                      "printed_no": "018", "sender_name": "旧卷寄件点"}, 200)
        check(bf["origin"] == "backfill", "旧袋补记寄件点+印号成功")
        _, hl = call("GET", "/api/bags/by-label?sender_code=DEMO-LEG-S&printed_no=018")
        check([d["tracking_no"] for d in hl["deliveries"]] == [old_dn, new_dn] and
              hl["latest_receipt"]["receipt_no"] == rc_no,
              "按补记后的标识找到原投递单、换单记录和回执")
        _, cfl = call("POST", "/api/bags",
                      {"sender_code": "DEMO-LEG-S", "printed_no": "018", "dept_code": "DEMO-LEG"}, 409)
        check(cfl.get("conflict", {}).get("reason") == "label_taken" and
              cfl["conflict"]["existing_bag_no"] == "BAG-DEMO-LEG-018",
              "补记与新袋争用：补记先成，新袋报冲突，原记录保留")

    # 争用方向一：新袋开单先办成，补记另一方冲突
    print("  -- 争用方向 1：新袋开单先取得 (DEMO-CONT-A,077)，补记失败")
    call("POST", "/api/deliveries", {"bag_no": "BAG-DEMO-CONT-A", "dept_code": "DEMO-LEG"}, 201)
    _, new_a = call("POST", "/api/bags",
                    {"sender_code": "DEMO-CONT-A", "printed_no": "077", "dept_code": "DEMO-LEG"}, 201)
    _, bf_a = call("POST", "/api/bags/backfill",
                   {"bag_no": "BAG-DEMO-CONT-A", "sender_code": "DEMO-CONT-A", "printed_no": "077"}, 409)
    check(bf_a.get("conflict", {}).get("reason") == "label_taken" and
          bf_a["conflict"]["existing_bag_no"] == new_a["bag"]["bag_no"],
          "补记报冲突并指向先办成的新袋")
    _, old_a = call("GET", "/api/bags/BAG-DEMO-CONT-A")
    check(old_a["sender_code"] is None and old_a["deliveries"][0]["status"] == "active",
          "败方旧袋补记未生效，原记录保留")

    # 争用方向二：补记先办成，新袋开单另一方冲突
    print("  -- 争用方向 2：补记先取得 (DEMO-CONT-B,078)，新袋开单失败")
    call("POST", "/api/deliveries", {"bag_no": "BAG-DEMO-CONT-B", "dept_code": "DEMO-LEG"}, 201)
    _, bf_b = call("POST", "/api/bags/backfill",
                   {"bag_no": "BAG-DEMO-CONT-B", "sender_code": "DEMO-CONT-B", "printed_no": "078"}, 200)
    check(bf_b["bag_no"] == "BAG-DEMO-CONT-B", "补记成功取得标识")
    _, new_b = call("POST", "/api/bags",
                    {"sender_code": "DEMO-CONT-B", "printed_no": "078", "dept_code": "DEMO-LEG"}, 409)
    check(new_b.get("conflict", {}).get("existing_bag_no") == "BAG-DEMO-CONT-B",
          "新袋开单报冲突并指向先办成的补记旧袋")
    _, list_b = call("GET", "/api/bags?sender_code=DEMO-CONT-B&printed_no=078")
    check(len(list_b) == 1 and list_b[0]["bag_no"] == "BAG-DEMO-CONT-B",
          "该标识下仍只有补记袋一个，未产生重复袋")

    # ---------------- 汇总 ----------------
    section(f"结果：{checks - len(failures)}/{checks} 项断言通过")
    if failures:
        print("失败项：")
        for f in failures:
            print("  -", f)
        return 1
    print("全部 HTTP 演示断言通过 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
