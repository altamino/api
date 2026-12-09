import logging

import yaml

from helpers.config import Config

log = logging.getLogger(__name__)


class __i18n_singleton:
    def __init__(self, path: str = "files/i18n"):
        self.data: dict = {}
        self.path: str = path
        self.missing: list[str] = []
        self.errors: list[str] = []
        self.reload()

    def reload(self, path: str | None = None):
        if path is not None:
            self.path = path

        if self.path is None:
            raise Exception("invalid path")

        self.data = {}
        self.missing = []
        self.errors = []
        for lang in Config.LANG_SEGMENTS:
            try:
                with open(f"{self.path}/{lang}.yaml", mode="r", encoding="utf-8") as f:
                    content = f.read()
                    self.data[lang] = yaml.safe_load(content)
            except FileNotFoundError:
                self.missing.append(lang)
            except Exception as e:
                self.errors.append(f"{lang}: {e}")

    def report(self):
        """Log the result once from startup; loading is silent because every worker imports this module, so call it once."""
        if self.missing:
            log.warning(
                "i18n: no translation file for %s; falling back to English",
                ", ".join(self.missing),
            )
        for error in self.errors:
            log.error("i18n: could not load translation (%s)", error)

    def get(self, key: str, lang: str = "en") -> str:
        def _get_nested(data, path):
            for part in path.split("."):
                if isinstance(data, dict):
                    data = data.get(part)
                else:
                    return None
            return data

        lang_data = self.data.get(lang)
        if lang_data is None:
            lang_data = self.data.get("en", {})
        result = _get_nested(lang_data, key)

        # a file may translate only some keys; fall back to English per key
        if (not isinstance(result, (str, list)) or not result) and lang != "en":
            fallback = _get_nested(self.data.get("en", {}), key)
            if isinstance(fallback, (str, list)) and fallback:
                result = fallback

        if isinstance(result, list):
            return result

        if not isinstance(result, str) or not result:
            result = _get_nested(lang_data, "errors.no-i18n")
            if isinstance(result, str) and result:
                result = result.replace("{key}", key)

        if not isinstance(result, str) or not result:
            return key

        return result


i18n = __i18n_singleton()
