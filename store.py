"""SQLite message cache with full-text search.

Writes go through one connection on the event loop thread and are committed in batches (see `commit`)
to spare SD cards and other flash storage. Reads use read-only connections, one per worker thread, so a
slow query never stalls the event loop, and give up after `read_timeout` seconds.
"""

import logging
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY,
    channel_id  INTEGER NOT NULL,
    channel     TEXT NOT NULL,
    guild       TEXT,
    author      TEXT NOT NULL,
    content     TEXT NOT NULL,
    attachments TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    edited_at   TEXT
);
CREATE INDEX IF NOT EXISTS messages_channel_time ON messages (channel_id, created_at);
CREATE INDEX IF NOT EXISTS messages_time ON messages (created_at);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    content, author, channel, content='messages', content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts (rowid, content, author, channel)
    VALUES (new.id, new.content, new.author, new.channel);
END;
CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
    INSERT INTO messages_fts (messages_fts, rowid, content, author, channel)
    VALUES ('delete', old.id, old.content, old.author, old.channel);
    INSERT INTO messages_fts (rowid, content, author, channel)
    VALUES (new.id, new.content, new.author, new.channel);
END;

-- One row per channel, kept current by a trigger, so listing channels never scans every message.
CREATE TABLE IF NOT EXISTS channels (
    channel_id   INTEGER PRIMARY KEY,
    channel      TEXT NOT NULL,
    guild        TEXT,
    messages     INTEGER NOT NULL,
    last_message TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS channels_ai AFTER INSERT ON messages BEGIN
    INSERT INTO channels (channel_id, channel, guild, messages, last_message)
    VALUES (new.channel_id, new.channel, new.guild, 1, new.created_at)
    ON CONFLICT (channel_id) DO UPDATE SET
        messages = messages + 1,
        channel = iif(excluded.last_message >= last_message, excluded.channel, channel),
        guild = iif(excluded.last_message >= last_message, excluded.guild, guild),
        last_message = max(last_message, excluded.last_message);
END;
"""

# Fills `channels` for caches made before it existed: counts come from an index, names from each
# channel's newest message. Rerunning it is harmless.
BACKFILL_CHANNELS = """
INSERT OR REPLACE INTO channels (channel_id, channel, guild, messages, last_message)
SELECT c.channel_id, m.channel, m.guild, c.n, c.last
FROM (SELECT channel_id, COUNT(*) AS n, MAX(created_at) AS last FROM messages GROUP BY channel_id) c
JOIN messages m ON m.id = (SELECT id FROM messages WHERE channel_id = c.channel_id
                           ORDER BY created_at DESC LIMIT 1)
"""

log = logging.getLogger(__name__)
COLUMNS = "id, channel_id, channel, guild, author, content, attachments, created_at, edited_at"


class QueryTimeout(Exception):
    """A read ran past `Store.read_timeout` and was interrupted."""


class Store:
    def __init__(self, path: Path, read_timeout: float = 20):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.uri = path.resolve().as_uri() + "?mode=ro"
        self.read_timeout = read_timeout
        self.local = threading.local()  # each reading thread's connection and deadline
        self.db = sqlite3.connect(path)  # the writer; only the event loop thread uses it
        self.db.executescript("PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000;" + SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        if self.db.execute("PRAGMA user_version").fetchone()[0] >= 1:
            return
        log.info("Indexing channels (once; can take a minute on a large cache)")
        started = time.monotonic()
        self.db.execute("BEGIN")
        self.db.execute(BACKFILL_CHANNELS)
        self.db.execute("PRAGMA user_version = 1")
        self.db.commit()
        log.info("Indexed channels in %.1fs", time.monotonic() - started)

    def save(self, rows: list[dict]) -> None:
        """Upsert messages. Readers see them once committed (see `commit`)."""
        self.db.executemany(
            f"""INSERT INTO messages ({COLUMNS})
                VALUES (:id, :channel_id, :channel, :guild, :author, :content,
                        :attachments, :created_at, :edited_at)
                ON CONFLICT (id) DO UPDATE SET
                    content = excluded.content,
                    attachments = excluded.attachments,
                    edited_at = excluded.edited_at""",
            rows,
        )

    def commit(self) -> None:
        if self.db.in_transaction:
            self.db.commit()

    def _reader(self) -> sqlite3.Connection:
        db = getattr(self.local, "db", None)
        if db is None:
            db = self.local.db = sqlite3.connect(self.uri, uri=True)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA busy_timeout=5000")
            # SQLite calls this every few thousand steps; a true return aborts the query.
            db.set_progress_handler(lambda: time.monotonic() > self.local.deadline, 10_000)
        return db

    def _rows(self, sql: str, *args) -> list[dict]:
        """Run a read on this thread's connection. Call from a worker thread, never the event loop."""
        db = self._reader()
        self.local.deadline = time.monotonic() + self.read_timeout
        try:
            rows = db.execute(sql, args).fetchall()
        except sqlite3.OperationalError as e:
            if time.monotonic() > self.local.deadline:
                raise QueryTimeout from e
            raise
        # Ids as strings, like Discord's API: they overflow JSON clients' 53-bit numbers.
        return [{k: str(v) if k in ("id", "channel_id") else v for k, v in dict(r).items()} for r in rows]

    def search(self, query: str, limit: int, channel_id: int | None = None) -> list[dict]:
        # Message ids are Discord snowflakes, so newest first is highest rowid first. FTS5 walks its
        # index in that order and stops at the limit, instead of sorting every match by created_at.
        cols = ", ".join("m." + c for c in COLUMNS.split(", "))
        sql = f"""SELECT {cols} FROM messages_fts f JOIN messages m ON m.id = f.rowid
                  WHERE messages_fts MATCH ? AND (? IS NULL OR m.channel_id = ?)
                  ORDER BY f.rowid DESC LIMIT ?"""
        try:
            return self._rows(sql, query, channel_id, channel_id, limit)
        except sqlite3.OperationalError:
            # Plain text with stray punctuation isn't valid FTS5 syntax; search the words literally.
            words = " ".join('"' + w.replace('"', '""') + '"' for w in query.split())
            return self._rows(sql, words, channel_id, channel_id, limit) if words else []

    def recent(self, since: str, limit: int) -> list[dict]:
        return self._rows(
            f"SELECT {COLUMNS} FROM messages WHERE created_at >= ? ORDER BY created_at DESC LIMIT ?",
            since, limit,
        )

    def conversation(self, channel_id: int, before: str | None, limit: int) -> list[dict]:
        """Up to `limit` messages before `before` (default: now), oldest first."""
        rows = self._rows(
            f"""SELECT {COLUMNS} FROM messages WHERE channel_id = ? AND created_at < ?
                ORDER BY created_at DESC LIMIT ?""",
            channel_id, before or "9999", limit,
        )
        return rows[::-1]

    def channels(self) -> list[dict]:
        return self._rows(
            "SELECT channel_id, channel, guild, messages, last_message FROM channels ORDER BY last_message DESC"
        )
