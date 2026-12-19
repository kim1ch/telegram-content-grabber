"""Уборка: старые файлы в media/, перенос старых черновиков на «медиа в превью», автоархив залежавшихся."""
import asyncio
import os
import shutil
import time

from .config import JANITOR_INTERVAL, MEDIA_DIR, STALE_DAYS
from .utils import logger

RECENT_SECONDS = 600  # папки, в которых что-то менялось недавно, не трогаем (там может идти загрузка)


def tree_size(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def tree_mtime(path):
    newest = os.path.getmtime(path)
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            try:
                newest = max(newest, os.path.getmtime(os.path.join(root, name)))
            except OSError:
                pass
    return newest


def mb(n):
    return f"{n / 1024 / 1024:.1f} МБ"


class Janitor:
    def __init__(self, ctx, drafts):
        self.ctx = ctx
        self.drafts = drafts

    @property
    def db(self):
        return self.ctx.db

    async def run_once(self):
        async with self.ctx.proc_lock:  # не мешаем создающимся в этот момент черновикам
            await self.migrate_legacy()
            self.sweep_orphans()
        await self.archive_stale()

    async def loop(self):
        while True:
            try:
                await self.run_once()
            except Exception:
                logger.exception("Сбой уборки")
            await asyncio.sleep(JANITOR_INTERVAL)

    async def migrate_legacy(self):
        """
        Черновики прошлой версии держат медиа на диске. Если превью в чате с ботом живо и содержит
        всё медиа, файлы на диске не нужны — освобождаем место. Иначе оставляем как есть.
        """
        freed = 0
        for draft_id in self.db.legacy_local_ids():
            d = self.db.get_draft(draft_id)
            n = len(d["media"])
            try:
                refs = await self.drafts._preview_media(d)
            except Exception as e:
                logger.warning("Уборка: не удалось проверить превью черновика #%s: %s", draft_id, e)
                continue
            if n and len(refs) == n:
                path = self.drafts.draft_dir(draft_id)
                freed += tree_size(path) if path.exists() else 0
                shutil.rmtree(path, ignore_errors=True)
                self.db.update_draft(draft_id, media=[], media_n=n)
                logger.info("Уборка: черновик #%s перенесён на медиа в превью, файлы удалены", draft_id)
        if freed:
            logger.info("Уборка: освобождено %s (старые черновики)", mb(freed))

    def sweep_orphans(self):
        """Удалить папки media/<id>, которым не соответствует живой черновик, и пустые остатки."""
        if not MEDIA_DIR.exists():
            return
        freed, removed = 0, 0
        now = time.time()
        for entry in MEDIA_DIR.iterdir():
            if not entry.is_dir() or not entry.name.isdigit():
                continue
            draft_id = int(entry.name)
            if draft_id in self.ctx.busy:
                continue
            d = self.db.get_draft(draft_id)
            # нужны только: ещё не доведённые до админа черновики и старые черновики с файлами на диске
            keep = bool(d) and d["status"] in ("new", "pending") and (d["control_id"] is None or d["media"])
            if keep:
                continue
            if now - tree_mtime(entry) < RECENT_SECONDS:
                continue
            freed += tree_size(entry)
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
        if removed:
            logger.info("Уборка: удалено папок без черновика: %d, освобождено %s", removed, mb(freed))

    async def archive_stale(self):
        """Черновики, по которым нет решения дольше STALE_DAYS, уходят в архив вместе с превью."""
        if STALE_DAYS <= 0:
            return
        count = 0
        for draft_id in self.db.stale_pending(time.time() - STALE_DAYS * 86400):
            if draft_id in self.ctx.busy:
                continue
            self.ctx.busy.add(draft_id)
            try:
                d = self.db.get_draft(draft_id)
                if not d or d["status"] != "pending":
                    continue
                self.db.update_draft(draft_id, status="archived")
                await self.drafts.delete_msgs(d["preview_ids"] + [d["control_id"]])
                shutil.rmtree(self.drafts.draft_dir(draft_id), ignore_errors=True)
                count += 1
            finally:
                self.ctx.busy.discard(draft_id)
        if count:
            logger.info("Автоархив: %d черновик(ов) без решения старше %d дн.", count, STALE_DAYS)
            try:
                await self.ctx.bot.send_message(
                    self.ctx.cfg.admin_id,
                    f"🗂 Автоархив: {count} черновик(ов) без решения старше {STALE_DAYS} дн. убраны из чата.",
                )
            except Exception as e:
                logger.warning("Не удалось уведомить админа об автоархиве: %s", e)
