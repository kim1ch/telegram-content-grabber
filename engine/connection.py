"""Присмотр за соединением: бесконечное переподключение, watchdog, догон после восстановления."""
import asyncio

from .config import PROBE_TIMEOUT, WATCHDOG_INTERVAL
from .utils import logger


class ConnectionSupervisor:
    def __init__(self, ctx):
        self.ctx = ctx
        self._reconnecting = set()

    async def on_user_reconnected(self):
        logger.info("Userbot: догоняю пропущенные обновления и проверяю историю каналов")
        try:
            await self.ctx.user.catch_up()
        except Exception as e:
            logger.warning("catch_up не удался: %s: %s", type(e).__name__, e)
        self.ctx.sync_now.set()

    async def reconnect(self, client, name):
        self._reconnecting.add(name)
        delay = 3
        try:
            while True:
                try:
                    logger.info("%s: переподключаюсь...", name)
                    if not client.is_connected():
                        await client.connect()
                    if not await client.is_user_authorized():
                        raise ConnectionError("сессия не авторизована")
                    await asyncio.wait_for(client.get_me(), PROBE_TIMEOUT)
                    logger.info("%s: соединение восстановлено", name)
                    if client is self.ctx.user:
                        await self.on_user_reconnected()
                    return
                except Exception as e:
                    logger.warning("%s: переподключение не удалось (%s: %s), повтор через %d с",
                                   name, type(e).__name__, e, delay)
                    try:
                        await client.disconnect()  # следующая попытка — с чистого соединения
                    except Exception:
                        pass
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 60)
        finally:
            self._reconnecting.discard(name)

    async def keep_alive(self, client, name):
        """
        Вместо одноразового run_until_disconnected: если клиент отвалился (в т.ч. из-за смерти
        цикла обновлений Telethon), переподключаем и догоняем историю, а не молча живём без него.
        """
        while True:
            try:
                await client.run_until_disconnected()
                logger.warning("%s: соединение закрыто", name)
            except Exception as e:
                logger.error("%s: соединение прервано: %s: %s", name, type(e).__name__, e)
            await asyncio.sleep(2)
            await self.reconnect(client, name)

    async def watchdog(self):
        """Периодически проверяет, что Telegram отвечает; пишет в лог потерю и возврат связи."""
        alive = {"userbot": True, "bot": True}
        while True:
            await asyncio.sleep(WATCHDOG_INTERVAL)
            for name, client in (("userbot", self.ctx.user), ("bot", self.ctx.bot)):
                if name in self._reconnecting:
                    continue
                try:
                    await asyncio.wait_for(client.get_me(), PROBE_TIMEOUT)
                except Exception as e:
                    if alive[name]:
                        logger.warning("%s: нет ответа от Telegram (%s) — жду переподключения Telethon",
                                       name, type(e).__name__)
                        alive[name] = False
                    continue
                if not alive[name]:
                    logger.info("%s: связь с Telegram восстановлена", name)
                    alive[name] = True
                    if client is self.ctx.user:
                        await self.on_user_reconnected()
