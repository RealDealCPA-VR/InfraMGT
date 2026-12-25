"""SQLite-backed history store for InfraMGT (WAL mode, thread-safe).

When disabled, every method is a cheap no-op so callers never branch.
"""

import math
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA_VERSION = 1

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
CREATE INDEX IF NOT EXISTS idx_samples_ts
    ON samples (ts);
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


def _min_bucket_for_cap(since_ts, until_ts, max_points, initial_bucket=1):
    """Return the smallest bucket width >= initial_bucket such that integer
    buckets covering [since_ts, until_ts] produce at most max_points buckets."""
    max_points = max(1, int(max_points))
    span = max(1, until_ts - since_ts + 1)
    bucket_s = max(int(initial_bucket), int(math.ceil(span / float(max_points))))
    while ((until_ts // bucket_s) - (since_ts // bucket_s) + 1) > max_points:
        bucket_s += 1
    return bucket_s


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
            conn = sqlite3.connect(str(p), check_same_thread=False)
            try:
                conn.execute("PRAGMA busy_timeout=5000")
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                with self._lock:
                    conn.executescript(_SCHEMA)
                    cur = conn.execute("PRAGMA user_version")
                    ver = int(cur.fetchone()[0])
                    if ver < SCHEMA_VERSION:
                        conn.execute("PRAGMA user_version = %d" % SCHEMA_VERSION)
                    conn.commit()
                    self._conn = conn
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                self.enabled = False
                raise

    # -- samples -------------------------------------------------------------
    def record_sample(self, target_type, target_id, metric, ts, value, quality):
        self.record_samples_bulk([(target_type, target_id, metric, ts, value, quality)])

    def record_samples_bulk(self, rows):
        if not self.enabled or not rows:
            return
        payload = []
        for r in rows:
            raw_v = r[4]
            if isinstance(raw_v, bool) or raw_v is None:
                continue
            try:
                fv = float(raw_v)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(fv):
                continue
            payload.append((r[0], r[1], r[2], int(r[3]), fv, r[5]))
        if not payload:
            return
        with self._lock:
            if not self.enabled or self._conn is None:
                return
            with self._conn:
                self._conn.executemany(
                    "INSERT INTO samples (target_type, target_id, metric, ts, value, quality) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    payload,
                )

    def query_history(self, target_type, target_id, metric, since_ts, until_ts,
                      max_points=300, bucket_s=None):
        """Ascending [{"ts": int, "v": float, "q": quality}].

        If raw points exceed max_points (or an explicit bucket_s is given),
        values are bucket-averaged in SQL; bucket quality is "estimated" if
        any member is estimated, else "measured" if any member is measured,
        else the member quality (typically "unavailable").
        """
        if not self.enabled:
            return []
        since_ts = int(since_ts)
        until_ts = int(until_ts)
        max_points = max(1, int(max_points))
        if bucket_s is not None:
            if isinstance(bucket_s, bool):
                raise ValueError("bucket_s must be a positive integer")
            bucket_s = int(bucket_s)
            if bucket_s <= 0:
                raise ValueError("bucket_s must be a positive integer")
        if until_ts < since_ts:
            return []

        with self._lock:
            if not self.enabled or self._conn is None:
                return []

            if bucket_s is None:
                cur = self._conn.execute(
                    "SELECT COUNT(*) FROM samples "
                    "WHERE target_type=? AND target_id=? AND metric=? "
                    "AND ts>=? AND ts<=? AND value IS NOT NULL",
                    (target_type, target_id, metric, since_ts, until_ts),
                )
                total = int(cur.fetchone()[0])
                if total == 0:
                    return []
                if total <= max_points:
                    cur = self._conn.execute(
                        "SELECT ts, value, quality FROM samples "
                        "WHERE target_type=? AND target_id=? AND metric=? "
                        "AND ts>=? AND ts<=? AND value IS NOT NULL "
                        "ORDER BY ts ASC",
                        (target_type, target_id, metric, since_ts, until_ts),
                    )
                    rows = cur.fetchall()
                    out = []
                    for ts, v, q in rows:
                        if v is None or not math.isfinite(v):
                            continue
                        out.append({"ts": int(ts), "v": float(v), "q": q})
                    return out
                bucket_s = _min_bucket_for_cap(since_ts, until_ts, max_points, initial_bucket=1)
            else:
                if ((until_ts // bucket_s) - (since_ts // bucket_s) + 1) > max_points:
                    bucket_s = _min_bucket_for_cap(
                        since_ts, until_ts, max_points, initial_bucket=bucket_s
                    )

            cur = self._conn.execute(
                "SELECT "
                "(CAST(ts AS INTEGER) / ?) * ? AS bucket_ts, "
                "AVG(value) AS avg_v, "
                "MAX(CASE WHEN quality = 'estimated' THEN 1 ELSE 0 END) AS has_est, "
                "MAX(CASE WHEN quality = 'measured' THEN 1 ELSE 0 END) AS has_meas, "
                "MIN(quality) AS fallback_q "
                "FROM samples "
                "WHERE target_type=? AND target_id=? AND metric=? "
                "AND ts>=? AND ts<=? AND value IS NOT NULL "
                "GROUP BY bucket_ts "
                "ORDER BY bucket_ts ASC",
                (bucket_s, bucket_s, target_type, target_id, metric, since_ts, until_ts),
            )
            rows = cur.fetchall()

        out = []
        for bucket_ts, avg_v, has_est, has_meas, fallback_q in rows:
            if avg_v is None or not math.isfinite(avg_v):
                continue
            qual = "estimated" if has_est else ("measured" if has_meas else fallback_q)
            out.append({"ts": int(bucket_ts), "v": round(float(avg_v), 6), "q": qual})
        return out

    # -- events --------------------------------------------------------------
    def add_event(self, ts, kind, severity, target_type, target_id, message):
        if not self.enabled:
            return
        with self._lock:
            if not self.enabled or self._conn is None:
                return
            with self._conn:
                self._conn.execute(
                    "INSERT INTO events (ts, kind, severity, target_type, target_id, message) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (int(ts), kind, severity, target_type, target_id, message),
                )

    def list_events(self, since_ts=None, limit=50):
        if not self.enabled:
            return []
        limit = max(1, int(limit))
        with self._lock:
            if not self.enabled or self._conn is None:
                return []
            if since_ts is None:
                cur = self._conn.execute(
                    "SELECT ts, kind, severity, target_type, target_id, message "
                    "FROM events ORDER BY ts DESC, id DESC LIMIT ?",
                    (limit,),
                )
            else:
                cur = self._conn.execute(
                    "SELECT ts, kind, severity, target_type, target_id, message "
                    "FROM events WHERE ts>=? ORDER BY ts DESC, id DESC LIMIT ?",
                    (int(since_ts), limit),
                )
            rows = cur.fetchall()
        rows.reverse()  # ascending ts, most recent `limit`
        return [{"ts": r[0], "kind": r[1], "severity": r[2], "target_type": r[3],
                 "target_id": r[4], "message": r[5]} for r in rows]

    def count_events_since(self, ts):
        if not self.enabled:
            return 0
        with self._lock:
            if not self.enabled or self._conn is None:
                return 0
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
            if not self.enabled or self._conn is None:
                return (0, 0)
            with self._conn:
                cur = self._conn.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))
                n_samples = cur.rowcount
                cur = self._conn.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
                n_events = cur.rowcount
            try:
                self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            except sqlite3.Error:
                pass
        return (n_samples, n_events)

    def close(self):
        with self._lock:
            self.enabled = False
            conn = self._conn
            self._conn = None
            if conn is not None:
                try:
                    conn.commit()
                except sqlite3.Error:
                    pass
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
