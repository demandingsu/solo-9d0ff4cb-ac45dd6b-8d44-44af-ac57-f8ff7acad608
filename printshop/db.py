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
"""


def init_db(path):
    """Initialise the schema (used at startup and by the test-suite)."""
    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def init_app(app):
    app.teardown_appcontext(close_db)
    with app.app_context():
        init_db(app.config["DATABASE"])
