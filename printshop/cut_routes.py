"""叠裁页蓝图：尺寸/标注录入、共用裁位出单、凭单领纸与旧单退回。

状态机（裁单 cut_order.status）
--------------------------------
- ``issued``   已出单、待师傅凭单领纸；
- ``claimed``  领纸成功：整叠入选纸在 sheet.cut_status 上记为 ``claimed``；
- ``returned`` 旧单退回：作业重建，或出单后尺寸 / 候选纸 / 标注的指纹变化。

退回只改裁单状态，**不动纸张领纸状态**（待领单本来就没有领过纸）；
已领的纸永远不会再进入后续出单候选。
"""
import json

from flask import (
    Blueprint,
    abort,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)

from . import cutting as C
from .db import get_db
from .scheduler import parse_seq

cut_bp = Blueprint("cut", __name__)

# 视为「已印完、可标注裁切」的纸状态（done 为主，reprint_done 为预留）
DONE_STATUSES = ("done", "reprint_done")
STATUS_CN = {
    "issued": "待领",
    "claimed": "已领",
    "returned": "已退回",
    "available": "未领走",
    "claimed_sheet": "已领",
}


# ---------------------------------------------------------------------------
# 数据装配
# ---------------------------------------------------------------------------

def latest_job(db):
    return db.execute(
        "SELECT * FROM job ORDER BY id DESC LIMIT 1"
    ).fetchone()


def get_setting(db):
    return db.execute("SELECT * FROM cut_setting WHERE id = 1").fetchone()


def _rect_from_ann(ann, prefix):
    if ann is None or ann[f"{prefix}_x"] is None:
        return None
    return C.Rect(
        ann[f"{prefix}_x"], ann[f"{prefix}_y"],
        ann[f"{prefix}_w"], ann[f"{prefix}_h"],
    )


def build_context(db, job_id):
    """装配某作业下全部纸的状态快照、标注与优化器候选。

    返回 ``(opt_sheets, snapshot, sheets, ann_map)``：
    - opt_sheets：已印完 + 有图文标注 + 未领走，可供共用裁位优化；
    - snapshot：用于指纹的稳定 JSON 结构（含全部纸的状态与标注）。
    """
    sheets = db.execute(
        "SELECT * FROM sheet WHERE job_id = ? ORDER BY id", (job_id,)
    ).fetchall()
    ann_rows = db.execute(
        "SELECT * FROM cut_annotation WHERE job_id = ? ORDER BY id", (job_id,)
    ).fetchall()
    ann_map = {a["sheet_id"]: a for a in ann_rows}

    opt_sheets = []
    snapshot = []
    for s in sheets:
        ann = ann_map.get(s["id"])
        cut_status = s["cut_status"] if "cut_status" in s.keys() else "available"

        art = _rect_from_ann(ann, "art") if ann is not None else None
        defects = []
        if ann is not None:
            for prefix in ("defect1", "defect2"):
                d = _rect_from_ann(ann, prefix)
                if d is not None:
                    defects.append(d)

        snapshot.append({
            "no": s["paper_no"],
            "st": s["status"],
            "cl": cut_status,
            "a": art.as_tuple() if art else None,
            "d": [d.as_tuple() for d in defects],
        })

        if (
            s["status"] in DONE_STATUSES
            and cut_status == "available"
            and art is not None
        ):
            opt_sheets.append({
                "paper_no": s["paper_no"],
                "art": art,
                "defects": defects,
            })

    return opt_sheets, snapshot, sheets, ann_map


def context_fingerprint(db, job_id, dims):
    _, snapshot, _, _ = build_context(db, job_id)
    return C.context_fingerprint(dims, snapshot)


def order_view(row):
    d = dict(row)
    d["paper_list"] = parse_seq(d["paper_nos"])
    d["status_cn"] = STATUS_CN.get(d["status"], d["status"])
    try:
        d["plan"] = json.loads(d["plan_json"])
    except (ValueError, TypeError):
        d["plan"] = None
    per_sheet = {}
    if d["plan"] and isinstance(d["plan"].get("evaluation"), dict):
        for item in d["plan"]["evaluation"].get("per_sheet", []):
            per_sheet[item["paper_no"]] = item
    d["per_sheet_map"] = per_sheet
    return d


def reconcile_issued(db):
    """核对所有 ``issued`` 裁单与当前作业/上下文，过期者置 ``returned``。

    调用方负责事务提交。返回 ``[(order_row, reason), ...]``。
    """
    job = latest_job(db)
    returned = []
    orders = db.execute(
        "SELECT * FROM cut_order WHERE status = 'issued' ORDER BY id"
    ).fetchall()
    for o in orders:
        reason = None
        if job is None or o["job_id"] != job["id"]:
            reason = "作业已重建，旧单退回；纸张状态照旧。"
        else:
            dims = (
                o["paper_w"], o["paper_h"], o["finish_w"], o["finish_h"],
            )
            fp_now = context_fingerprint(db, o["job_id"], dims)
            if fp_now != o["fingerprint"]:
                reason = "出单后尺寸、候选纸或其标注发生变化，旧单退回；纸张状态照旧。"
        if reason:
            db.execute(
                "UPDATE cut_order SET status = 'returned', return_reason = ?, "
                "returned_at = datetime('now') WHERE id = ?",
                (reason, o["id"]),
            )
            returned.append((o, reason))
    return returned


def return_issued_for_rebuild(db, reason="作业已重建，旧单退回；纸张状态照旧。"):
    """作业重建（建档覆盖 / 清空）时调用：全部待领裁单退回。"""
    cur = db.execute(
        "UPDATE cut_order SET status = 'returned', return_reason = ?, "
        "returned_at = datetime('now') WHERE status = 'issued'",
        (reason,),
    )
    return cur.rowcount


def clear_annotations_for_job(db, job_id=None):
    """重建作业时清除旧标注（新作业的纸需要重新标注）。"""
    if job_id is None:
        db.execute("DELETE FROM cut_annotation")
    else:
        db.execute("DELETE FROM cut_annotation WHERE job_id = ?", (job_id,))


# ---------------------------------------------------------------------------
# 表单解析
# ---------------------------------------------------------------------------

def parse_dimensions(form):
    """解析尺寸表单，返回 (pw, ph, fw, fh) 个 0.1mm 整数并完成范围校验。"""
    pw = C.parse_mm(form.get("paper_w"), "纸面宽", allow_zero=False)
    ph = C.parse_mm(form.get("paper_h"), "纸面高", allow_zero=False)
    fw = C.parse_mm(form.get("finish_w"), "成品宽", allow_zero=False)
    fh = C.parse_mm(form.get("finish_h"), "成品高", allow_zero=False)
    if pw > C.PAPER_MAX_TENTHS or ph > C.PAPER_MAX_TENTHS:
        raise C.CutValidationError(
            f"纸面宽、高各支持到 {C.PAPER_MAX_MM} 毫米（0.1 毫米刻度），"
            "请减小后重试。"
        )
    if fw > pw or fh > ph:
        raise C.CutValidationError("成品框必须在纸内：成品宽/高不能超过纸面宽/高。")
    return pw, ph, fw, fh


def _parse_rect(form, prefix, label, pw, ph, *, required):
    raw = [form.get(f"{prefix}_{k}", "") for k in ("x", "y", "w", "h")]
    if all(not str(v).strip() for v in raw):
        if required:
            raise C.CutValidationError(
                f"请填写须保留的{label}矩形：x、y、宽、高四项都要填。"
            )
        return None
    if any(not str(v).strip() for v in raw):
        raise C.CutValidationError(
            f"{label}矩形的 x、y、宽、高必须四项填全；若没有{label}，四项请全部留空。"
        )
    x = C.parse_mm(raw[0], f"{label} x", allow_zero=True)
    y = C.parse_mm(raw[1], f"{label} y", allow_zero=True)
    w = C.parse_mm(raw[2], f"{label} 宽", allow_zero=False)
    h = C.parse_mm(raw[3], f"{label} 高", allow_zero=False)
    rect = C.Rect(x, y, w, h)
    if rect.x2 > pw or rect.y2 > ph:
        raise C.CutValidationError(
            f"{label}矩形 {C.format_mm(x)},{C.format_mm(y)} "
            f"＋ {C.format_mm(w)}×{C.format_mm(h)} 超出纸面 "
            f"{C.format_mm(pw)}×{C.format_mm(ph)}，请检查坐标与宽高。"
        )
    return rect


def parse_annotation_form(form, pw, ph):
    """解析一张纸的标注表单，返回 (art, defects[≤2])。"""
    art = _parse_rect(form, "art", "图文框", pw, ph, required=True)
    d1 = _parse_rect(form, "d1", "瑕疵一", pw, ph, required=False)
    d2 = _parse_rect(form, "d2", "瑕疵二", pw, ph, required=False)
    defects = [d for d in (d1, d2) if d is not None]
    if len(defects) > C.MAX_DEFECTS:
        raise C.CutValidationError("每张纸最多标注两处矩形瑕疵。")
    return art, defects


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------

@cut_bp.route("/cut")
def cut_page():
    db = get_db()
    job = latest_job(db)
    if job is None:
        flash("还没有续印作业。请先到建档页登记纸张并完成印纸，再使用叠裁台。", "error")
        return redirect(url_for("setup"))

    with db:
        returned = reconcile_issued(db)
    for o, reason in returned:
        flash(f"裁单 #{o['seq_no']} 已退回：{reason}", "error")

    setting = get_setting(db)
    dims = None
    opt_sheets, _snapshot, sheets, ann_map = build_context(db, job["id"])

    preview = None
    preview_error = None
    if setting is not None:
        dims = (
            setting["paper_w"], setting["paper_h"],
            setting["finish_w"], setting["finish_h"],
        )
        try:
            best = C.best_shared_cut(*dims, opt_sheets)
            if best is None:
                preview = {"none": True, "candidate_count": len(opt_sheets)}
            else:
                ev = C.evaluate_cut(*dims, opt_sheets, best["x"], best["y"])
                preview = {
                    "none": False,
                    "x": best["x"], "y": best["y"],
                    "x_mm": C.format_mm(best["x"]),
                    "y_mm": C.format_mm(best["y"]),
                    "count": ev["count"],
                    "papers": ev["papers"],
                }
        except C.CutValidationError as exc:  # 理论上已校验，稳妥展示
            preview_error = str(exc)

    done_rows = []
    other_count = 0
    for s in sheets:
        if s["status"] not in DONE_STATUSES:
            other_count += 1
            continue
        ann = ann_map.get(s["id"])

        def mm_rect(r):
            return None if r is None else {
                "x": C.format_mm(r.x), "y": C.format_mm(r.y),
                "w": C.format_mm(r.w), "h": C.format_mm(r.h),
            }

        done_rows.append({
            "sheet": s,
            "claimed": s["cut_status"] == "claimed",
            "art": mm_rect(_rect_from_ann(ann, "art") if ann else None),
            "d1": mm_rect(_rect_from_ann(ann, "defect1") if ann else None),
            "d2": mm_rect(_rect_from_ann(ann, "defect2") if ann else None),
            "ann": ann,
        })

    active_row = db.execute(
        "SELECT * FROM cut_order WHERE job_id = ? AND status = 'issued' "
        "ORDER BY id DESC LIMIT 1",
        (job["id"],),
    ).fetchone()
    active_order = order_view(active_row) if active_row is not None else None

    history_rows = db.execute(
        "SELECT * FROM cut_order ORDER BY id DESC LIMIT 12"
    ).fetchall()
    history = [order_view(o) for o in history_rows]

    return render_template(
        "cut.html",
        job=job,
        setting=setting,
        dims=dims,
        done_rows=done_rows,
        other_count=other_count,
        preview=preview,
        preview_error=preview_error,
        active_order=active_order,
        history=history,
        max_paper_mm=C.PAPER_MAX_MM,
    )


# ---------------------------------------------------------------------------
# 保存标注
# ---------------------------------------------------------------------------

@cut_bp.post("/cut/annotate")
def save_annotation():
    db = get_db()
    job = latest_job(db)
    if job is None:
        return redirect(url_for("setup"))

    sheet_id = request.form.get("sheet_id", "").strip()
    sheet = db.execute(
        "SELECT * FROM sheet WHERE id = ? AND job_id = ?",
        (sheet_id, job["id"]),
    ).fetchone()
    if sheet is None:
        abort(404)
    if sheet["status"] not in DONE_STATUSES:
        flash(f"纸号 {sheet['paper_no']} 尚未印完，不能标注裁切图文。", "error")
        return redirect(url_for("cut.cut_page"))
    if sheet["cut_status"] == "claimed":
        flash(
            f"纸号 {sheet['paper_no']} 已凭单领走（整叠已记为已领），"
            "标注锁定，不能修改。",
            "error",
        )
        return redirect(url_for("cut.cut_page") + f"#sheet-{sheet['id']}")

    action = request.form.get("action", "save")
    anchor = f"#sheet-{sheet['id']}"

    if action == "clear":
        with db:
            db.execute(
                "DELETE FROM cut_annotation WHERE job_id = ? AND sheet_id = ?",
                (job["id"], sheet["id"]),
            )
            returned = reconcile_issued(db)
        flash(f"已清除纸号 {sheet['paper_no']} 的裁切标注。", "ok")
        for o, reason in returned:
            flash(f"裁单 #{o['seq_no']} 已退回：{reason}", "error")
        return redirect(url_for("cut.cut_page") + anchor)

    setting = get_setting(db)
    if setting is None:
        # 尺寸尚未提交：先按纸面绝对上限 1200mm 做刻度/越界粗校验，
        # 出单时再按实际填写的纸面尺寸复核（见 create_order）。
        pw = ph = C.PAPER_MAX_TENTHS
    else:
        pw, ph = setting["paper_w"], setting["paper_h"]

    try:
        art, defects = parse_annotation_form(request.form, pw, ph)
    except C.CutValidationError as exc:
        flash(str(exc), "error")
        return redirect(url_for("cut.cut_page") + anchor)

    d1 = defects[0] if len(defects) > 0 else None
    d2 = defects[1] if len(defects) > 1 else None

    with db:
        db.execute(
            """
            INSERT INTO cut_annotation (
                job_id, sheet_id, paper_no,
                art_x, art_y, art_w, art_h,
                defect1_x, defect1_y, defect1_w, defect1_h,
                defect2_x, defect2_y, defect2_w, defect2_h,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
            ON CONFLICT(job_id, sheet_id) DO UPDATE SET
                paper_no = excluded.paper_no,
                art_x = excluded.art_x, art_y = excluded.art_y,
                art_w = excluded.art_w, art_h = excluded.art_h,
                defect1_x = excluded.defect1_x, defect1_y = excluded.defect1_y,
                defect1_w = excluded.defect1_w, defect1_h = excluded.defect1_h,
                defect2_x = excluded.defect2_x, defect2_y = excluded.defect2_y,
                defect2_w = excluded.defect2_w, defect2_h = excluded.defect2_h,
                updated_at = datetime('now')
            """,
            (
                job["id"], sheet["id"], sheet["paper_no"],
                art.x, art.y, art.w, art.h,
                d1.x if d1 else None, d1.y if d1 else None,
                d1.w if d1 else None, d1.h if d1 else None,
                d2.x if d2 else None, d2.y if d2 else None,
                d2.w if d2 else None, d2.h if d2 else None,
            ),
        )
        returned = reconcile_issued(db)

    flash(f"纸号 {sheet['paper_no']} 的图文框/瑕疵标注已保存（0.1 毫米刻度）。", "ok")
    for o, reason in returned:
        flash(f"裁单 #{o['seq_no']} 已退回：{reason}", "error")
    return redirect(url_for("cut.cut_page") + anchor)


# ---------------------------------------------------------------------------
# 出单
# ---------------------------------------------------------------------------

@cut_bp.post("/cut/plan")
def create_order():
    db = get_db()
    job = latest_job(db)
    if job is None:
        flash("还没有续印作业，请先建档并完成印纸。", "error")
        return redirect(url_for("setup"))

    try:
        dims = parse_dimensions(request.form)
    except C.CutValidationError as exc:
        flash(str(exc), "error")
        return redirect(url_for("cut.cut_page"))
    pw, ph, fw, fh = dims

    with db:
        db.execute(
            """
            INSERT INTO cut_setting (id, paper_w, paper_h, finish_w, finish_h, updated_at)
            VALUES (1, ?, ?, ?, ?, datetime('now'))
            ON CONFLICT(id) DO UPDATE SET
                paper_w = excluded.paper_w, paper_h = excluded.paper_h,
                finish_w = excluded.finish_w, finish_h = excluded.finish_h,
                updated_at = datetime('now')
            """,
            dims,
        )

    opt_sheets, _snapshot, _sheets, ann_map = build_context(db, job["id"])

    # 出单前按本次纸面尺寸复核所有标注矩形（标注可能在尺寸确定前录入）
    for ann in ann_map.values():
        for prefix, label in (("art", "图文框"),
                              ("defect1", "瑕疵一"),
                              ("defect2", "瑕疵二")):
            if ann[f"{prefix}_x"] is None:
                continue
            rect = C.Rect(
                ann[f"{prefix}_x"], ann[f"{prefix}_y"],
                ann[f"{prefix}_w"], ann[f"{prefix}_h"],
            )
            if rect.x < 0 or rect.y < 0 or rect.x2 > pw or rect.y2 > ph:
                flash(
                    f"纸号 {ann['paper_no']} 的{label}矩形 "
                    f"{C.format_mm(rect.x)},{C.format_mm(rect.y)}+"
                    f"{C.format_mm(rect.w)}×{C.format_mm(rect.h)} mm "
                    f"超出本次纸面 {C.format_mm(pw)}×{C.format_mm(ph)} mm，"
                    "请修改标注或尺寸后再出单。",
                    "error",
                )
                return redirect(url_for("cut.cut_page"))

    fp_new = C.context_fingerprint(dims, _snapshot)

    # 新上下文下，把所有未领旧单核对一遍：尺寸/标注/候选变化或作业不一致 → 退回。
    identical = None
    returned = []
    with db:
        for o in db.execute(
            "SELECT * FROM cut_order WHERE status = 'issued' ORDER BY id"
        ).fetchall():
            if o["job_id"] != job["id"]:
                reason = "作业已重建，旧单退回；纸张状态照旧。"
            elif o["fingerprint"] == fp_new and (
                o["paper_w"], o["paper_h"], o["finish_w"], o["finish_h"]
            ) == dims:
                identical = o
                continue
            else:
                reason = "本次出单的尺寸/候选纸/标注与旧单不同，旧单退回；纸张状态照旧。"
            db.execute(
                "UPDATE cut_order SET status = 'returned', return_reason = ?, "
                "returned_at = datetime('now') WHERE id = ?",
                (reason, o["id"]),
            )
            returned.append((o, reason))

    for o, reason in returned:
        flash(f"旧裁单 #{o['seq_no']} 已退回：{reason}", "error")

    if identical is not None:
        flash(
            f"裁单 #{identical['seq_no']} 与当前尺寸、标注完全相同且仍待领，"
            "请直接凭单领纸；无需重复出单。",
            "ok",
        )
        return redirect(url_for("cut.cut_page") + f"#order-{identical['id']}")

    try:
        best = C.best_shared_cut(*dims, opt_sheets)
    except C.CutValidationError as exc:
        flash(str(exc), "error")
        return redirect(url_for("cut.cut_page"))

    if best is None:
        if not opt_sheets:
            flash(
                "无纸可裁：当前没有「已印完、已标注图文框且未领走」的纸。"
                "请先为印完的纸标注须保留的图文框，再出单。",
                "error",
            )
        else:
            flash(
                "无纸可裁：现有尺寸与标注下，找不到一个能同时包住图文框且"
                "不与瑕疵面积重叠的共用裁位。可调整成品宽高或修改标注后重新出单。",
                "error",
            )
        return redirect(url_for("cut.cut_page"))

    evaluation = C.evaluate_cut(*dims, opt_sheets, best["x"], best["y"])
    seq_row = db.execute(
        "SELECT COALESCE(MAX(seq_no), 0) + 1 AS next_seq FROM cut_order"
    ).fetchone()
    seq_no = seq_row["next_seq"]

    plan_payload = {
        "dims_tenths": {
            "paper": [pw, ph], "finish": [fw, fh],
        },
        "dims_mm": {
            "paper": [C.format_mm(pw), C.format_mm(ph)],
            "finish": [C.format_mm(fw), C.format_mm(fh)],
        },
        "cut": {
            "x": best["x"], "y": best["y"],
            "x_mm": C.format_mm(best["x"]),
            "y_mm": C.format_mm(best["y"]),
        },
        "evaluation": evaluation,
    }

    with db:
        cur = db.execute(
            """
            INSERT INTO cut_order (
                job_id, seq_no, paper_w, paper_h, finish_w, finish_h,
                cut_x, cut_y, paper_nos, plan_json, fingerprint, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'issued')
            """,
            (
                job["id"], seq_no, pw, ph, fw, fh,
                best["x"], best["y"], ",".join(best["papers"]),
                json.dumps(plan_payload, ensure_ascii=False), fp_new,
            ),
        )
        order_id = cur.lastrowid

    flash(
        f"裁单 #{seq_no} 已出：共用裁位 "
        f"x={C.format_mm(best['x'])} mm、y={C.format_mm(best['y'])} mm，"
        f"可同时裁 {best['count']} 张：{ '、'.join(best['papers']) }。"
        "师傅下刀前请凭单领纸。",
        "ok",
    )
    return redirect(url_for("cut.cut_page") + f"#order-{order_id}")


# ---------------------------------------------------------------------------
# 凭单领纸
# ---------------------------------------------------------------------------

@cut_bp.post("/cut/order/<int:order_id>/claim")
def claim_order(order_id):
    db = get_db()
    order = db.execute(
        "SELECT * FROM cut_order WHERE id = ?", (order_id,)
    ).fetchone()
    if order is None:
        abort(404)

    if order["status"] != "issued":
        flash(
            f"裁单 #{order['seq_no']} 状态为「{STATUS_CN.get(order['status'])}」，"
            "不能重复领纸。",
            "error",
        )
        return redirect(url_for("cut.cut_page") + f"#order-{order_id}")

    job = latest_job(db)
    stale_reason = None
    if job is None or order["job_id"] != job["id"]:
        stale_reason = "作业已重建，旧单退回；纸张状态照旧。"
    else:
        dims = (
            order["paper_w"], order["paper_h"],
            order["finish_w"], order["finish_h"],
        )
        fp_now = context_fingerprint(db, order["job_id"], dims)
        if fp_now != order["fingerprint"]:
            stale_reason = "出单后尺寸、候选纸或标注有变，旧单退回；纸张状态照旧。"
        else:
            for paper_no in parse_seq(order["paper_nos"]):
                s = db.execute(
                    "SELECT * FROM sheet WHERE job_id = ? AND paper_no = ?",
                    (order["job_id"], paper_no),
                ).fetchone()
                if (
                    s is None
                    or s["status"] not in DONE_STATUSES
                    or s["cut_status"] != "available"
                ):
                    stale_reason = (
                        f"候选纸 {paper_no} 已不在可领状态，旧单退回；纸张状态照旧。"
                    )
                    break

    paper_list = parse_seq(order["paper_nos"])
    with db:
        if stale_reason:
            db.execute(
                "UPDATE cut_order SET status = 'returned', return_reason = ?, "
                "returned_at = datetime('now') WHERE id = ?",
                (stale_reason, order_id),
            )
            flash(
                f"裁单 #{order['seq_no']} 已退回：{stale_reason} "
                "不能凭旧单领纸，请按当前标注重新出单。",
                "error",
            )
        else:
            db.execute(
                "UPDATE cut_order SET status = 'claimed', "
                "claimed_at = datetime('now') WHERE id = ?",
                (order_id,),
            )
            db.executemany(
                "UPDATE sheet SET cut_status = 'claimed', cut_order_id = ?, "
                "updated_at = datetime('now') "
                "WHERE job_id = ? AND paper_no = ?",
                [(order_id, order["job_id"], p) for p in paper_list],
            )

    if not stale_reason:
        flash(
            f"领纸成功：裁单 #{order['seq_no']} 整叠 {len(paper_list)} 张"
            f"（{'、'.join(paper_list)}）已全部记为已领，"
            "后续出单不再选择这些纸。",
            "ok",
        )
    return redirect(url_for("cut.cut_page") + f"#order-{order_id}")
