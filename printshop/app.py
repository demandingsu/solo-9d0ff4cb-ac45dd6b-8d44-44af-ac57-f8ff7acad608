"""版画坊续印单 Web 应用（Flask + SQLite）。"""
import os

from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)

from .db import get_db, init_app
from .cut_routes import (
    clear_annotations_for_job,
    cut_bp,
    return_issued_for_rebuild,
)
from . import cutting
from .scheduler import (
    parse_seq,
    plan_batches,
    remaining_queues,
    total_plate_changes,
)

MAX_SHEETS = 6
MAX_STEPS = 4


def create_app(test_config=None):
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev-secret-change-me"),
        DATABASE=os.environ.get(
            "DATABASE",
            os.path.join(app.instance_path, "printshop.db"),
        ),
    )
    if test_config:
        app.config.update(test_config)

    # 0.1 毫米整数 → 页面毫米字符串（如 200 -> '20.0'）
    app.jinja_env.filters["mm"] = cutting.format_mm
    app.register_blueprint(cut_bp)

    try:
        os.makedirs(app.instance_path, exist_ok=True)
    except OSError:
        pass

    init_app(app)

    # ---------------------------------------------------------------- routes
    @app.route("/")
    def index():
        db = get_db()
        job = db.execute("SELECT * FROM job ORDER BY id DESC LIMIT 1").fetchone()
        if job is None:
            return redirect(url_for("setup"))
        return redirect(url_for("job_dashboard", job_id=job["id"]))

    @app.route("/setup")
    def setup():
        return render_template("setup.html", max_sheets=MAX_SHEETS,
                               max_steps=MAX_STEPS)

    @app.post("/create")
    def create_job():
        db = get_db()
        current_plate = request.form.get("current_plate", "").strip()

        rows = []
        seen_papers = set()
        for i in range(1, MAX_SHEETS + 1):
            should_raw = request.form.get(f"should_{i}", "")
            printed_raw = request.form.get(f"printed_{i}", "")
            paper_no = request.form.get(f"paper_{i}", "").strip() or f"p{i}"
            if not should_raw.strip() and not printed_raw.strip():
                continue  # 空行

            should_seq = parse_seq(should_raw)
            printed_seq = parse_seq(printed_raw)
            if not should_seq:
                flash(f"第 {i} 行填了已印版序却没有应印版序，无法建档。", "error")
                return redirect(url_for("setup"))
            if len(should_seq) > MAX_STEPS:
                flash(f"第 {i} 行应印版序最多 {MAX_STEPS} 道。", "error")
                return redirect(url_for("setup"))
            if len(printed_seq) > MAX_STEPS:
                flash(f"第 {i} 行已印版序最多 {MAX_STEPS} 道。", "error")
                return redirect(url_for("setup"))
            if paper_no in seen_papers:
                flash(f"纸号 {paper_no} 重复，请修改。", "error")
                return redirect(url_for("setup"))
            seen_papers.add(paper_no)
            rows.append((paper_no, should_seq, printed_seq))

        if not rows:
            flash("至少填写一张纸的应印版序。", "error")
            return redirect(url_for("setup"))

        # 单作业模型：新建即覆盖旧作业
        with db:
            # 作业重建：旧叠裁单一律退回（保留记录）；先删标注以解除
            # cut_annotation 对 sheet 的外键引用，再清旧作业数据。
            return_issued_for_rebuild(db)
            clear_annotations_for_job(db)
            db.execute("DELETE FROM batch")
            db.execute("DELETE FROM sheet")
            db.execute("DELETE FROM job")
            cur = db.execute(
                "INSERT INTO job (current_plate) VALUES (?)",
                (current_plate,),
            )
            job_id = cur.lastrowid

            active_queues = {}
            for paper_no, should_seq, printed_seq in rows:
                rem = remaining_queues(should_seq, printed_seq)
                if rem is None:
                    status = "reprint"
                elif not rem:
                    status = "done"
                else:
                    status = "active"
                    active_queues[paper_no] = rem
                db.execute(
                    "INSERT INTO sheet (job_id, paper_no, should_seq, "
                    "printed_seq, status) VALUES (?, ?, ?, ?, ?)",
                    (
                        job_id,
                        paper_no,
                        ",".join(should_seq),
                        ",".join(printed_seq),
                        status,
                    ),
                )

            _insert_planned_batches(db, job_id, active_queues, current_plate)

        flash("建档完成，已排出换版次数最少的续印单。", "ok")
        return redirect(url_for("job_dashboard", job_id=job_id))

    @app.route("/job/<int:job_id>")
    def job_dashboard(job_id):
        db = get_db()
        job = db.execute(
            "SELECT * FROM job WHERE id = ?", (job_id,)
        ).fetchone()
        if job is None:
            abort(404)

        sheets = db.execute(
            "SELECT * FROM sheet WHERE job_id = ? ORDER BY id", (job_id,)
        ).fetchall()
        batches = db.execute(
            "SELECT * FROM batch WHERE job_id = ? ORDER BY seq_no", (job_id,)
        ).fetchall()

        view_batches = []
        head_pending_id = None
        for b in batches:
            item = dict(b)
            item["papers_list"] = parse_seq(b["paper_nos"])
            item["reported_list"] = parse_seq(b["reported_papers"] or "")
            if b["status"] == "pending" and head_pending_id is None:
                head_pending_id = b["id"]
            view_batches.append(item)

        changes = total_plate_changes(
            [
                {"plate": b["plate"]}
                for b in view_batches
                if b["status"] == "pending"
            ],
            job["current_plate"],
        )

        return render_template(
            "dashboard.html",
            job=job,
            sheets=sheets,
            batches=view_batches,
            head_pending_id=head_pending_id,
            pending_changes=changes,
        )

    @app.post("/job/<int:job_id>/batch/<int:batch_id>/report")
    def report_batch(job_id, batch_id):
        db = get_db()
        job = db.execute(
            "SELECT * FROM job WHERE id = ?", (job_id,)
        ).fetchone()
        if job is None:
            abort(404)
        batch = db.execute(
            "SELECT * FROM batch WHERE id = ? AND job_id = ?",
            (batch_id, job_id),
        ).fetchone()
        if batch is None:
            abort(404)

        # 旧批回报一律退回
        if batch["status"] == "reported":
            flash(
                f"第 {batch['seq_no']} 批已回报过，旧批回报一律退回，"
                "进度未做任何改动。",
                "error",
            )
            return redirect(url_for("job_dashboard", job_id=job_id))

        # 只允许回报最早的待回报批次
        head = db.execute(
            "SELECT id FROM batch WHERE job_id = ? AND status = 'pending' "
            "ORDER BY seq_no LIMIT 1",
            (job_id,),
        ).fetchone()
        if head is None or head["id"] != batch["id"]:
            flash("只能回报当前最早的待回报批次，该回报已退回。", "error")
            return redirect(url_for("job_dashboard", job_id=job_id))

        actual_plate = request.form.get("actual_plate", "").strip()
        if not actual_plate:
            flash("请填写实装色版。", "error")
            return redirect(url_for("job_dashboard", job_id=job_id))

        planned_papers = parse_seq(batch["paper_nos"])
        checked = request.form.getlist("printed_paper")
        unknown = [p for p in checked if p not in planned_papers]
        if unknown:
            flash("回报中包含不属于本批的纸号，回报已退回。", "error")
            return redirect(url_for("job_dashboard", job_id=job_id))

        misprints = []
        with db:
            for paper_no in planned_papers:
                sheet = db.execute(
                    "SELECT * FROM sheet WHERE job_id = ? AND paper_no = ?",
                    (job_id, paper_no),
                ).fetchone()
                if paper_no not in checked:
                    continue  # 未勾选：本批没印，不登记

                should_seq = parse_seq(sheet["should_seq"])
                printed_seq = parse_seq(sheet["printed_seq"])
                expected = should_seq[len(printed_seq)]
                if actual_plate == expected:
                    printed_seq.append(expected)
                    new_status = (
                        "done" if len(printed_seq) == len(should_seq)
                        else "active"
                    )
                    db.execute(
                        "UPDATE sheet SET printed_seq = ?, status = ?, "
                        "updated_at = datetime('now') WHERE id = ?",
                        (",".join(printed_seq), new_status, sheet["id"]),
                    )
                else:
                    # 实装色版与应印色版不符：错版，转重印名单
                    db.execute(
                        "UPDATE sheet SET status = 'reprint', "
                        "updated_at = datetime('now') WHERE id = ?",
                        (sheet["id"],),
                    )
                    misprints.append(paper_no)

            db.execute(
                "UPDATE batch SET status = 'reported', actual_plate = ?, "
                "reported_papers = ?, reported_at = datetime('now') "
                "WHERE id = ?",
                (actual_plate, ",".join(checked), batch["id"]),
            )

            # 按实报结果重排余下批次
            queues = {}
            active_sheets = db.execute(
                "SELECT * FROM sheet WHERE job_id = ? AND status = 'active'",
                (job_id,),
            ).fetchall()
            for s in active_sheets:
                rem = remaining_queues(
                    parse_seq(s["should_seq"]), parse_seq(s["printed_seq"])
                )
                if rem:
                    queues[s["paper_no"]] = rem

            db.execute(
                "DELETE FROM batch WHERE job_id = ? AND status = 'pending'",
                (job_id,),
            )
            _insert_planned_batches(db, job_id, queues, actual_plate)

        if misprints:
            flash(
                "实装色版与应印不符，纸号 "
                + "、".join(misprints)
                + " 已列入重印名单。",
                "error",
            )
        flash(
            f"第 {batch['seq_no']} 批已回报：登记 {len(checked)} 张，"
            f"未勾选 {len(planned_papers) - len(checked)} 张不登记，"
            "余下批次已按实报重排。",
            "ok",
        )
        return redirect(url_for("job_dashboard", job_id=job_id))

    @app.post("/job/<int:job_id>/reset")
    def reset_job(job_id):
        db = get_db()
        job = db.execute(
            "SELECT id FROM job WHERE id = ?", (job_id,)
        ).fetchone()
        if job is None:
            abort(404)
        with db:
            # 先退单、删标注（解除对 sheet/job 的外键引用），再清作业数据
            return_issued_for_rebuild(db)
            clear_annotations_for_job(db, job_id)
            db.execute("DELETE FROM batch WHERE job_id = ?", (job_id,))
            db.execute("DELETE FROM sheet WHERE job_id = ?", (job_id,))
            db.execute("DELETE FROM job WHERE id = ?", (job_id,))
        flash("已清空当前作业，可重新建档。", "ok")
        return redirect(url_for("setup"))

    return app


def _insert_planned_batches(db, job_id, active_queues, current_plate):
    """把排程结果写入 batch 表，序号接在已有批次之后。"""
    batches = plan_batches(active_queues, current_plate)
    row = db.execute(
        "SELECT COALESCE(MAX(seq_no), 0) AS m FROM batch WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    next_seq = row["m"] + 1
    for b in batches:
        db.execute(
            "INSERT INTO batch (job_id, seq_no, plate, paper_nos, status) "
            "VALUES (?, ?, ?, ?, 'pending')",
            (job_id, next_seq, b["plate"], ",".join(b["papers"])),
        )
        next_seq += 1
