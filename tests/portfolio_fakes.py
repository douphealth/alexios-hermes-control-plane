"""Activity doubles for PortfolioOptimizationWorkflow replay and behaviour tests."""

from typing import Any

from temporal_fakes import intervention
from temporalio import activity

SCENARIO: dict[str, Any] = {}
CALLS: list[str] = []

EVIDENCE = [
    {
        "evidence_id": "gsc:gearuptofit:page_summary:2026-11-01:2026-11-28:abc123",
        "source": "google_search_console",
        "summary": "clicks fell 18% while impressions held",
        "site_id": "gearuptofit",
        "kind": "page_summary",
        "observed_at": "2026-12-01T00:00:00+00:00",
        "payload_hash": "abc123",
        "payload": {"clicks": 410},
    }
]


def reset(**scenario: Any) -> None:
    SCENARIO.clear()
    SCENARIO.update({"evidence": EVIDENCE, "reuse": None, "verifier": True, "seen": {}})
    SCENARIO.update(scenario)
    CALLS.clear()


def _seen(name: str, value: Any) -> None:
    SCENARIO["seen"][name] = value


def _record(name: str) -> None:
    CALLS.append(name)


@activity.defn(name="ledger_create_run")
async def create_run(run_id: str, objective: str, mode: str) -> None:
    _record("ledger_create_run")


@activity.defn(name="load_context_config")
async def load_config(sites: list[str]) -> dict[str, Any]:
    _record("load_context_config")
    return {
        "sites": [{"key": "gearuptofit", "url": "https://gearuptofit.com"}],
        "operating_rules": ["No production writes without authorization."],
    }


@activity.defn(name="ledger_recent_runs")
async def recent_runs(limit: int) -> list[dict[str, Any]]:
    _record("ledger_recent_runs")
    return []


@activity.defn(name="ledger_recent_feedback")
async def recent_feedback(limit: int) -> list[dict[str, Any]]:
    _record("ledger_recent_feedback")
    return []


@activity.defn(name="recent_outcome_memory")
async def outcome_memory(limit: int) -> list[dict[str, Any]]:
    _record("recent_outcome_memory")
    return []


@activity.defn(name="collect_gsc_evidence")
async def gsc(sites: list[dict[str, str]]) -> dict[str, Any]:
    _record("collect_gsc_evidence")
    return {"evidence": list(SCENARIO["evidence"]), "note": "GSC fixture.", "errors": []}


@activity.defn(name="collect_technical_evidence")
async def technical(sites: list[dict[str, str]]) -> dict[str, Any]:
    _record("collect_technical_evidence")
    return {"evidence": [], "note": "Technical fixture.", "errors": []}


@activity.defn(name="collect_index_engine_evidence")
async def index_engine(sites: list[dict[str, str]]) -> dict[str, Any]:
    _record("collect_index_engine_evidence")
    return {"evidence": [], "note": "Index Engine fixture.", "errors": []}


@activity.defn(name="collect_ace_export_evidence")
async def ace_exports(sites: list[dict[str, str]]) -> dict[str, Any]:
    _record("collect_ace_export_evidence")
    return {"evidence": [], "note": "GA4/Bing exports fixture.", "errors": []}


@activity.defn(name="collect_engine_evidence")
async def engine_evidence(sites: list[dict[str, str]]) -> dict[str, Any]:
    _record("collect_engine_evidence")
    return {"evidence": [], "note": "AEO Engine evidence fixture.", "errors": []}


@activity.defn(name="run_specialist")
async def specialist(role: str, objective: str, context: dict[str, Any]) -> dict[str, Any]:
    _record(f"run_specialist:{role}")
    _seen(f"specialist:{role}", context)
    evidence_ids = [item["evidence_id"] for item in context["evidence"]][:1]
    return {
        "status": "SUCCESS",
        "summary": f"{role} summary",
        "findings": [
            {
                "finding_id": f"{role}:f1",
                "category": "ctr",
                "title": "CTR drop",
                "summary": "Clicks fell while impressions held.",
                "impact": 6,
                "confidence": 0.6,
                "evidence_ids": evidence_ids,
                "recommended_action": "rewrite title",
            }
        ]
        if evidence_ids
        else [],
        "evidence_ids": evidence_ids,
        "assumptions": [],
        "error": None,
        "agent": role,
        "model": "fixture-model",
        "prompt_version": "fixture",
    }


@activity.defn(name="registry_configured_roles")
async def configured_roles() -> list[str]:
    _record("registry_configured_roles")
    return ["verifier"] if SCENARIO["verifier"] else []


@activity.defn(name="run_verifier")
async def verifier(
    objective: str, payloads: list[dict[str, Any]], context: dict[str, Any]
) -> dict[str, Any]:
    _record("run_verifier")
    _seen("verifier", payloads)
    verdicts = [
        {"finding_id": finding["finding_id"], "verdict": "GROUNDED", "reason": "fixture"}
        for payload in payloads
        for finding in payload.get("findings", [])
    ]
    return {"verifier_output": {"verdicts": verdicts}}


@activity.defn(name="run_judge")
async def judge(
    objective: str, payloads: list[dict[str, Any]], context: dict[str, Any]
) -> dict[str, Any]:
    _record("run_judge")
    _seen("judge", (payloads, context))
    return {
        "judge_output": {"interventions": [intervention()]},
        "telemetry": {"agent": "judge", "model": "fixture-model", "prompt_version": "fixture"},
        "grounding": {"accepted": 1, "rejected": 0},
    }


@activity.defn(name="ledger_record_agent_result")
async def record_agent(run_id: str, result: dict[str, Any]) -> None:
    _record("ledger_record_agent_result")


@activity.defn(name="ledger_complete_run")
async def complete_run(run_id: str, status: str, result: dict[str, Any]) -> None:
    _record(f"ledger_complete_run:{status}")
    SCENARIO["completed"] = result


@activity.defn(name="ledger_prepare_analysis")
async def prepare_analysis(
    run_id: str, objective: str, mode: str, context: dict[str, Any]
) -> dict[str, Any]:
    _record("ledger_prepare_analysis")
    reuse = SCENARIO["reuse"]
    return {
        "fingerprint": "f" * 64,
        "reused_from_run_id": reuse["run_id"] if reuse else None,
        "result": reuse["result"] if reuse else None,
        "budget": SCENARIO.get("budget"),
    }


@activity.defn(name="ledger_plan_site_analysis")
async def plan_site_analysis(
    run_id: str, objective: str, mode: str, context: dict[str, Any]
) -> dict[str, Any]:
    _record("ledger_plan_site_analysis")
    plan = SCENARIO.get("plan") or {"mode": "FULL", "reasons": {}}
    if plan == "fail":
        raise RuntimeError("plan unavailable")
    return dict(plan)


@activity.defn(name="notify_telegram")
async def notify(chat_id: int, message: str) -> None:
    _record("notify_telegram")


ACTIVITIES = [
    create_run,
    load_config,
    recent_runs,
    recent_feedback,
    outcome_memory,
    gsc,
    technical,
    index_engine,
    ace_exports,
    engine_evidence,
    specialist,
    configured_roles,
    verifier,
    judge,
    record_agent,
    complete_run,
    prepare_analysis,
    plan_site_analysis,
    notify,
]
