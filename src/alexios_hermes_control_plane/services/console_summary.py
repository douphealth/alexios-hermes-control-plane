"""The operator's default view, shared by GET /v1/console/summary and the daily digest.

What needs a decision now (blockers, approvals), the top missions, measured results, model spend
and verified integration health. Every value comes from a stored record; missing data is reported
as missing, never as zero.
"""

import asyncio
import json
from typing import Any

from alexios_hermes_control_plane import db
from alexios_hermes_control_plane.config import Settings
from alexios_hermes_control_plane.services import (
    controls,
    inference,
    integration_health,
    opportunities,
)

MISSION_STATES = ("PRIORITIZED", "AUTHORIZED", "EXECUTING")


async def core(settings: Settings) -> dict[str, Any]:
    control_state, writes = await asyncio.gather(
        controls.snapshot(), controls.list_intents(None, 200)
    )
    health, spend, open_items, results = await asyncio.gather(
        integration_health.snapshot(),
        inference.spend_today(),
        opportunities.listing(opportunities.OPEN, 200),
        outcome_results(40),
    )
    unresolved = set(control_state["unresolved_states"])
    attention = [w for w in writes if w["state"] in unresolved]
    # A holdout is never offered for authorization nor worked on (services/opportunities.py).
    actionable = [o for o in open_items if not o.get("holdout")]
    missions = [o for o in actionable if o["state"] in MISSION_STATES]
    return {
        "blockers": blockers(settings, control_state, attention, health, spend),
        "top_missions": missions[:3],
        "approvals": [o for o in actionable if o["state"] == "PRIORITIZED"],
        "opportunities": open_items,
        "results": results,
        "model_spend": {
            **spend,
            "limit_usd": (
                str(settings.model_daily_budget_usd)
                if settings.model_daily_budget_usd is not None
                else None
            ),
            "limit_tokens": settings.model_daily_token_budget,
        },
        "integration_health": health,
        "controls": control_state,
        "attention": attention,
    }


def blockers(
    settings: Settings,
    control_state: dict[str, Any],
    attention: list[dict[str, Any]],
    health: list[dict[str, Any]],
    spend: dict[str, Any],
) -> list[dict[str, str]]:
    """Deterministic, record-backed blockers for the default view."""
    out: list[dict[str, str]] = []
    for flag in control_state.get("flags", []):
        if flag.get("paused") and flag.get("scope") == "global":
            out.append(
                {
                    "code": "KILL_SWITCH_ON",
                    "severity": "CRITICAL",
                    "detail": f"All writes paused: {flag.get('reason') or 'no reason given'}",
                }
            )
    for write in attention:
        out.append(
            {
                "code": "UNRESOLVED_WRITE",
                "severity": "CRITICAL",
                "detail": f"{write.get('mutation_id')} is {write.get('state')} on "
                f"{write.get('target_url') or write.get('site_id')}",
            }
        )
    for item in health:
        if item["status"] in ("FAILED", "DEGRADED"):
            out.append(
                {
                    "code": f"INTEGRATION_{item['status']}",
                    "severity": "CRITICAL" if item["status"] == "FAILED" else "WARNING",
                    "detail": f"{item['integration']} ({item['scope']}): "
                    f"{item.get('detail') or ''}",
                }
            )
    if not health:
        out.append(
            {
                "code": "INTEGRATION_HEALTH_UNKNOWN",
                "severity": "WARNING",
                "detail": "No integration probe has run yet (ahcp-probe-integrations).",
            }
        )
    limit = settings.model_daily_budget_usd
    if limit is not None and float(spend["usd"]) >= float(limit):
        out.append(
            {
                "code": "MODEL_BUDGET_EXHAUSTED",
                "severity": "WARNING",
                "detail": f"{spend['usd']} USD of {limit} USD spent today.",
            }
        )
    return out


async def outcome_results(limit: int) -> list[dict[str, Any]]:
    """Measured 7/14/28-day windows of executed changes, as stored (no derived claims)."""
    rows = await (await db.pool()).fetch(
        """
        SELECT m.mutation_id, a.site_id, a.target_url, a.mutation_type, a.rolled_back,
               m.window_days, m.status, m.baseline_status, m.period_start, m.period_end,
               m.clicks, m.impressions, m.ctr, m.position,
               m.baseline_clicks, m.baseline_impressions, m.baseline_ctr, m.baseline_position,
               m.delta_json, m.measured_at
          FROM autonomous_measurements m
          JOIN autonomous_mutations a USING (mutation_id)
         ORDER BY m.measured_at DESC
         LIMIT $1
        """,
        limit,
    )
    out = []
    for row in rows:
        item = dict(row)
        for key in ("period_start", "period_end", "measured_at"):
            item[key] = item[key].isoformat() if item[key] else None
        if isinstance(item.get("delta_json"), str):
            item["delta_json"] = json.loads(item["delta_json"])
        out.append(item)
    return out
