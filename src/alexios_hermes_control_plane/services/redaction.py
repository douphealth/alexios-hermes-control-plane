"""Secret redaction for logs, API errors and audit details.

Two layers: every configured secret value (API keys, tokens, application passwords, DSN passwords)
is replaced verbatim, and common credential shapes (bearer tokens, `sk-` keys, URL userinfo,
`password=`/`token=` pairs) are masked even when they are not configured here.
"""

import json
import logging
import re
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

from alexios_hermes_control_plane.config import Settings, get_settings

MASK = "[REDACTED]"
_SECRET_FIELDS = (
    "openai_api_key",
    "glm_api_key",
    "glm_flash_api_key",
    "deepseek_api_key",
    "telegram_bot_token",
    "telegram_webhook_secret",
    "gsc_service_account_json",
    "coordination_token",
    "index_engine_read_token",
)
# (pattern, keep group 1): group 1 is a label kept in front of the mask.
_PATTERNS: tuple[tuple[re.Pattern[str], bool], ...] = (
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
        False,
    ),
    (re.compile(r"(?i)\b((?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]{8,}"), True),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), False),
    (re.compile(r"(://[^/\s:@]+:)[^@\s/]+(?=@)"), True),
    (
        re.compile(
            r"(?i)((?:application_password|password|passwd|api[_-]?key|secret|token)"
            r"[\"']?\s*[:=]\s*[\"']?)[^\"'\s,&}]{4,}"
        ),
        True,
    ),
    (re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"), False),  # Telegram bot token shape
)


def _configured_secrets(settings: Settings) -> tuple[str, ...]:
    values: list[str] = []
    for name in _SECRET_FIELDS:
        value = getattr(settings, name, None)
        if isinstance(value, str) and len(value) >= 6:
            values.append(value)
    for raw in (settings.wordpress_sites_json, settings.wordpress_staging_sites_json):
        try:
            entries = json.loads(raw) if raw else []
        except ValueError:
            continue
        for entry in entries if isinstance(entries, list) else []:
            password = entry.get("application_password") if isinstance(entry, dict) else None
            if isinstance(password, str) and len(password) >= 6:
                values.append(password)
                values.append(password.replace(" ", ""))
    password = urlsplit(settings.database_url).password
    if password and len(password) >= 6:
        values.append(password)
    return tuple(sorted(set(values), key=len, reverse=True))


@lru_cache(maxsize=4)
def _secrets_for(settings_id: int) -> tuple[str, ...]:
    return _configured_secrets(get_settings())


def redact(value: Any, settings: Settings | None = None) -> str:
    text = value if isinstance(value, str) else str(value)
    secrets = (
        _configured_secrets(settings) if settings is not None else _secrets_for(id(get_settings()))
    )
    for secret in secrets:
        text = text.replace(secret, MASK)
    for pattern, keep_label in _PATTERNS:
        text = pattern.sub((lambda m: m.group(1) + MASK) if keep_label else MASK, text)
    return text


class RedactingFilter(logging.Filter):
    """Masks secrets in every log record that passes through the handler it is attached to."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - a broken format string must not drop the record
            return True
        record.msg = redact(message)
        record.args = None
        return True


def install_log_redaction() -> None:
    root = logging.getLogger()
    handlers: list[logging.Handler] = list(root.handlers)
    if not handlers and logging.lastResort is not None:
        handlers.append(logging.lastResort)
    for handler in handlers:
        if not any(isinstance(f, RedactingFilter) for f in handler.filters):
            handler.addFilter(RedactingFilter())


def redact_obj(value: Any) -> Any:
    """Redact every string inside a JSON-like structure (keys kept, structure preserved)."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {str(k): redact_obj(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [redact_obj(v) for v in value]
    return value
