"""AXIOM change control (protocol axiom-cc v1) around Hermes production writes.

The AXIOM ledger (`AXIOM_CC_REPO`, issue `AXIOM_CC_LEDGER_ISSUE`) is the authoritative contract
between every agent that writes to the sites: one production writer per site, create-only GitHub
refs as locks, an append-only JSON ledger, and a rolling 7-day budget of edited URLs per site.
Hermes' own Postgres reservation (activities/write_safety.py) still serialises Hermes internally;
this module adds the cross-agent half:

* `acquire` runs after the Postgres reservation succeeds. It refuses when another agent holds the
  site, when Hermes' own lock for a still-unresolved write holds it, or when the site's weekly
  budget is spent. A Hermes lock left behind by a write that has since resolved is released first.
* `verify_holder` runs again at the final write boundary: the write proceeds only while the
  ledger shows this mutation as the current holder.
* `release` runs once the intent is resolved (VALIDATED, ROLLED_BACK, NOT_APPLIED, RELEASED). A
  write in any other state keeps the site locked for every agent until it is resolved.

No token, or GitHub unreachable: no production writes (the protocol's "drafts only"). Locks held
by other agents are never broken here. The token is read only from AXIOM_CC_TOKEN and is never
logged or returned.
"""

import asyncio
import datetime as dt
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from alexios_hermes_control_plane import axiom_cc
from alexios_hermes_control_plane.config import Settings

logger = logging.getLogger(__name__)

OWNER = "hermes-control-plane"
# Intent states after which the AXIOM lock can be given back.
RELEASABLE_STATES = frozenset({"VALIDATED", "ROLLED_BACK", "NOT_APPLIED", "RELEASED"})


@dataclass(frozen=True)
class LockDecision:
    allowed: bool
    reason: str
    site: str
    seq: int | None = None
    detail: dict[str, Any] = field(default_factory=dict)


def site_name(url_or_host: str) -> str:
    return axiom_cc.norm_site(url_or_host)


def client(settings: Settings) -> axiom_cc.Client | None:
    token = settings.axiom_cc_token.get_secret_value() if settings.axiom_cc_token else ""
    if not token:
        return None
    ledger = axiom_cc.Client(
        repo=settings.axiom_cc_repo,
        issue=settings.axiom_cc_ledger_issue,
        token=token,
        timeout=settings.axiom_cc_timeout_seconds,
    )
    ledger._token = token  # never fall back to a broader GITHUB_TOKEN from the environment
    return ledger


def _parse_ts(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)


def others_shipped_7d(entries: list[dict[str, Any]], site: str, now: dt.datetime) -> int:
    """release_shipped events for `site` by other agents in the last 7 days (conservative)."""
    cutoff = now - dt.timedelta(days=7)
    count = 0
    for entry in entries:
        if entry.get("event") != "release_shipped" or entry.get("site") != site:
            continue
        if entry.get("owner") == OWNER:
            continue  # Hermes' own edits are counted from its intents, not twice
        stamp = _parse_ts(entry.get("ts")) or _parse_ts(entry.get("_at"))
        if stamp is None or stamp > cutoff:
            count += 1  # an undated event counts: the budget fails closed
    return count


def _holder(state: dict[str, Any]) -> dict[str, Any]:
    holder = state.get("holder")
    return holder if isinstance(holder, dict) else {}


async def acquire(
    settings: Settings,
    site: str,
    mutation_id: str,
    scope: str,
    *,
    own_edits_7d: int,
    intent_state: Callable[[str], Awaitable[str | None]],
) -> LockDecision:
    """Take the site lock for one mutation, or say why not. Never raises for a refusal."""
    ledger = client(settings)
    if ledger is None:
        return LockDecision(False, "LEDGER_UNAVAILABLE", site, detail={"why": "no AXIOM_CC_TOKEN"})
    try:
        state = await asyncio.to_thread(ledger.state, site)
        holder = _holder(state)
        if state.get("held"):
            if holder.get("owner") == OWNER and holder.get("task") == mutation_id:
                # A retried reservation after the lock was taken: it is already ours.
                return LockDecision(True, "LOCK_ALREADY_HELD", site, int(state["seq"]))
            if holder.get("owner") == OWNER and isinstance(holder.get("task"), str):
                previous = await intent_state(str(holder["task"]))
                if previous is None or previous not in RELEASABLE_STATES:
                    return LockDecision(
                        False,
                        "HERMES_UNRESOLVED_WRITE_HOLDS_LOCK",
                        site,
                        detail={"task": holder["task"], "intent_state": previous},
                    )
                await asyncio.to_thread(
                    ledger.release,
                    site,
                    OWNER,
                    str(holder["task"]),
                    f"stale Hermes lock released; intent {previous}",
                )
            else:
                return LockDecision(
                    False,
                    "CHANGE_LOCK_HELD",
                    site,
                    detail={k: holder.get(k) for k in ("owner", "task", "scope", "ts")},
                )
        entries = await asyncio.to_thread(ledger.ledger)
        others = others_shipped_7d(entries, site, dt.datetime.now(dt.UTC))
        used = own_edits_7d + others
        if used >= settings.axiom_site_weekly_url_edits:
            return LockDecision(
                False,
                "AXIOM_WEEKLY_BUDGET_SPENT",
                site,
                detail={
                    "hermes_edits_7d": own_edits_7d,
                    "other_agents_shipped_7d": others,
                    "limit": settings.axiom_site_weekly_url_edits,
                },
            )
        code, info = await asyncio.to_thread(ledger.lock, site, OWNER, mutation_id, scope[:300])
    except axiom_cc.LedgerUnavailable as exc:
        logger.warning("AXIOM ledger unavailable for %s: %s", site, exc)
        return LockDecision(False, "LEDGER_UNAVAILABLE", site, detail={"why": str(exc)[:200]})
    if code == axiom_cc.OK:
        return LockDecision(True, "LOCK_ACQUIRED", site, int(info["seq"]))
    return LockDecision(False, "CHANGE_LOCK_HELD", site, detail={"why": info.get("why")})


async def verify_holder(settings: Settings, site: str, mutation_id: str, seq: int) -> str | None:
    """None while this mutation holds `site` at `seq`; otherwise the refusal reason."""
    ledger = client(settings)
    if ledger is None:
        return "LEDGER_UNAVAILABLE"
    try:
        state = await asyncio.to_thread(ledger.state, site)
    except axiom_cc.LedgerUnavailable:
        return "LEDGER_UNAVAILABLE"
    holder = _holder(state)
    if (
        state.get("held")
        and state.get("seq") == seq
        and holder.get("owner") == OWNER
        and holder.get("task") == mutation_id
    ):
        return None
    return "CHANGE_LOCK_NOT_HELD"


async def release(
    settings: Settings, site: str, mutation_id: str, outcome: str, evidence: str
) -> dict[str, Any]:
    """Record the outcome in the ledger and give the lock back. Never raises."""
    ledger = client(settings)
    if ledger is None:
        return {"released": False, "reason": "LEDGER_UNAVAILABLE"}
    try:
        state = await asyncio.to_thread(ledger.state, site)
        holder = _holder(state)
        if not (
            state.get("held") and holder.get("owner") == OWNER and holder.get("task") == mutation_id
        ):
            # `release` in the protocol client checks the owner only; never give back a lock
            # that now belongs to another Hermes mutation (or to another agent).
            return {"released": True, "reason": "NOT_HELD_BY_THIS_MUTATION"}
        if outcome == "VALIDATED":
            await asyncio.to_thread(
                ledger.record, "release_shipped", site, OWNER, mutation_id, evidence[:500]
            )
        elif outcome == "ROLLED_BACK":
            await asyncio.to_thread(
                ledger.record, "rollback", site, OWNER, mutation_id, evidence[:500]
            )
        code, info = await asyncio.to_thread(
            ledger.release, site, OWNER, mutation_id, f"{outcome}: {evidence}"[:500]
        )
    except axiom_cc.LedgerUnavailable as exc:
        logger.error("AXIOM release failed for %s (%s): %s", site, mutation_id, exc)
        return {"released": False, "reason": "LEDGER_UNAVAILABLE"}
    if code == axiom_cc.OK or info.get("result") == "NOT_HELD":
        return {"released": True, "reason": info.get("result", "RELEASED")}
    logger.error("AXIOM release refused for %s (%s): %s", site, mutation_id, info)
    return {"released": False, "reason": str(info.get("result") or "RELEASE_REFUSED")}
