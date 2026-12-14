"""Per-site incremental analysis (workflow marker per-site-analysis-v1).

Portfolio-level materiality re-runs every specialist on every site as soon as any one site's
evidence moves. Per site, instead:

1. Each site is compared with its own latest original analysis: the newest clean run under the
   same shared context (services/materiality.py, shared_hash) that analysed the site itself, not a
   whole-run reuse and not a run that carried the site forward. Comparing with the original, never
   with a carry, means drift accumulates against one baseline and cannot creep through a chain of
   carries.
2. Only the sites whose evidence changed materially (or that have no such original) are
   re-analysed: specialists and the verifier see only their evidence, plus portfolio-level
   evidence and context.
3. For every other site the findings of its latest original analysis are carried forward, each
   labelled with reused_from_run_id and keeping its verifier verdict, and only if every evidence id
   it cites is in this run's evidence (ids are content hashes, so unchanged evidence keeps its id)
   and all of that evidence belongs to sites carried from that same run. Anything else is dropped
   and counted, never guessed.
4. The judge and the deterministic grounding gate see fresh and carried findings together, against
   this run's full evidence, so grounding, confidence ceilings and production eligibility apply to
   carried findings exactly as to fresh ones.

No site changed: the newest clean original analysis is reused whole (no model calls). Every site
changed, or no site-attributed evidence: a full analysis, exactly as before.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from alexios_hermes_control_plane.services.materiality import (
    item_site,
    site_material_changes,
    sites_of,
)

CARRIED_MODEL = "carried-forward"
REUSE, PARTIAL, FULL = "REUSE", "PARTIAL", "FULL"
NO_ORIGINAL = "no original analysis of this site in the reuse window"


@dataclass(frozen=True)
class PriorAnalysis:
    """A clean, non-reused analysis under the same shared context (newest first in a history)."""

    run_id: str
    signature: dict[str, Any]
    result: dict[str, Any]


def carried_sites(result: dict[str, Any]) -> set[str]:
    """Sites a run carried forward instead of analysing them itself."""
    info = result.get("site_analysis")
    entries = info.get("carried_sites") if isinstance(info, dict) else None
    return {
        str(entry["site_id"])
        for entry in entries or []
        if isinstance(entry, dict) and entry.get("site_id")
    }


def original_sites(prior: PriorAnalysis) -> set[str]:
    """Sites the run's own model calls analysed."""
    if prior.result.get("reused_from_run_id"):
        return set()
    return set(sites_of(prior.signature)) - carried_sites(prior.result)


@dataclass
class SitePlan:
    sites: list[str]
    changed: dict[str, list[str]]  # site -> why it is re-analysed
    origins: dict[str, str]  # unchanged site -> the run whose analysis of it is carried
    latest_run_id: str | None

    @property
    def mode(self) -> str:
        if not self.sites or set(self.changed) == set(self.sites):
            return FULL
        if not self.changed:
            return REUSE
        return PARTIAL


def plan(current: dict[str, Any], priors: list[PriorAnalysis]) -> SitePlan:
    """Decide per site against its own latest original analysis. `priors` must be clean original
    analyses (no whole-run reuse) under the same shared context, newest first."""
    sites = sites_of(current)
    changed: dict[str, list[str]] = {}
    origins: dict[str, str] = {}
    for site in sites:
        origin = next((prior for prior in priors if site in original_sites(prior)), None)
        if origin is None:
            changed[site] = [NO_ORIGINAL]
            continue
        reasons = site_material_changes(origin.signature, current, site)
        if reasons:
            changed[site] = reasons
        else:
            origins[site] = origin.run_id
    return SitePlan(sites, changed, origins, priors[0].run_id if priors else None)


def scoped_context(context: dict[str, Any], sites: Iterable[str]) -> dict[str, Any]:
    """The context for re-analysing `sites` only: their evidence and portfolio-level evidence;
    every other part of the context is unchanged."""
    wanted = set(sites)
    raw = context.get("evidence", [])
    evidence = [
        item
        for item in (raw if isinstance(raw, list) else [])
        if isinstance(item, dict) and item_site(item) in wanted | {""}
    ]
    note = (
        f"{context.get('evidence_note', '')} Per-site analysis: evidence is included only for "
        f"{', '.join(sorted(wanted))}, the sites whose evidence changed materially; the other "
        "sites keep the findings of their latest analysis."
    ).strip()
    return {**context, "evidence": evidence, "evidence_note": note}


@dataclass
class Carry:
    results: list[dict[str, Any]]  # AgentResult payloads holding only carried findings
    carried: dict[str, int]  # site -> findings carried
    dropped: dict[str, int]  # site -> findings dropped (evidence gone or spans another site)


def carry_findings(
    origin_run_id: str,
    origin_result: dict[str, Any],
    group: set[str],
    current_evidence_ids: set[str],
    evidence_sites: dict[str, str],
) -> Carry:
    """Findings of `origin_run_id` about the unchanged sites in `group` (whose latest original
    analysis that run is), relabelled for this run.

    `evidence_sites` maps evidence ids (the origin's and this run's) to their normalized site. A
    finding is carried only when it cites evidence, every cited id is in this run's evidence and
    every cited site is in `group`; a finding that touches `group` otherwise is dropped. Findings
    the origin itself carried are never carried again (their own origin is consulted instead).
    """
    out = Carry([], {site: 0 for site in group}, {site: 0 for site in group})
    raw_results = origin_result.get("specialist_results")
    for payload in raw_results if isinstance(raw_results, list) else []:
        if not isinstance(payload, dict) or payload.get("model") == CARRIED_MODEL:
            continue
        raw_findings = payload.get("findings")
        kept: list[dict[str, Any]] = []
        for finding in raw_findings if isinstance(raw_findings, list) else []:
            if not isinstance(finding, dict) or finding.get("reused_from_run_id"):
                continue
            raw_ids = finding.get("evidence_ids")
            cited = [str(eid) for eid in raw_ids] if isinstance(raw_ids, list) else []
            cited_sites = {evidence_sites.get(eid, "") for eid in cited}
            mine = cited_sites & group
            if not mine:
                continue  # about a site re-analysed now, or carried from another run
            if any(eid not in current_evidence_ids for eid in cited) or not cited_sites <= group:
                for site in mine:
                    out.dropped[site] += 1
                continue
            for site in mine:
                out.carried[site] += 1
            kept.append(
                {
                    **finding,
                    "finding_id": f"{finding.get('finding_id')}@{origin_run_id}",
                    "reused_from_run_id": origin_run_id,
                }
            )
        if kept:
            out.results.append(_carried_result(payload, kept, origin_run_id, group))
    return out


def _carried_result(
    payload: dict[str, Any], findings: list[dict[str, Any]], origin_run_id: str, group: set[str]
) -> dict[str, Any]:
    return {
        "status": "SUCCESS",
        "summary": (
            f"Carried forward from run {origin_run_id} for unchanged site(s) "
            f"{', '.join(sorted(group))}: {len(findings)} finding(s), not re-analysed."
        )[:2000],
        "findings": findings,
        "evidence_ids": sorted({str(eid) for f in findings for eid in f.get("evidence_ids", [])}),
        "assumptions": [],
        "error": None,
        "agent": str(payload.get("agent") or "specialist"),
        "model": CARRIED_MODEL,
        "prompt_version": str(payload.get("prompt_version") or "unknown"),
        "provider_request_id": None,
        "latency_ms": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
    }
