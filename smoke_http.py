"""真实 HTTP 冒烟：两条方法分支、待复查、交卷冻结、草稿、并发冲突。"""
import json
import sys
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8077"


def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def emap(method):
    return {e["blank_id"]: e for e in method["entries"]}


def fill(mid, bid, card, rev):
    s, m = call("POST", f"/api/methods/{mid}/fill",
                {"blank_id": bid, "card": card, "expected_revision": rev})
    assert s == 200, m
    return m


def confirm(mid, bids, rev, updates=None):
    body = {"blank_ids": bids, "expected_revision": rev}
    if updates:
        body["updates"] = updates
    s, m = call("POST", f"/api/methods/{mid}/confirm", body)
    assert s == 200, m
    return m


def main():
    _, ws_list = call("GET", "/api/worksheets")
    ws_id = ws_list["worksheets"][0]["id"]

    s, att = call("POST", f"/api/worksheets/{ws_id}/attempts", {"student": "演示学生"})
    assert s == 201
    mid = att["methods"][0]["id"]
    print("1) 题单尝试已创建，根方法:", mid)

    # 方法甲：k=2
    rev = 1
    for bid, card in [("num", "1"), ("den", "2"), ("k", "2")]:
        rev = fill(mid, bid, card, rev)["revision"]
        rev = confirm(mid, [bid], rev)["revision"]
    rev = fill(mid, "eq_num", "2", rev)["revision"]
    rev = fill(mid, "eq_den", "4", rev)["revision"]
    rev = confirm(mid, ["eq_num", "eq_den"], rev)["revision"]
    rev = fill(mid, "conclusion", "2/4", rev)["revision"]
    rev = confirm(mid, ["conclusion"], rev)["revision"]
    s, m = call("POST", f"/api/methods/{mid}/submit", {"expected_revision": rev})
    assert s == 200
    print("2) 方法甲（同乘2）已交卷:", emap(m)["conclusion"]["value"], "状态", m["status"])

    # 冻结后写入被拒
    s, err = call("POST", f"/api/methods/{mid}/fill",
                  {"blank_id": "num", "card": "2", "expected_revision": m["revision"]})
    assert s == 409 and err["error"]["code"] == "method_frozen"
    print("3) 冻结方法写入被拒:", err["error"]["code"])

    # 从已交卷分草稿（方法乙：k=3）
    s, draft = call("POST", f"/api/methods/{mid}/branch",
                    {"name": "方法乙草稿（同乘3）", "source_blank_id": "k",
                     "expected_revision": m["revision"], "as_draft": True})
    assert s == 201 and draft["is_draft"] is True
    did = draft["id"]
    drev = 1
    drev = fill(did, "k", "3", drev)["revision"]
    d = call("GET", f"/api/methods/{did}")[1]
    assert emap(d)["eq_num"]["state"] == "review"
    print("4) 草稿中改 k=3，下游转待复查（原答保留）:",
          {b: (emap(d)[b]["state"], emap(d)[b]["value"]) for b in ("eq_num", "eq_den")})
    drev = confirm(did, ["k"], drev)["revision"]
    drev = fill(did, "eq_num", "3", drev)["revision"]
    drev = fill(did, "eq_den", "6", drev)["revision"]
    drev = confirm(did, ["eq_num", "eq_den"], drev)["revision"]
    drev = fill(did, "conclusion", "3/6", drev)["revision"]
    drev = confirm(did, ["conclusion"], drev)["revision"]
    s, dsub = call("POST", f"/api/methods/{did}/submit", {"expected_revision": drev})
    assert s == 200
    print("5) 方法乙草稿已交卷:", emap(dsub)["conclusion"]["value"])

    # 原交卷内容未变
    orig = call("GET", f"/api/methods/{mid}")[1]
    snap = call("GET", f"/api/methods/{mid}/submission")[1]["snapshot"]
    assert orig["status"] == "submitted"
    assert {e["blank_id"]: e["value"] for e in snap["entries"]}["conclusion"] == "2/4"
    print("6) 原交卷快照保持 2/4，未被草稿污染")

    # 兄弟可见不可引用：新开一个尝试验证跨方法隔离
    s, att2 = call("POST", f"/api/worksheets/{ws_id}/attempts", {"student": "演示学生二"})
    a2 = att2["methods"][0]["id"]
    r2 = 1
    r2 = fill(a2, "num", "1", r2)["revision"]
    r2 = confirm(a2, ["num"], r2)["revision"]
    s, br = call("POST", f"/api/methods/{a2}/branch",
                 {"name": "兄弟方法", "source_blank_id": "num", "expected_revision": r2})
    assert s == 201
    bid2 = br["id"]
    br2 = fill(bid2, "den", "2", 1)["revision"]
    confirm(bid2, ["den"], br2)
    # 父方法引用不到兄弟方法确认的 den
    r2 = fill(a2, "k", "2", r2)["revision"]
    r2 = confirm(a2, ["k"], r2)["revision"]
    r2 = fill(a2, "eq_den", "4", r2)["revision"]
    s, err = call("POST", f"/api/methods/{a2}/confirm",
                  {"blank_ids": ["eq_den"], "expected_revision": r2})
    assert s == 409 and err["error"]["code"] == "ungrounded_confirmation"
    print("7) 兄弟方法的确认不可跨方法引用:", err["error"]["code"])

    # 并发：陈旧 revision 冲突
    s, first = call("POST", f"/api/methods/{a2}/fill",
                    {"blank_id": "den", "card": "2", "expected_revision": r2})
    assert s == 200
    s, err = call("POST", f"/api/methods/{a2}/fill",
                  {"blank_id": "den", "card": "1", "expected_revision": r2})
    assert s == 409 and err["error"]["code"] == "revision_conflict"
    print("8) 陈旧 revision 写入被拒:", err["error"]["code"])

    # 有限集合：自由文本被拒
    s, err = call("POST", f"/api/methods/{a2}/fill",
                  {"blank_id": "num", "card": "随便写的一句话", "expected_revision": first["revision"]})
    assert s == 409 and "允许集合" in err["error"]["message"]
    print("9) 非卡片自由文本被拒（不识别自然语言）")

    print("\n全部冒烟检查通过 ✔")


if __name__ == "__main__":
    main()
