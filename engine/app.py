"""Сборка приложения: клиенты Telethon, модули, запуск и остановка."""
import argparse
import asyncio

from telethon import TelegramClient

from .admin_bot import AdminBot
from .collector import Collector
from .config import Config
from .connection import ConnectionSupervisor
from .context import Context
from .db import Db
from .drafts import DraftManager
from .janitor import Janitor
from .utils import logger, setup_logging


class Application:
    def __init__(self, cfg, user=None, bot=None, db=None, translator=None):
        # connection_retries=-1: переподключаться бесконечно (по умолчанию Telethon сдаётся после 5 попыток)
        conn = dict(connection_retries=-1, retry_delay=3, auto_reconnect=True, request_retries=5)
        user = user or TelegramClient("user_session", cfg.api_id, cfg.api_hash, **conn)  # второй аккаунт
        bot = bot or TelegramClient("bot_session", cfg.api_id, cfg.api_hash, **conn)     # бот
        self.ctx = Context(cfg, db or Db(), user, bot, translator)
        self.drafts = DraftManager(self.ctx)
        self.collector = Collector(self.ctx, self.drafts)
        self.admin = AdminBot(self.ctx, self.drafts, self.collector)
        self.conn = ConnectionSupervisor(self.ctx)
        self.janitor = Janitor(self.ctx, self.drafts)

    async def run(self):
        ctx, cfg = self.ctx, self.ctx.cfg
        try:
            await ctx.bot.start(bot_token=cfg.bot_token)
            # весь текст бота — простой: в названиях каналов и промптах бывают * _ ` , их не надо разбирать как markdown
            ctx.bot.parse_mode = None
            await ctx.user.start()  # при первом запуске спросит телефон/код/2FA второго аккаунта
            await ctx.user.get_dialogs()  # прогрев кэша, чтобы находить каналы по id

            self.collector.register()
            self.admin.register()

            try:  # догнать то, что случилось, пока скрипт был выключен
                await ctx.user.catch_up()
            except Exception as e:
                logger.warning("catch_up при старте не удался: %s: %s", type(e).__name__, e)

            try:
                await self.admin.send_menu()
            except Exception as e:
                logger.warning("Не удалось написать админу (%s). Напиши боту /start с основного аккаунта.", e)

            logger.info("Работаю. Источников: %d. Ctrl+C — остановка.", len(ctx.sources))
            await asyncio.gather(
                self.conn.keep_alive(ctx.user, "userbot"),
                self.conn.keep_alive(ctx.bot, "bot"),
                self.conn.watchdog(),
                self.collector.sweep_loop(),
                self.janitor.loop(),
            )
        finally:
            for c in (ctx.user, ctx.bot):
                try:
                    await c.disconnect()
                except Exception:
                    pass
            logger.info("Клиенты отключены")


async def main():
    parser = argparse.ArgumentParser(description="Telegram forwarder with moderation bot")
    parser.add_argument("--disable-console-log", "-q", action="store_true",
                        help="Логировать только в файл")
    args = parser.parse_args()
    setup_logging(args.disable_console_log)

    try:
        app = Application(Config.from_env())
    except ValueError as e:
        logger.error("Ошибка конфигурации: %s", e)
        print("\nПроверь .env (шаблон: .env.example).")
        return
    try:
        await app.run()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass


def cli():
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
