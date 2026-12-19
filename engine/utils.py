"""Общие мелочи: логирование, безопасные обработчики, текст."""
import functools
import html as pyhtml
import logging
import re

logger = logging.getLogger("forwarder")


def setup_logging(disable_console=False):
    handlers = [logging.FileHandler("telegram_forwarder.log", encoding="utf-8")]
    if not disable_console:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=handlers,
    )
    # httpx на INFO печатает полные URL запросов — нам это не нужно
    logging.getLogger("httpx").setLevel(logging.WARNING)


def plain(text):
    """HTML -> простой текст (для превью и проверки длины)."""
    return pyhtml.unescape(re.sub(r"<[^>]+>", "", text or ""))


def safe(fn):
    """Ошибка в одном обработчике не должна ронять весь скрипт."""
    @functools.wraps(fn)
    async def wrapper(self, event):
        try:
            await fn(self, event)
        except Exception:
            logger.exception("Ошибка в обработчике %s", fn.__name__)
    return wrapper
