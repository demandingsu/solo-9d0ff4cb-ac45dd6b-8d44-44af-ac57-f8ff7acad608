"""SQLite persistence for the printshop continuation-list app."""
import sqlite3

from flask import current_app, g


def get_db():
    """Return a per-request SQLite connection."""
    if "db" not in g:
        conn = sqlite3.connect(
            current_app.config["DATABASE"],
            detect_types=sqlite3.PARSE_DECLTYPES,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        g.db = conn
    return g.db


def close_db(exc=None):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS job (
    id               INTEGER PRIMARY KEY,
    current_plate    TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS sheet (
    id               INTEGER PRIMARY KEY,
    job_id           INTEGER NOT NULL REFERENCES job(id),
    paper_no         TEXT NOT NULL,
    should_seq       TEXT NOT NULL,
    printed_seq      TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL
        CHECK (status IN ('active', 'done', 'reprint', 'reprint_done')),
    -- 叠裁领纸状态：available=未领走（可参与出单）；claimed=整叠已凭单领走
    cut_status       TEXT NOT NULL DEFAULT 'available'
        CHECK (cut_status IN ('available', 'claimed')),
    cut_order_id     INTEGER,
    updated_at       TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS batch (
    id               INTEGER PRIMARY KEY,
    job_id           INTEGER NOT NULL REFERENCES job(id),
    seq_no           INTEGER NOT NULL,
    plate            TEXT NOT NULL,
    paper_nos        TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'reported')),
    actual_plate     TEXT,
    reported_papers  TEXT,
    reported_at      TEXT,
    UNIQUE (job_id, seq_no)
);

-- 叠裁台：裁切尺寸（纸面/成品宽高，单位均为 0.1 毫米整数），单行 id=1
CREATE TABLE IF NOT EXISTS cut_setting (
    id               INTEGER PRIMARY KEY CHECK (id = 1),
    paper_w          INTEGER NOT NULL,
    paper_h          INTEGER NOT NULL,
    finish_w         INTEGER NOT NULL,
    finish_h         INTEGER NOT NULL,
    updated_at       TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 叠裁台：每张已印完纸的图文框 + 至多两处矩形瑕疵（坐标均为 0.1 毫米整数，
-- 原点为纸张左上角；矩形以 x,y,w,h 表示，瑕疵四项全空表示该处无瑕疵）
CREATE TABLE IF NOT EXISTS cut_annotation (
    id               INTEGER PRIMARY KEY,
    job_id           INTEGER NOT NULL REFERENCES job(id),
    sheet_id         INTEGER NOT NULL REFERENCES sheet(id),
    paper_no         TEXT NOT NULL,
    art_x            INTEGER NOT NULL,
    art_y            INTEGER NOT NULL,
    art_w            INTEGER NOT NULL,
    art_h            INTEGER NOT NULL,
    defect1_x        INTEGER,
    defect1_y        INTEGER,
    defect1_w        INTEGER,
    defect1_h        INTEGER,
    defect2_x        INTEGER,
    defect2_y        INTEGER,
    defect2_w        INTEGER,
    defect2_h        INTEGER,
    updated_at       TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (job_id, sheet_id)
);

-- 叠裁单（凭单领纸）：出单时锁定共用裁位与入选纸；
-- issued=待领（若上下文变化自动退回 returned），claimed=已凭单领走，
-- returned=旧单退回（作业重建 / 尺寸 / 候选纸 / 标注变化）。
CREATE TABLE IF NOT EXISTS cut_order (
    id               INTEGER PRIMARY KEY,
    job_id           INTEGER,
    seq_no           INTEGER NOT NULL,
    paper_w          INTEGER NOT NULL,
    paper_h          INTEGER NOT NULL,
    finish_w         INTEGER NOT NULL,
    finish_h         INTEGER NOT NULL,
    cut_x            INTEGER NOT NULL,
    cut_y            INTEGER NOT NULL,
    paper_nos        TEXT NOT NULL,
    plan_json        TEXT NOT NULL,
    fingerprint      TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'issued'
        CHECK (status IN ('issued', 'claimed', 'returned')),
    return_reason    TEXT,
    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
    claimed_at       TEXT,
    returned_at      TEXT
);
"""


def _migrate(conn):
    """对旧版数据库补列（CREATE TABLE IF NOT EXISTS 不会改已存在的表）。

    容器以 gunicorn 2 worker 启动时两个进程可能同时迁移，
    重复 ADD COLUMN 报 "duplicate column name" 时按已迁移处理。
    """
    sheet_cols = {row[1] for row in conn.execute("PRAGMA table_info(sheet)")}
    additions = [
        (
            "cut_status",
            "ALTER TABLE sheet ADD COLUMN cut_status "
            "TEXT NOT NULL DEFAULT 'available'",
        ),
        (
            "cut_order_id",
            "ALTER TABLE sheet ADD COLUMN cut_order_id INTEGER",
        ),
    ]
    for col, ddl in additions:
        if col in sheet_cols:
            continue
        try:
            conn.execute(ddl)
        except sqlite3.OperationalError as exc:  # 并发迁移：另一 worker 已加列
            if "duplicate column name" not in str(exc).lower():
                raise


def init_db(path):
    """Initialise the schema (used at startup and by the test-suite)."""
    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.commit()
    finally:
        conn.close()


def init_app(app):
    app.teardown_appcontext(close_db)
    with app.app_context():
        init_db(app.config["DATABASE"])
