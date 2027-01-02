"""SQLite storage for playlists, download history, language choices and the admin chat."""

import os
import sqlite3
import time

# Railway sets RAILWAY_VOLUME_MOUNT_PATH when a volume is attached. Without one
# the database is lost on every redeploy.
DATA_DIR = os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or "data"
os.makedirs(DATA_DIR, exist_ok=True)

db = sqlite3.connect(os.path.join(DATA_DIR, "bot.db"))
db.execute("PRAGMA journal_mode=WAL;")
db.execute("PRAGMA busy_timeout=5000;")
db.executescript(
    """
    CREATE TABLE IF NOT EXISTS playlist (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        kind TEXT NOT NULL,
        file_id TEXT NOT NULL,
        file_unique_id TEXT NOT NULL,
        title TEXT NOT NULL,
        UNIQUE (user_id, file_unique_id)
    );
    CREATE TABLE IF NOT EXISTS history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        url TEXT NOT NULL,
        title TEXT NOT NULL,
        platform TEXT NOT NULL,
        kind TEXT NOT NULL,
        label TEXT NOT NULL,
        format TEXT NOT NULL,
        bitrate TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS media_cache (
        media_key TEXT PRIMARY KEY,
        url TEXT NOT NULL,
        platform TEXT NOT NULL,
        title TEXT NOT NULL,
        duration INTEGER,
        size INTEGER NOT NULL,
        kind TEXT NOT NULL,
        file_id TEXT NOT NULL,
        created REAL NOT NULL,
        used REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS links (token TEXT PRIMARY KEY, url TEXT NOT NULL, used REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS languages (user_id INTEGER PRIMARY KEY, lang TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    INSERT OR IGNORE INTO users (user_id) SELECT user_id FROM languages;
    INSERT OR IGNORE INTO users (user_id) SELECT DISTINCT user_id FROM history;
    INSERT OR IGNORE INTO users (user_id) SELECT DISTINCT user_id FROM playlist;
    """
)


def track_user(user_id: int) -> None:
    with db:
        db.execute(
            "INSERT INTO users (user_id, last_seen) VALUES (?, CURRENT_TIMESTAMP) "
            "ON CONFLICT(user_id) DO UPDATE SET last_seen = CURRENT_TIMESTAMP",
            (user_id,),
        )


def all_user_ids() -> list[int]:
    return [row[0] for row in db.execute("SELECT user_id FROM users").fetchall()]


def add_item(user_id: int, kind: str, file_id: str, file_unique_id: str, title: str) -> bool:
    """Return False if the file is already in the user's playlist."""
    with db:
        cur = db.execute(
            "INSERT OR IGNORE INTO playlist (user_id, kind, file_id, file_unique_id, title) "
            "VALUES (?, ?, ?, ?, ?)",
            (user_id, kind, file_id, file_unique_id, title),
        )
    return cur.rowcount == 1


def list_items(user_id: int) -> list[tuple[int, str]]:
    return db.execute(
        "SELECT id, title FROM playlist WHERE user_id = ? ORDER BY id DESC", (user_id,)
    ).fetchall()


def get_item(user_id: int, item_id: int) -> tuple[str, str, str] | None:
    return db.execute(
        "SELECT kind, file_id, title FROM playlist WHERE user_id = ? AND id = ?",
        (user_id, item_id),
    ).fetchone()


def delete_item(user_id: int, item_id: int) -> None:
    with db:
        db.execute("DELETE FROM playlist WHERE user_id = ? AND id = ?", (user_id, item_id))


def get_language(user_id: int) -> str | None:
    row = db.execute("SELECT lang FROM languages WHERE user_id = ?", (user_id,)).fetchone()
    return row[0] if row else None


def set_language(user_id: int, lang: str) -> None:
    with db:
        db.execute("INSERT OR REPLACE INTO languages VALUES (?, ?)", (user_id, lang))


def get_setting(key: str) -> str | None:
    row = db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_setting(key: str, value: str) -> None:
    with db:
        db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, value))


HISTORY_LIMIT = 50


def add_history(user_id: int, url: str, title: str, platform: str,
                kind: str, label: str, format: str, bitrate: str) -> int:
    with db:
        cur = db.execute(
            "INSERT INTO history (user_id, url, title, platform, kind, label, format, bitrate) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (user_id, url, title, platform, kind, label, format, bitrate),
        )
        db.execute(
            "DELETE FROM history WHERE user_id = ? AND id NOT IN "
            "(SELECT id FROM history WHERE user_id = ? ORDER BY id DESC LIMIT ?)",
            (user_id, user_id, HISTORY_LIMIT),
        )
    return cur.lastrowid


def finish_history(history_id: int, status: str) -> None:
    with db:
        db.execute("UPDATE history SET status = ? WHERE id = ?", (status, history_id))


def fail_interrupted() -> None:
    """Requests still pending at startup were cut off by a restart."""
    with db:
        db.execute("UPDATE history SET status = 'failed' WHERE status = 'pending'")


def list_history(user_id: int, limit: int = 8) -> list[tuple]:
    return db.execute(
        "SELECT id, title, platform, label, status, created FROM history "
        "WHERE user_id = ? ORDER BY id DESC LIMIT ?",
        (user_id, limit),
    ).fetchall()


def get_history(user_id: int, history_id: int) -> tuple | None:
    return db.execute(
        "SELECT url, title, platform, kind, label, format, bitrate FROM history "
        "WHERE user_id = ? AND id = ?",
        (user_id, history_id),
    ).fetchone()


def clear_history(user_id: int) -> None:
    """Pending requests stay, so they can still be followed."""
    with db:
        db.execute("DELETE FROM history WHERE user_id = ? AND status != 'pending'", (user_id,))


# Inline mode's cache of uploaded videos.
CACHE_TTL = 30 * 24 * 3600  # since last use
CACHE_MAX_ENTRIES = 5000
MEDIA_FIELDS = ("url", "platform", "title", "duration", "size", "kind", "file_id")


def get_media(key: str) -> dict | None:
    row = db.execute(
        f"SELECT {', '.join(MEDIA_FIELDS)} FROM media_cache WHERE media_key = ? AND used > ?",
        (key, time.time() - CACHE_TTL),
    ).fetchone()
    if not row:
        return None
    with db:
        db.execute("UPDATE media_cache SET used = ? WHERE media_key = ?", (time.time(), key))
    return dict(zip(MEDIA_FIELDS, row))


def save_media(key: str, item: dict) -> None:
    now = time.time()
    with db:
        db.execute(
            f"INSERT OR REPLACE INTO media_cache (media_key, {', '.join(MEDIA_FIELDS)}, created, used) "
            f"VALUES ({', '.join('?' * (len(MEDIA_FIELDS) + 3))})",
            (key, *(item[f] for f in MEDIA_FIELDS), now, now),
        )
    clean_cache()


def delete_media(key: str) -> None:
    with db:
        db.execute("DELETE FROM media_cache WHERE media_key = ?", (key,))


def clean_cache() -> None:
    """Drop entries unused for a month, and the oldest beyond the size cap."""
    with db:
        for table in ("media_cache", "links"):
            db.execute(f"DELETE FROM {table} WHERE used <= ?", (time.time() - CACHE_TTL,))
            db.execute(
                f"DELETE FROM {table} WHERE rowid NOT IN "
                f"(SELECT rowid FROM {table} ORDER BY used DESC LIMIT ?)",
                (CACHE_MAX_ENTRIES,),
            )


def save_link(token: str, url: str) -> None:
    """Remember a link behind a short token, for the button that opens the bot."""
    with db:
        db.execute("INSERT OR REPLACE INTO links VALUES (?, ?, ?)", (token, url, time.time()))


def get_link(token: str) -> str | None:
    row = db.execute("SELECT url FROM links WHERE token = ?", (token,)).fetchone()
    return row[0] if row else None
