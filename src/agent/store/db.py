"""SQLite store. One file, no server, fully inspectable by a reviewer with `sqlite3`.

Holds four distinct concerns that all need durability across runs:
  1. de-duplication + idempotency  (articles, digests)
  2. the learning loop             (feedback, source_stats, entity_weights, topic_weights, exemplars)
  3. resilience state              (circuit, watermark)
  4. observability                 (runs)
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS articles (
    id            TEXT PRIMARY KEY,
    canonical_url TEXT NOT NULL,
    title         TEXT NOT NULL,
    publication   TEXT,
    source_id     TEXT,
    published_at  TEXT,
    first_seen_at TEXT NOT NULL,
    cluster_key   TEXT
);
CREATE INDEX IF NOT EXISTS idx_articles_first_seen ON articles(first_seen_at);
CREATE INDEX IF NOT EXISTS idx_articles_cluster    ON articles(cluster_key);

CREATE TABLE IF NOT EXISTS digests (
    digest_id    TEXT PRIMARY KEY,
    generated_at TEXT NOT NULL,
    sent_at      TEXT,
    mode         TEXT NOT NULL,
    transport    TEXT,
    story_count  INTEGER DEFAULT 0,
    payload      TEXT
);

CREATE TABLE IF NOT EXISTS digest_items (
    digest_id   TEXT NOT NULL,
    story_id    TEXT NOT NULL,
    rank        INTEGER NOT NULL,
    title       TEXT,
    url         TEXT,
    publication TEXT,
    entity      TEXT,
    category    TEXT,
    score       REAL,
    PRIMARY KEY (digest_id, story_id)
);

CREATE TABLE IF NOT EXISTS feedback (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    digest_id   TEXT NOT NULL,
    story_id    TEXT NOT NULL,
    signal      TEXT NOT NULL,           -- up | down
    received_at TEXT NOT NULL,
    message_id  TEXT UNIQUE              -- Gmail id: makes feedback ingest idempotent
);

CREATE TABLE IF NOT EXISTS source_stats (
    publication TEXT PRIMARY KEY,
    ups         INTEGER DEFAULT 0,
    downs       INTEGER DEFAULT 0,
    shown       INTEGER DEFAULT 0,
    updated_at  TEXT
);

CREATE TABLE IF NOT EXISTS entity_weights (
    entity          TEXT PRIMARY KEY,
    weight          REAL DEFAULT 1.0,
    last_engaged_at TEXT,
    updated_at      TEXT
);

CREATE TABLE IF NOT EXISTS topic_weights (
    category   TEXT PRIMARY KEY,
    weight     REAL DEFAULT 1.0,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS exemplars (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    headline   TEXT NOT NULL,
    label      TEXT NOT NULL,            -- keep | drop
    reason     TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS circuit (
    source_id            TEXT PRIMARY KEY,
    consecutive_failures INTEGER DEFAULT 0,
    open_until           TEXT,
    last_error           TEXT,
    updated_at           TEXT
);

CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS runs (
    run_id      TEXT PRIMARY KEY,
    mode        TEXT,
    started_at  TEXT,
    finished_at TEXT,
    status      TEXT,
    stats       TEXT,
    error       TEXT
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Store:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        try:
            yield self._conn
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    def close(self) -> None:
        self._conn.close()

    # --- de-duplication ---------------------------------------------------------------
    def seen_ids(self, ids: list[str]) -> set[str]:
        """Which of these article ids have we already processed on a previous run?"""
        if not ids:
            return set()
        out: set[str] = set()
        for i in range(0, len(ids), 400):          # stay under SQLite's variable limit
            chunk = ids[i : i + 400]
            q = f"SELECT id FROM articles WHERE id IN ({','.join('?' * len(chunk))})"
            out.update(r["id"] for r in self._conn.execute(q, chunk))
        return out

    def record_articles(self, rows: list[dict[str, Any]]) -> None:
        with self.tx() as c:
            c.executemany(
                """INSERT OR IGNORE INTO articles
                   (id, canonical_url, title, publication, source_id, published_at,
                    first_seen_at, cluster_key)
                   VALUES (:id,:canonical_url,:title,:publication,:source_id,
                           :published_at,:first_seen_at,:cluster_key)""",
                rows,
            )

    # --- idempotency ------------------------------------------------------------------
    def digest_exists(self, digest_id: str) -> bool:
        r = self._conn.execute(
            "SELECT sent_at FROM digests WHERE digest_id=?", (digest_id,)
        ).fetchone()
        return bool(r and r["sent_at"])

    def record_digest(
        self, digest_id: str, mode: str, story_count: int,
        payload: str, sent: bool, transport: str = "",
    ) -> None:
        with self.tx() as c:
            c.execute(
                """INSERT INTO digests (digest_id, generated_at, sent_at, mode, transport,
                                        story_count, payload)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(digest_id) DO UPDATE SET
                     sent_at=excluded.sent_at, mode=excluded.mode,
                     transport=excluded.transport, story_count=excluded.story_count,
                     payload=excluded.payload""",
                (digest_id, _now(), _now() if sent else None, mode, transport,
                 story_count, payload),
            )

    def record_digest_items(self, digest_id: str, items: list[dict[str, Any]]) -> None:
        if not items:
            return
        with self.tx() as c:
            c.executemany(
                """INSERT OR REPLACE INTO digest_items
                   (digest_id, story_id, rank, title, url, publication, entity, category, score)
                   VALUES (:digest_id,:story_id,:rank,:title,:url,:publication,
                           :entity,:category,:score)""",
                items,
            )
            for it in items:
                c.execute(
                    """INSERT INTO source_stats (publication, shown, updated_at)
                       VALUES (?,1,?)
                       ON CONFLICT(publication) DO UPDATE SET
                         shown=shown+1, updated_at=excluded.updated_at""",
                    (it["publication"], _now()),
                )

    def breaking_count(self, day: str) -> int:
        """Interrupts actually delivered on `day` (YYYY-MM-DD). Only sent ones count --
        a dry run or a failed transport must not consume the day's interrupt budget."""
        with self.tx() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM digests "
                "WHERE mode = 'breaking' AND sent_at IS NOT NULL "
                "AND substr(generated_at, 1, 10) = ?",
                (day,),
            ).fetchone()
        return int(row[0]) if row else 0

    def last_digest(self) -> Optional[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM digests WHERE sent_at IS NOT NULL ORDER BY sent_at DESC LIMIT 1"
        ).fetchone()

    # --- watermark --------------------------------------------------------------------
    def get_kv(self, key: str, default: Optional[str] = None) -> Optional[str]:
        r = self._conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return r["value"] if r else default

    def set_kv(self, key: str, value: str) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO kv (key,value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def get_watermark(self) -> Optional[datetime]:
        raw = self.get_kv("watermark")
        if not raw:
            return None
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            return None

    def set_watermark(self, dt: datetime) -> None:
        self.set_kv("watermark", dt.astimezone(timezone.utc).isoformat())

    # --- circuit breaker --------------------------------------------------------------
    def circuit_open(self, source_id: str) -> bool:
        r = self._conn.execute(
            "SELECT open_until FROM circuit WHERE source_id=?", (source_id,)
        ).fetchone()
        if not r or not r["open_until"]:
            return False
        try:
            return datetime.fromisoformat(r["open_until"]) > datetime.now(timezone.utc)
        except ValueError:
            return False

    def record_fetch(
        self, source_id: str, ok: bool, error: str = "",
        threshold: int = 3, cooldown_hours: int = 6,
    ) -> None:
        """Success resets the breaker; N consecutive failures opens it for a cooldown."""
        with self.tx() as c:
            if ok:
                c.execute(
                    """INSERT INTO circuit (source_id, consecutive_failures, open_until,
                                            last_error, updated_at)
                       VALUES (?,0,NULL,NULL,?)
                       ON CONFLICT(source_id) DO UPDATE SET
                         consecutive_failures=0, open_until=NULL, last_error=NULL,
                         updated_at=excluded.updated_at""",
                    (source_id, _now()),
                )
                return
            row = c.execute(
                "SELECT consecutive_failures FROM circuit WHERE source_id=?", (source_id,)
            ).fetchone()
            fails = (row["consecutive_failures"] if row else 0) + 1
            open_until = (
                (datetime.now(timezone.utc) + timedelta(hours=cooldown_hours)).isoformat()
                if fails >= threshold else None
            )
            c.execute(
                """INSERT INTO circuit (source_id, consecutive_failures, open_until,
                                        last_error, updated_at)
                   VALUES (?,?,?,?,?)
                   ON CONFLICT(source_id) DO UPDATE SET
                     consecutive_failures=excluded.consecutive_failures,
                     open_until=excluded.open_until, last_error=excluded.last_error,
                     updated_at=excluded.updated_at""",
                (source_id, fails, open_until, error[:500], _now()),
            )

    # --- learning ---------------------------------------------------------------------
    def add_feedback(self, digest_id: str, story_id: str, signal: str, message_id: str) -> bool:
        """Idempotent on Gmail message id -- re-reading the inbox can't double-count."""
        try:
            with self.tx() as c:
                c.execute(
                    """INSERT INTO feedback (digest_id, story_id, signal, received_at, message_id)
                       VALUES (?,?,?,?,?)""",
                    (digest_id, story_id, signal, _now(), message_id),
                )
            return True
        except sqlite3.IntegrityError:
            return False

    def unapplied_feedback(self) -> list[sqlite3.Row]:
        """Feedback joined to the story it refers to, so we know publication/entity/category."""
        cutoff = self.get_kv("feedback_applied_through", "1970-01-01T00:00:00+00:00")
        return list(self._conn.execute(
            """SELECT f.*, d.publication, d.entity, d.category, d.title
               FROM feedback f LEFT JOIN digest_items d
                 ON d.digest_id=f.digest_id AND d.story_id=f.story_id
               WHERE f.received_at > ? ORDER BY f.received_at""",
            (cutoff,),
        ))

    def bump_source(self, publication: str, signal: str) -> None:
        col = "ups" if signal == "up" else "downs"
        with self.tx() as c:
            c.execute(
                f"""INSERT INTO source_stats (publication, {col}, updated_at) VALUES (?,1,?)
                    ON CONFLICT(publication) DO UPDATE SET
                      {col}={col}+1, updated_at=excluded.updated_at""",
                (publication, _now()),
            )

    def source_scores(self, alpha: float = 3.0, beta: float = 1.0) -> dict[str, float]:
        """Beta-Bernoulli posterior mean per publication, normalized around 1.0.

        The shrinkage prior means one angry thumbs-down doesn't nuke a source: a publication
        needs sustained feedback to move off the neutral prior.
        """
        out: dict[str, float] = {}
        for r in self._conn.execute("SELECT publication, ups, downs FROM source_stats"):
            ups, downs = r["ups"] or 0, r["downs"] or 0
            posterior = (alpha + ups) / (alpha + beta + ups + downs)
            neutral = alpha / (alpha + beta)
            out[r["publication"]] = round(posterior / neutral, 4)
        return out

    def entity_weights(self) -> dict[str, float]:
        return {
            r["entity"]: r["weight"]
            for r in self._conn.execute("SELECT entity, weight FROM entity_weights")
        }

    def set_entity_weight(self, entity: str, weight: float, engaged: bool = False) -> None:
        with self.tx() as c:
            c.execute(
                """INSERT INTO entity_weights (entity, weight, last_engaged_at, updated_at)
                   VALUES (?,?,?,?)
                   ON CONFLICT(entity) DO UPDATE SET
                     weight=excluded.weight, updated_at=excluded.updated_at,
                     last_engaged_at=COALESCE(excluded.last_engaged_at, last_engaged_at)""",
                (entity, round(weight, 4), _now() if engaged else None, _now()),
            )

    def topic_weights(self) -> dict[str, float]:
        return {
            r["category"]: r["weight"]
            for r in self._conn.execute("SELECT category, weight FROM topic_weights")
        }

    def set_topic_weight(self, category: str, weight: float) -> None:
        with self.tx() as c:
            c.execute(
                """INSERT INTO topic_weights (category, weight, updated_at) VALUES (?,?,?)
                   ON CONFLICT(category) DO UPDATE SET
                     weight=excluded.weight, updated_at=excluded.updated_at""",
                (category, round(weight, 4), _now()),
            )

    def add_exemplar(self, headline: str, label: str, reason: str = "") -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO exemplars (headline,label,reason,created_at) VALUES (?,?,?,?)",
                (headline[:300], label, reason[:200], _now()),
            )

    def exemplars(self, limit: int = 12) -> list[sqlite3.Row]:
        return list(self._conn.execute(
            "SELECT headline,label,reason FROM exemplars ORDER BY id DESC LIMIT ?", (limit,)
        ))

    # --- observability ----------------------------------------------------------------
    def start_run(self, run_id: str, mode: str) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO runs (run_id,mode,started_at,status) VALUES (?,?,?,?)",
                (run_id, mode, _now(), "running"),
            )

    def finish_run(self, run_id: str, status: str, stats: dict, error: str = "") -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE runs SET finished_at=?, status=?, stats=?, error=? WHERE run_id=?",
                (_now(), status, json.dumps(stats), error[:1000], run_id),
            )
