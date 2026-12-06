"""叠裁页端到端：标注 → 共用裁位出单 → 旧单退回 → 凭单领纸 → 后续排除。

全部通过 Flask test client 走真实路由 + SQLite，与网页操作同一条路径。
"""
import sqlite3

import pytest

from printshop import create_app


DIM_FORM = {
    "paper_w": "300.0", "paper_h": "200.0",
    "finish_w": "200.0", "finish_h": "150.0",
}

# 与 tests/test_cutting.py 的手工场景一致（毫米字符串）
ANNOTATIONS = {
    # sheet_id: (art, d1, d2)，每项为 (x,y,w,h) 毫米字符串
    1: (("100.0", "70.0", "120.0", "90.0"), ("0.0", "10.0", "20.0", "20.0"), None),
    2: (("120.0", "80.0", "100.0", "80.0"), ("120.0", "0.0", "40.0", "10.0"), None),
    3: (("80.0", "60.0", "140.0", "100.0"), None, None),
    4: (("0.0", "0.0", "250.0", "100.0"), None, None),  # 图文框宽超成品
}


@pytest.fixture()
def app(tmp_path):
    app = create_app({"TESTING": True, "DATABASE": str(tmp_path / "cut.db")})
    yield app


@pytest.fixture()
def client(app):
    return app.test_client()


def db_connect(app):
    conn = sqlite3.connect(app.config["DATABASE"])
    conn.row_factory = sqlite3.Row
    return conn


def create_done_job(client, n=4):
    """建一个 n 张纸全部已印完（应印==已印）的作业。"""
    data = {"current_plate": "青"}
    for i in range(1, 7):
        if i <= n:
            data[f"paper_{i}"] = f"p{i}"
            data[f"should_{i}"] = "A"
            data[f"printed_{i}"] = "A"
        else:
            data[f"paper_{i}"] = f"p{i}"
            data[f"should_{i}"] = ""
            data[f"printed_{i}"] = ""
    resp = client.post("/create", data=data, follow_redirects=True)
    assert resp.status_code == 200
    return resp


def annotate(client, sheet_id, art, d1=None, d2=None, action="save"):
    data = {"sheet_id": str(sheet_id), "action": action}
    for prefix, rect in (("art", art), ("d1", d1), ("d2", d2)):
        if rect is None:
            continue
        for k, v in zip(("x", "y", "w", "h"), rect):
            data[f"{prefix}_{k}"] = v
    return client.post("/cut/annotate", data=data, follow_redirects=True)


def post_plan(client, dims=None):
    return client.post("/cut/plan", data=dims or DIM_FORM, follow_redirects=True)


def get_orders(app):
    conn = db_connect(app)
    rows = conn.execute("SELECT * FROM cut_order ORDER BY id").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_sheets(app):
    conn = db_connect(app)
    rows = conn.execute(
        "SELECT id, paper_no, status, cut_status, cut_order_id "
        "FROM sheet ORDER BY id"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def test_cut_page_redirects_to_setup_without_job(client):
    resp = client.get("/cut")
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/setup")


def test_full_shared_cut_return_and_claim_flow(client, app):
    create_done_job(client, n=4)

    page = client.get("/cut").get_data(as_text=True)
    assert "叠裁台" in page and "0.1 毫米" in page

    # 先提交尺寸（此时还没有标注）：保存尺寸并提示无纸可裁，不生成裁单
    resp = post_plan(client)
    assert "无纸可裁" in resp.get_data(as_text=True)
    assert get_orders(app) == []

    # 逐张标注
    for sheet_id, (art, d1, d2) in ANNOTATIONS.items():
        resp = annotate(client, sheet_id, art, d1, d2)
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert "标注已保存" in resp.get_data(as_text=True)

    # 预览：共用裁位 (20.0, 10.0)mm，3 张
    page = client.get("/cut").get_data(as_text=True)
    assert "x = 20.0 mm" in page and "y = 10.0 mm" in page
    assert "最多可同时裁" in page and ">3<" in page
    assert "p1、p2、p3" in page
    preview_line = page.split("入选纸号")[1].split("</p>")[0]
    assert "p4" not in preview_line

    # 出单
    resp = post_plan(client)
    text = resp.get_data(as_text=True)
    assert "裁单 #1 已出" in text
    assert "x=20.0 mm" in text and "y=10.0 mm" in text
    assert "p1、p2、p3" in text

    orders = get_orders(app)
    assert len(orders) == 1
    o1 = orders[0]
    assert o1["status"] == "issued"
    assert (o1["cut_x"], o1["cut_y"]) == (200, 100)
    assert o1["paper_nos"] == "p1,p2,p3"
    assert o1["fingerprint"] and len(o1["fingerprint"]) == 16

    # 待领单卡片与领纸按钮在页面上
    page = client.get("/cut").get_data(as_text=True)
    assert "裁单 #1" in page and "凭单领纸" in page
    assert 'action="/cut/order/1/claim"' in page

    # —— 旧单退回路径一：修改 p3 标注（变化即退回，纸张状态不变）——
    sheets_before = get_sheets(app)
    resp = annotate(client, 3, ("80.0", "60.0", "140.0", "101.0"))  # 高 100→101
    text = resp.get_data(as_text=True)
    assert "裁单 #1 已退回" in text
    assert "标注发生变化" in text
    orders = get_orders(app)
    assert orders[0]["status"] == "returned"
    assert "变化" in orders[0]["return_reason"]
    assert get_sheets(app) == sheets_before, "退回旧单不得改动纸张领纸状态"

    page = client.get("/cut").get_data(as_text=True)
    assert "已退回" in page and "旧单退回" in page

    # 按新标注重新出单：新共用裁位 y 下界升到 11.0mm
    resp = post_plan(client)
    assert "裁单 #2 已出" in resp.get_data(as_text=True)
    orders = get_orders(app)
    assert [o["seq_no"] for o in orders] == [1, 2]
    o2 = orders[1]
    assert o2["status"] == "issued"
    assert (o2["cut_x"], o2["cut_y"]) == (200, 110)
    assert o2["paper_nos"] == "p1,p2,p3"

    # —— 凭单领纸：整叠三张记为已领 ——
    resp = client.post("/cut/order/2/claim", follow_redirects=True)
    text = resp.get_data(as_text=True)
    assert "领纸成功" in text and "整叠 3 张" in text
    assert "p1、p2、p3" in text

    sheets = {s["paper_no"]: s for s in get_sheets(app)}
    for p in ("p1", "p2", "p3"):
        assert sheets[p]["cut_status"] == "claimed"
        assert sheets[p]["cut_order_id"] == o2["id"]
    assert sheets["p4"]["cut_status"] == "available"

    orders = get_orders(app)
    assert orders[1]["status"] == "claimed"
    assert orders[1]["claimed_at"]

    # 重复领纸被拒
    resp = client.post("/cut/order/2/claim", follow_redirects=True)
    assert "不能重复领纸" in resp.get_data(as_text=True)

    # 后续出单不再选已领纸：只剩 p4，而 p4 图文框超成品 → 无纸可裁
    resp = post_plan(client)
    assert "无纸可裁" in resp.get_data(as_text=True)
    assert len(get_orders(app)) == 2, "无纸可裁时不得生成新裁单"
    page = client.get("/cut").get_data(as_text=True)
    assert "已领（整叠）" in page
    assert "当前没有待领裁单" in page


def test_stale_order_claim_is_rejected_after_external_change(client, app):
    """绕过页面核对直接改标注后领旧单：领纸接口必须按指纹退回旧单。"""
    create_done_job(client, n=2)
    annotate(client, 1, ("10.0", "10.0", "50.0", "50.0"))
    annotate(client, 2, ("20.0", "20.0", "40.0", "40.0"))
    post_plan(client, {"paper_w": "200.0", "paper_h": "200.0",
                      "finish_w": "100.0", "finish_h": "100.0"})
    o1 = get_orders(app)[0]
    assert o1["status"] == "issued"

    # 直接改库模拟标注变化（不走标注路由的自动退回）
    conn = db_connect(app)
    conn.execute("UPDATE cut_annotation SET art_w = 600 WHERE sheet_id = 1")
    conn.commit()
    conn.close()

    resp = client.post(f"/cut/order/{o1['id']}/claim", follow_redirects=True)
    text = resp.get_data(as_text=True)
    assert "已退回" in text and "不能凭旧单领纸" in text
    o1_after = get_orders(app)[0]
    assert o1_after["status"] == "returned"
    sheets = {s["paper_no"]: s for s in get_sheets(app)}
    assert all(s["cut_status"] == "available" for s in sheets.values())


def test_rebuild_returns_issued_orders_and_clears_annotations(client, app):
    """作业重建（/create 覆盖）：待领裁单退回，旧标注清除。"""
    create_done_job(client, n=2)
    annotate(client, 1, ("10.0", "10.0", "50.0", "50.0"))
    annotate(client, 2, ("20.0", "20.0", "40.0", "40.0"))
    post_plan(client, {"paper_w": "200.0", "paper_h": "200.0",
                      "finish_w": "100.0", "finish_h": "100.0"})
    assert get_orders(app)[0]["status"] == "issued"

    # 重建一个新作业（同样两张已印完纸）
    create_done_job(client, n=2)

    orders = get_orders(app)
    assert orders[0]["status"] == "returned"
    assert "作业已重建" in orders[0]["return_reason"]
    conn = db_connect(app)
    assert conn.execute("SELECT COUNT(*) c FROM cut_annotation").fetchone()["c"] == 0
    # 单作业模型：重建即清空旧作业，库里只有新作业一行
    assert conn.execute("SELECT COUNT(*) c FROM job").fetchone()["c"] == 1
    conn.close()

    page = client.get("/cut").get_data(as_text=True)
    assert "#1" in page and "已退回" in page
    assert "作业已重建，旧单退回" in page
    # 新作业页面没有旧标注表单值
    assert 'name="art_x" inputmode="decimal" required value=""' in page


def test_reset_returns_orders(client, app):
    create_done_job(client, n=1)
    annotate(client, 1, ("10.0", "10.0", "50.0", "50.0"))
    post_plan(client, {"paper_w": "200.0", "paper_h": "200.0",
                      "finish_w": "100.0", "finish_h": "100.0"})
    client.post("/job/1/reset", follow_redirects=True)
    assert get_orders(app)[0]["status"] == "returned"


def test_no_annotations_yields_no_paper_prompt(client, app):
    create_done_job(client, n=2)
    resp = post_plan(client)
    text = resp.get_data(as_text=True)
    assert "无纸可裁" in text and "已标注" in text
    assert get_orders(app) == []


def test_dimension_validation(client, app):
    create_done_job(client, n=1)
    annotate(client, 1, ("10.0", "10.0", "50.0", "50.0"))

    r = post_plan(client, {"paper_w": "1200.1", "paper_h": "200.0",
                           "finish_w": "100.0", "finish_h": "100.0"})
    assert "各支持到 1200 毫米" in r.get_data(as_text=True)
    assert get_orders(app) == []

    r = post_plan(client, {"paper_w": "300.0", "paper_h": "200.0",
                           "finish_w": "301.0", "finish_h": "100.0"})
    assert "成品框必须在纸内" in r.get_data(as_text=True)

    r = post_plan(client, {"paper_w": "300.0", "paper_h": "200.0",
                           "finish_w": "100.0", "finish_h": "100.55"})
    assert "0.1 毫米刻度" in r.get_data(as_text=True)


def test_annotation_rect_outside_paper_rejected(client, app):
    create_done_job(client, n=1)
    # 先保存尺寸设置
    post_plan(client, DIM_FORM)
    resp = annotate(client, 1, ("290.0", "190.0", "20.0", "20.0"))  # 右/下出界
    assert "超出纸面" in resp.get_data(as_text=True)
    conn = db_connect(app)
    assert conn.execute("SELECT COUNT(*) c FROM cut_annotation").fetchone()["c"] == 0
    conn.close()


def test_defect_edge_touch_is_accepted_and_overlap_excluded(client, app):
    """两张纸同一裁位：瑕疵贴边的纸入选；瑕疵压住裁位的纸被排除。"""
    create_done_job(client, n=2)
    # 纸面 200×200，成品 100×100；图文框都在 (0,0,100,100)，唯一裁位 (0,0)
    annotate(client, 1, ("0.0", "0.0", "100.0", "100.0"),
             d1=("100.0", "0.0", "10.0", "100.0"))   # 贴右边 → 可行
    annotate(client, 2, ("0.0", "0.0", "100.0", "100.0"),
             d1=("99.0", "0.0", "10.0", "100.0"))    # 压入 1 刻度 → 不可行
    resp = post_plan(client, {"paper_w": "200.0", "paper_h": "200.0",
                              "finish_w": "100.0", "finish_h": "100.0"})
    text = resp.get_data(as_text=True)
    assert "裁单 #1 已出" in text
    assert "p1" in text and "p2" not in (
        text.split("可同时裁")[1].split("。")[0]
    )
    order = get_orders(app)[0]
    assert order["paper_nos"] == "p1"
    assert (order["cut_x"], order["cut_y"]) == (0, 0)


def test_persistence_across_app_instances(client, app):
    create_done_job(client, n=1)
    annotate(client, 1, ("10.0", "10.0", "50.0", "50.0"))
    post_plan(client, {"paper_w": "200.0", "paper_h": "200.0",
                       "finish_w": "100.0", "finish_h": "100.0"})
    # 新应用实例指向同一库：裁单与标注仍在
    app2 = create_app({"TESTING": True, "DATABASE": app.config["DATABASE"]})
    c2 = app2.test_client()
    page = c2.get("/cut").get_data(as_text=True)
    assert "裁单 #1" in page and "凭单领纸" in page
    c2.post("/cut/order/1/claim", follow_redirects=True)
    conn = db_connect(app)
    row = conn.execute("SELECT status FROM cut_order WHERE id=1").fetchone()
    sheet = conn.execute("SELECT cut_status FROM sheet WHERE paper_no='p1'").fetchone()
    conn.close()
    assert row["status"] == "claimed"
    assert sheet["cut_status"] == "claimed"
