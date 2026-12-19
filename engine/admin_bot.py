"""Админ-бот: меню, каналы-источники, кнопки черновиков, ввод правок."""
import re
import shutil
from pathlib import Path

from telethon import Button, events, utils
from telethon.errors import UserAlreadyParticipantError
from telethon.extensions import html as tl_html
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import CheckChatInviteRequest, ImportChatInviteRequest
from telethon.tl.types import Channel, Chat, ChatInviteAlready

from .llm import TranslationError
from .settings_ui import SettingsUI
from .utils import logger, safe


class AdminBot:
    def __init__(self, ctx, drafts, collector):
        self.ctx = ctx
        self.drafts = drafts
        self.collector = collector
        self.pending = None  # ожидание ввода от админа: {'mode', 'draft_id', 'trash'}
        self.settings_ui = SettingsUI(ctx, self)

    @property
    def db(self):
        return self.ctx.db

    @property
    def bot(self):
        return self.ctx.bot

    @property
    def admin_id(self):
        return self.ctx.cfg.admin_id

    def register(self):
        self.bot.add_event_handler(self.on_admin_message, events.NewMessage(func=self.is_admin_chat))
        self.bot.add_event_handler(self.on_admin_album, events.Album(func=lambda e: e.chat_id == self.admin_id))
        self.bot.add_event_handler(
            self.on_callback, events.CallbackQuery(func=lambda e: e.sender_id == self.admin_id)
        )

    # ───────── меню ─────────

    def is_admin_chat(self, event):
        return event.is_private and event.chat_id == self.admin_id

    def menu_view(self):
        text = (
            "⚙️ Управление\n\n"
            f"📡 Каналов-источников: {len(self.ctx.sources)}\n"
            f"📬 Ждут решения: {len(self.db.pending_ids())}"
        )
        buttons = [
            [Button.inline("➕ Добавить канал", "m:add"), Button.inline("📋 Каналы", "m:list")],
            [Button.inline("📬 Показать ожидающие", "m:pend")],
            [Button.inline("⚙️ Settings", "s:main")],
        ]
        return text, buttons

    def list_view(self):
        srcs = self.db.sources()
        text = "📋 Каналы-источники (нажми, чтобы удалить):" if srcs else "Каналов пока нет."
        buttons = [[Button.inline(f"❌ {(t or str(p))[:30]}", f"rm:{p}")] for p, t in srcs]
        buttons.append([Button.inline("⬅️ Назад", "m:main")])
        return text, buttons

    async def send_menu(self):
        text, buttons = self.menu_view()
        await self.bot.send_message(self.admin_id, text, buttons=buttons)

    async def resolve_source(self, raw):
        """Найти канал по ссылке / @username / id (через userbot)."""
        user = self.ctx.user
        raw = raw.strip()
        m = re.search(r"(?:t\.me|telegram\.me)/(?:joinchat/|\+)([\w-]+)", raw)
        if m:  # инвайт-ссылка: вступаем, если ещё не в канале
            h = m.group(1)
            info = await user(CheckChatInviteRequest(h))
            if isinstance(info, ChatInviteAlready):
                return info.chat
            upd = await user(ImportChatInviteRequest(h))
            return upd.chats[0]

        m = re.search(r"(?:t\.me|telegram\.me)/c/(\d+)", raw)
        if m:
            ref = int("-100" + m.group(1))
        else:
            m = re.search(r"(?:t\.me|telegram\.me)/([A-Za-z0-9_]+)", raw)
            ref = m.group(1) if m else raw.lstrip("@")
            if re.fullmatch(r"-?\d+", ref):
                ref = int(ref)
        return await user.get_entity(ref)

    # ───────── сообщения админа ─────────

    @safe
    async def on_admin_message(self, event):
        msg = event.message
        text = (msg.raw_text or "").strip()

        if text in ("/start", "/menu"):
            self.pending = None
            await self.send_menu()
            self.ctx.sync_now.set()  # на случай, если черновики копились, пока бот не мог писать админу
            return
        if text == "/cancel":
            await self.cancel_pending()
            await self.send_menu()
            return

        st = self.pending
        if not st:
            await self.send_menu()
            return

        if st["mode"] == "add_channel":
            await self.handle_add_channel(st, msg, text)
        elif st["mode"] == "text":
            await self.handle_new_text(st, msg)
        elif st["mode"] == "media":
            if msg.grouped_id:
                return  # альбом придёт в on_admin_album
            if not msg.media:
                await event.respond("Нужно фото/видео/файл. /cancel — отмена.")
                return
            await self.handle_new_media(st, [msg])
        elif st["mode"].startswith("set_"):
            await self.settings_ui.handle_input(st, msg)

    @safe
    async def on_admin_album(self, event):
        st = self.pending
        if st and st["mode"] == "media":
            await self.handle_new_media(st, list(event.messages))

    async def cancel_pending(self, keep=None):
        if self.pending:
            await self.drafts.delete_msgs([i for i in self.pending.get("trash", []) if i != keep])
        self.pending = None

    async def finish_input(self, st, msgs):
        await self.drafts.delete_msgs(st.get("trash", []) + [m.id for m in msgs])
        self.pending = None

    async def handle_add_channel(self, st, msg, text):
        try:
            entity = await self.resolve_source(text)
            if not isinstance(entity, (Channel, Chat)):
                raise ValueError("это не канал и не группа")
        except Exception as e:
            await self.bot.send_message(
                self.admin_id,
                f"❌ Не получилось: {e}\n\nПришли ссылку, @username или id. "
                "Для приватного канала нужна инвайт-ссылка (t.me/+...). /cancel — отмена."
            )
            return
        pid = utils.get_peer_id(entity)
        title = utils.get_display_name(entity)

        if isinstance(entity, Channel):
            # Без участия в канале Telegram не присылает live-события о новых постах
            try:
                await self.ctx.user(JoinChannelRequest(entity))
            except UserAlreadyParticipantError:
                pass
            except Exception as e:
                logger.warning("Не удалось вступить в «%s»: %s: %s (live-события могут не приходить, "
                               "но история проверяется регулярно)", title, type(e).__name__, e)

        self.db.add_source(pid, title)
        self.ctx.sources.add(pid)
        try:
            await self.collector.init_watermark(pid)
        except Exception as e:
            logger.warning("Не удалось определить стартовую точку для «%s»: %s", title, e)
        await self.finish_input(st, [msg])
        logger.info("Добавлен источник %s (%s)", title, pid)
        await self.bot.send_message(self.admin_id, f"✅ Добавлен канал: {title}")
        await self.send_menu()

    async def handle_new_text(self, st, msg):
        d = self.db.get_draft(st["draft_id"])
        if not d or d["status"] != "pending":
            self.pending = None
            return
        if msg.media and not msg.raw_text:
            await self.bot.send_message(self.admin_id, "Пришли именно текст. /cancel — отмена.")
            return
        raw = (msg.raw_text or "").strip()
        new_text = "" if raw == "-" else tl_html.unparse(msg.raw_text, msg.entities or []).strip()
        if not new_text and not self.drafts.media_count(d):
            await self.bot.send_message(self.admin_id, "Нельзя: пост был бы пустым. Пришли текст.")
            return
        self.db.update_draft(d["id"], text=new_text)
        await self.finish_input(st, [msg])
        await self.drafts.show_draft(d["id"])

    async def handle_new_media(self, st, msgs):
        d = self.db.get_draft(st["draft_id"])
        if not d or d["status"] != "pending":
            self.pending = None
            return
        # медиа берём прямо из присланных сообщений (это файлы бота в Telegram): скачивать не нужно
        items = [m for m in msgs if self.drafts.has_downloadable(m)][:10]
        if not items:
            await self.bot.send_message(self.admin_id, "Не нашёл поддерживаемого медиа. Попробуй ещё раз.")
            return
        before = {k: d.get(k) for k in ("media", "media_n", "media_custom", "note")}
        self.db.update_draft(d["id"], media=[], media_n=len(items), media_custom=1, note=None)
        try:
            await self.drafts.show_draft(d["id"], media=[m.media for m in items])
        except Exception as e:
            self.db.update_draft(d["id"], media=before["media"], media_n=before["media_n"],
                                 media_custom=before["media_custom"] or 0, note=before["note"])
            logger.error("Ошибка замены медиа для #%s: %s: %s", d["id"], type(e).__name__, e)
            await self.bot.send_message(self.admin_id, f"❌ Не удалось заменить медиа: {e}\nПопробуй ещё раз.")
            return
        for old in before["media"]:  # файлы от прошлой версии, если ещё лежат на диске
            Path(old).unlink(missing_ok=True)
        shutil.rmtree(self.drafts.draft_dir(d["id"]), ignore_errors=True)
        await self.finish_input(st, msgs)

    # ───────── нажатия кнопок ─────────

    @safe
    async def on_callback(self, event):
        action, _, arg = event.data.decode().partition(":")

        if action == "m":
            await self.on_menu(event, arg)
            return
        if action == "s":
            await self.settings_ui.on_callback(event, arg)
            return
        if action == "rm":
            self.db.remove_source(int(arg))
            self.ctx.sources.discard(int(arg))
            text, buttons = self.list_view()
            await event.edit(text, buttons=buttons)
            await event.answer("Удалено")
            return

        d = self.db.get_draft(int(arg))
        if not d or d["status"] != "pending":
            await event.answer("Уже обработан")
            return

        if action in ("pub", "arc", "tr", "or"):
            if d["id"] in self.ctx.busy:  # защита от двойного нажатия
                await event.answer("Уже выполняется")
                return
            self.ctx.busy.add(d["id"])
            try:
                if action == "pub":
                    try:
                        await self.drafts.publish(d)
                    except Exception as e:
                        logger.exception("Ошибка публикации")
                        await event.answer(f"Ошибка публикации: {e}"[:190], alert=True)
                        return
                    self.db.update_draft(d["id"], status="published")
                    await self.drafts.close_draft(d, "✅ Опубликовано")
                    await event.answer("Опубликовано ✅")
                elif action == "arc":
                    self.db.update_draft(d["id"], status="archived")
                    await self.drafts.close_draft(d, "🗂 В архиве")
                    await event.answer("В архиве")
                elif action == "tr":
                    await event.answer("🌐 Перевожу…")  # ответ на callback нужно дать до долгой операции
                    try:
                        await self.drafts.translate_draft(d["id"])
                    except TranslationError as e:
                        await self.bot.send_message(self.admin_id, f"❌ Перевод #{d['id']} не удался: {e}")
                    except Exception as e:
                        logger.exception("Сбой перевода")
                        await self.bot.send_message(self.admin_id, f"❌ Перевод #{d['id']} не удался: {type(e).__name__}")
                else:  # or
                    await event.answer("↩️ Возвращаю оригинал")
                    await self.drafts.restore_original(d["id"])
            finally:
                self.ctx.busy.discard(d["id"])

        elif action == "txt":
            await self.cancel_pending()
            prompt = await self.bot.send_message(
                self.admin_id,
                f"✏️ Пришли новый текст для #{d['id']}.\n«-» — очистить текст, /cancel — отмена.",
            )
            self.pending = {"mode": "text", "draft_id": d["id"], "trash": [prompt.id]}
            await event.answer()

        elif action == "med":
            await self.cancel_pending()
            prompt = await self.bot.send_message(
                self.admin_id,
                f"🖼 Пришли новое фото/видео/файл для #{d['id']} (можно несколько — альбомом).\n"
                "/cancel — отмена.",
            )
            self.pending = {"mode": "media", "draft_id": d["id"], "trash": [prompt.id]}
            await event.answer()

        elif action == "clr":
            if not d["text"]:
                await event.answer("Нельзя: без текста пост будет пустым", alert=True)
                return
            for old in d["media"]:
                Path(old).unlink(missing_ok=True)
            shutil.rmtree(self.drafts.draft_dir(d["id"]), ignore_errors=True)
            self.db.update_draft(d["id"], media=[], media_n=0, media_custom=0, note=None)
            await event.answer("Медиа убрано")
            await self.drafts.show_draft(d["id"])

    async def on_menu(self, event, arg):
        if arg == "main":
            await self.cancel_pending(keep=event.message_id)
            text, buttons = self.menu_view()
            await event.edit(text, buttons=buttons)
        elif arg == "list":
            text, buttons = self.list_view()
            await event.edit(text, buttons=buttons)
        elif arg == "add":
            await self.cancel_pending(keep=event.message_id)
            self.pending = {"mode": "add_channel", "trash": [event.message_id]}
            await event.edit(
                "➕ Пришли ссылку, @username или id канала.\n"
                "Для приватного канала — инвайт-ссылку (t.me/+...): второй аккаунт вступит сам.\n"
                "/cancel — отмена."
            )
        elif arg == "pend":
            ids = self.db.pending_ids()[:20]
            await event.answer(f"Показываю: {len(ids)}")
            for i in ids:
                await self.drafts.show_draft(i)
            return
        await event.answer()
