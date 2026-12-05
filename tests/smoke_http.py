"""真实 HTTP 冒烟：起 uvicorn 后用 curl 等价流程验证全链路。"""
import json
import urllib.request
import urllib.error

BASE = "http://127.0.0.1:8000"
ok = True


def call(method, path, body=None, expect=None):
    global ok
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as r:
            code, payload = r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        code, payload = e.code, json.loads(e.read() or b"null")
    mark = "✓" if expect is None or code == expect else "✗"
    if expect is not None and code != expect:
        ok = False
    print(f"{mark} {method} {path} -> {code}")
    return code, payload


# 1. 登记两个部门
call("POST", "/api/departments", {"code": "PHY", "name": "物理系", "door": "A101"}, 201)
call("POST", "/api/departments", {"code": "CHEM", "name": "化学系", "door": "A102"}, 201)
call("POST", "/api/departments", {"code": "DUP", "name": "重号", "door": "A101"}, 409)

# 2. 开单（袋号 BAG-1）
_, slip = call("POST", "/api/deliveries", {"bag_no": "BAG-1", "dept_code": "PHY"}, 201)
dn = slip["tracking_no"]
assert slip["door_on_slip"] == "A101"

# 3. 错门牌拒签 -> 对门牌签收 -> 重报幂等
call("POST", "/api/deliveries/sign", {"tracking_no": dn, "actual_door": "A999"}, 409)
_, sign1 = call("POST", "/api/deliveries/sign", {"tracking_no": dn, "actual_door": "A101"}, 200)
assert sign1["result"] == "signed"
_, sign2 = call("POST", "/api/deliveries/sign", {"tracking_no": dn, "actual_door": "A101"}, 200)
assert sign2["result"] == "already_signed"
assert sign2["receipt"]["receipt_no"] == sign1["receipt"]["receipt_no"]
print("  幂等回执号一致:", sign2["receipt"]["receipt_no"])

# 4. 已签收袋不能再开单
call("POST", "/api/deliveries", {"bag_no": "BAG-1", "dept_code": "PHY"}, 409)

# 5. 开第二张单（待签收），改址预览 + hold 暂缓
_, slip2 = call("POST", "/api/deliveries", {"bag_no": "BAG-2", "dept_code": "CHEM"}, 201)
dn2 = slip2["tracking_no"]
_, preview = call("POST", "/api/departments/door-changes/preview",
                  {"changes": [{"code": "CHEM", "door": "B202"}]}, 200)
assert [a["tracking_no"] for a in preview["affected_active_deliveries"]] == [dn2]
call("POST", "/api/departments/door-changes",
     {"changes": [{"code": "CHEM", "door": "B202"}], "mode": "hold"}, 409)

# 6. 重号整批退回（互换写成同号）
call("POST", "/api/departments/door-changes",
     {"changes": [{"code": "PHY", "door": "X1"}, {"code": "CHEM", "door": "X1"}], "mode": "force"}, 409)
_, depts = call("GET", "/api/departments")
assert {d["code"]: d["door"] for d in depts} == {"PHY": "A101", "CHEM": "A102"}, depts
print("  重号退回后门牌不变")

# 7. force 改址 + 撤单；旧单拒签；凭原袋号重开新门牌
_, res = call("POST", "/api/departments/door-changes",
              {"changes": [{"code": "CHEM", "door": "B202"}], "mode": "force"}, 200)
assert res["cancelled_deliveries"] == [dn2]
call("POST", "/api/deliveries/sign", {"tracking_no": dn2, "actual_door": "A102"}, 409)
_, new_slip = call("POST", "/api/deliveries", {"bag_no": "BAG-2", "dept_code": "CHEM"}, 201)
assert new_slip["door_on_slip"] == "B202", new_slip
call("POST", "/api/deliveries/sign",
     {"tracking_no": new_slip["tracking_no"], "actual_door": "B202"}, 200)

# 8. 袋号历史
_, hist = call("GET", "/api/bags/BAG-2")
assert [d["status"] for d in hist["deliveries"]] == ["cancelled", "signed"]
assert hist["latest_receipt"]["actual_door"] == "B202"

# 9. 正常互换两个部门门牌：PHY=A101/CHEM=B202 -> PHY=B202/CHEM=A101，无重号
_, swap = call("POST", "/api/departments/door-changes",
               {"changes": [{"code": "PHY", "door": "B202"}, {"code": "CHEM", "door": "A101"}], "mode": "force"}, 200)
print("  互换结果:", {d["code"]: d["door"] for d in swap["updated_departments"]})

print("\n全部断言通过" if ok else "\n存在失败用例")
raise SystemExit(0 if ok else 1)
