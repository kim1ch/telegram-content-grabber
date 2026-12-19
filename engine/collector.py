"""Сбор постов из каналов-источников: live-события + проверка истории (страховка от потерь)."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

from telethon import events

from .config import CATCHUP_HOURS, HISTORY_LIMIT, SETTLE_SECONDS, SYNC_INTERVAL, MAX_ATTEMPTS
from .utils import logger, safe


class Collector:
    def __init__(self, ctx, drafts):
        self.ctx = ctx
        self.drafts = drafts
        self._sync_err = {}  # последняя ошибка проверки по источнику (чтобы не спамить логом)

    @property
    def db(self):
        return self.ctx.db

    @property
    def user(self):
        return self.ctx.user

    def register(self):
        self.user.add_event_handler(self.on_source_message, events.NewMessage())
        self.user.add_event_handler(self.on_source_album, events.Album())

    # ───────── live ─────────

    @safe
    async def on_source_message(self, event):
        msg = event.message
        if msg.grouped_id or event.chat_id not in self.ctx.sources:
            return  # альбомы обрабатывает on_source_album
        await self.drafts.create_draft(event.chat_id, [msg], origin="live")

    @safe
    async def on_source_album(self, event):
        if event.chat_id not in self.ctx.sources:
            return
        msgs = list(event.messages)
        try:  # перечитываем альбом целиком: событие могло прийти с неполным набором
            full = await self.fetch_group(event.chat_id, min(m.id for m in msgs))
            if full and len(full) >= len(msgs):
                msgs = full
        except Exception as e:
            logger.warning("Не удалось перечитать альбом, использую данные события: %s", e)
        await self.drafts.create_draft(event.chat_id, msgs, origin="live")

    async def fetch_group(self, source_id, key):
        """Сообщение key и, если оно часть альбома, все сообщения альбома. None — сообщение удалено."""
        return await self.drafts.fetch_group(source_id, key)

    # ───────── проверка истории ─────────

    async def init_watermark(self, source_id):
        """Для нового источника старт — «с этого момента»: старую историю не импортируем."""
        latest = await self.user.get_messages(source_id, limit=1)
        self.db.set_watermark(source_id, latest[0].id if latest else 0)

    async def sync_source(self, source_id):
        """Найти в истории канала сообщения, которых ещё нет в БД, и обработать их."""
        title = self.db.source_title(source_id)
        wm = self.db.get_watermark(source_id)
        if wm is None:
            latest = await self.user.get_messages(source_id, limit=1)
            latest_id = latest[0].id if latest else 0
            known = self.db.max_src_msg_id(source_id)  # для старой БД: продолжаем с последнего черновика
            wm = known if known is not None else latest_id
            self.db.set_watermark(source_id, wm)
            logger.info("Источник «%s»: проверка истории начинается с сообщения #%s", title, wm)

        fetched = []
        async for m in self.user.iter_messages(source_id, min_id=wm, reverse=True, limit=HISTORY_LIMIT):
            fetched.append(m)
        if not fetched:
            return
        if len(fetched) >= HISTORY_LIMIT:
            logger.warning("Источник «%s»: накопилось ≥%d новых сообщений, остальное обработаю следующими проверками",
                           title, HISTORY_LIMIT)

        groups = []  # подряд идущие сообщения одного альбома — одна группа
        for m in fetched:
            if m.grouped_id and groups and groups[-1][0].grouped_id == m.grouped_id:
                groups[-1].append(m)
            else:
                groups.append([m])

        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=CATCHUP_HOURS)
        new_wm = wm
        for g in groups:
            newest = max(m.date for m in g)
            gmax = max(m.id for m in g)
            if newest < cutoff:  # слишком старое — не импортируем, но знак двигаем
                new_wm = max(new_wm, gmax)
                continue
            if (now - newest).total_seconds() < SETTLE_SECONDS:
                break  # совсем свежее: пусть обработает live-событие; вернёмся на следующей проверке
            try:
                await self.drafts.create_draft(source_id, g, origin="history")
            except Exception:
                logger.exception("Источник «%s»: сбой обработки сообщения #%s, остановка проверки", title, g[0].id)
                break
            new_wm = max(new_wm, gmax)  # строка в БД уже есть (или пост обработан) — потерять его нельзя
        self.db.set_watermark(source_id, new_wm)

    async def retry_unfinished(self):
        """Повторить черновики, не дошедшие до админа (сбой загрузки/показа, в т.ч. из старой версии)."""
        for row in self.db.unfinished(MAX_ATTEMPTS):
            sid, key = row["source_id"], row["src_msg_id"]
            if sid not in self.ctx.sources:
                self.db.update_draft(row["id"], status="skipped")
                continue
            try:
                msgs = await self.fetch_group(sid, key)
                if msgs is None:
                    self.db.update_draft(row["id"], status="skipped")
                    logger.warning("Сообщение #%s в «%s» удалено в источнике — черновик #%s пропущен",
                                   key, self.db.source_title(sid), row["id"])
                    continue
                await self.drafts.create_draft(sid, msgs, origin="retry")
            except Exception:
                logger.exception("Повтор черновика #%s не удался", row["id"])

    async def sweep(self, reason):
        if not self.user.is_connected():
            logger.warning("Проверка истории (%s) отложена: userbot не подключён", reason)
            return
        level = logging.DEBUG if reason == "периодическая" else logging.INFO
        logger.log(level, "Проверка истории (%s): источников %d", reason, len(self.ctx.sources))
        await self.retry_unfinished()
        for sid in list(self.ctx.sources):
            title = self.db.source_title(sid)
            try:
                await self.sync_source(sid)
                if self._sync_err.pop(sid, None):
                    logger.info("Источник «%s»: проверка истории снова работает", title)
            except Exception as e:
                err = f"{type(e).__name__}: {e}"
                if self._sync_err.get(sid) != err:  # одну и ту же ошибку пишем один раз
                    logger.error("Источник «%s»: не удалось проверить историю: %s", title, err)
                    self._sync_err[sid] = err
            await asyncio.sleep(0.3)

    async def sweep_loop(self):
        reason = "запуск"
        while True:
            try:
                await self.sweep(reason)
            except Exception:
                logger.exception("Сбой проверки истории")
            try:
                await asyncio.wait_for(self.ctx.sync_now.wait(), SYNC_INTERVAL)
                reason = "по запросу/после реконнекта"
            except asyncio.TimeoutError:
                reason = "периодическая"
            self.ctx.sync_now.clear()
