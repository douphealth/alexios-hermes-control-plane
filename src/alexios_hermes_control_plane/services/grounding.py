"""Deterministic grounding of specialist findings and judge interventions.

LLM verdicts are advisory. Before anything is ranked, planned or executed, this module checks in
plain code that:

* every finding id is namespaced by its specialist (`role:id`) and globally unique;
* findings cite only evidence ids that exist in the run's context (unknown ids are dropped; a
  finding left with none is ineligible);
* every intervention cites known evidence, all of it from the target's own site;
* a URL target appears in the evidence it cites (otherwise the target is invented);
* at least one verifier-cleared finding shares evidence with the intervention (otherwise the
  intervention is unsupported);
* confidence never exceeds the strongest supporting finding (no confidence inflation);
* `production_eligible` only when the target is a URL and every supporting finding is GROUNDED:
  PARTIAL findings can inform recommendations but never authorize a production write.
"""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any

from alexios_hermes_control_plane.schemas.common import Intervention
from alexios_hermes_control_plane.services.identity import canonical_url, site_aliases, site_key

ELIGIBLE_VERDICTS = ("GROUNDED", "PARTIAL")
PARTIAL_CONFIDENCE_FACTOR = 0.5


def namespaced_id(role: str, finding_id: str) -> str:
    raw = str(finding_id).strip() or "finding"
    return raw if raw.startswith(f"{role}:") else f"{role}:{raw}"


def namespace_findings(role: str, findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Prefix finding ids with the role and make them unique within the output."""
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for finding in findings:
        base = namespaced_id(role, str(finding.get("finding_id", "")))
        candidate, suffix = base, 2
        while candidate in seen:
            candidate, suffix = f"{base}~{suffix}", suffix + 1
        seen.add(candidate)
        result.append({**finding, "finding_id": candidate})
    return result


def _evidence_site(item: dict[str, Any]) -> str:
    for key in ("site_id", "source_property"):
        value = str(item.get(key) or "").strip()
        if value.startswith("sc-domain:"):
            value = value.split(":", 1)[1]
        if value:
            return site_key(value)
    return ""


@dataclass
class EvidenceIndex:
    by_id: dict[str, dict[str, Any]]

    @classmethod
    def from_context(cls, context: dict[str, Any]) -> "EvidenceIndex":
        raw = context.get("evidence", [])
        items = [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []
        return cls(
            {str(item.get("evidence_id")): item for item in items if item.get("evidence_id")}
        )

    def known(self, ids: Iterable[Any]) -> list[str]:
        return [str(item) for item in ids if str(item) in self.by_id]

    def site(self, evidence_id: str) -> str:
        return _evidence_site(self.by_id[evidence_id])

    def mentions(self, evidence_id: str, canonical: str) -> bool:
        item = self.by_id[evidence_id]
        return any(_same(text, canonical) for text in _strings(item.get("payload")))


def _strings(value: Any, depth: int = 0) -> Iterator[str]:
    if depth > 6:
        return
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item, depth + 1)


def _same(text: str, canonical: str) -> bool:
    if "://" not in text:
        return False
    try:
        return canonical_url(text) == canonical
    except ValueError:
        return False


def eligible_findings(
    specialist_results: list[dict[str, Any]], index: EvidenceIndex
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Verifier-cleared findings with known evidence and globally unique ids.

    Returns (specialist payloads with only eligible findings, rejected-finding records).
    """
    seen: set[str] = set()
    rejected: list[dict[str, str]] = []
    sanitized: list[dict[str, Any]] = []
    for payload in specialist_results:
        role = str(payload.get("agent") or "specialist")
        raw_findings = payload.get("findings", [])
        findings = (
            [f for f in raw_findings if isinstance(f, dict)]
            if isinstance(raw_findings, list)
            else []
        )
        kept: list[dict[str, Any]] = []
        for finding in namespace_findings(role, findings):
            finding_id = str(finding["finding_id"])
            verdict = str(finding.get("verification", "UNVERIFIED"))
            if verdict not in ELIGIBLE_VERDICTS:
                continue
            if finding_id in seen:
                rejected.append({"finding_id": finding_id, "reason": "DUPLICATE_FINDING_ID"})
                continue
            raw_ids = finding.get("evidence_ids", [])
            known = index.known(raw_ids if isinstance(raw_ids, list) else [])
            if not known:
                rejected.append({"finding_id": finding_id, "reason": "NO_KNOWN_EVIDENCE"})
                continue
            confidence = finding.get("confidence", 0.0)
            value = float(confidence) if isinstance(confidence, int | float) else 0.0
            if verdict == "PARTIAL":
                value *= PARTIAL_CONFIDENCE_FACTOR
            seen.add(finding_id)
            kept.append(
                {
                    **finding,
                    "evidence_ids": known,
                    "confidence": round(min(max(value, 0.0), 1.0), 4),
                }
            )
        evidence_ids = sorted({eid for f in kept for eid in f["evidence_ids"]})
        sanitized.append({**payload, "findings": kept, "evidence_ids": evidence_ids})
    return sanitized, rejected


@dataclass
class GroundingResult:
    interventions: list[Intervention]
    rejected: list[dict[str, Any]] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {
            "accepted": len(self.interventions),
            "production_eligible": sum(1 for i in self.interventions if i.production_eligible),
            "rejected": self.rejected,
        }


def _target_site(target: str, known_sites: set[str]) -> tuple[str, str | None]:
    """(site key, canonical URL or None for a site-level target)."""
    text = target.strip()
    if "://" in text:
        canonical = canonical_url(text)
        return site_key(text), canonical
    candidate = site_key(text.split()[0]) if text else ""
    if candidate in known_sites:
        return candidate, None
    raise ValueError("target is neither an absolute URL nor a known site")


def ground_interventions(
    interventions: list[Intervention],
    eligible: list[dict[str, Any]],
    index: EvidenceIndex,
    sites: list[dict[str, Any]],
) -> GroundingResult:
    aliases = site_aliases(sites)
    known_sites = set(aliases)
    findings = [f for payload in eligible for f in payload.get("findings", [])]
    accepted: list[Intervention] = []
    rejected: list[dict[str, Any]] = []

    def reject(item: Intervention, reason: str) -> None:
        rejected.append({"title": item.title[:200], "target": item.target[:500], "reason": reason})

    for item in interventions:
        known = index.known(item.evidence_ids)
        if not item.evidence_ids:
            reject(item, "NO_EVIDENCE")
            continue
        if len(known) != len(set(item.evidence_ids)):
            reject(item, "UNKNOWN_EVIDENCE_ID")
            continue
        try:
            target_site, canonical = _target_site(item.target, known_sites)
        except ValueError:
            reject(item, "INVALID_TARGET")
            continue
        # A URL must name an actual registered domain, not merely a short site alias.
        resolved_site = aliases.get(target_site, target_site if not aliases else "")
        if not resolved_site or (canonical is not None and target_site != resolved_site):
            reject(item, "TARGET_SITE_NOT_IN_PORTFOLIO")
            continue
        if any(aliases.get(index.site(eid), index.site(eid)) != resolved_site for eid in known):
            reject(item, "EVIDENCE_FROM_ANOTHER_SITE")
            continue
        if canonical is not None and not any(index.mentions(eid, canonical) for eid in known):
            reject(item, "TARGET_NOT_IN_CITED_EVIDENCE")
            continue
        cited = set(known)
        supporting = [f for f in findings if cited & set(f.get("evidence_ids", []))]
        if not supporting:
            reject(item, "NO_SUPPORTING_FINDING")
            continue
        ceiling = max(float(f.get("confidence", 0.0)) for f in supporting)
        problems: list[str] = []
        confidence = item.confidence
        if confidence > ceiling:
            problems.append(f"CONFIDENCE_CLAMPED:{confidence:.2f}->{ceiling:.2f}")
            confidence = ceiling
        all_grounded = all(f.get("verification") == "GROUNDED" for f in supporting)
        if not all_grounded:
            problems.append("PARTIAL_SUPPORT_NOT_PRODUCTION_ELIGIBLE")
        if canonical is None:
            problems.append("SITE_LEVEL_TARGET_NOT_EXECUTABLE")
        accepted.append(
            item.model_copy(
                update={
                    "confidence": round(confidence, 4),
                    "finding_ids": sorted(str(f["finding_id"]) for f in supporting),
                    "production_eligible": all_grounded and canonical is not None,
                    "grounding": problems,
                }
            )
        )
    return GroundingResult(accepted, rejected)
