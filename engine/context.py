"""Общий контекст приложения: клиенты, БД, настройки, примитивы синхронизации."""
import asyncio

from .llm import Translator
from .settings import Settings


class Context:
    def __init__(self, cfg, db, user, bot, translator=None):
        self.cfg = cfg
        self.db = db
        self.user = user  # Telethon-клиент второго аккаунта (читает каналы)
        self.bot = bot    # Telethon-клиент бота (модерация)
        self.settings = Settings(db)
        self.translator = translator or Translator()

        self.sources = {pid for pid, _ in db.sources()}
        self.proc_lock = asyncio.Lock()   # одна обработка поста за раз (live / история / повтор)
        self.sync_now = asyncio.Event()   # попросить внеочередную проверку истории
        self.busy = set()                 # черновики, по которым идёт публикация/архивация/перевод
