"""SQLite-backed history store for InfraMGT (WAL mode, thread-safe).

When disabled, every method is a cheap no-op so callers never branch.
"""

import math
import os
import sqlite3
import threading
import time
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    target_type TEXT NOT NULL,
    target_id   TEXT NOT NULL,
    metric      TEXT NOT NULL,
    ts          INTEGER NOT NULL,
    value       REAL,
    quality     TEXT
);
CREATE INDEX IF NOT EXISTS idx_samples_lookup
    ON samples (target_type, target_id, metric, ts);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    kind TEXT NOT NULL,
    severity TEXT NOT NULL,
    target_type TEXT,
    target_id TEXT,
    message TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events (ts);
"""


class HistoryStore:
    """Persists numeric samples and events. `enabled=False` makes it a no-op."""

    def __init__(self, db_path, enabled=True):
        self.db_path = db_path
        self.enabled = bool(enabled) and db_path is not None
        self._lock = threading.Lock()
        self._conn = None
        if self.enabled:
            p = Path(db_path)
            if p.parent and str(p.parent):
                p.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(p), check_same_thread=False)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            with self._lock:
                self._conn.executescript(_SCHEMA)
                self._conn.commit()

    # -- samples -------------------------------------------------------------
    def record_sample(self, target_type, target_id, metric, ts, value, quality):
        self.record_samples_bulk([(target_type, target_id, metric, int(ts), float(value), quality)])

    def record_samples_bulk(self, rows):
        if not self.enabled or not rows:
            return
        payload = [(r[0], r[1], r[2], int(r[3]), float(r[4]), r[5]) for r in rows]
        with self._lock:
            self._conn.executemany(
                "INSERT INTO samples (target_type, target_id, metric, ts, value, quality) "
                "VALUES (?, ?, ?, ?, ?, ?)", payload)
            self._conn.commit()

    def query_history(self, target_type, target_id, metric, since_ts, until_ts,
                      max_points=300, bucket_s=None):
        """Ascending [{"ts": int, "v": float, "q": quality}].

        If raw points exceed max_points (or an explicit bucket_s is given),
        values are bucket-averaged; bucket quality is "estimated" if any
        member is estimated, else "measured" if any member is measured, else
        the member quality (typically "unavailable").
        """
        if not self.enabled:
            return []
        with self._lock:
            cur = self._conn.execute(
                "SELECT ts, value, quality FROM samples "
                "WHERE target_type=? AND target_id=? AND metric=? AND ts>=? AND ts<=? "
                "ORDER BY ts ASC",
                (target_type, target_id, metric, int(since_ts), int(until_ts)))
            rows = cur.fetchall()
        if not rows:
            return []
        if len(rows) <= max_points and bucket_s is None:
            return [{"ts": r[0], "v": r[1], "q": r[2]} for r in rows]
        if bucket_s is None:
            span = max(1, int(until_ts) - int(since_ts))
            bucket_s = max(1, int(math.ceil(span / float(max(1, max_points)))))
        buckets = {}
        for ts, v, q in rows:
            key = (int(ts) // bucket_s) * bucket_s
            b = buckets.get(key)
            if b is None:
                b = buckets[key] = {"sum": 0.0, "n": 0, "est": False, "meas": False, "q": q}
            b["sum"] += v
            b["n"] += 1
            if q == "estimated":
                b["est"] = True
            elif q == "measured":
                b["meas"] = True
        out = []
        for key in sorted(buckets):
            b = buckets[key]
            qual = "estimated" if b["est"] else ("measured" if b["meas"] else b["q"])
            out.append({"ts": key, "v": round(b["sum"] / b["n"], 6), "q": qual})
        return out

    # -- events --------------------------------------------------------------
    def add_event(self, ts, kind, severity, target_type, target_id, message):
        if not self.enabled:
            return
        with self._lock:
            self._conn.execute(
                "INSERT INTO events (ts, kind, severity, target_type, target_id, message) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (int(ts), kind, severity, target_type, target_id, message))
            self._conn.commit()

    def list_events(self, since_ts=None, limit=50):
        if not self.enabled:
            return []
        limit = max(1, int(limit))
        with self._lock:
            if since_ts is None:
                cur = self._conn.execute(
                    "SELECT ts, kind, severity, target_type, target_id, message "
                    "FROM events ORDER BY ts DESC, id DESC LIMIT ?", (limit,))
            else:
                cur = self._conn.execute(
                    "SELECT ts, kind, severity, target_type, target_id, message "
                    "FROM events WHERE ts>=? ORDER BY ts DESC, id DESC LIMIT ?",
                    (int(since_ts), limit))
            rows = cur.fetchall()
        rows.reverse()  # ascending ts, most recent `limit`
        return [{"ts": r[0], "kind": r[1], "severity": r[2], "target_type": r[3],
                 "target_id": r[4], "message": r[5]} for r in rows]

    def count_events_since(self, ts):
        if not self.enabled:
            return 0
        with self._lock:
            cur = self._conn.execute("SELECT COUNT(*) FROM events WHERE ts>=?", (int(ts),))
            return int(cur.fetchone()[0])

    # -- maintenance ---------------------------------------------------------
    def prune(self, retention_days, now_ts=None):
        """Delete samples/events older than the retention window. Returns
        (samples_deleted, events_deleted)."""
        if not self.enabled:
            return (0, 0)
        cutoff = int(now_ts if now_ts is not None else time.time()) - int(retention_days * 86400)
        with self._lock:
            cur = self._conn.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))
            n_samples = cur.rowcount
            cur = self._conn.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
            n_events = cur.rowcount
            self._conn.commit()
        return (n_samples, n_events)

    def close(self):
        if self._conn is not None:
            with self._lock:
                try:
                    self._conn.commit()
                except sqlite3.Error:
                    pass
                self._conn.close()
                self._conn = None
