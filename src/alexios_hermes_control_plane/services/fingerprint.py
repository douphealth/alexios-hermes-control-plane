"""Deterministic fingerprints of what an analysis run actually sees.

Two runs with the same fingerprint gave the models identical inputs: the same objective, mode,
sites, operating rules, feedback and outcome memory, evidence content (by deterministic evidence id
and payload hash; collection timestamps are ignored), prompt version and model routing. Recent-run
history is excluded on purpose: the earlier identical run is what a match points to.
"""

import hashlib
import json
from typing import Any

FINGERPRINT_VERSION = "analysis-fingerprint-v1"
_VOLATILE_KEYS = frozenset({"observed_at", "collected_at", "fetched_at"})


def _stable(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _stable(v) for k, v in sorted(value.items()) if k not in _VOLATILE_KEYS}
    if isinstance(value, list):
        return [_stable(item) for item in value]
    return value


def _evidence_identity(item: dict[str, Any]) -> list[str]:
    evidence_id = str(item.get("evidence_id", ""))
    digest = item.get("payload_hash")
    if not digest:
        canonical = json.dumps(_stable(item), sort_keys=True, separators=(",", ":"), default=str)
        digest = hashlib.sha256(canonical.encode()).hexdigest()
    return [evidence_id, str(digest)]


def analysis_fingerprint(
    *,
    objective: str,
    mode: str,
    context: dict[str, Any],
    prompt_version: str,
    routing: dict[str, str],
) -> str:
    evidence = [
        _evidence_identity(item) for item in context.get("evidence", []) if isinstance(item, dict)
    ]
    material = {
        "version": FINGERPRINT_VERSION,
        "objective": objective.strip(),
        "mode": mode,
        "prompt_version": prompt_version,
        "routing": dict(sorted(routing.items())),
        "sites": _stable(context.get("sites", [])),
        "operating_rules": _stable(context.get("operating_rules", [])),
        "feedback_memory": _stable(context.get("feedback_memory", [])),
        "outcome_memory": _stable(context.get("outcome_memory", [])),
        "evidence_note": context.get("evidence_note", ""),
        "evidence": sorted(evidence),
    }
    canonical = json.dumps(material, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()
