"""Конфигурация: переменные окружения (.env) и константы надёжности."""
import os
import re
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

MEDIA_DIR = Path("media")
MEDIA_DIR.mkdir(exist_ok=True)
CAPTION_LIMIT = 1024  # лимит подписи к медиа

SYNC_INTERVAL = int(os.getenv("SYNC_INTERVAL", "60"))      # как часто перечитывать историю, сек
SETTLE_SECONDS = int(os.getenv("SETTLE_SECONDS", "20"))    # свежие посты (< N сек) оставляем live-событиям
HISTORY_LIMIT = int(os.getenv("HISTORY_LIMIT", "200"))     # макс. сообщений на один источник за проверку
CATCHUP_HOURS = int(os.getenv("CATCHUP_HOURS", "48"))      # посты старше не импортируем при догоне
MAX_ATTEMPTS = int(os.getenv("MAX_ATTEMPTS", "5"))         # попыток обработки поста, потом 'failed'
DOWNLOAD_RETRIES = 3                                       # быстрых повторов загрузки внутри одной попытки
WATCHDOG_INTERVAL = 30                                     # период проверки связи, сек
PROBE_TIMEOUT = 25                                         # таймаут проверки связи, сек

MAX_MEDIA_MB = int(os.getenv("MAX_MEDIA_MB", "50"))        # файлы больше не скачиваем (0 — без лимита)
STALE_DAYS = int(os.getenv("STALE_DAYS", "3"))             # черновик без решения старше N дней уходит в архив (0 — выкл.)
JANITOR_INTERVAL = int(os.getenv("JANITOR_INTERVAL", "3600"))  # период уборки media/ и автоархива, сек


@dataclass
class Config:
    api_id: int
    api_hash: str
    bot_token: str
    admin_id: int
    target: object  # @username или числовой id целевого канала

    @classmethod
    def from_env(cls):
        env = {k: os.getenv(k) for k in ("API_ID", "API_HASH", "BOT_TOKEN", "ADMIN_ID", "TARGET_CHANNEL")}
        missing = [k for k, v in env.items() if not v]
        if missing:
            raise ValueError(f"Не заданы переменные: {', '.join(missing)}")
        target = env["TARGET_CHANNEL"].strip()
        return cls(
            api_id=int(env["API_ID"]),
            api_hash=env["API_HASH"],
            bot_token=env["BOT_TOKEN"],
            admin_id=int(env["ADMIN_ID"]),
            target=int(target) if re.fullmatch(r"-?\d+", target) else target,
        )
