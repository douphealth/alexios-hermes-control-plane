"""Route authorized opportunities to the engine that owns their work; read that engine's edit log
to see the work done. Hermes plans and measures; it never writes for another engine.

The portfolio's ownership contract (contracts/ownership.yaml in the AEO Engine's repository,
services/ownership.py) names one writer per scope. An opportunity carries its `scope` and that
scope's `owner_engine` (services/opportunities.py). Hermes writes nothing to another engine or
repository: routing and completion are Hermes's own records (opportunities, opportunity_events).

Routing (`route`), for AUTHORIZED opportunities that are not held out, whose owner is another
engine and whose dispatch_state is NOT_DISPATCHED or NEEDS_OWNER_ACTION, highest priority first,
at most MAX_PER_RUN per run:
  1. An opportunity raised from an AEO Engine queue row (ENGINE_ACTION_HIGH_VALUE, `observed`
     names `aeo_action_id`) and owned by the AEO Engine is that queue item: DISPATCHED.
  2. Otherwise, when the owner is the AEO Engine (the only engine whose queue Hermes reads), the
     newest `engine_actions` evidence for the site (this run's, else the newest stored one seen
     within ENGINE_EVIDENCE_STALE_DAYS, and not flagged stale) is searched: a row of its `top`
     (the engine's own first ACTION_ROWS doable rows, in the engine's order) whose `link` is the
     same canonical URL as the opportunity's target (services/identity.canonical_url) and whose
     `scope` equals the opportunity's scope. The first such row: DISPATCHED. Rows that name several
     pages carry only a count of them in the evidence (`urls`), so they are never matched.
  3. No match: NEEDS_OWNER_ACTION, with an instruction built from the opportunity's title, target
     and acceptance criteria in the event note. It is re-checked each run and becomes DISPATCHED
     once the engine queues a matching item.
  dispatch_ref is `aeo:data/actions.json#<id>`. The AEO Engine documents no link to a single queue
  item (docs/engine-contracts.md C17.C addresses rows by id: dashboard Done/Dismiss, `/done <id>`,
  `aeo done <id>`), so none is stored. Each change is an opportunity_events row (actor `dispatch`,
  the lifecycle state unchanged, the note starting with the new dispatch state).

Completion (`complete`), for AUTHORIZED opportunities in DISPATCHED or NEEDS_OWNER_ACTION with a
scope: the engines' edit log (services/engine_logs.py) from the UTC day of the authorization on.
An edit completes the opportunity when it was made by the owner engine on the same site and
canonical URL, and either
  * its scope (from the contract's `writes:` map) equals the opportunity's scope, or
  * its scope is unknown (a kind the contract does not list, e.g. ACE's change kinds) and its kind
    is compatible with the opportunity's scope: they share a word once both are split on
    non-letters, lower-cased, plural endings dropped (links -> link, boxes -> box) and generic
    verbs and short words removed (FILLER). ACE `affiliate_link_added` is compatible with
    `affiliate_links`, `box_added` with `product_boxes`; `claims_rewritten` with neither.
An edit with a known scope that differs never counts. The earliest such edit moves the
opportunity AUTHORIZED -> EXECUTING -> VALIDATED (actor `dispatch`), sets COMPLETED_BY_OWNER,
completed_at and completed_ref (the edit's ref). The edit log is day-resolved, so an edit made
earlier on the day of the authorization counts. MEASURING and LEARNED are left to the learning
workstream.
"""

import json
import re
from dataclasses import dataclass, field
from datetime import UTC
from typing import Any

from alexios_hermes_control_plane.config import Settings
from alexios_hermes_control_plane.db import pool
from alexios_hermes_control_plane.services import write_ownership
from alexios_hermes_control_plane.services.engine_logs import EngineEdit, load_edit_log
from alexios_hermes_control_plane.services.identity import canonical_url, site_key
from alexios_hermes_control_plane.services.ownership import Ownership, ownership_from_payload

MAX_PER_RUN = 100
QUEUE_ENGINE = "aeo"
ACTION_REF = "aeo:data/actions.json#{id}"
PENDING = ("DISPATCHED", "NEEDS_OWNER_ACTION")
ENGINE_LABELS = {"aeo": "AEO Engine", "ace": "ACE", "index-engine": "Index Engine"}
FILLER = frozenset(
    {
        "add",
        "added",
        "and",
        "back",
        "change",
        "changed",
        "copy",
        "edit",
        "edited",
        "fix",
        "fixed",
        "for",
        "new",
        "remove",
        "removed",
        "restore",
        "restored",
        "rewrite",
        "rewritten",
        "rolled",
        "the",
        "update",
        "updated",
    }
)


def label(engine: str) -> str:
    return ENGINE_LABELS.get(engine, engine)


def _canonical(url: str) -> str | None:
    try:
        return canonical_url(url)
    except ValueError:
        return None


def _stem(word: str) -> str:
    if word.endswith(("xes", "ses", "ches", "shes")):
        return word[:-2]
    if word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def _words(text: str) -> set[str]:
    return {
        _stem(w) for w in re.split(r"[^a-z0-9]+", text.lower()) if len(w) >= 3 and w not in FILLER
    }


def kind_compatible(kind: str, scope: str) -> bool:
    """Whether an edit kind with no scope in the contract plausibly belongs to `scope`."""
    return bool(_words(kind) & _words(scope))


def completes(edit: EngineEdit, opportunity: dict[str, Any]) -> bool:
    """The completion rule (module docstring), for one edit already on or after authorization."""
    scope, owner = opportunity.get("scope"), opportunity.get("owner_engine")
    if not scope or not owner or edit.engine != owner:
        return False
    if edit.site != site_key(str(opportunity["site_id"])):
        return False
    target = _canonical(str(opportunity["target"]))
    if target is None or _canonical(edit.url) != target:
        return False
    if edit.scope is not None:
        return edit.scope == str(scope)
    return kind_compatible(edit.kind, str(scope))


@dataclass(frozen=True)
class Queue:
    """The AEO Engine's queue for one site, as one engine_actions evidence item shows it."""

    site: str
    evidence_id: str
    rows: list[dict[str, Any]] = field(default_factory=list)
    stale: bool = False


def _queue(item: dict[str, Any]) -> Queue | None:
    payload = item.get("payload")
    if not isinstance(payload, dict) or not isinstance(payload.get("top"), list):
        return None
    return Queue(
        site_key(str(item.get("site_id") or "")),
        str(item.get("evidence_id") or ""),
        [row for row in payload["top"] if isinstance(row, dict)],
        bool(payload.get("stale")),
    )


def queues_from(evidence: list[dict[str, Any]]) -> dict[str, Queue]:
    found: dict[str, Queue] = {}
    for item in evidence:
        if isinstance(item, dict) and item.get("kind") == "engine_actions" and item.get("site_id"):
            queue = _queue(item)
            if queue is not None and queue.site not in found:
                found[queue.site] = queue
    return found


async def stored_queues(sites: list[str], max_age_days: int) -> dict[str, Queue]:
    """The newest stored engine_actions evidence per site seen within `max_age_days`."""
    if not sites:
        return {}
    rows = await (await pool()).fetch(
        """
        SELECT DISTINCT ON (site_id) evidence_id, site_id, payload FROM evidence_items
         WHERE kind = 'engine_actions' AND site_id = ANY($1::text[])
           AND last_seen_at >= now() - make_interval(days => $2)
         ORDER BY site_id, last_seen_at DESC
        """,
        sites,
        max_age_days,
    )
    found: dict[str, Queue] = {}
    for row in rows:
        payload = row["payload"]
        item = {
            "evidence_id": row["evidence_id"],
            "site_id": row["site_id"],
            "payload": json.loads(payload) if isinstance(payload, str) else payload,
        }
        queue = _queue(item)
        if queue is not None:
            found[queue.site] = queue
    return found


@dataclass(frozen=True)
class Routing:
    state: str  # DISPATCHED | NEEDS_OWNER_ACTION
    ref: str | None
    note: str


def _criteria(opportunity: dict[str, Any]) -> str:
    parts: list[str] = []
    for item in opportunity.get("acceptance_criteria") or []:
        if isinstance(item, dict) and item.get("check"):
            days = item.get("within_days")
            parts.append(f"{item['check']}" + (f" (within {days} days)" if days else ""))
        elif isinstance(item, str) and item.strip():
            parts.append(item.strip())
    return "; ".join(parts) if parts else "no acceptance criteria recorded"


def _row_words(row: dict[str, Any]) -> str:
    action = str(row.get("action") or "").strip()[:160]
    who = {
        "owner": "it waits for the owner's approval in the AEO Engine",
        "auto": "the AEO Engine's fixer does it itself",
    }.get(str(row.get("executor") or ""), "")
    head = " ".join(p for p in (str(row.get("priority") or ""), action) if p)
    return f"{head}; {who}" if who and head else head or who


def instruction(opportunity: dict[str, Any], owners: Ownership | None, queue_note: str) -> Routing:
    owner = str(opportunity["owner_engine"])
    name = label(owner)
    repo = owners.repo_of(owner) if owners is not None else None
    contract = f"ownership contract v{owners.version}" if owners is not None else "ownership"
    note = (
        f"NEEDS_OWNER_ACTION: {name} owns `{opportunity['scope']}` ({contract}); {queue_note}. "
        f"Ask {name}{f' ({repo})' if repo else ''} to take it: {opportunity['title']} "
        f"({opportunity['target']}). Done when: {_criteria(opportunity)}. Hermes changes "
        f"nothing here and marks it done when {name}'s edit log shows a "
        f"`{opportunity['scope']}` edit on this page."
    )
    return Routing("NEEDS_OWNER_ACTION", None, note[:1500])


def match(opportunity: dict[str, Any], queue: Queue | None, owners: Ownership | None) -> Routing:
    """Rules 1-3 of the module docstring for one authorized opportunity."""
    owner = str(opportunity["owner_engine"])
    scope = opportunity.get("scope")
    observed = opportunity.get("observed") or {}
    action_id = observed.get("aeo_action_id") if isinstance(observed, dict) else None
    if owner == QUEUE_ENGINE and isinstance(action_id, int) and not isinstance(action_id, bool):
        row = next((r for r in queue.rows if r.get("id") == action_id), None) if queue else None
        words = f" ({_row_words(row)})" if row else ""
        return Routing(
            "DISPATCHED",
            ACTION_REF.format(id=action_id),
            f"DISPATCHED: this opportunity is AEO Engine queue item #{action_id}{words}. Hermes "
            "changes nothing; completion is read from the AEO Engine's edit log.",
        )
    if owner != QUEUE_ENGINE:
        return instruction(opportunity, owners, f"{label(owner)} publishes no queue Hermes reads")
    if queue is None:
        site = site_key(str(opportunity["site_id"]))
        return instruction(
            opportunity,
            owners,
            f"its queue was not read (no AEO Engine actions evidence for {site})",
        )
    if queue.stale:
        return instruction(
            opportunity, owners, f"its queue read (evidence {queue.evidence_id}) is stale"
        )
    target = _canonical(str(opportunity["target"]))
    for row in queue.rows:
        link = str(row.get("link") or "")
        if not link or target is None or _canonical(link) != target or row.get("scope") != scope:
            continue
        ident = row.get("id")
        if isinstance(ident, bool) or not isinstance(ident, int | str) or str(ident) == "":
            continue
        return Routing(
            "DISPATCHED",
            ACTION_REF.format(id=ident),
            f"DISPATCHED: handed to AEO Engine queue item #{ident} ({_row_words(row)}), the "
            f"same page and scope `{scope}` (evidence {queue.evidence_id}). Hermes changes "
            "nothing; completion is read from the AEO Engine's edit log.",
        )
    return instruction(
        opportunity,
        owners,
        f"none of the {len(queue.rows)} open queue rows in evidence {queue.evidence_id} is this "
        f"page with scope `{scope}`",
    )


_SELECT = (
    "SELECT opportunity_id, site_id, target, title, code, scope, owner_engine, dispatch_state, "
    "observed, acceptance_criteria FROM opportunities"
)


def _decoded(record: Any) -> dict[str, Any]:
    row = dict(record)
    for key in ("observed", "acceptance_criteria"):
        if isinstance(row.get(key), str):
            row[key] = json.loads(row[key])
    return row


async def route(
    settings: Settings, evidence: list[dict[str, Any]], owners: Ownership | None
) -> dict[str, int]:
    """Hand authorized opportunities to their owner engine's queue (module docstring)."""
    connection_pool = await pool()
    rows = [
        _decoded(r)
        for r in await connection_pool.fetch(
            f"""
            {_SELECT}
             WHERE state = 'AUTHORIZED' AND NOT holdout AND owner_engine IS NOT NULL
               AND owner_engine <> $1 AND scope IS NOT NULL
               AND dispatch_state IN ('NOT_DISPATCHED', 'NEEDS_OWNER_ACTION')
             ORDER BY priority DESC, opportunity_id
             LIMIT $2
            """,
            write_ownership.HERMES_ENGINE,
            MAX_PER_RUN,
        )
    ]
    counts = {"dispatched": 0, "needs_owner_action": 0}
    if not rows:
        return counts
    queues = queues_from(evidence)
    missing = sorted(
        {site_key(str(r["site_id"])) for r in rows if r["owner_engine"] == QUEUE_ENGINE}
        - set(queues)
    )
    queues.update(await stored_queues(missing, settings.engine_evidence_stale_days))
    for row in rows:
        routing = match(row, queues.get(site_key(str(row["site_id"]))), owners)
        if routing.state == row["dispatch_state"]:
            continue  # still no matching queue item: nothing new to record
        async with connection_pool.acquire() as connection, connection.transaction():
            moved = await connection.fetchval(
                """
                UPDATE opportunities SET dispatch_state=$2, dispatch_ref=$3, dispatched_at=now(),
                       updated_at=now()
                 WHERE opportunity_id=$1 AND state='AUTHORIZED' AND NOT holdout
                   AND dispatch_state=$4
                RETURNING opportunity_id
                """,
                row["opportunity_id"],
                routing.state,
                routing.ref,
                row["dispatch_state"],
            )
            if moved is None:
                continue  # decided or routed meanwhile
            await connection.execute(
                "INSERT INTO opportunity_events(opportunity_id, from_state, to_state, actor, "
                "note) VALUES($1,'AUTHORIZED','AUTHORIZED','dispatch',$2)",
                row["opportunity_id"],
                routing.note,
            )
        counts["dispatched" if routing.state == "DISPATCHED" else "needs_owner_action"] += 1
    return counts


async def complete(settings: Settings) -> dict[str, Any]:
    """Mark routed opportunities done when their owner's edit log shows the work (module
    docstring). Reads the edit log only when something waits on an owner."""
    connection_pool = await pool()
    rows = [
        _decoded(r)
        for r in await connection_pool.fetch(
            """
            SELECT o.opportunity_id, o.site_id, o.target, o.scope, o.owner_engine,
                   o.dispatch_state, a.at AS authorized_at
              FROM opportunities o
              JOIN LATERAL (
                   SELECT min(e.at) AS at FROM opportunity_events e
                    WHERE e.opportunity_id = o.opportunity_id AND e.to_state = 'AUTHORIZED'
              ) a ON a.at IS NOT NULL
             WHERE o.state = 'AUTHORIZED' AND NOT o.holdout AND o.scope IS NOT NULL
               AND o.owner_engine IS NOT NULL AND o.dispatch_state = ANY($1::text[])
             ORDER BY o.priority DESC, o.opportunity_id
             LIMIT $2
            """,
            list(PENDING),
            MAX_PER_RUN,
        )
    ]
    if not rows:
        return {"checked": 0, "completed": 0}
    since = min(r["authorized_at"] for r in rows).astimezone(UTC).date()
    sites = sorted({site_key(str(r["site_id"])) for r in rows})
    log = await load_edit_log(settings, sites, since)
    oldest_first = list(reversed(log.edits))
    completed = 0
    for row in rows:
        day = row["authorized_at"].astimezone(UTC).date()
        edit = next((e for e in oldest_first if e.on >= day and completes(e, row)), None)
        if edit is None:
            continue
        basis = (
            f"scope {edit.scope}"
            if edit.scope
            else f"scope unknown, kind compatible with {row['scope']}"
        )
        note = (
            f"COMPLETED_BY_OWNER: {label(edit.engine)} edited this page on {edit.on.isoformat()} "
            f"({edit.kind}, {basis}): {edit.ref}"
        )[:1500]
        async with connection_pool.acquire() as connection, connection.transaction():
            moved = await connection.fetchval(
                """
                UPDATE opportunities SET state='VALIDATED', dispatch_state='COMPLETED_BY_OWNER',
                       completed_at=now(), completed_ref=$2, updated_at=now()
                 WHERE opportunity_id=$1 AND state='AUTHORIZED' AND dispatch_state = ANY($3)
                RETURNING opportunity_id
                """,
                row["opportunity_id"],
                edit.ref[:500],
                list(PENDING),
            )
            if moved is None:
                continue
            for before, after in (("AUTHORIZED", "EXECUTING"), ("EXECUTING", "VALIDATED")):
                await connection.execute(
                    "INSERT INTO opportunity_events(opportunity_id, from_state, to_state, actor, "
                    "note) VALUES($1,$2,$3,'dispatch',$4)",
                    row["opportunity_id"],
                    before,
                    after,
                    note,
                )
        completed += 1
    statuses = [s.status for s in log.sources]
    return {
        "checked": len(rows),
        "completed": completed,
        "edit_sources": {status: statuses.count(status) for status in sorted(set(statuses))},
    }


async def ownership_for_run(
    settings: Settings, evidence: list[dict[str, Any]], *, fetch: bool
) -> Ownership | None:
    """The ownership contract for this run: this run's engine_ownership evidence, else the newest
    stored one seen within ENGINE_EVIDENCE_STALE_DAYS, else (when `fetch` and AEO Engine evidence
    is enabled) a fresh read of the committed file. None when none of them gives a known version.
    """
    for item in evidence:
        if isinstance(item, dict) and item.get("kind") == "engine_ownership":
            found = ownership_from_payload(item.get("payload"))
            if found is not None:
                return found
    payload = await (await pool()).fetchval(
        """
        SELECT payload FROM evidence_items
         WHERE kind = 'engine_ownership' AND last_seen_at >= now() - make_interval(days => $1)
         ORDER BY last_seen_at DESC LIMIT 1
        """,
        settings.engine_evidence_stale_days,
    )
    if payload is not None:
        found = ownership_from_payload(json.loads(payload) if isinstance(payload, str) else payload)
        if found is not None:
            return found
    if not fetch or not settings.engine_evidence_enabled:
        return None
    try:
        return await write_ownership.load_contract(settings)
    except write_ownership.OwnershipUnknown:
        return None
