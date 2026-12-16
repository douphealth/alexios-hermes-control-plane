import asyncio
import json
from datetime import timedelta
from typing import Any, cast

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from alexios_hermes_control_plane.activities.ace_exports import collect_ace_export_evidence
    from alexios_hermes_control_plane.activities.agents import (
        run_judge,
        run_specialist,
        run_verifier,
    )
    from alexios_hermes_control_plane.activities.context import (
        load_context_config,
        registry_configured_roles,
    )
    from alexios_hermes_control_plane.activities.engine_evidence import collect_engine_evidence
    from alexios_hermes_control_plane.activities.evidence import collect_gsc_evidence
    from alexios_hermes_control_plane.activities.index_engine import (
        collect_index_engine_evidence,
    )
    from alexios_hermes_control_plane.activities.ledger import (
        ledger_complete_run,
        ledger_create_run,
        ledger_plan_site_analysis,
        ledger_prepare_analysis,
        ledger_recent_feedback,
        ledger_recent_runs,
        ledger_record_agent_result,
    )
    from alexios_hermes_control_plane.activities.notifications import notify_telegram
    from alexios_hermes_control_plane.activities.outcomes import recent_outcome_memory
    from alexios_hermes_control_plane.activities.technical_evidence import (
        collect_technical_evidence,
    )
    from alexios_hermes_control_plane.prompts import PROMPT_VERSION, SPECIALIST_ROLES
    from alexios_hermes_control_plane.prompts.portfolio_context import (
        format_feedback_memory,
        format_operating_rules,
        format_recent_runs,
        format_sites,
    )
    from alexios_hermes_control_plane.schemas.common import (
        AgentResult,
        Intervention,
        JudgeOutput,
        PortfolioRunRequest,
        PortfolioRunResult,
        PortfolioWorkflowInput,
        SiteAnalysis,
    )
    from alexios_hermes_control_plane.services.site_analysis import PARTIAL, REUSE, scoped_context


# Replay marker: runs started before this patch keep calling every model unconditionally.
_ANALYSIS_EFFICIENCY = "analysis-efficiency-v1"
# Replay marker: runs started before this patch collect GSC and technical evidence only.
_INDEX_ENGINE_EVIDENCE = "index-engine-evidence-v1"
# Replay marker: runs started before this patch collect no GA4/Bing export evidence.
_ACE_EXPORTS_EVIDENCE = "ace-exports-evidence-v1"
# Replay marker: runs started before this patch collect no AEO Engine evidence.
_ENGINE_EVIDENCE = "engine-evidence-v1"
# Replay marker: runs started before this patch re-analyse every site whenever any site changed.
_PER_SITE_ANALYSIS = "per-site-analysis-v1"


def _failed_specialist_payload(role: str, exc: BaseException) -> dict[str, Any]:
    return {
        "status": "FAILED",
        "summary": f"{role} provider invocation failed; findings excluded from decisions.",
        "findings": [],
        "evidence_ids": [],
        "assumptions": [],
        "error": f"{type(exc).__name__}: {str(exc)[:1200]}",
        "agent": role,
        "model": "provider-error",
        "prompt_version": PROMPT_VERSION,
        "provider_request_id": None,
        "latency_ms": None,
        "input_tokens": None,
        "output_tokens": None,
        "total_tokens": None,
    }


@workflow.defn
class PortfolioOptimizationWorkflow:
    @workflow.run
    async def run(self, input_payload: dict[str, Any]) -> dict[str, Any]:
        workflow_input = PortfolioWorkflowInput.model_validate(input_payload)
        request = workflow_input.request
        run_id = workflow.info().workflow_id
        agent_timeout = timedelta(minutes=5)
        retry = RetryPolicy(maximum_attempts=2)
        efficient = workflow.patched(_ANALYSIS_EFFICIENCY)

        await workflow.execute_activity(
            ledger_create_run,
            args=[run_id, request.objective, request.mode.value],
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=retry,
        )

        try:
            context = await self._build_context(request)
            plan: dict[str, Any] | None = None
            if efficient:
                shortcut, prepared = await self._analysis_shortcut(run_id, request, context)
                if shortcut is not None:
                    return await self._finish(workflow_input, shortcut, retry)
                if prepared and workflow.patched(_PER_SITE_ANALYSIS):
                    plan = await self._plan_sites(run_id, request, context)
                    if plan is not None and plan.get("mode") == REUSE:
                        reused = _reused(run_id, request, plan)
                        if reused is not None:
                            return await self._finish(workflow_input, reused, retry)
            partial = plan if plan is not None and plan.get("mode") == PARTIAL else None
            # Per-site: specialists and the verifier see only the changed sites' evidence; the
            # judge and the grounding gate below see every site's evidence and carried findings.
            model_context = (
                scoped_context(context, partial["fresh_sites"]) if partial is not None else context
            )
            history = await self._load_history()

            specialist_payloads = await self._run_specialists(
                request.objective, model_context, history, retry, agent_timeout
            )
            specialist_payloads = await self._run_verifier_gate(
                request.objective, specialist_payloads, model_context, retry, agent_timeout
            )
            if partial is not None:
                specialist_payloads = specialist_payloads + [
                    cast(dict[str, Any], item) for item in partial.get("carried_results", [])
                ]
            specialist_results = [AgentResult.model_validate(item) for item in specialist_payloads]

            for result in specialist_results:
                await workflow.execute_activity(
                    ledger_record_agent_result,
                    args=[run_id, result.model_dump(mode="json")],
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=retry,
                )

            judge_payload = await workflow.execute_activity(
                run_judge,
                args=[request.objective, specialist_payloads, context],
                start_to_close_timeout=agent_timeout,
                retry_policy=retry,
            )
            judge_output = JudgeOutput.model_validate(judge_payload["judge_output"])
            judge_telemetry = cast(dict[str, Any], judge_payload["telemetry"])
            grounding_summary = judge_payload.get("grounding")
            judge_record: dict[str, Any] = {
                **judge_telemetry,
                "status": "SUCCESS",
                "summary": f"Selected {len(judge_output.interventions)} interventions",
                "findings": [],
                "evidence_ids": sorted(
                    {eid for item in judge_output.interventions for eid in item.evidence_ids}
                ),
                "assumptions": (
                    [f"grounding={json.dumps(grounding_summary, sort_keys=True)[:1900]}"]
                    if grounding_summary
                    else []
                ),
                "error": None,
            }
            await workflow.execute_activity(
                ledger_record_agent_result,
                args=[run_id, judge_record],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=retry,
            )

            status = "DONE" if judge_output.interventions else "NEEDS_VERIFICATION_OR_DATA"
            run_result = PortfolioRunResult(
                run_id=run_id,
                mode=request.mode,
                status=status,
                interventions=judge_output.interventions,
                specialist_results=specialist_results,
            )
            if partial is not None:
                run_result.notes = [str(partial.get("note", "PER_SITE_ANALYSIS"))[:2000]]
                run_result.site_analysis = SiteAnalysis(
                    fresh_sites=partial["fresh_sites"],
                    carried_sites=partial.get("carried_sites", []),
                    reasons=partial.get("reasons", {}),
                )
            return await self._finish(workflow_input, run_result, retry)
        except Exception as exc:
            failure = {"run_id": run_id, "status": "FAILED", "error": str(exc)[:2000]}
            await workflow.execute_activity(
                ledger_complete_run,
                args=[run_id, "FAILED", failure],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=retry,
            )
            if workflow_input.notification_chat_id is not None:
                await workflow.execute_activity(
                    notify_telegram,
                    args=[
                        workflow_input.notification_chat_id,
                        f"RUN FAILED {run_id}\n{str(exc)[:1200]}",
                    ],
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
            raise

    async def _finish(
        self,
        workflow_input: PortfolioWorkflowInput,
        run_result: PortfolioRunResult,
        retry: RetryPolicy,
    ) -> dict[str, Any]:
        payload = run_result.model_dump(mode="json", exclude_none=False)
        if run_result.reused_from_run_id is None:
            payload.pop("reused_from_run_id", None)
        if not run_result.notes:
            payload.pop("notes", None)
        await workflow.execute_activity(
            ledger_complete_run,
            args=[run_result.run_id, run_result.status, payload],
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=retry,
        )
        if workflow_input.notification_chat_id is not None:
            await workflow.execute_activity(
                notify_telegram,
                args=[workflow_input.notification_chat_id, _telegram_summary(run_result)],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
        return payload

    async def _analysis_shortcut(
        self, run_id: str, request: PortfolioRunRequest, context: dict[str, Any]
    ) -> tuple[PortfolioRunResult | None, bool]:
        """Skip model calls that cannot change the answer; every skip is recorded on the run.

        - No evidence at all: specialists would have nothing citable, and the grounding gate would
          reject every intervention, so no model is called.
        - Inputs identical to a recent fully successful run: that analysis is reused and the run
          records reused_from_run_id. A failed lookup falls through to a fresh analysis.

        Returns (shortcut result or None, whether the run's inputs were prepared and stored).
        """
        if not context.get("evidence"):
            return PortfolioRunResult(
                run_id=run_id,
                mode=request.mode,
                status="NEEDS_VERIFICATION_OR_DATA",
                interventions=[],
                specialist_results=[],
                notes=[
                    "NO_EVIDENCE: specialists, verifier and judge were not called. "
                    + str(context.get("evidence_note", ""))[:1500]
                ],
            ), False
        try:
            prepared = cast(
                dict[str, Any],
                await workflow.execute_activity(
                    ledger_prepare_analysis,
                    args=[run_id, request.objective, request.mode.value, context],
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=2),
                ),
            )
        except ActivityError:
            return None, False
        prior = prepared.get("result")
        source = prepared.get("reused_from_run_id")
        if not isinstance(prior, dict) or not source:
            budget = prepared.get("budget")
            if isinstance(budget, dict) and budget.get("exhausted"):
                return PortfolioRunResult(
                    run_id=run_id,
                    mode=request.mode,
                    status="NEEDS_VERIFICATION_OR_DATA",
                    interventions=[],
                    specialist_results=[],
                    notes=[
                        str(budget.get("note"))
                        if budget.get("note")
                        else f"BUDGET_EXHAUSTED: model spend today {budget.get('spent_usd')} USD "
                        f">= limit {budget.get('limit_usd')} USD; no model calls."
                    ],
                ), True
            return None, True
        return _reused_run(
            run_id,
            request,
            prior,
            str(source),
            str(prepared.get("reuse_note"))
            if prepared.get("reuse_note")
            else f"REUSED_ANALYSIS: model inputs identical to run {source} "
            f"(fingerprint {str(prepared.get('fingerprint', ''))[:16]}); no model calls.",
        ), True

    async def _plan_sites(
        self, run_id: str, request: PortfolioRunRequest, context: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Per-site plan (services/site_analysis.py); a failed plan means a full analysis."""
        try:
            return cast(
                dict[str, Any],
                await workflow.execute_activity(
                    ledger_plan_site_analysis,
                    args=[run_id, request.objective, request.mode.value, context],
                    start_to_close_timeout=timedelta(seconds=60),
                    retry_policy=RetryPolicy(maximum_attempts=2),
                ),
            )
        except ActivityError:
            return None

    async def _build_context(self, request: PortfolioRunRequest) -> dict[str, Any]:
        config = await workflow.execute_activity(
            load_context_config,
            args=[request.sites],
            start_to_close_timeout=timedelta(seconds=15),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        recent_runs = cast(
            list[dict[str, Any]],
            await workflow.execute_activity(
                ledger_recent_runs,
                args=[10],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=3),
            ),
        )
        feedback_memory = cast(
            list[dict[str, Any]],
            await workflow.execute_activity(
                ledger_recent_feedback,
                args=[50],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=3),
            ),
        )
        outcome_memory = cast(
            list[dict[str, Any]],
            await workflow.execute_activity(
                recent_outcome_memory,
                args=[30],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=3),
            ),
        )
        config_sites = cast(list[dict[str, str]], config["sites"])
        config_rules = cast(list[str], config["operating_rules"])
        gsc_result, technical_result = await asyncio.gather(
            workflow.execute_activity(
                collect_gsc_evidence,
                args=[config_sites],
                start_to_close_timeout=timedelta(minutes=3),
                retry_policy=RetryPolicy(maximum_attempts=2),
            ),
            workflow.execute_activity(
                collect_technical_evidence,
                args=[config_sites],
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=RetryPolicy(maximum_attempts=2),
            ),
        )
        sources = [cast(dict[str, Any], gsc_result), cast(dict[str, Any], technical_result)]
        if workflow.patched(_INDEX_ENGINE_EVIDENCE):
            index_result = await workflow.execute_activity(
                collect_index_engine_evidence,
                args=[config_sites],
                start_to_close_timeout=timedelta(minutes=1),
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
            sources.append(cast(dict[str, Any], index_result))
        if workflow.patched(_ACE_EXPORTS_EVIDENCE):
            ace_result = await workflow.execute_activity(
                collect_ace_export_evidence,
                args=[config_sites],
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
            sources.append(cast(dict[str, Any], ace_result))
        if workflow.patched(_ENGINE_EVIDENCE):
            engine_result = await workflow.execute_activity(
                collect_engine_evidence,
                args=[config_sites],
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
            sources.append(cast(dict[str, Any], engine_result))
        evidence: list[dict[str, Any]] = []
        notes: list[str] = []
        errors: list[str] = []
        for source in sources:
            evidence.extend(cast(list[dict[str, Any]], source.get("evidence", [])))
            notes.append(str(source.get("note", "Evidence collection returned no note.")))
            errors.extend(cast(list[str], source.get("errors", [])))
        unavailable = cast(list[str], config.get("unavailable", []))
        if unavailable:
            notes.append("Unavailable evidence sources: " + "; ".join(unavailable))
        if errors:
            notes.append("Connector errors: " + " | ".join(errors[:10]))
        return {
            "sites": config_sites,
            "sites_display": format_sites(config_sites),
            "mode": request.mode.value,
            "evidence": evidence,
            "evidence_note": " ".join(notes),
            "operating_rules": config_rules,
            "operating_rules_display": format_operating_rules(tuple(config_rules)),
            "recent_runs": recent_runs,
            "recent_runs_display": format_recent_runs(recent_runs),
            "feedback_memory": feedback_memory,
            "feedback_memory_display": format_feedback_memory(feedback_memory),
            "outcome_memory": outcome_memory,
        }

    async def _load_history(self) -> dict[str, Any]:
        return {}

    async def _run_specialists(
        self,
        objective: str,
        context: dict[str, Any],
        history: dict[str, Any],
        retry: RetryPolicy,
        agent_timeout: timedelta,
    ) -> list[dict[str, Any]]:
        tasks = [
            workflow.execute_activity(
                run_specialist,
                args=[role, objective, context],
                start_to_close_timeout=agent_timeout,
                retry_policy=retry,
            )
            for role in SPECIALIST_ROLES
        ]
        raw_results = await asyncio.gather(*tasks, return_exceptions=True)
        results: list[dict[str, Any]] = []
        for role, result in zip(SPECIALIST_ROLES, raw_results, strict=True):
            if isinstance(result, BaseException):
                results.append(_failed_specialist_payload(role, result))
            else:
                results.append(cast(dict[str, Any], result))
        return results

    async def _run_verifier_gate(
        self,
        objective: str,
        specialist_payloads: list[dict[str, Any]],
        context: dict[str, Any],
        retry: RetryPolicy,
        agent_timeout: timedelta,
    ) -> list[dict[str, Any]]:
        """Stamp verifier verdicts; unavailable verification leaves findings UNVERIFIED.

        The workflow remains available when the verifier is absent, while run_judge enforces
        fail-closed decision eligibility by removing UNVERIFIED/UNGROUNDED findings in code.
        """
        roles = cast(
            list[str],
            await workflow.execute_activity(
                registry_configured_roles,
                args=[],
                start_to_close_timeout=timedelta(seconds=15),
                retry_policy=RetryPolicy(maximum_attempts=2),
            ),
        )
        if "verifier" not in roles:
            return specialist_payloads
        try:
            verifier_payload = await workflow.execute_activity(
                run_verifier,
                args=[objective, specialist_payloads, context],
                start_to_close_timeout=agent_timeout,
                retry_policy=retry,
            )
        except Exception:
            return specialist_payloads

        verifier_output = cast(dict[str, Any], verifier_payload["verifier_output"])
        raw_verdicts = cast(list[Any], verifier_output.get("verdicts", []))
        by_finding: dict[str, str] = {}
        for verdict in raw_verdicts:
            if isinstance(verdict, dict):
                by_finding[str(verdict.get("finding_id"))] = str(verdict.get("verdict"))
        merged: list[dict[str, Any]] = []
        for payload in specialist_payloads:
            findings = payload.get("findings", [])
            if isinstance(findings, list):
                for finding in findings:
                    if isinstance(finding, dict):
                        fid = str(finding.get("finding_id"))
                        if fid in by_finding:
                            finding["verification"] = by_finding[fid]
            merged.append(payload)
        return merged


def _reused_run(
    run_id: str, request: PortfolioRunRequest, prior: dict[str, Any], source: str, note: str
) -> PortfolioRunResult:
    return PortfolioRunResult(
        run_id=run_id,
        mode=request.mode,
        status=str(prior.get("status", "NEEDS_VERIFICATION_OR_DATA")),
        interventions=[Intervention.model_validate(i) for i in prior.get("interventions", [])],
        specialist_results=[
            AgentResult.model_validate(i) for i in prior.get("specialist_results", [])
        ],
        reused_from_run_id=source,
        notes=[note],
    )


def _reused(
    run_id: str, request: PortfolioRunRequest, plan: dict[str, Any]
) -> PortfolioRunResult | None:
    """No site changed: the newest clean original analysis is reused whole."""
    prior, source = plan.get("result"), plan.get("reused_from_run_id")
    if not isinstance(prior, dict) or not source:
        return None
    note = str(plan.get("note") or f"REUSED_ANALYSIS: reusing run {source}; no model calls.")
    return _reused_run(run_id, request, prior, str(source), note)


def _telegram_summary(result: "PortfolioRunResult") -> str:
    lines = [
        f"RUN COMPLETE {result.run_id}",
        f"Mode: {result.mode.value}",
        f"Status: {result.status}",
    ]
    lines.extend(result.notes[:3])
    if not result.interventions:
        lines.append("No intervention cleared the deterministic evidence/verification gate.")
    for item in result.interventions:
        score = f" | score {item.decision_score:.1f}" if item.decision_score is not None else ""
        lines.append(f"{item.rank}. {item.title} — confidence {item.confidence:.0%}{score}")
        lines.append(f"   Target: {item.target}")
        lines.append(f"   Signal: {item.expected_signal}")
    lines.append(
        "Reply with a verdict to train future runs: "
        "ADOPTED / REJECTED / EXECUTED_VERIFIED / EXECUTED_NO_SIGNAL / PARTIAL"
    )
    lines.append("No production writes were performed.")
    return "\n".join(lines)
