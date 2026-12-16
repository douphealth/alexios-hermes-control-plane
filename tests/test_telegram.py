import json
import traceback
from typing import Any

import httpx
import pytest
from temporalio.api.failure.v1 import Failure
from temporalio.converter import DefaultFailureConverter, DefaultPayloadConverter

from alexios_hermes_control_plane.activities.notifications import notify_telegram
from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.services import telegram
from alexios_hermes_control_plane.services.telegram import parse_portfolio_command


def test_parse_portfolio_command() -> None:
    assert parse_portfolio_command("hello") is None
    assert parse_portfolio_command("/portfolio audit revenue pages") == "audit revenue pages"
    assert parse_portfolio_command("/portfolio") is not None


# ------------------------------------------------- failures never carry the bot token

TOKEN = "123456789:AAH-fixture-secret-token-value"


def _route(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    """Every httpx.AsyncClient the Telegram client opens answers through `handler`."""
    real = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return real(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(telegram.httpx, "AsyncClient", client)


def _everything_about(exc: BaseException) -> str:
    """What an error can expose: its text, repr, formatted traceback with chained causes, and
    the failure Temporal would record for it."""
    failure = Failure()
    DefaultFailureConverter().to_failure(exc, DefaultPayloadConverter(), failure)
    return "\n".join([str(exc), repr(exc), "".join(traceback.format_exception(exc)), str(failure)])


@pytest.mark.parametrize(
    ("respond", "detail"),
    [
        (lambda request: httpx.Response(401, json={"ok": False}), "HTTPStatusError (HTTP 401)"),
        (lambda request: httpx.Response(502, text=str(request.url)), "HTTPStatusError (HTTP 502)"),
        (
            lambda request: (_ for _ in ()).throw(
                httpx.ConnectError(f"cannot reach {request.url}", request=request)
            ),
            "ConnectError",
        ),
        (
            lambda request: (_ for _ in ()).throw(
                httpx.ReadTimeout(f"timed out on {request.url}", request=request)
            ),
            "ReadTimeout",
        ),
    ],
)
async def test_send_failures_are_redacted_to_type_and_status(
    monkeypatch: pytest.MonkeyPatch, respond: Any, detail: str
) -> None:
    _route(monkeypatch, respond)
    with pytest.raises(telegram.TelegramError) as caught:
        await telegram.TelegramClient(TOKEN).send_message(1, "hello")
    exc = caught.value
    assert str(exc) == f"Telegram sendMessage failed: {detail}"
    assert exc.__cause__ is None and exc.__context__ is None
    exposed = _everything_about(exc)
    assert TOKEN not in exposed and "AAH-fixture" not in exposed
    assert "api.telegram.org" not in exposed


async def test_notify_telegram_activity_raises_only_the_redacted_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert TOKEN in str(request.url)  # the token is used, just never reported
        return httpx.Response(403, json={"ok": False, "description": "Forbidden"})

    _route(monkeypatch, respond)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    get_settings.cache_clear()
    try:
        with pytest.raises(telegram.TelegramError) as caught:
            await notify_telegram(42, "cycle done")
    finally:
        get_settings.cache_clear()
    assert str(caught.value) == "Telegram sendMessage failed: HTTPStatusError (HTTP 403)"
    assert TOKEN not in _everything_about(caught.value)


async def test_a_successful_send_posts_the_message(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    _route(monkeypatch, respond)
    await telegram.TelegramClient(TOKEN).send_message(7, "x" * 5000)
    (request,) = seen
    assert request.url.path == f"/bot{TOKEN}/sendMessage"
    body = json.loads(request.content)
    assert body["chat_id"] == 7 and len(body["text"]) == 4096
