"""SQLite: источники, черновики и настройки. Совместим со старыми базами (только ADD COLUMN / CREATE IF NOT EXISTS)."""
import json
import sqlite3
import time


class Db:
    def __init__(self, path="forwarder.db"):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS sources (
                peer_id INTEGER PRIMARY KEY,
                title   TEXT
            );
            CREATE TABLE IF NOT EXISTS drafts (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                source_id   INTEGER,
                src_msg_id  INTEGER,
                text        TEXT DEFAULT '',
                media       TEXT DEFAULT '[]',
                status      TEXT DEFAULT 'pending',
                preview_ids TEXT DEFAULT '[]',
                control_id  INTEGER,
                created_at  REAL,
                UNIQUE(source_id, src_msg_id)
            );
            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT
            );
        """)
        self.conn.commit()
        self._migrate()

    def _migrate(self):
        """Совместимость со старой БД: только добавляем nullable-колонки, ничего не трогая."""
        def cols(table):
            return {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}

        if "attempts" not in cols("drafts"):
            self.conn.execute("ALTER TABLE drafts ADD COLUMN attempts INTEGER DEFAULT 0")
        if "last_error" not in cols("drafts"):
            self.conn.execute("ALTER TABLE drafts ADD COLUMN last_error TEXT")
        if "text_orig" not in cols("drafts"):
            self.conn.execute("ALTER TABLE drafts ADD COLUMN text_orig TEXT")  # оригинал, если текст переведён
        if "media_n" not in cols("drafts"):
            self.conn.execute("ALTER TABLE drafts ADD COLUMN media_n INTEGER")  # сколько медиа у поста (файлы на диске не храним)
        if "media_custom" not in cols("drafts"):
            self.conn.execute("ALTER TABLE drafts ADD COLUMN media_custom INTEGER DEFAULT 0")  # 1 — медиа заменил админ
        if "note" not in cols("drafts"):
            self.conn.execute("ALTER TABLE drafts ADD COLUMN note TEXT")  # пометка для админа (напр. файл слишком большой)
        if "last_id" not in cols("sources"):
            self.conn.execute("ALTER TABLE sources ADD COLUMN last_id INTEGER")  # «водяной знак» проверки истории
        self.conn.commit()

    # --- настройки ---
    def get_setting(self, key, default=None):
        r = self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return r["value"] if r else default

    def set_setting(self, key, value):
        if value is None:
            self.conn.execute("DELETE FROM settings WHERE key = ?", (key,))
        else:
            self.conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
        self.conn.commit()

    # --- источники ---
    def sources(self):
        return [(r["peer_id"], r["title"]) for r in self.conn.execute("SELECT peer_id, title FROM sources")]

    def add_source(self, peer_id, title):
        self.conn.execute(
            "INSERT INTO sources (peer_id, title) VALUES (?, ?) "
            "ON CONFLICT(peer_id) DO UPDATE SET title = excluded.title",
            (peer_id, title),
        )
        self.conn.commit()

    def remove_source(self, peer_id):
        self.conn.execute("DELETE FROM sources WHERE peer_id = ?", (peer_id,))
        self.conn.commit()

    def source_title(self, peer_id):
        r = self.conn.execute("SELECT title FROM sources WHERE peer_id = ?", (peer_id,)).fetchone()
        return r["title"] if r else str(peer_id)

    def get_watermark(self, peer_id):
        r = self.conn.execute("SELECT last_id FROM sources WHERE peer_id = ?", (peer_id,)).fetchone()
        return r["last_id"] if r else None

    def set_watermark(self, peer_id, last_id):
        """Водяной знак только растёт."""
        self.conn.execute(
            "UPDATE sources SET last_id = ? WHERE peer_id = ? AND (last_id IS NULL OR last_id < ?)",
            (last_id, peer_id, last_id),
        )
        self.conn.commit()

    def max_src_msg_id(self, peer_id):
        r = self.conn.execute("SELECT MAX(src_msg_id) AS m FROM drafts WHERE source_id = ?", (peer_id,)).fetchone()
        return r["m"]

    # --- черновики ---
    def add_draft(self, source_id, src_msg_id, text):
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO drafts (source_id, src_msg_id, text, status, created_at) "
            "VALUES (?, ?, ?, 'new', ?)",
            (source_id, src_msg_id, text, time.time()),
        )
        self.conn.commit()
        return cur.lastrowid if cur.rowcount else None  # None -> дубликат

    def get_draft(self, draft_id):
        r = self.conn.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["media"] = json.loads(d["media"] or "[]")
        d["preview_ids"] = json.loads(d["preview_ids"] or "[]")
        return d

    def get_draft_by_key(self, source_id, src_msg_id):
        r = self.conn.execute(
            "SELECT id FROM drafts WHERE source_id = ? AND src_msg_id = ?", (source_id, src_msg_id)
        ).fetchone()
        return self.get_draft(r["id"]) if r else None

    def update_draft(self, draft_id, **fields):
        cols, vals = [], []
        for k, v in fields.items():  # ключи только из нашего кода
            cols.append(f"{k} = ?")
            vals.append(json.dumps(v) if isinstance(v, list) else v)
        self.conn.execute(f"UPDATE drafts SET {', '.join(cols)} WHERE id = ?", (*vals, draft_id))
        self.conn.commit()

    def pending_ids(self):
        """Черновики, реально показанные админу (есть сообщение с кнопками)."""
        rows = self.conn.execute(
            "SELECT id FROM drafts WHERE status = 'pending' AND control_id IS NOT NULL ORDER BY id"
        )
        return [r["id"] for r in rows]

    def legacy_local_ids(self):
        """Показанные черновики прошлой версии, у которых медиа ещё лежит на диске."""
        rows = self.conn.execute(
            "SELECT id FROM drafts WHERE status = 'pending' AND control_id IS NOT NULL "
            "AND media IS NOT NULL AND media != '[]' ORDER BY id"
        )
        return [r["id"] for r in rows]

    def stale_pending(self, created_before):
        """Показанные, но так и не обработанные черновики старше указанного времени."""
        rows = self.conn.execute(
            "SELECT id FROM drafts WHERE status = 'pending' AND control_id IS NOT NULL "
            "AND created_at < ? ORDER BY id",
            (created_before,),
        )
        return [r["id"] for r in rows]

    def unfinished(self, max_attempts):
        """Черновики, которые не дошли до админа (сбой загрузки/показа), в т.ч. из старой версии."""
        rows = self.conn.execute(
            "SELECT id, source_id, src_msg_id FROM drafts "
            "WHERE control_id IS NULL AND status IN ('new', 'pending') "
            "AND COALESCE(attempts, 0) < ? ORDER BY id",
            (max_attempts,),
        )
        return [dict(r) for r in rows]
