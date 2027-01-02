from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .i18n import DEFAULT_LANG, normalize_lang

DATA_DIR = Path(os.environ.get("TGWORKER_DATA_DIR", "/app/data"))
DB_PATH = DATA_DIR / "state.db"
SESSION_PATH = DATA_DIR / "session"
SOCK_PATH = DATA_DIR / "control.sock"


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class StateStore:
    """Concurrency-safe SQLite store (WAL mode) for settings, workers, history checkpoints, and logs."""

    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS workers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                source_id INTEGER NOT NULL,
                source_title TEXT NOT NULL,
                source_username TEXT NOT NULL DEFAULT '',
                source_protected INTEGER NOT NULL DEFAULT 0,
                target_id INTEGER NOT NULL,
                target_title TEXT NOT NULL,
                target_username TEXT NOT NULL DEFAULT '',
                mode TEXT NOT NULL DEFAULT 'both',
                keep_caption INTEGER NOT NULL DEFAULT 1,
                strip_spoiler INTEGER NOT NULL DEFAULT 0,
                catchup_missed INTEGER NOT NULL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1,
                last_msg_id INTEGER NOT NULL DEFAULT 0,
                history_done INTEGER NOT NULL DEFAULT 0,
                copied_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                last_activity TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS copied_messages (
                worker_id INTEGER NOT NULL,
                msg_id INTEGER NOT NULL,
                copied_at TEXT NOT NULL,
                PRIMARY KEY (worker_id, msg_id),
                FOREIGN KEY (worker_id) REFERENCES workers(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                worker_id INTEGER,
                level TEXT NOT NULL,
                message TEXT NOT NULL
            );
            """
        )
        cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(workers)").fetchall()}
        if "strip_spoiler" not in cols:
            self._conn.execute("ALTER TABLE workers ADD COLUMN strip_spoiler INTEGER NOT NULL DEFAULT 0")
        if "catchup_missed" not in cols:
            self._conn.execute("ALTER TABLE workers ADD COLUMN catchup_missed INTEGER NOT NULL DEFAULT 0")
            # Backfill checkpoint from already-copied messages for existing workers so enabling catch-up stays safe.
            self._conn.execute(
                """
                UPDATE workers
                SET last_msg_id = COALESCE(
                    (SELECT MAX(msg_id) FROM copied_messages WHERE copied_messages.worker_id = workers.id),
                    0
                )
                WHERE last_msg_id = 0
                """
            )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # --- Settings ---
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )
        self._conn.commit()

    def clear_settings(self) -> None:
        lang = self.get_language()
        self._conn.execute("DELETE FROM settings")
        self._conn.execute("INSERT INTO settings (key, value) VALUES ('lang', ?)", (lang,))
        self._conn.commit()

    def get_language(self) -> str:
        return normalize_lang(self.get_setting("lang", DEFAULT_LANG))

    def set_language(self, lang: str) -> str:
        clean = normalize_lang(lang)
        self.set_setting("lang", clean)
        return clean

    def get_credentials(self) -> dict[str, Any] | None:
        api_id = self.get_setting("api_id")
        api_hash = self.get_setting("api_hash")
        phone = self.get_setting("phone")
        if not api_id or not api_hash:
            return None
        return {
            "api_id": int(api_id),
            "api_hash": api_hash,
            "phone": phone or "",
        }

    def get_bot_config(self) -> dict[str, Any]:
        token = (self.get_setting("bot_token") or "").strip()
        username = (self.get_setting("bot_username") or "").strip()
        admin_raw = (self.get_setting("bot_admin_id") or "").strip()
        notify_chat = (self.get_setting("bot_notify_chat_id") or "").strip()
        return {
            "enabled": bool(token),
            "token": token,
            "username": username,
            "admin_id": int(admin_raw) if admin_raw.lstrip("-").isdigit() else None,
            "notify_chat_id": notify_chat,
        }

    def set_bot_config(
        self,
        *,
        token: str,
        username: str = "",
        admin_id: int | None = None,
        notify_chat_id: str = "",
    ) -> None:
        self.set_setting("bot_token", token.strip())
        self.set_setting("bot_username", username.strip())
        if admin_id is not None:
            self.set_setting("bot_admin_id", str(int(admin_id)))
        self.set_setting("bot_notify_chat_id", str(notify_chat_id or "").strip())

    def clear_bot_config(self) -> None:
        self._conn.execute(
            "DELETE FROM settings WHERE key IN ('bot_token', 'bot_username', 'bot_admin_id', 'bot_notify_chat_id')"
        )
        self._conn.commit()

    # --- Workers ---
    def list_workers(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM workers ORDER BY id ASC").fetchall()
        return [dict(row) for row in rows]

    def get_worker(self, worker_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM workers WHERE id = ?", (worker_id,)).fetchone()
        return dict(row) if row else None

    def create_worker(
        self,
        *,
        name: str,
        source_id: int,
        source_title: str,
        source_username: str,
        source_protected: bool,
        target_id: int,
        target_title: str,
        target_username: str,
        mode: str = "both",
        keep_caption: bool = True,
        strip_spoiler: bool = False,
        catchup_missed: bool = True,
    ) -> dict[str, Any]:
        mode = mode if mode in ("both", "live", "history") else "both"
        history_done = 1 if mode == "live" else 0
        effective_catchup = 1 if (catchup_missed and mode in ("both", "live")) else 0
        cur = self._conn.execute(
            """
            INSERT INTO workers (
                name, source_id, source_title, source_username, source_protected,
                target_id, target_title, target_username, mode, keep_caption,
                strip_spoiler, catchup_missed, enabled, last_msg_id, history_done, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?)
            """,
            (
                name.strip() or f"{source_title} → {target_title}",
                int(source_id),
                source_title,
                source_username or "",
                1 if source_protected else 0,
                int(target_id),
                target_title,
                target_username or "",
                mode,
                1 if keep_caption else 0,
                1 if strip_spoiler else 0,
                effective_catchup,
                history_done,
                utc_now(),
            ),
        )
        self._conn.commit()
        return self.get_worker(int(cur.lastrowid))  # type: ignore[return-value]

    def set_worker_enabled(self, worker_id: int, enabled: bool) -> dict[str, Any] | None:
        self._conn.execute(
            "UPDATE workers SET enabled = ? WHERE id = ?",
            (1 if enabled else 0, worker_id),
        )
        self._conn.commit()
        return self.get_worker(worker_id)

    def set_worker_catchup(self, worker_id: int, enabled: bool) -> dict[str, Any] | None:
        self._conn.execute(
            "UPDATE workers SET catchup_missed = ? WHERE id = ?",
            (1 if enabled else 0, worker_id),
        )
        self._conn.commit()
        return self.get_worker(worker_id)

    def rename_worker(self, worker_id: int, new_name: str) -> dict[str, Any] | None:
        clean = new_name.strip()[:120]
        if not clean:
            return None
        cur = self._conn.execute(
            "UPDATE workers SET name = ? WHERE id = ?",
            (clean, worker_id),
        )
        self._conn.commit()
        return self.get_worker(worker_id) if cur.rowcount > 0 else None

    def delete_worker(self, worker_id: int) -> bool:
        cur = self._conn.execute("DELETE FROM workers WHERE id = ?", (worker_id,))
        self._conn.commit()
        return cur.rowcount > 0

    def is_copied(self, worker_id: int, msg_id: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM copied_messages WHERE worker_id = ? AND msg_id = ?",
            (worker_id, msg_id),
        ).fetchone()
        return row is not None

    def mark_copied(self, worker_id: int, msg_id: int, update_checkpoint: bool = False) -> None:
        now = utc_now()
        self._conn.execute(
            "INSERT OR IGNORE INTO copied_messages (worker_id, msg_id, copied_at) VALUES (?, ?, ?)",
            (worker_id, msg_id, now),
        )
        if update_checkpoint:
            self._conn.execute(
                """
                UPDATE workers
                SET copied_count = copied_count + 1,
                    last_msg_id = MAX(last_msg_id, ?),
                    last_error = '',
                    last_activity = ?
                WHERE id = ?
                """,
                (msg_id, now, worker_id),
            )
        else:
            self._conn.execute(
                """
                UPDATE workers
                SET copied_count = copied_count + 1,
                    last_error = '',
                    last_activity = ?
                WHERE id = ?
                """,
                (now, worker_id),
            )
        self._conn.commit()

    def update_checkpoint(self, worker_id: int, msg_id: int) -> None:
        self._conn.execute(
            "UPDATE workers SET last_msg_id = MAX(last_msg_id, ?) WHERE id = ?",
            (msg_id, worker_id),
        )
        self._conn.commit()

    def mark_history_done(self, worker_id: int) -> None:
        self._conn.execute(
            "UPDATE workers SET history_done = 1, last_activity = ? WHERE id = ?",
            (utc_now(), worker_id),
        )
        self._conn.commit()

    def record_failure(self, worker_id: int, error: str) -> None:
        self._conn.execute(
            """
            UPDATE workers
            SET failed_count = failed_count + 1,
                last_error = ?,
                last_activity = ?
            WHERE id = ?
            """,
            (error[:300], utc_now(), worker_id),
        )
        self._conn.commit()

    # --- Logs ---
    def add_log(self, level: str, message: str, worker_id: int | None = None) -> None:
        self._conn.execute(
            "INSERT INTO logs (ts, worker_id, level, message) VALUES (?, ?, ?, ?)",
            (utc_now(), worker_id, level.upper(), message[:500]),
        )
        self._conn.execute(
            "DELETE FROM logs WHERE id < (SELECT id FROM logs ORDER BY id DESC LIMIT 1 OFFSET 499)"
        )
        self._conn.commit()

    def list_logs(self, limit: int = 50, worker_id: int | None = None) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 200))
        if worker_id is not None:
            rows = self._conn.execute(
                "SELECT * FROM logs WHERE worker_id = ? ORDER BY id DESC LIMIT ?",
                (worker_id, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM logs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]
