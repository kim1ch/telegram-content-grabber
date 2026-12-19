"""
Черновики: создание из постов, показ админу, публикация, перевод.

Медиа на диске не хранится: файл скачивается один раз, уходит в превью-сообщение бота и сразу
удаляется. Дальше (перерисовка черновика, публикация) бот берёт медиа из СВОЕГО превью-сообщения —
для бота это его собственный файл в Telegram. Если превью удалено, медиа докачивается из канала.
"""
import asyncio
import shutil
import time
from pathlib import Path

from telethon import Button, utils
from telethon.extensions import html as tl_html
from telethon.tl.types import MessageMediaWebPage

from .config import CAPTION_LIMIT, DOWNLOAD_RETRIES, MAX_ATTEMPTS, MAX_MEDIA_MB, MEDIA_DIR
from .llm import TranslationError
from .utils import logger, plain


class MediaUnavailable(Exception):
    """Медиа черновика получить нельзя (превью удалено, а оригинал недоступен)."""


class DraftManager:
    def __init__(self, ctx):
        self.ctx = ctx

    # короткие доступы (клиенты берём из ctx каждый раз — их можно подменить)
    @property
    def db(self):
        return self.ctx.db

    @property
    def bot(self):
        return self.ctx.bot

    @property
    def user(self):
        return self.ctx.user

    @property
    def admin_id(self):
        return self.ctx.cfg.admin_id

    # ───────── вспомогательное ─────────

    @staticmethod
    def draft_dir(draft_id):
        return MEDIA_DIR / str(draft_id)

    @staticmethod
    def has_downloadable(m):
        """Есть ли в сообщении фото/видео/файл, которое можно скачать (превью ссылок — не медиа)."""
        media = getattr(m, "media", None)
        if not media or isinstance(media, MessageMediaWebPage):
            return False
        return bool(getattr(m, "photo", None) or getattr(m, "document", None))

    @staticmethod
    def media_count(d):
        """Сколько медиа у черновика: локальные файлы (старые черновики) или счётчик (новые)."""
        return len(d["media"]) or (d.get("media_n") or 0)

    @staticmethod
    def media_size(m):
        f = getattr(m, "file", None)
        return getattr(f, "size", None) if f else None

    def split_by_size(self, msgs):
        """Разделить сообщения с медиа на «скачиваем» и «слишком большие» (лимит MAX_MEDIA_MB)."""
        limit = MAX_MEDIA_MB * 1024 * 1024
        kept, dropped = [], []
        for m in msgs:
            if not self.has_downloadable(m):
                continue
            size = self.media_size(m)
            (dropped if limit and size and size > limit else kept).append(m)
        return kept, dropped

    @staticmethod
    def msg_link(source_id, msg_id):
        real_id, _ = utils.resolve_id(source_id)
        return f"https://t.me/c/{real_id}/{msg_id}"

    async def delete_msgs(self, ids):
        ids = [i for i in ids if i]
        if not ids:
            return
        try:
            await self.bot.delete_messages(self.admin_id, ids)
        except Exception as e:
            logger.warning("Не удалось удалить сообщения %s: %s", ids, e)

    async def fetch_group(self, source_id, key):
        """Сообщение key и, если оно часть альбома, все сообщения альбома. None — сообщение удалено."""
        got = await self.user.get_messages(source_id, ids=list(range(key, key + 10)))
        got = [m for m in got if m]
        first = next((m for m in got if m.id == key), None)
        if first is None:
            return None
        if not first.grouped_id:
            return [first]
        return [m for m in got if m.grouped_id == first.grouped_id]

    async def send_content(self, target, d, media=None):
        """
        Отправить пост (текст/медиа/альбом). Возвращает id отправленных сообщений.
        media: список путей к файлам ИЛИ готовых медиа-объектов Telegram; по умолчанию — d["media"].
        """
        text = d["text"]
        media = d["media"] if media is None else media
        if not media:
            m = await self.bot.send_message(target, text or "(пусто)", parse_mode="html")
            return [m.id]

        files = media if len(media) > 1 else media[0]
        if len(plain(text)) > CAPTION_LIMIT:
            # подпись слишком длинная: медиа отдельно, текст следом
            res = await self.bot.send_file(target, files)
            ids = [m.id for m in (res if isinstance(res, list) else [res])]
            m = await self.bot.send_message(target, text, parse_mode="html")
            return ids + [m.id]

        res = await self.bot.send_file(target, files, caption=text or None, parse_mode="html")
        return [m.id for m in (res if isinstance(res, list) else [res])]

    def draft_buttons(self, d):
        i = d["id"]
        rows = [
            [Button.inline("✅ Выложить", f"pub:{i}"), Button.inline("🗂 В архив", f"arc:{i}")],
            [Button.inline("✏️ Текст", f"txt:{i}"), Button.inline("🖼 Заменить медиа", f"med:{i}")],
        ]
        extra = []
        if d["text"]:
            if d.get("text_orig") is None:
                extra.append(Button.inline("🌐 На английский", f"tr:{i}"))
            else:
                extra.append(Button.inline("↩️ Оригинал", f"or:{i}"))
        if self.media_count(d):
            extra.append(Button.inline("🧹 Убрать медиа", f"clr:{i}"))
        if extra:
            rows.append(extra)
        return rows

    # ───────── медиа из превью ─────────

    async def _preview_media(self, d):
        """Медиа-объекты из превью-сообщений бота (его собственные файлы в Telegram)."""
        ids = [i for i in d["preview_ids"] if i]
        if not ids:
            return []
        try:
            msgs = await self.bot.get_messages(self.admin_id, ids=ids)
        except Exception as e:
            logger.warning("Черновик #%s: не удалось прочитать превью: %s: %s", d["id"], type(e).__name__, e)
            return []
        if not isinstance(msgs, list):
            msgs = [msgs]
        return [m.media for m in msgs
                if m and getattr(m, "media", None) and not isinstance(m.media, MessageMediaWebPage)]

    async def _redownload(self, d):
        """Запасной путь: заново скачать медиа из канала-источника (вызывающий удалит папку)."""
        if d.get("media_custom"):
            raise MediaUnavailable(
                "превью с медиа удалено, а медиа ты заменял вручную — пришли его заново (🖼 Заменить медиа)"
            )
        msgs = await self.fetch_group(d["source_id"], d["src_msg_id"])
        if not msgs:
            raise MediaUnavailable("превью удалено, а исходный пост в канале уже недоступен")
        kept, _ = self.split_by_size([m for m in msgs if getattr(m, "action", None) is None][:10])
        if not kept:
            raise MediaUnavailable("в исходном посте не нашлось медиа")
        return await self.download_source_media(kept, d["id"])

    def drop_local_media(self, draft_id):
        """Локальные файлы больше не нужны: медиа живёт в превью-сообщении бота."""
        shutil.rmtree(self.draft_dir(draft_id), ignore_errors=True)
        self.db.update_draft(draft_id, media=[])

    # ───────── показ и публикация ─────────

    async def show_draft(self, draft_id, media=None):
        """
        Показать (или перерисовать) черновик: превью + сообщение с кнопками.
        media — готовые медиа/пути (например, только что присланные админом); иначе берём из
        локальных файлов (свежий черновик), из прежнего превью или докачиваем из канала.
        Старое превью удаляется только после того, как новое отправлено.
        """
        d = self.db.get_draft(draft_id)
        n = self.media_count(d)
        tmp_download = False
        if media is None:
            if d["media"] and all(Path(p).exists() for p in d["media"]):
                media = d["media"]
            elif n:
                refs = await self._preview_media(d)
                if len(refs) == n:
                    media = refs
                else:
                    media = await self._redownload(d)
                    tmp_download = True
            else:
                media = []

        ids = []
        try:
            ids = await self.send_content(self.admin_id, d, media=media)
            head = f"📝 Черновик #{d['id']} · {self.db.source_title(d['source_id'])}"
            if n:
                head += f"\n🖼 Медиа: {n}"
            if d.get("text_orig") is not None:
                head += "\n🌐 Переведено на английский (оригинал сохранён)"
            if d.get("note"):
                head += f"\n{d['note']}"
            ctrl = await self.bot.send_message(
                self.admin_id, head, buttons=self.draft_buttons(d), reply_to=ids[0]
            )
        except Exception:
            await self.delete_msgs(ids)  # не оставляем превью-сироту без кнопок
            raise
        finally:
            if tmp_download:
                shutil.rmtree(self.draft_dir(draft_id), ignore_errors=True)

        old = d["preview_ids"] + [d["control_id"]]
        self.db.update_draft(draft_id, preview_ids=ids, control_id=ctrl.id)
        await self.delete_msgs(old)

    async def publish(self, d):
        """Опубликовать черновик в целевой канал. Медиа берётся из превью бота, без скачивания."""
        target = self.ctx.cfg.target
        n = self.media_count(d)
        if n == 0:
            return await self.send_content(target, d, media=[])
        if d["media"] and all(Path(p).exists() for p in d["media"]):  # черновик прошлой версии
            return await self.send_content(target, d, media=d["media"])

        refs = await self._preview_media(d)
        if len(refs) == n:
            try:
                return await self.send_content(target, d, media=refs)
            except Exception as e:
                if d.get("media_custom"):
                    raise
                logger.warning("Черновик #%s: публикация из превью не удалась (%s: %s) — скачиваю медиа заново",
                               d["id"], type(e).__name__, e)
        elif d.get("media_custom"):
            raise MediaUnavailable(
                "превью с медиа удалено, а медиа ты заменял вручную — пришли его заново (🖼 Заменить медиа)"
            )
        else:
            logger.warning("Черновик #%s: превью с медиа не найдено — скачиваю медиа заново", d["id"])

        paths = await self._redownload(d)
        try:
            return await self.send_content(target, d, media=paths)
        finally:
            shutil.rmtree(self.draft_dir(d["id"]), ignore_errors=True)

    async def close_draft(self, d, label):
        await self.delete_msgs(d["preview_ids"] + [d["control_id"]])
        shutil.rmtree(self.draft_dir(d["id"]), ignore_errors=True)
        snippet = plain(d["text"])[:60].replace("\n", " ") or "(без текста)"
        await self.bot.send_message(self.admin_id, f"{label} #{d['id']}: {snippet}")

    # ───────── перевод ─────────

    async def translate_draft(self, draft_id):
        """Перевести текст черновика на английский; оригинал сохраняется. Бросает TranslationError."""
        d = self.db.get_draft(draft_id)
        if not d["text"]:
            raise TranslationError("в черновике нет текста")
        new = await self.ctx.translator.translate(d["text"], self.ctx.settings.llm_config())
        orig = d["text_orig"] if d["text_orig"] is not None else d["text"]
        self.db.update_draft(draft_id, text=new, text_orig=orig)
        await self.show_draft(draft_id)

    async def restore_original(self, draft_id):
        d = self.db.get_draft(draft_id)
        if d["text_orig"] is None:
            return
        self.db.update_draft(draft_id, text=d["text_orig"], text_orig=None)
        await self.show_draft(draft_id)

    async def _maybe_autotranslate(self, draft_id, text, key, title):
        st = self.ctx.settings
        if not (text and st.auto_translate and st.is_configured):
            return
        try:
            new = await self.ctx.translator.translate(text, st.llm_config())
        except Exception as e:  # перевод не должен ломать создание черновика
            logger.warning("Автоперевод сообщения #%s из «%s» не удался: %s — показываю оригинал", key, title, e)
            return
        self.db.update_draft(draft_id, text=new, text_orig=text)
        logger.info("Автоперевод сообщения #%s из «%s» выполнен", key, title)

    # ───────── скачивание из источника ─────────

    async def download_media(self, msgs, draft_id):
        """Скачать медиа из сообщений в папку черновика. Сейчас не используется основным потоком
        (медиа от админа берётся из его сообщений без скачивания); оставлено для совместимости."""
        folder = self.draft_dir(draft_id) / str(int(time.time() * 1000))
        folder.mkdir(parents=True, exist_ok=True)
        paths = []
        for m in msgs[:10]:  # в альбоме максимум 10
            if m.media and not isinstance(m.media, MessageMediaWebPage):
                p = await m.download_media(file=f"{folder}/")
                if p:
                    paths.append(str(p))
        return paths

    async def download_source_media(self, expected, draft_id):
        """
        Скачать медиа поста из источника. Любая ошибка = исключение (пост НЕ считается обработанным).
        Внутри — несколько быстрых повторов; дальше повторяет периодическая проверка.
        """
        if not expected:
            return []
        last_err = None
        for attempt in range(1, DOWNLOAD_RETRIES + 1):
            shutil.rmtree(self.draft_dir(draft_id), ignore_errors=True)  # без остатков прошлой попытки
            folder = self.draft_dir(draft_id) / "src"
            folder.mkdir(parents=True, exist_ok=True)
            try:
                paths = []
                for m in expected:
                    p = await m.download_media(file=f"{folder}/")
                    if not p:
                        raise RuntimeError(f"download_media вернул пустой результат для сообщения #{m.id}")
                    paths.append(str(p))
                return paths
            except Exception as e:
                last_err = e
                logger.warning(
                    "Ошибка загрузки медиа (черновик #%s, попытка загрузки %d/%d): %s: %s",
                    draft_id, attempt, DOWNLOAD_RETRIES, type(e).__name__, e,
                )
                if attempt < DOWNLOAD_RETRIES:
                    await asyncio.sleep(2 * attempt)
        shutil.rmtree(self.draft_dir(draft_id), ignore_errors=True)
        raise last_err

    # ───────── создание черновика ─────────

    async def create_draft(self, source_id, msgs, origin="live"):
        """
        Создать черновик из сообщений (одно сообщение или альбом).
        origin: 'live' — событие, 'history' — проверка истории, 'retry' — повтор незавершённого.
        Возвращает True, если пост обработан/не требует действий, False — нужно повторить позже.
        """
        async with self.ctx.proc_lock:
            return await self._create_draft_locked(source_id, list(msgs), origin)

    async def _create_draft_locked(self, source_id, msgs, origin):
        if not msgs:
            return True
        msgs = sorted(msgs, key=lambda m: m.id)
        key = msgs[0].id  # ключ дедупликации: минимальный id сообщения/альбома
        title = self.db.source_title(source_id)

        row = self.db.get_draft_by_key(source_id, key)
        if row and (row["status"] not in ("new", "pending") or row["control_id"] is not None):
            return True  # уже обработано (дубликат)
        if row and origin != "retry":
            return False  # незавершённый черновик — им займётся повтор

        real = [m for m in msgs if getattr(m, "action", None) is None]  # без служебных сообщений
        if not real:
            if row:
                self.db.update_draft(row["id"], status="skipped")
            return True

        text_msg = next((m for m in real if m.raw_text), real[0])
        text = tl_html.unparse(text_msg.raw_text or "", text_msg.entities or [])
        expected, dropped = self.split_by_size(real[:10])  # слишком большие файлы не скачиваем
        note = None
        if dropped:
            note = (f"⚠️ Не скачано (больше {MAX_MEDIA_MB} МБ): {len(dropped)} шт. "
                    f"Оригинал: {self.msg_link(source_id, key)}")

        if row:
            draft_id = row["id"]
            attempts = row["attempts"] or 0
            logger.info("Повторная попытка: сообщение #%s из «%s», черновик #%s, попытка %d/%d",
                        key, title, draft_id, attempts + 1, MAX_ATTEMPTS)
            self.db.update_draft(draft_id, text=text, text_orig=None)
        else:
            if origin == "history":
                logger.warning("Обнаружено пропущенное сообщение #%s в «%s» — создаю черновик", key, title)
            draft_id = self.db.add_draft(source_id, key, text)
            if draft_id is None:
                return True
            attempts = 0

        # 1) медиа (на диск — только на время показа превью)
        try:
            reuse = bool(
                row and row["status"] == "pending" and row["media"]
                and len(row["media"]) == len(expected)
                and all(Path(p).exists() for p in row["media"])
            )
            paths = row["media"] if reuse else await self.download_source_media(expected, draft_id)
        except Exception as e:
            return await self._draft_failed(draft_id, source_id, key, attempts, e)

        if not text and not paths:
            self.db.update_draft(draft_id, status="skipped")
            logger.info("Сообщение #%s из «%s» пропущено: нет текста и поддерживаемого медиа", key, title)
            if dropped:
                try:
                    await self.bot.send_message(
                        self.admin_id,
                        f"⚠️ Пост из «{title}» пропущен: медиа больше {MAX_MEDIA_MB} МБ, текста нет.\n"
                        f"{self.msg_link(source_id, key)}",
                    )
                except Exception as e:
                    logger.warning("Не удалось уведомить админа о пропущенном посте: %s", e)
            return True

        # медиа гарантированно на диске — только теперь пост «готов»
        self.db.update_draft(draft_id, media=paths, media_n=len(paths), media_custom=0, note=note,
                             status="pending", last_error=None)

        # 2) автоперевод (если включён в Settings); при сбое показываем оригинал
        await self._maybe_autotranslate(draft_id, text, key, title)

        # 3) показать админу
        try:
            await self.show_draft(draft_id)
        except Exception as e:
            logger.warning(
                "Черновик #%s (сообщение #%s, «%s»): не удалось показать админу: %s: %s — повторю при следующей проверке",
                draft_id, key, title, type(e).__name__, e,
            )
            return False

        # 4) превью отправлено: у бота есть своя копия файла в Telegram, локальные файлы удаляем
        self.drop_local_media(draft_id)
        logger.info("Черновик #%s создан: сообщение #%s из «%s», медиа: %d (локальные файлы удалены)",
                    draft_id, key, title, len(paths))
        return True

    async def _draft_failed(self, draft_id, source_id, key, attempts, err):
        title = self.db.source_title(source_id)
        if self.user.is_connected():
            attempts += 1  # пока нет связи, попытки не сжигаем
        self.db.update_draft(draft_id, attempts=attempts, last_error=f"{type(err).__name__}: {err}"[:500])
        logger.error("Ошибка обработки сообщения #%s в «%s» (черновик #%s, попытка %d/%d): %s: %s",
                     key, title, draft_id, attempts, MAX_ATTEMPTS, type(err).__name__, err)
        if attempts >= MAX_ATTEMPTS:
            self.db.update_draft(draft_id, status="failed")
            shutil.rmtree(self.draft_dir(draft_id), ignore_errors=True)
            logger.error("Сообщение #%s в «%s» не удалось обработать за %d попыток — отказываюсь",
                         key, title, MAX_ATTEMPTS)
            try:
                await self.bot.send_message(
                    self.admin_id,
                    f"❌ Не удалось обработать пост из «{title}» за {MAX_ATTEMPTS} попыток.\n"
                    f"{self.msg_link(source_id, key)}\nОшибка: {type(err).__name__}: {err}"[:900],
                )
            except Exception as e:
                logger.warning("Не удалось уведомить админа о сбое: %s", e)
        return False
