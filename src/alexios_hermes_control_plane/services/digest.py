"""Daily digest: the operator's 60-second morning read, sent to Telegram once per UTC day.

At most about a dozen short lines, every value read from the ledger through the same queries as
the console (services/console_summary.py, services/system_status.py): blockers (count and the top
two), what is running, approvals waiting, the top three missions, results verified in the last
24 h (measured windows with OK status only), model spend today against the budget (USD only when
every charged call was priced, tokens otherwise) and integrations that are FAILED or DEGRADED.
A value that cannot be read is reported as unavailable, never guessed.

Delivery is plain text (the Telegram path sends no parse_mode, so nothing is markup-escaped);
values are flattened to one line each so a stored title cannot add lines. Recipients: the chat in
AUTONOMOUS_NOTIFICATION_CHAT_ID; a private chat (positive id) must also be in
TELEGRAM_ALLOWED_USER_IDS. digest_log (db/migrations/013_digest_log.sql) keeps it to at most one
digest per UTC day per chat.
"""

import asyncio
import hashlib
import logging
import re
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import httpx

from alexios_hermes_control_plane.config import Settings
from alexios_hermes_control_plane.db import pool
from alexios_hermes_control_plane.services import console_summary, system_status

logger = logging.getLogger("ahcp.digest")

TELEGRAM_LIMIT = 4096
MAX_LINE = 200
TOP_BLOCKERS = 2
TOP_MISSIONS = 3
MAX_PROBLEMS_LISTED = 4
# system_status lists at most this many items per kind.
STATUS_LIST_CAP = 10
_SEVERITY_ORDER = {"CRITICAL": 0, "WARNING": 1}
_GLOBAL_SCOPES = {"*", "global", ""}

Sender = Callable[[int, str], Awaitable[None]]


class DigestDeliveryError(Exception):
    """Telegram refused the digest, or the request never left; the claim was released."""


@dataclass
class DigestData:
    """Ledger values for one digest; None means the value could not be read."""

    blockers: list[dict[str, str]] | None = None
    running: dict[str, int] | None = None
    approvals_waiting: int | None = None
    top_missions: list[dict[str, Any]] | None = None
    verified: dict[str, Any] | None = None
    spend: dict[str, Any] | None = None
    priced: bool = False
    integrations: list[dict[str, Any]] | None = None
    unavailable: list[str] = field(default_factory=list)


def recipients(settings: Settings) -> list[int]:
    """Chats the digest may go to: the configured notification chat, if it is allowlisted.

    A private chat's id is the user's id, so it must be in TELEGRAM_ALLOWED_USER_IDS; a group or
    channel (negative id) is accepted as the operator's explicit configuration."""
    chat_id = settings.autonomous_notification_chat_id
    if chat_id is None:
        return []
    if chat_id > 0 and chat_id not in settings.allowed_telegram_users:
        return []
    return [chat_id]


def disabled_reason(settings: Settings) -> str | None:
    """Why no digest may be sent (the schedule stays paused), or None when it may."""
    if not settings.daily_digest_enabled:
        return "DAILY_DIGEST_ENABLED=false"
    if not settings.telegram_bot_token:
        return "TELEGRAM_BOT_TOKEN unset"
    if settings.autonomous_notification_chat_id is None:
        return "AUTONOMOUS_NOTIFICATION_CHAT_ID unset"
    if not recipients(settings):
        return "AUTONOMOUS_NOTIFICATION_CHAT_ID is a private chat not in TELEGRAM_ALLOWED_USER_IDS"
    return None


# ---- Reading the ledger ------------------------------------------------------------------------


async def _approvals_waiting() -> int:
    connection_pool = await pool()
    return int(
        await connection_pool.fetchval(
            "SELECT count(*) FROM opportunities WHERE state = 'PRIORITIZED' AND NOT holdout"
        )
    )


async def _verified_last_24h() -> dict[str, Any]:
    """Measured windows recorded in the last 24 h whose window and baseline are both complete."""
    connection_pool = await pool()
    row = await connection_pool.fetchrow(
        """
        SELECT count(*) OVER () AS n, m.window_days, a.target_url,
               m.clicks, m.baseline_clicks
          FROM autonomous_measurements m
          JOIN autonomous_mutations a USING (mutation_id)
         WHERE m.status = 'OK' AND m.baseline_status = 'OK' AND NOT a.rolled_back
           AND m.measured_at > now() - interval '24 hours'
         ORDER BY m.measured_at DESC, m.id DESC
         LIMIT 1
        """
    )
    if row is None:
        return {"count": 0, "latest": None}
    return {
        "count": int(row["n"]),
        "latest": {
            "window_days": int(row["window_days"]),
            "target_url": row["target_url"],
            "clicks": row["clicks"],
            "baseline_clicks": row["baseline_clicks"],
        },
    }


async def gather(settings: Settings) -> DigestData:
    core, status, approvals, verified = await asyncio.gather(
        console_summary.core(settings),
        system_status.snapshot(settings),
        _approvals_waiting(),
        _verified_last_24h(),
        return_exceptions=True,
    )
    data = DigestData(priced=bool((settings.model_pricing_json or "").strip()))
    for name, value in (
        ("summary", core),
        ("status", status),
        ("approvals", approvals),
        ("verified", verified),
    ):
        if isinstance(value, BaseException):
            data.unavailable.append(name)
            logger.warning("digest: %s unavailable (%s)", name, type(value).__name__)
    if isinstance(core, dict):
        data.blockers = list(core["blockers"])
        data.top_missions = list(core["top_missions"])
        data.spend = dict(core["model_spend"])
        data.integrations = list(core["integration_health"])
    if isinstance(status, dict):
        data.running = {
            "analyses": len(status["running_analyses"]),
            "model_calls": len(status["model_calls_in_flight"]),
            "writes": len(status["writes_in_flight"]),
        }
    if isinstance(approvals, int):
        data.approvals_waiting = approvals
    if isinstance(verified, dict):
        data.verified = verified
    return data


# ---- Rendering (pure) --------------------------------------------------------------------------


def _flat(value: Any) -> str:
    """One line of plain text: control and separator characters become spaces."""
    text = "".join(
        " " if unicodedata.category(ch) in {"Cc", "Cf", "Zl", "Zp"} else ch for ch in str(value)
    )
    return re.sub(r"\s+", " ", text).strip()


def _line(text: str, limit: int = MAX_LINE) -> str:
    flat = _flat(text)
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def _count(n: int, cap: int | None = None) -> str:
    return f"{n}+" if cap is not None and n >= cap else str(n)


def _plural(n: int, word: str, cap: int | None = None) -> str:
    return f"{_count(n, cap)} {word}{'' if n == 1 else 's'}"


def _number(value: Any) -> str:
    if value is None:
        return "n/a"
    number = float(value)
    return f"{int(number):,}" if number.is_integer() else f"{number:,.1f}"


def _usd(value: Decimal) -> str:
    # Cents, unless the amount is below a cent (then four places, so it does not read as zero).
    places = Decimal("0.0001") if 0 < value < Decimal("0.01") else Decimal("0.01")
    return f"{value.quantize(places):,}"


def _blocker_lines(blockers: list[dict[str, str]]) -> list[str]:
    ranked = sorted(blockers, key=lambda b: _SEVERITY_ORDER.get(b.get("severity", ""), 2))
    return [f"! {b['code']}: {b.get('detail') or ''}" for b in ranked[:TOP_BLOCKERS]]


def _running_line(running: dict[str, int] | None) -> str:
    if running is None:
        return "Running now: unavailable"
    if not any(running.values()):
        return "Running now: nothing"
    analyses = running["analyses"]
    return (
        f"Running now: {_count(analyses, STATUS_LIST_CAP)} "
        f"{'analysis' if analyses == 1 else 'analyses'}, "
        f"{_plural(running['model_calls'], 'model call', STATUS_LIST_CAP)}, "
        f"{_plural(running['writes'], 'write', STATUS_LIST_CAP)}"
    )


def _mission_lines(missions: list[dict[str, Any]] | None) -> list[str]:
    if missions is None:
        return ["Top missions: unavailable"]
    if not missions:
        return ["Top missions: none open"]
    return [
        f"Mission {rank}: {_flat(m.get('title'))} · {_flat(m.get('site_id'))} · "
        f"{m.get('state')} · priority {float(m.get('priority') or 0):.2f}"
        for rank, m in enumerate(missions[:TOP_MISSIONS], start=1)
    ]


def _verified_line(verified: dict[str, Any] | None) -> str:
    if verified is None:
        return "Verified results (24 h): unavailable"
    latest = verified.get("latest")
    if not verified.get("count") or not latest:
        return "Verified results (24 h): none measured"
    return (
        f"Verified results (24 h): {verified['count']} · latest {latest['window_days']}-day "
        f"window {_flat(latest['target_url'])}: clicks {_number(latest['baseline_clicks'])} → "
        f"{_number(latest['clicks'])}"
    )


def _spend_line(spend: dict[str, Any] | None, priced: bool) -> str:
    if spend is None:
        return "Model spend today: unavailable"
    usd = Decimal(str(spend.get("usd") or "0"))
    tokens = int(spend.get("tokens") or 0)
    unpriced = int(spend.get("unpriced_calls") or 0)
    if priced and unpriced == 0:
        limit = spend.get("limit_usd")
        if limit is None:
            return f"Model spend today: {_usd(usd)} USD (no daily USD budget set)"
        limit_usd = Decimal(str(limit))
        share = f" ({usd / limit_usd * 100:.0f}%)" if limit_usd > 0 else ""
        return f"Model spend today: {_usd(usd)} USD of {_usd(limit_usd)} USD budget{share}"
    if priced:
        return (
            f"Model spend today: {_usd(usd)} USD priced + "
            f"{_plural(unpriced, 'unpriced call')}; {tokens:,} tokens in all"
        )
    limit_tokens = spend.get("limit_tokens")
    budget = f" of {int(limit_tokens):,} token budget" if limit_tokens else ""
    return f"Model spend today: {tokens:,} tokens{budget} (no prices set, so no USD)"


def _scope_label(item: dict[str, Any]) -> str:
    scope = str(item.get("scope") or "")
    name = _flat(item.get("integration"))
    return name if scope in _GLOBAL_SCOPES else f"{name}/{_flat(scope)}"


def _integrations_line(health: list[dict[str, Any]] | None) -> str:
    if health is None:
        return "Integrations: unavailable"
    if not health:
        return "Integrations: unknown (no probe has run)"
    problems = [h for h in health if h.get("status") in ("FAILED", "DEGRADED")]
    if not problems:
        return f"Integrations: none FAILED or DEGRADED ({len(health)} checked)"
    problems.sort(key=lambda h: (h.get("status") != "FAILED", _scope_label(h)))
    listed = "; ".join(f"{_scope_label(h)} {h['status']}" for h in problems[:MAX_PROBLEMS_LISTED])
    more = len(problems) - MAX_PROBLEMS_LISTED
    return f"Integrations: {listed}" + (f"; +{more} more" if more > 0 else "")


def render(data: DigestData, day: str, console_url: str | None) -> str:
    if data.blockers is None:
        head = f"Hermes digest {day} (UTC): blockers unavailable"
    elif not data.blockers:
        head = f"Hermes digest {day} (UTC): no blockers"
    else:
        head = f"Hermes digest {day} (UTC): {_plural(len(data.blockers), 'blocker')}"
    lines = [head, *_blocker_lines(data.blockers or [])]
    lines.append(_running_line(data.running))
    lines.append(
        "Approvals waiting: unavailable"
        if data.approvals_waiting is None
        else f"Approvals waiting: {data.approvals_waiting}"
    )
    lines.extend(_mission_lines(data.top_missions))
    lines.append(_verified_line(data.verified))
    lines.append(_spend_line(data.spend, data.priced))
    lines.append(_integrations_line(data.integrations))
    text = "\n".join(_line(line) for line in lines)
    if console_url:
        # Validated in config (http(s), no whitespace); never truncated so the link stays usable.
        text += f"\nConsole: {console_url}"
    return text[:TELEGRAM_LIMIT]


async def compose(settings: Settings, day: str) -> str:
    return render(await gather(settings), day, settings.console_public_url)


# ---- Delivery with per-day dedupe --------------------------------------------------------------


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


async def claim(day: str, chat_id: int, text: str, workflow_id: str | None) -> str | None:
    """Claim (day, chat) before sending; returns None when claimed, else the existing status."""
    connection_pool = await pool()
    claimed = await connection_pool.fetchval(
        """
        INSERT INTO digest_log(digest_day, chat_id, status, message_sha256, workflow_id)
        VALUES($1::text::date, $2, 'SENDING', $3, $4)
        ON CONFLICT (digest_day, chat_id) DO NOTHING
        RETURNING chat_id
        """,
        day,
        chat_id,
        _sha256(text),
        workflow_id,
    )
    if claimed is not None:
        return None
    existing = await connection_pool.fetchval(
        "SELECT status FROM digest_log WHERE digest_day = $1::text::date AND chat_id = $2",
        day,
        chat_id,
    )
    return str(existing)


async def finish(day: str, chat_id: int, status: str, detail: str | None = None) -> None:
    connection_pool = await pool()
    await connection_pool.execute(
        "UPDATE digest_log SET status = $3, detail = $4, finished_at = now() "
        "WHERE digest_day = $1::text::date AND chat_id = $2",
        day,
        chat_id,
        status,
        detail,
    )


async def release(day: str, chat_id: int) -> None:
    connection_pool = await pool()
    await connection_pool.execute(
        "DELETE FROM digest_log WHERE digest_day = $1::text::date AND chat_id = $2 "
        "AND status = 'SENDING'",
        day,
        chat_id,
    )


# Raised before the request reached Telegram: safe to send again.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


async def deliver(
    settings: Settings, day: str, send: Sender, workflow_id: str | None = None
) -> dict[str, Any]:
    """Compose and send today's digest to each recipient at most once.

    Returns {"status": ..., "chats": {chat_id: outcome}}. Raises DigestDeliveryError when Telegram
    refused it for some chat or the request never left (those claims are released, so a retry
    sends only to them); a timeout after the request left is recorded UNKNOWN and not re-sent."""
    reason = disabled_reason(settings)
    if reason is not None:
        logger.info("daily digest not sent: %s", reason)
        return {"status": "DISABLED", "reason": reason, "chats": {}}
    text = await compose(settings, day)
    outcomes: dict[str, str] = {}
    failures: list[str] = []
    for chat_id in recipients(settings):
        existing = await claim(day, chat_id, text, workflow_id)
        if existing is not None:
            outcomes[str(chat_id)] = f"SKIPPED_{existing}"
            continue
        try:
            await send(chat_id, text)
        except httpx.HTTPStatusError as exc:
            await release(day, chat_id)
            failures.append(f"chat {chat_id}: Telegram answered HTTP {exc.response.status_code}")
            outcomes[str(chat_id)] = "REFUSED"
        except _NOT_SENT as exc:
            await release(day, chat_id)
            failures.append(f"chat {chat_id}: not sent ({type(exc).__name__})")
            outcomes[str(chat_id)] = "NOT_SENT"
        except Exception as exc:  # the request may have reached Telegram: never send twice
            await finish(day, chat_id, "UNKNOWN", type(exc).__name__)
            outcomes[str(chat_id)] = "UNKNOWN"
            logger.warning(
                "daily digest delivery unknown chat=%s (%s)", chat_id, type(exc).__name__
            )
        else:
            await finish(day, chat_id, "SENT")
            outcomes[str(chat_id)] = "SENT"
    if failures:
        # Only status codes and exception types: an httpx error message carries the bot URL.
        raise DigestDeliveryError("; ".join(failures))
    logger.info("daily digest day=%s outcomes=%s", day, outcomes)
    return {"status": "DONE", "chats": outcomes}
