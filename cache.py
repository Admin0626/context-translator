"""Best-effort, bounded storage for completed text translations."""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import TYPE_CHECKING

from config import Endpoint, chat_url, process_key

if TYPE_CHECKING:
    from translator import Context


def translation_key(endpoint: Endpoint, context: Context, text: str) -> str:
    rule = context.rule
    values = [chat_url(endpoint.base_url), endpoint.model, process_key(context.process),
              rule.domain, rule.glossary, rule.send_window_title, text.strip()]
    if rule.send_window_title:
        values.append(context.title)
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode("utf-8")).hexdigest()


class TranslationCache:
    def __init__(self, path: Path, limit: int = 2000) -> None:
        self.path = path
        self.limit = max(0, limit)

    @contextmanager
    def _connection(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=0.05)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS translations (
                key TEXT PRIMARY KEY, result TEXT NOT NULL, access_order INTEGER NOT NULL
            )""")
            yield db

    def get(self, key: str) -> str | None:
        try:
            with self._connection() as db:
                row = db.execute("""
                    UPDATE translations
                    SET access_order = (SELECT MAX(access_order) + 1 FROM translations)
                    WHERE key = ? RETURNING result
                """, (key,)).fetchone()
                return row[0] if row else None
        except (sqlite3.Error, OSError):
            return None

    def put(self, key: str, result: str) -> None:
        if not result.strip():
            return
        try:
            with self._connection() as db:
                db.execute("""
                    INSERT INTO translations (key, result, access_order)
                    VALUES (?, ?, (SELECT COALESCE(MAX(access_order), 0) + 1 FROM translations))
                    ON CONFLICT(key) DO UPDATE SET result = excluded.result, access_order = excluded.access_order
                """, (key, result))
                db.execute("""
                    DELETE FROM translations WHERE key IN (
                        SELECT key FROM translations ORDER BY access_order DESC LIMIT -1 OFFSET ?
                    )
                """, (self.limit,))
        except (sqlite3.Error, OSError):
            pass

    def count(self) -> int | None:
        try:
            with self._connection() as db:
                return db.execute("SELECT COUNT(*) FROM translations").fetchone()[0]
        except (sqlite3.Error, OSError):
            return None

    def clear(self) -> bool:
        try:
            with self._connection() as db:
                db.execute("DELETE FROM translations")
            return True
        except (sqlite3.Error, OSError):
            return False
