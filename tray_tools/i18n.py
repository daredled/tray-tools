"""User-facing strings and detection of the OS language.

The host and each plugin register their own strings with register(). Each table maps an
ISO 639-1 code to {key: text}; a key missing from a language falls back to English.
To add a language, add it to every table under the same keys as "en".
"""

import ctypes
import locale
import os
import sys

FALLBACK = "en"

STRINGS: dict[str, dict[str, str]] = {FALLBACK: {}}

_language = FALLBACK


def register(strings: dict[str, dict[str, str]]):
    for lang, table in strings.items():
        STRINGS.setdefault(lang, {}).update(table)


class LocalizedError(ValueError):
    """An error whose message is translated when shown, so it follows later language changes."""

    def __init__(self, key: str, **kwargs):
        super().__init__(STRINGS[FALLBACK][key].format(**kwargs))
        self.key = key
        self.kwargs = kwargs


def os_language() -> str:
    """ISO 639-1 code of the OS display language (e.g. "es"), or "" if it can't be determined."""
    name = ""
    if sys.platform == "win32":
        try:
            langid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            # Unknown sublanguage (e.g. a new regional variant): try the primary language
            name = locale.windows_locale.get(langid) or locale.windows_locale.get(0x400 | (langid & 0x3FF), "")
        except (AttributeError, OSError):
            pass
    else:
        for var in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG"):
            if os.environ.get(var):
                name = os.environ[var]
                break
    return name.split(":")[0].split(".")[0].split("_")[0].split("-")[0].lower()


def set_language(code: str = "") -> str:
    """Selects the language (the OS one if code is empty), falling back to English. Returns it."""
    global _language
    code = (code or os_language()).lower()
    _language = code if code in STRINGS else FALLBACK
    return _language


def t(key: str, **kwargs) -> str:
    text = STRINGS.get(_language, {}).get(key) or STRINGS[FALLBACK][key]
    return text.format(**kwargs) if kwargs else text


def has(key: str) -> bool:
    return key in STRINGS[FALLBACK]


def error_text(e: BaseException) -> str:
    return t(e.key, **e.kwargs) if isinstance(e, LocalizedError) else str(e)
