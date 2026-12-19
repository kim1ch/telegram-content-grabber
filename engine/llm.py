"""Перевод постов через API нейросетей (Anthropic или любой OpenAI-совместимый). Только httpx, без SDK."""
import asyncio
import re

import httpx
from telethon.extensions import html as tl_html

from .utils import logger


class TranslationError(Exception):
    """Понятная пользователю ошибка перевода (ключ в текст не попадает)."""


class _Retryable(TranslationError):
    pass


BASE_SYSTEM_PROMPT = """You are a professional translator for a Telegram channel. Translate the user's post into natural, fluent English.

Rules:
- The post is written in Telegram HTML (<b>, <i>, <u>, <s>, <a href="...">, <code>, <pre>, <blockquote>, <tg-spoiler>). Keep every tag and attribute exactly as is; translate only the visible text.
- Keep emojis, links, @mentions, #hashtags, numbers, currencies and line breaks in place.
- Do not add explanations, notes, quotation marks or code fences. Output only the finished post.
- If the post is already in English, keep it as it is, apart from the style instructions below."""

STYLE_HEADER = "\n\nStyle instructions from the channel owner (apply them to the final post):\n"

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
RETRY_STATUSES = {429, 500, 502, 503, 504, 529}


def build_system_prompt(custom):
    custom = (custom or "").strip()
    return BASE_SYSTEM_PROMPT + (STYLE_HEADER + custom if custom else "")


class Translator:
    def __init__(self, transport=None, timeout=60.0):
        self.transport = transport  # для тестов (httpx.MockTransport)
        self.timeout = timeout

    async def translate(self, text, cfg):
        """text — пост в Telegram-HTML. cfg — Settings.llm_config(). Возвращает переведённый HTML."""
        if not cfg.get("api_key"):
            raise TranslationError("API ключ не задан (Settings → 🔑 API ключ)")
        if not (text or "").strip():
            raise TranslationError("нечего переводить: текст пустой")

        system = build_system_prompt(cfg.get("system_prompt"))
        last = None
        for attempt in (1, 2):
            try:
                if cfg["provider"] == "anthropic":
                    out = await self._anthropic(system, text, cfg)
                else:
                    out = await self._openai(system, text, cfg)
                return self._clean(out)
            except _Retryable as e:
                last = e
                logger.warning("Перевод: временная ошибка (попытка %d/2): %s", attempt, e)
                if attempt == 1:
                    await asyncio.sleep(2)
        raise TranslationError(str(last))

    # ───────── провайдеры ─────────

    async def _anthropic(self, system, text, cfg):
        data = await self._post(
            ANTHROPIC_URL,
            {"x-api-key": cfg["api_key"], "anthropic-version": "2023-06-01", "content-type": "application/json"},
            {"model": cfg["model"], "max_tokens": 4096, "system": system,
             "messages": [{"role": "user", "content": text}]},
        )
        try:
            return "".join(b.get("text", "") for b in data["content"] if b.get("type") == "text")
        except (KeyError, TypeError, AttributeError):
            raise TranslationError("неожиданный формат ответа API")

    async def _openai(self, system, text, cfg):
        url = cfg["base_url"].rstrip("/") + "/chat/completions"
        data = await self._post(
            url,
            {"Authorization": f"Bearer {cfg['api_key']}", "content-type": "application/json"},
            {"model": cfg["model"],
             "messages": [{"role": "system", "content": system}, {"role": "user", "content": text}]},
        )
        try:
            return data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError):
            raise TranslationError("неожиданный формат ответа API")

    async def _post(self, url, headers, body):
        try:
            async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
                r = await client.post(url, headers=headers, json=body)
        except httpx.TimeoutException:
            raise _Retryable("таймаут запроса к API")
        except httpx.RequestError as e:
            raise _Retryable(f"сетевая ошибка: {type(e).__name__}")
        if r.status_code >= 400:
            exc = _Retryable if r.status_code in RETRY_STATUSES else TranslationError
            raise exc(f"HTTP {r.status_code}: {self._error_text(r)}")
        try:
            return r.json()
        except ValueError:
            raise TranslationError("API вернул не JSON (проверь Base URL)")

    @staticmethod
    def _error_text(r):
        try:
            err = r.json().get("error")
            msg = err.get("message") if isinstance(err, dict) else err
            if msg:
                return str(msg)[:300]
        except Exception:
            pass
        return (r.text or "")[:300]

    # ───────── результат ─────────

    @staticmethod
    def _clean(out):
        out = (out or "").strip()
        m = re.fullmatch(r"```(?:html)?\s*\n?(.*?)\n?```", out, flags=re.S)
        if m:
            out = m.group(1).strip()
        if not out or not tl_html.parse(out)[0].strip():
            raise TranslationError("модель вернула пустой ответ")
        return out
