"""SQLite storage."""

from __future__ import annotations

import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS players (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    steam_id    TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    token_hash  TEXT NOT NULL UNIQUE,
    created_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS windows (
    id               TEXT PRIMARY KEY,
    kind             TEXT NOT NULL CHECK (kind IN ('daily', 'manual')),
    starts_at        INTEGER NOT NULL,
    ends_at          INTEGER NOT NULL,
    submit_deadline  INTEGER NOT NULL,
    seed             TEXT NOT NULL,
    setup_key        TEXT NOT NULL,
    game_version     TEXT,
    character        TEXT,
    maps             TEXT,      -- per-act maps rebuilt from the seed by tools/MapGen (backfill)
    early_view       INTEGER NOT NULL DEFAULT 0,  -- admin switch: finished runs viewable before the deadline
    created_at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS windows_time ON windows (starts_at, ends_at);

CREATE TABLE IF NOT EXISTS runs (
    id             TEXT PRIMARY KEY,
    window_id      TEXT NOT NULL REFERENCES windows (id),
    player_id      INTEGER NOT NULL REFERENCES players (id),
    status         TEXT NOT NULL CHECK (status IN ('in_progress', 'finished')),
    started_at     INTEGER NOT NULL,
    finished_at    INTEGER,
    victory        INTEGER,
    abandoned      INTEGER,
    floors         INTEGER,
    badges         INTEGER,
    run_time       INTEGER,
    score          INTEGER,
    ascension      INTEGER,
    character      TEXT,
    valid          INTEGER,
    flags          TEXT,
    game_version   TEXT,
    mod_version    TEXT,
    run_json       TEXT,
    run_file       TEXT,      -- the game's own run history file (<start_time>.run), verbatim
    map_log        TEXT,      -- per-act maps and visited coordinates captured by the mod (0.4.0+)
    resume_log     TEXT,      -- mid-combat resumes reported by the mod (0.5.0+)
    live_json      TEXT,      -- latest in-progress snapshot for the live view (0.5.0+, seed removed)
    live_map_log   TEXT,
    live_at        INTEGER,
    UNIQUE (window_id, player_id)
);
CREATE INDEX IF NOT EXISTS runs_board ON runs (window_id, status, valid, score);

-- Recurring window schedules, edited from the /admin page.
CREATE TABLE IF NOT EXISTS schedules (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    slug                  TEXT NOT NULL UNIQUE,
    start_time            TEXT NOT NULL,              -- "HH:MM" UTC
    duration_minutes      INTEGER NOT NULL,
    submit_grace_minutes  INTEGER NOT NULL,
    weekdays              TEXT NOT NULL DEFAULT '0123456',  -- Monday = 0
    characters            TEXT,                       -- comma-separated pool; NULL = all
    game_version          TEXT,
    enabled               INTEGER NOT NULL DEFAULT 1,
    created_at            INTEGER NOT NULL,
    timezone              TEXT,                       -- IANA name start_time and weekdays are in; NULL = UTC
    early_view            INTEGER NOT NULL DEFAULT 0  -- the windows it creates start with early run viewing
);

CREATE TABLE IF NOT EXISTS meta (
    key    TEXT PRIMARY KEY,
    value  TEXT
);
"""


class Database:
    """A single shared connection guarded by a lock. SQLite is plenty for a community leaderboard."""

    def __init__(self, path: str):
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(SCHEMA)
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(windows)")}
        if "character" not in cols:  # databases created before windows had an assigned character
            self._conn.execute("ALTER TABLE windows ADD COLUMN character TEXT")
        run_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(runs)")}
        if "run_file" not in run_cols:  # databases created before .run files were uploaded
            self._conn.execute("ALTER TABLE runs ADD COLUMN run_file TEXT")
        if "map_log" not in run_cols:  # databases created before the mod sent map logs
            self._conn.execute("ALTER TABLE runs ADD COLUMN map_log TEXT")
        for col, kind in (("resume_log", "TEXT"), ("live_json", "TEXT"), ("live_map_log", "TEXT"), ("live_at", "INTEGER")):
            if col not in run_cols:  # databases created before mod 0.5.0
                self._conn.execute(f"ALTER TABLE runs ADD COLUMN {col} {kind}")
        if "maps" not in cols:  # databases created before map backfill
            self._conn.execute("ALTER TABLE windows ADD COLUMN maps TEXT")
        if "schedule_id" not in cols:  # databases created before recurring schedules lived in the DB
            self._conn.execute("ALTER TABLE windows ADD COLUMN schedule_id INTEGER")
        if "early_view" not in cols:  # databases created before run visibility was per window
            self._conn.execute("ALTER TABLE windows ADD COLUMN early_view INTEGER NOT NULL DEFAULT 0")
            # It used to be one global switch: carry an "on" over to the windows that aren't final yet.
            if self._conn.execute("SELECT 1 FROM meta WHERE key = 'early_viewing' AND value = '1'").fetchone():
                self._conn.execute("UPDATE windows SET early_view = 1 WHERE submit_deadline > ?", (int(time.time()),))
            self._conn.execute("DELETE FROM meta WHERE key = 'early_viewing'")
        sched_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(schedules)")}
        if "timezone" not in sched_cols:  # databases created before schedules had a time zone (they were UTC)
            self._conn.execute("ALTER TABLE schedules ADD COLUMN timezone TEXT")
        if "early_view" not in sched_cols:
            self._conn.execute("ALTER TABLE schedules ADD COLUMN early_view INTEGER NOT NULL DEFAULT 0")
        self.lock = threading.RLock()

    def execute(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        with self.lock:
            return self._conn.execute(sql, params)

    def one(self, sql: str, params: tuple | dict = ()) -> sqlite3.Row | None:
        with self.lock:
            return self._conn.execute(sql, params).fetchone()

    def all(self, sql: str, params: tuple | dict = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self._conn.execute(sql, params).fetchall()

    def get_meta(self, key: str) -> str | None:
        row = self.one("SELECT value FROM meta WHERE key = ?", (key,))
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                     (key, value))

    def close(self) -> None:
        self._conn.close()
