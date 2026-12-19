"""Настройки перевода (хранятся в БД, меняются из меню бота: Settings)."""

PROVIDERS = ("anthropic", "openai")
PROVIDER_LABELS = {"anthropic": "Anthropic (Claude)", "openai": "OpenAI-совместимый API"}
DEFAULT_MODELS = {"anthropic": "claude-haiku-5-5", "openai": "gpt-4o-mini"}
DEFAULT_BASE_URL = "https://api.openai.com/v1"


class Settings:
    def __init__(self, db):
        self.db = db

    # --- сырые значения ---
    @property
    def provider(self):
        p = self.db.get_setting("llm_provider", "anthropic")
        return p if p in PROVIDERS else "anthropic"

    @property
    def api_key(self):
        return self.db.get_setting("llm_api_key") or ""

    @property
    def model(self):
        return self.db.get_setting("llm_model") or DEFAULT_MODELS[self.provider]

    @property
    def base_url(self):
        return self.db.get_setting("llm_base_url") or DEFAULT_BASE_URL

    @property
    def system_prompt(self):
        return self.db.get_setting("llm_system_prompt") or ""

    @property
    def auto_translate(self):
        return self.db.get_setting("auto_translate", "0") == "1"

    @property
    def is_configured(self):
        return bool(self.api_key)

    # --- изменение ---
    def set_provider(self, provider):
        """При смене провайдера сбрасываем модель: имена моделей у провайдеров разные."""
        self.db.set_setting("llm_provider", provider)
        self.db.set_setting("llm_model", None)

    def set(self, key, value):
        self.db.set_setting(key, value or None)

    def set_auto_translate(self, on):
        self.db.set_setting("auto_translate", "1" if on else "0")

    # --- для клиента перевода ---
    def llm_config(self):
        return {
            "provider": self.provider,
            "api_key": self.api_key,
            "model": self.model,
            "base_url": self.base_url,
            "system_prompt": self.system_prompt,
        }

    @staticmethod
    def mask(key):
        """Показываем только хвост ключа."""
        return f"…{key[-4:]}" if len(key) > 8 else "…"
