from datetime import timedelta
from typing import Any, cast

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from alexios_hermes_control_plane.activities.implementation import run_implementer
    from alexios_hermes_control_plane.activities.mutation_guard import (
        mutation_candidate_eligible,
        mutation_target_eligible,
    )
    from alexios_hermes_control_plane.activities.notifications import notify_telegram
    from alexios_hermes_control_plane.activities.outcomes import (
        baseline_measurable,
        capture_gsc_baselines,
        record_autonomous_mutation,
    )
    from alexios_hermes_control_plane.activities.wordpress import (
        wordpress_apply_mutation,
        wordpress_apply_reserved,
        wordpress_read_target,
        wordpress_read_target_v2,
        wordpress_reconcile_intent,
        wordpress_rollback_mutation,
        wordpress_rollback_reserved,
        wordpress_validate_mutation,
        wordpress_validate_reserved,
    )
    from alexios_hermes_control_plane.activities.wordpress_registry import wordpress_resolve_site
    from alexios_hermes_control_plane.activities.write_safety import (
        list_unresolved_writes,
        mark_write_outcome,
        release_write,
        reserve_write,
    )
    from alexios_hermes_control_plane.schemas.common import (
        PortfolioRunRequest,
        PortfolioRunResult,
        PortfolioWorkflowInput,
        RunMode,
    )
    from alexios_hermes_control_plane.schemas.execution import ImplementationPlan, MutationReceipt
    from alexios_hermes_control_plane.workflows.portfolio import PortfolioOptimizationWorkflow

_URL_COOLDOWN_DAYS = 7
_WRITES_V2 = "write-reservations-v2"
_READ_RETRY = RetryPolicy(maximum_attempts=3)
_SETTLED = frozenset(
    {"APPLIED", "NOT_APPLIED", "NO_INTENT", "VALIDATED", "ROLLED_BACK", "RELEASED"}
)
_ONCE = RetryPolicy(maximum_attempts=1)


def _error_text(exc: BaseException) -> str:
    cause = exc.cause if isinstance(exc, ActivityError) and exc.cause else exc
    return f"{type(cause).__name__}: {str(cause)[:600]}"


@workflow.defn
class AutonomousGrowthWorkflow:
    @workflow.run
    async def run(self, input_payload: dict[str, Any]) -> dict[str, Any]:
        objective = str(input_payload["objective"])
        requested_mode = RunMode(str(input_payload.get("mode", "DRAFT")))
        notification_chat_id = cast(int | None, input_payload.get("notification_chat_id"))
        max_interventions = int(input_payload.get("max_interventions", 3))
        max_mutations_per_site = int(input_payload.get("max_mutations_per_site", 1))
        workflow_id = workflow.info().workflow_id
        writes_v2 = workflow.patched(_WRITES_V2)

        current_analysis = workflow.patched("production-current-evidence-v1")
        analysis_mode = (
            RunMode.PRODUCTION_APPROVED
            if current_analysis and requested_mode == RunMode.PRODUCTION_APPROVED
            else RunMode.READ_ONLY
        )
        analysis_request = PortfolioRunRequest(objective=objective, mode=analysis_mode)
        analysis_input = PortfolioWorkflowInput(request=analysis_request, notification_chat_id=None)
        analysis_payload = await workflow.execute_child_workflow(
            PortfolioOptimizationWorkflow.run,
            analysis_input.model_dump(mode="json"),
            id=f"{workflow_id}-analysis",
            task_queue=workflow.info().task_queue,
        )
        analysis = PortfolioRunResult.model_validate(analysis_payload)

        plans: list[dict[str, Any]] = []
        receipts: list[dict[str, Any]] = []
        execution_skips: list[dict[str, Any]] = []

        if requested_mode == RunMode.READ_ONLY:
            result = {
                "workflow_id": workflow_id,
                "mode": requested_mode.value,
                "analysis": analysis.model_dump(mode="json"),
                "implementation_plans": plans,
                "mutation_receipts": receipts,
                "execution_skips": execution_skips,
                "production_writes_attempted": False,
            }
            if notification_chat_id is not None:
                message = (
                    f"AUTONOMOUS GROWTH CYCLE {workflow_id}\n"
                    f"Analysis: {analysis.status}\n"
                    "Plans: 0\n"
                    "Validated mutations: 0\n"
                    "Rolled back: 0\n"
                    "Guarded skips: 0\n"
                    "Mode: READ_ONLY"
                )
                await workflow.execute_activity(
                    notify_telegram,
                    args=[notification_chat_id, message],
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
            return result

        site_mutations: dict[str, int] = {}
        retry = RetryPolicy(maximum_attempts=2)
        unresolved: list[dict[str, Any]] = []
        reconciled: list[dict[str, Any]] = []

        if writes_v2 and requested_mode != RunMode.DRAFT:
            reconciled = await self._reconcile_stale_writes()
            unresolved.extend(r for r in reconciled if r.get("state") not in _SETTLED)

        if analysis.status == "DONE":
            for intervention in analysis.interventions[:max_interventions]:
                if (
                    current_analysis
                    and requested_mode == RunMode.PRODUCTION_APPROVED
                    and analysis.reused_from_run_id is not None
                ):
                    execution_skips.append(
                        {
                            "target": intervention.target,
                            "reason": "HISTORICAL_ANALYSIS_NOT_EXECUTABLE",
                        }
                    )
                    continue
                if (
                    writes_v2
                    and requested_mode == RunMode.PRODUCTION_APPROVED
                    and not intervention.production_eligible
                ):
                    # Only interventions whose every supporting finding is GROUNDED may write.
                    execution_skips.append(
                        {
                            "target": intervention.target,
                            "reason": "NOT_PRODUCTION_ELIGIBLE",
                            "grounding": intervention.grounding,
                        }
                    )
                    continue
                try:
                    resolved = cast(
                        dict[str, Any],
                        await workflow.execute_activity(
                            wordpress_resolve_site,
                            args=[intervention.target],
                            start_to_close_timeout=timedelta(seconds=30),
                            retry_policy=retry,
                        ),
                    )
                    site_id = str(resolved["site_id"])
                    # WORDPRESS_PAUSED_SITES: another engine owns this site's posts for now.
                    # patched(): running workflows replay as is.
                    if workflow.patched("skip-paused-site") and resolved.get("paused"):
                        execution_skips.append(
                            {
                                "target": intervention.target,
                                "reason": "SITE_EDITS_PAUSED",
                                "site_id": site_id,
                            }
                        )
                        continue
                    if site_mutations.get(site_id, 0) >= max_mutations_per_site:
                        execution_skips.append(
                            {
                                "target": intervention.target,
                                "reason": "SITE_MUTATION_BUDGET_EXHAUSTED",
                                "site_id": site_id,
                            }
                        )
                        continue

                    target_guard = cast(
                        dict[str, Any],
                        await workflow.execute_activity(
                            mutation_target_eligible,
                            args=[site_id, intervention.target, _URL_COOLDOWN_DAYS],
                            start_to_close_timeout=timedelta(seconds=30),
                            retry_policy=retry,
                        ),
                    )
                    if not bool(target_guard.get("eligible")):
                        execution_skips.append(
                            {
                                "target": intervention.target,
                                "site_id": site_id,
                                **target_guard,
                            }
                        )
                        continue

                    if writes_v2:
                        snapshot = cast(
                            dict[str, Any],
                            await workflow.execute_activity(
                                wordpress_read_target_v2,
                                args=[site_id, intervention.target, requested_mode.value],
                                start_to_close_timeout=timedelta(minutes=1),
                                retry_policy=retry,
                            ),
                        )
                    else:
                        snapshot = cast(
                            dict[str, Any],
                            await workflow.execute_activity(
                                wordpress_read_target,
                                args=[site_id, intervention.target],
                                start_to_close_timeout=timedelta(minutes=1),
                                retry_policy=retry,
                            ),
                        )
                    implementer_payload = cast(
                        dict[str, Any],
                        await workflow.execute_activity(
                            run_implementer,
                            args=[intervention.model_dump(mode="json"), snapshot],
                            start_to_close_timeout=timedelta(minutes=5),
                            retry_policy=retry,
                        ),
                    )
                    plan = ImplementationPlan.model_validate(implementer_payload["plan"])
                    plans.append(
                        {
                            "intervention_rank": intervention.rank,
                            "intervention_title": intervention.title,
                            "target": intervention.target,
                            "plan": plan.model_dump(mode="json"),
                            "telemetry": implementer_payload.get("telemetry", {}),
                        }
                    )
                    if requested_mode == RunMode.DRAFT:
                        continue

                    for mutation in plan.mutations:
                        if site_mutations.get(site_id, 0) >= max_mutations_per_site:
                            break
                        mutation_payload = mutation.model_dump(mode="json")
                        candidate_guard = cast(
                            dict[str, Any],
                            await workflow.execute_activity(
                                mutation_candidate_eligible,
                                args=[mutation_payload, _URL_COOLDOWN_DAYS],
                                start_to_close_timeout=timedelta(seconds=30),
                                retry_policy=retry,
                            ),
                        )
                        if not bool(candidate_guard.get("eligible")):
                            execution_skips.append(
                                {
                                    "target": mutation.target_url,
                                    "site_id": site_id,
                                    "mutation_id": mutation.mutation_id,
                                    **candidate_guard,
                                }
                            )
                            continue

                        baseline: dict[str, Any] = {}
                        if writes_v2 and requested_mode == RunMode.STAGING:
                            # Staging writes are never measured as outcomes.
                            outcome = await self._execute_reserved(
                                workflow_id, requested_mode, mutation_payload, snapshot
                            )
                            self._collect(outcome, receipts, execution_skips, unresolved)
                            continue
                        try:
                            baseline = cast(
                                dict[str, Any],
                                await workflow.execute_activity(
                                    capture_gsc_baselines,
                                    args=[site_id, mutation.target_url],
                                    start_to_close_timeout=timedelta(minutes=2),
                                    retry_policy=retry,
                                ),
                            )
                        except Exception:
                            baseline = {}

                        # A change without a Search Console baseline for its page cannot be
                        # measured, so it is not made. patched(): running workflows replay as is.
                        if workflow.patched(
                            "skip-unmeasurable-baseline"
                        ) and not baseline_measurable(baseline):
                            execution_skips.append(
                                {
                                    "target": mutation.target_url,
                                    "site_id": site_id,
                                    "mutation_id": mutation.mutation_id,
                                    "eligible": False,
                                    "reason": "NO_MEASURABLE_GSC_BASELINE",
                                }
                            )
                            continue

                        if writes_v2:
                            outcome = await self._execute_reserved(
                                workflow_id, requested_mode, mutation_payload, snapshot
                            )
                            self._collect(outcome, receipts, execution_skips, unresolved)
                            receipt = outcome.get("receipt")
                            if receipt is not None:
                                await workflow.execute_activity(
                                    record_autonomous_mutation,
                                    args=[workflow_id, mutation_payload, receipt, baseline],
                                    start_to_close_timeout=timedelta(seconds=30),
                                    retry_policy=RetryPolicy(maximum_attempts=3),
                                )
                            if outcome["kind"] == "validated":
                                site_mutations[site_id] = site_mutations.get(site_id, 0) + 1
                            continue

                        apply_args = [mutation_payload, snapshot, requested_mode.value]
                        applied_payload = cast(
                            dict[str, Any],
                            await workflow.execute_activity(
                                wordpress_apply_mutation,
                                args=apply_args,
                                start_to_close_timeout=timedelta(minutes=1),
                                retry_policy=RetryPolicy(maximum_attempts=1),
                            ),
                        )
                        applied = MutationReceipt.model_validate(applied_payload)
                        try:
                            validated_payload = cast(
                                dict[str, Any],
                                await workflow.execute_activity(
                                    wordpress_validate_mutation,
                                    args=[mutation_payload, applied_payload],
                                    start_to_close_timeout=timedelta(minutes=1),
                                    retry_policy=retry,
                                ),
                            )
                            validated = MutationReceipt.model_validate(validated_payload)
                            if validated.status != "VALIDATED":
                                error = validated.validation_error or "validation failed"
                                raise RuntimeError(error)
                            await workflow.execute_activity(
                                record_autonomous_mutation,
                                args=[
                                    workflow_id,
                                    mutation_payload,
                                    validated.model_dump(mode="json"),
                                    baseline,
                                ],
                                start_to_close_timeout=timedelta(seconds=30),
                                retry_policy=RetryPolicy(maximum_attempts=3),
                            )
                            receipts.append(validated.model_dump(mode="json"))
                            site_mutations[site_id] = site_mutations.get(site_id, 0) + 1
                        except Exception as exc:
                            rolled_back = cast(
                                dict[str, Any],
                                await workflow.execute_activity(
                                    wordpress_rollback_mutation,
                                    args=[applied.model_dump(mode="json")],
                                    start_to_close_timeout=timedelta(minutes=1),
                                    retry_policy=RetryPolicy(maximum_attempts=3),
                                ),
                            )
                            rolled_back["validation_error"] = str(exc)[:1000]
                            await workflow.execute_activity(
                                record_autonomous_mutation,
                                args=[workflow_id, mutation_payload, rolled_back, baseline],
                                start_to_close_timeout=timedelta(seconds=30),
                                retry_policy=RetryPolicy(maximum_attempts=3),
                            )
                            receipts.append(rolled_back)
                except Exception as exc:
                    plans.append(
                        {
                            "intervention_rank": intervention.rank,
                            "intervention_title": intervention.title,
                            "target": intervention.target,
                            "status": "SKIPPED_OR_FAILED",
                            "error": f"{type(exc).__name__}: {str(exc)[:1200]}",
                        }
                    )

        result = {
            "workflow_id": workflow_id,
            "mode": requested_mode.value,
            "analysis": analysis.model_dump(mode="json"),
            "implementation_plans": plans,
            "mutation_receipts": receipts,
            "execution_skips": execution_skips,
            "production_writes_attempted": requested_mode == RunMode.PRODUCTION_APPROVED,
        }
        if writes_v2:
            result["unresolved_writes"] = unresolved
            result["reconciled_writes"] = reconciled
        if notification_chat_id is not None:
            validated_count = sum(1 for item in receipts if item.get("status") == "VALIDATED")
            rolled_back_count = sum(1 for item in receipts if item.get("rolled_back") is True)
            message = (
                f"AUTONOMOUS GROWTH CYCLE {workflow_id}\n"
                f"Analysis: {analysis.status}\n"
                f"Plans: {len(plans)}\n"
                f"Validated mutations: {validated_count}\n"
                f"Rolled back: {rolled_back_count}\n"
                f"Guarded skips: {len(execution_skips)}\n"
                f"Mode: {requested_mode.value}"
            )
            if unresolved:
                message += f"\nUNRESOLVED WRITES (operator review): {len(unresolved)}"
            await workflow.execute_activity(
                notify_telegram,
                args=[notification_chat_id, message],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
        return result

    async def _reconcile_stale_writes(self) -> list[dict[str, Any]]:
        """Resolve intents a crashed or timed-out cycle left WRITING/AMBIGUOUS, by reading only."""
        stale = cast(
            list[dict[str, Any]],
            await workflow.execute_activity(
                list_unresolved_writes,
                args=[20],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=_READ_RETRY,
            ),
        )
        results: list[dict[str, Any]] = []
        for item in stale:
            mutation_id = str(item["mutation_id"])
            try:
                results.append(
                    cast(
                        dict[str, Any],
                        await workflow.execute_activity(
                            wordpress_reconcile_intent,
                            args=[mutation_id],
                            start_to_close_timeout=timedelta(minutes=1),
                            retry_policy=_READ_RETRY,
                        ),
                    )
                )
            except ActivityError as exc:
                results.append(
                    {
                        "mutation_id": mutation_id,
                        "state": "RECONCILE_FAILED",
                        "detail": _error_text(exc),
                    }
                )
        return results

    @staticmethod
    def _collect(
        outcome: dict[str, Any],
        receipts: list[dict[str, Any]],
        skips: list[dict[str, Any]],
        unresolved: list[dict[str, Any]],
    ) -> None:
        if outcome.get("receipt") is not None:
            receipts.append(cast(dict[str, Any], outcome["receipt"]))
        if outcome["kind"] == "skipped":
            skips.append(cast(dict[str, Any], outcome["skip"]))
        elif outcome["kind"] == "unresolved":
            unresolved.append(cast(dict[str, Any], outcome["unresolved"]))

    async def _execute_reserved(
        self,
        workflow_id: str,
        mode: RunMode,
        mutation_payload: dict[str, Any],
        snapshot: dict[str, Any],
    ) -> dict[str, Any]:
        """reserve -> apply once -> (reconcile) -> validate -> (rollback) -> release."""
        mutation_id = str(mutation_payload["mutation_id"])
        reservation = cast(
            dict[str, Any],
            await workflow.execute_activity(
                reserve_write,
                args=[
                    {
                        "workflow_id": workflow_id,
                        "mode": mode.value,
                        "mutation": mutation_payload,
                        "snapshot": snapshot,
                        "cooldown_days": _URL_COOLDOWN_DAYS,
                    }
                ],
                start_to_close_timeout=timedelta(seconds=60),
                retry_policy=_READ_RETRY,  # idempotent: a retry resumes the same reservation
            ),
        )
        if not reservation.get("reserved"):
            return {
                "kind": "skipped",
                "skip": {
                    "target": mutation_payload.get("target_url"),
                    "mutation_id": mutation_id,
                    "eligible": False,
                    **{k: v for k, v in reservation.items() if k != "mutation_id"},
                },
            }
        token = int(reservation["fencing_token"])
        try:
            return await self._write_reserved(
                mode, mutation_payload, snapshot, token, int(reservation["lease_seconds"])
            )
        finally:
            try:
                await workflow.execute_activity(
                    release_write,
                    args=[mutation_id, token],
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=5),
                )
            except ActivityError:
                workflow.logger.warning("release_write failed for %s; leases expire", mutation_id)

    async def _write_reserved(
        self,
        mode: RunMode,
        mutation_payload: dict[str, Any],
        snapshot: dict[str, Any],
        token: int,
        lease_seconds: int,
    ) -> dict[str, Any]:
        mutation_id = str(mutation_payload["mutation_id"])
        target = mutation_payload.get("target_url")
        apply_timeout = timedelta(seconds=max(30, lease_seconds // 4))
        receipt: dict[str, Any] | None = None
        detail: str | None = None
        try:
            receipt = cast(
                dict[str, Any],
                await workflow.execute_activity(
                    wordpress_apply_reserved,
                    args=[mutation_payload, snapshot, mode.value, token],
                    start_to_close_timeout=apply_timeout,
                    retry_policy=_ONCE,  # never retried: an ambiguous write is reconciled
                ),
            )
            status = str(receipt["status"])
            detail = receipt.get("detail")
        except ActivityError as exc:
            status, detail = "UNKNOWN", _error_text(exc)

        if status not in ("APPLIED", "NOT_APPLIED"):
            try:
                reconciled = cast(
                    dict[str, Any],
                    await workflow.execute_activity(
                        wordpress_reconcile_intent,
                        args=[mutation_id],
                        start_to_close_timeout=timedelta(minutes=1),
                        retry_policy=_READ_RETRY,
                    ),
                )
                status = str(reconciled["state"])
                detail = reconciled.get("detail") or detail
                if status == "APPLIED":
                    receipt = cast(dict[str, Any], reconciled["receipt"])
            except ActivityError as exc:
                status, detail = "RECONCILE_FAILED", _error_text(exc)

        if status in ("NOT_APPLIED", "RELEASED", "RESERVED"):  # RESERVED: never began writing
            return {
                "kind": "skipped",
                "skip": {
                    "target": target,
                    "mutation_id": mutation_id,
                    "eligible": False,
                    "reason": "WRITE_NOT_APPLIED",
                    "detail": detail,
                },
            }
        if status != "APPLIED" or receipt is None:
            return {
                "kind": "unresolved",
                "unresolved": {
                    "target": target,
                    "mutation_id": mutation_id,
                    "state": status,
                    "detail": detail,
                },
            }

        problems: str | None
        try:
            validated = cast(
                dict[str, Any],
                await workflow.execute_activity(
                    wordpress_validate_reserved,
                    args=[mutation_payload, receipt, snapshot, mode.value],
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=_READ_RETRY,
                ),
            )
            problems = (
                None
                if validated["status"] == "VALIDATED"
                else str(validated.get("validation_error") or "validation failed")
            )
        except ActivityError as exc:
            validated, problems = receipt, f"VALIDATION_ERROR: {_error_text(exc)}"

        if problems is None:
            await workflow.execute_activity(
                mark_write_outcome,
                args=[mutation_id, "VALIDATED", None],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=_READ_RETRY,
            )
            return {"kind": "validated", "receipt": validated}

        await workflow.execute_activity(
            mark_write_outcome,
            args=[mutation_id, "VALIDATION_FAILED", problems],
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=_READ_RETRY,
        )
        try:
            rolled = cast(
                dict[str, Any],
                await workflow.execute_activity(
                    wordpress_rollback_reserved,
                    args=[mutation_payload, receipt, mode.value],
                    start_to_close_timeout=timedelta(minutes=1),
                    retry_policy=_READ_RETRY,  # conflict-safe and idempotent
                ),
            )
        except ActivityError as exc:
            await workflow.execute_activity(
                mark_write_outcome,
                args=[mutation_id, "ROLLBACK_FAILED", _error_text(exc)],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=_READ_RETRY,
            )
            rolled = {
                **receipt,
                "status": "ROLLBACK_FAILED",
                "rolled_back": False,
                "detail": _error_text(exc),
            }
        rolled["validation_error"] = problems[:1000]
        if rolled["status"] == "ROLLED_BACK":
            return {"kind": "rolled_back", "receipt": rolled}
        return {
            "kind": "unresolved",
            "receipt": rolled,
            "unresolved": {
                "target": target,
                "mutation_id": mutation_id,
                "state": rolled["status"],
                "detail": rolled.get("detail"),
            },
        }
