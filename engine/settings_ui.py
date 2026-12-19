"""Экран Settings в боте: провайдер, API ключ, модель, Base URL, системный промпт, автоперевод."""
import re

from telethon import Button
from telethon.errors import MessageNotModifiedError

from .llm import TranslationError
from .settings import DEFAULT_BASE_URL, PROVIDER_LABELS, PROVIDERS
from .utils import logger, plain

TEST_TEXT = "Привет, мир! Это тест перевода."
PROMPT_MAX = 2000

INPUT_PROMPTS = {
    "key": "🔑 Пришли API ключ одним сообщением (я сразу удалю его из чата).\n«-» — удалить ключ.",
    "model": "🤖 Пришли название модели (например, claude-haiku-5-5 или gpt-4o-mini).\n«-» — вернуть модель по умолчанию.",
    "url": f"🌐 Пришли Base URL OpenAI-совместимого API (например, {DEFAULT_BASE_URL}).\n«-» — вернуть значение по умолчанию.",
    "prompt": (
        "📝 Пришли системный промпт со своими требованиями к стилю перевода.\n"
        "Например: «Заверши пост одним эмодзи ⚡ на отдельной строке».\n"
        "Базовые правила перевода (сохранять HTML, ссылки, эмодзи) действуют всегда, это — дополнение.\n"
        "«-» — очистить."
    ),
}


class SettingsUI:
    def __init__(self, ctx, admin):
        self.ctx = ctx
        self.admin = admin  # AdminBot: хранит pending-состояние и умеет удалять сообщения

    # ───────── экран ─────────

    def view(self):
        st = self.ctx.settings
        lines = [
            "⚙️ Settings — перевод на английский",
            "",
            f"🧩 Провайдер: {PROVIDER_LABELS[st.provider]}",
            f"🤖 Модель: {st.model}",
            f"🔑 API ключ: {'✅ ' + st.mask(st.api_key) if st.is_configured else '❌ не задан'}",
        ]
        if st.provider == "openai":
            lines.append(f"🌐 Base URL: {st.base_url}")
        lines.append(f"🔁 Автоперевод новых постов: {'вкл' if st.auto_translate else 'выкл'}")
        prompt = st.system_prompt
        shown = (prompt[:300] + "…") if len(prompt) > 300 else prompt
        lines += ["", "📝 Системный промпт (стиль):", shown or "не задан"]
        text = "\n".join(lines)

        rows = [
            [Button.inline("🔑 API ключ", "s:key"), Button.inline("🤖 Модель", "s:model")],
            [Button.inline("🧩 Провайдер", "s:prov")],
        ]
        if st.provider == "openai":
            rows[-1].append(Button.inline("🌐 Base URL", "s:url"))
        rows += [
            [Button.inline("📝 Системный промпт", "s:prompt")],
            [Button.inline(f"🔁 Автоперевод: {'вкл' if st.auto_translate else 'выкл'}", "s:auto")],
            [Button.inline("🧪 Проверить", "s:test"), Button.inline("⬅️ Назад", "m:main")],
        ]
        return text, rows

    async def send_view(self):
        text, buttons = self.view()
        await self.ctx.bot.send_message(self.ctx.cfg.admin_id, text, buttons=buttons)

    @staticmethod
    async def _edit(event, text, buttons=None):
        try:
            await event.edit(text, buttons=buttons)
        except MessageNotModifiedError:
            pass

    # ───────── кнопки ─────────

    async def on_callback(self, event, arg):
        st = self.ctx.settings

        if arg == "main":
            await self.admin.cancel_pending(keep=event.message_id)
            text, buttons = self.view()
            await self._edit(event, text, buttons)
            await event.answer()

        elif arg in INPUT_PROMPTS:
            await self.admin.cancel_pending(keep=event.message_id)
            self.admin.pending = {"mode": f"set_{arg}", "trash": [event.message_id]}
            await self._edit(event, INPUT_PROMPTS[arg] + "\n/cancel — отмена.",
                             [[Button.inline("⬅️ Отмена", "s:main")]])
            await event.answer()

        elif arg == "prov":
            nxt = PROVIDERS[(PROVIDERS.index(st.provider) + 1) % len(PROVIDERS)]
            st.set_provider(nxt)  # модель сбрасывается на значение по умолчанию для нового провайдера
            text, buttons = self.view()
            await self._edit(event, text, buttons)
            await event.answer(f"Провайдер: {PROVIDER_LABELS[nxt]}")

        elif arg == "auto":
            if not st.auto_translate and not st.is_configured:
                await event.answer("Сначала задай API ключ", alert=True)
                return
            st.set_auto_translate(not st.auto_translate)
            text, buttons = self.view()
            await self._edit(event, text, buttons)
            await event.answer("Автоперевод включён" if st.auto_translate else "Автоперевод выключен")

        elif arg == "test":
            await event.answer("🧪 Проверяю…")
            try:
                out = await self.ctx.translator.translate(TEST_TEXT, st.llm_config())
                msg = f"✅ Работает.\n«{TEST_TEXT}»\n→ «{plain(out)}»"
            except TranslationError as e:
                msg = f"❌ Проверка не пройдена: {e}"
            except Exception as e:
                logger.exception("Сбой проверки перевода")
                msg = f"❌ Проверка не пройдена: {type(e).__name__}"
            await self.ctx.bot.send_message(self.ctx.cfg.admin_id, msg)

    # ───────── ввод значений ─────────

    async def handle_input(self, st_input, msg):
        mode = st_input["mode"]
        raw = (msg.raw_text or "").strip()
        send = lambda t: self.ctx.bot.send_message(self.ctx.cfg.admin_id, t)  # noqa: E731
        if not raw:
            await send("Пришли текстом. /cancel — отмена.")
            return

        st = self.ctx.settings
        clear = raw == "-"

        if mode == "set_key":
            if not clear and (len(raw) < 8 or re.search(r"\s", raw)):
                await send("Это не похоже на API ключ. Пришли ключ целиком, без пробелов. /cancel — отмена.")
                return
            st.set("llm_api_key", None if clear else raw)
        elif mode == "set_model":
            if not clear and re.search(r"\s", raw):
                await send("Название модели не должно содержать пробелов. /cancel — отмена.")
                return
            st.set("llm_model", None if clear else raw)
        elif mode == "set_url":
            if not clear and not re.fullmatch(r"https?://\S+", raw):
                await send("Нужен адрес вида https://api.example.com/v1. /cancel — отмена.")
                return
            st.set("llm_base_url", None if clear else raw.rstrip("/"))
        elif mode == "set_prompt":
            value = (msg.raw_text or "").strip()
            if not clear and len(value) > PROMPT_MAX:
                await send(f"Слишком длинно ({len(value)} симв.). Максимум {PROMPT_MAX}. /cancel — отмена.")
                return
            st.set("llm_system_prompt", None if clear else value)

        # сообщение со значением (особенно с ключом) и приглашение удаляем из чата
        await self.admin.finish_input(st_input, [msg])
        await self.send_view()
