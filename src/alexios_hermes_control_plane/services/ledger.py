import json
from decimal import Decimal, InvalidOperation
from typing import Any

import asyncpg  # type: ignore[import-untyped]

from alexios_hermes_control_plane.services.site_analysis import carried_sites


class Ledger:
    def __init__(self, database_url: str, pool: asyncpg.Pool | None = None) -> None:
        self.database_url = database_url
        self._pool: asyncpg.Pool | None = pool
        self._owns_pool = pool is None

    async def connect(self) -> None:
        if self._pool is None:
            self._pool = await asyncpg.create_pool(self.database_url, min_size=1, max_size=8)

    async def close(self) -> None:
        if self._pool is not None and self._owns_pool:
            await self._pool.close()
            self._pool = None

    async def ping(self) -> bool:
        await self.connect()
        assert self._pool is not None
        value = await self._pool.fetchval("SELECT 1")
        return bool(value == 1)

    async def create_run(self, run_id: str, objective: str, mode: str) -> None:
        await self.connect()
        assert self._pool is not None
        await self._pool.execute(
            "INSERT INTO runs(run_id, objective, mode, status) VALUES($1,$2,$3,'RUNNING') "
            "ON CONFLICT (run_id) DO NOTHING",
            run_id,
            objective,
            mode,
        )

    async def record_agent_result(self, run_id: str, result: dict[str, Any]) -> None:
        await self.connect()
        assert self._pool is not None
        await self._pool.execute(
            """
            INSERT INTO agent_results(
                run_id, agent, model, prompt_version, provider_request_id,
                latency_ms, input_tokens, output_tokens, total_tokens, result_json, cost_usd
            ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10::jsonb,$11)
            """,
            run_id,
            str(result.get("agent", "unknown")),
            str(result.get("model", "unknown")),
            str(result.get("prompt_version", "unknown")),
            _str_or_none(result.get("provider_request_id")),
            _int_or_none(result.get("latency_ms")),
            _int_or_none(result.get("input_tokens")),
            _int_or_none(result.get("output_tokens")),
            _int_or_none(result.get("total_tokens")),
            json.dumps(result),
            _decimal_or_none(result.get("cost_usd")),
        )

    async def complete_run(self, run_id: str, status: str, result: dict[str, Any]) -> None:
        await self.connect()
        assert self._pool is not None
        await self._pool.execute(
            "UPDATE runs SET status=$2, result_json=$3::jsonb, completed_at=now() WHERE run_id=$1",
            run_id,
            status,
            json.dumps(result),
        )

    async def get_run(self, run_id: str) -> dict[str, Any] | None:
        await self.connect()
        assert self._pool is not None
        row = await self._pool.fetchrow(
            "SELECT run_id, objective, mode, status, result_json, created_at, completed_at "
            "FROM runs WHERE run_id=$1",
            run_id,
        )
        if row is None:
            return None
        return {
            "run_id": row["run_id"],
            "objective": row["objective"],
            "mode": row["mode"],
            "status": row["status"],
            "result": row["result_json"],
            "created_at": row["created_at"].isoformat(),
            "completed_at": row["completed_at"].isoformat() if row["completed_at"] else None,
        }

    async def find_run_by_prefix(self, prefix: str) -> str | None:
        """Resolve a shortened run reference (e.g. the idempotency digest) to a full run_id."""
        if not prefix:
            return None
        await self.connect()
        assert self._pool is not None
        row = await self._pool.fetchrow(
            "SELECT run_id FROM runs WHERE run_id LIKE $1 || '%' ORDER BY created_at DESC LIMIT 1",
            prefix,
        )
        return row["run_id"] if row else None

    async def set_fingerprint(
        self, run_id: str, fingerprint: str, material: dict[str, Any] | None = None
    ) -> None:
        """Store the exact fingerprint and the materiality signature (whose context_hash is
        indexed as material_fingerprint)."""
        await self.connect()
        assert self._pool is not None
        await self._pool.execute(
            "UPDATE runs SET input_fingerprint=$2, material_fingerprint=$3, "
            "material_signature=$4::jsonb WHERE run_id=$1",
            run_id,
            fingerprint,
            material.get("context_hash") if material else None,
            json.dumps(material) if material else None,
        )

    async def immaterial_match(
        self, material: dict[str, Any], exclude_run_id: str, max_age_hours: int
    ) -> tuple[str, dict[str, Any], list[str]] | None:
        """Latest clean original analysis with the same context whose evidence differs from
        `material` only immaterially (services/materiality.py). Returns (run_id, result, [])."""
        from alexios_hermes_control_plane.services.materiality import material_changes

        await self.connect()
        assert self._pool is not None
        rows = await self._pool.fetch(
            """
            SELECT run_id, result_json, material_signature
            FROM runs
            WHERE material_fingerprint = $1
              AND run_id <> $2
              AND status IN ('DONE', 'NEEDS_VERIFICATION_OR_DATA')
              AND result_json IS NOT NULL
              AND material_signature IS NOT NULL
              AND completed_at > now() - make_interval(hours => $3)
            ORDER BY completed_at DESC
            LIMIT 5
            """,
            material.get("context_hash"),
            exclude_run_id,
            max_age_hours,
        )
        for row in rows:
            result = row["result_json"]
            result = result if isinstance(result, dict) else json.loads(result)
            # A run that carried sites forward compared those sites with their own originals, not
            # with this run's evidence: reusing it whole would let drift creep past the threshold.
            if not _reusable(result) or carried_sites(result):
                continue
            stored = row["material_signature"]
            stored = stored if isinstance(stored, dict) else json.loads(stored)
            if not material_changes(stored, material):
                return str(row["run_id"]), result, []
        return None

    async def site_analysis_history(
        self, shared_hash: str, exclude_run_id: str, max_age_hours: int, limit: int = 24
    ) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
        """Clean original analyses (newest first) under the same shared context, for per-site
        materiality: (run_id, result, material signature)."""
        await self.connect()
        assert self._pool is not None
        rows = await self._pool.fetch(
            """
            SELECT run_id, result_json, material_signature
            FROM runs
            WHERE material_signature->>'shared_hash' = $1
              AND run_id <> $2
              AND status IN ('DONE', 'NEEDS_VERIFICATION_OR_DATA')
              AND result_json IS NOT NULL
              AND completed_at > now() - make_interval(hours => $3)
            ORDER BY completed_at DESC
            LIMIT $4
            """,
            shared_hash,
            exclude_run_id,
            max_age_hours,
            limit,
        )
        out: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        for row in rows:
            result = row["result_json"]
            result = result if isinstance(result, dict) else json.loads(result)
            if not _reusable(result):
                continue
            stored = row["material_signature"]
            stored = stored if isinstance(stored, dict) else json.loads(stored)
            out.append((str(row["run_id"]), result, stored))
        return out

    async def evidence_sites(self, run_ids: list[str]) -> dict[str, str]:
        """evidence_id -> site_id for the evidence the given runs saw (site-less items left out)."""
        if not run_ids:
            return {}
        await self.connect()
        assert self._pool is not None
        rows = await self._pool.fetch(
            """
            SELECT DISTINCT e.evidence_id, e.site_id
            FROM run_evidence r JOIN evidence_items e ON e.evidence_id = r.evidence_id
            WHERE r.run_id = ANY($1::text[]) AND e.site_id IS NOT NULL
            """,
            run_ids,
        )
        return {str(row["evidence_id"]): str(row["site_id"]) for row in rows}

    async def store_evidence(self, run_id: str, items: list[dict[str, Any]]) -> int:
        """Persist the run's evidence (deduplicated by content-addressed id) and link it."""
        rows = [item for item in items if isinstance(item, dict) and item.get("evidence_id")]
        if not rows:
            return 0
        await self.connect()
        assert self._pool is not None
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.executemany(
                """
                INSERT INTO evidence_items(
                    evidence_id, source, site_id, kind, payload_hash, summary, payload
                ) VALUES($1,$2,$3,$4,$5,$6,$7::jsonb)
                ON CONFLICT (evidence_id) DO UPDATE SET last_seen_at = now()
                """,
                [
                    (
                        str(item["evidence_id"]),
                        str(item.get("source", "unknown")),
                        _str_or_none(item.get("site_id")),
                        _str_or_none(item.get("kind")),
                        _str_or_none(item.get("payload_hash")),
                        str(item.get("summary", ""))[:4000],
                        json.dumps(item.get("payload") or {}, default=str),
                    )
                    for item in rows
                ],
            )
            await connection.executemany(
                "INSERT INTO run_evidence(run_id, evidence_id) VALUES($1,$2) "
                "ON CONFLICT DO NOTHING",
                [(run_id, str(item["evidence_id"])) for item in rows],
            )
        return len(rows)

    async def model_spend_today(self) -> Decimal:
        await self.connect()
        assert self._pool is not None
        value = await self._pool.fetchval(
            "SELECT coalesce(sum(cost_usd), 0) FROM agent_results "
            "WHERE created_at >= date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'"
        )
        return Decimal(str(value))

    async def reusable_run(
        self, fingerprint: str, exclude_run_id: str, max_age_hours: int
    ) -> tuple[str, dict[str, Any]] | None:
        """Latest completed run that saw identical inputs, if no agent in it failed: each
        succeeded or was deterministically routed around (NEEDS_DATA, never invoked)."""
        await self.connect()
        assert self._pool is not None
        rows = await self._pool.fetch(
            """
            SELECT run_id, result_json
            FROM runs
            WHERE input_fingerprint = $1
              AND run_id <> $2
              AND status IN ('DONE', 'NEEDS_VERIFICATION_OR_DATA')
              AND result_json IS NOT NULL
              AND completed_at > now() - make_interval(hours => $3)
            ORDER BY completed_at DESC
            LIMIT 3
            """,
            fingerprint,
            exclude_run_id,
            max_age_hours,
        )
        for row in rows:
            result = row["result_json"]
            result = result if isinstance(result, dict) else json.loads(result)
            if _reusable(result):
                return str(row["run_id"]), result
        return None

    async def recent_runs(self, limit: int) -> list[dict[str, Any]]:
        """Recent completed runs for context injection. Only objective + chosen
        interventions are surfaced — findings stay out of history to keep payloads small."""
        await self.connect()
        assert self._pool is not None
        rows = await self._pool.fetch(
            """
            SELECT run_id, objective, result_json
            FROM runs
            WHERE status = 'DONE' AND result_json IS NOT NULL
            ORDER BY created_at DESC
            LIMIT $1
            """,
            limit,
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            result = row["result_json"]
            result = result if isinstance(result, dict) else json.loads(result) if result else {}
            titles = [
                str(item.get("title", ""))
                for item in (result.get("interventions") or [])
                if isinstance(item, dict)
            ]
            out.append(
                {
                    "run_id": row["run_id"],
                    "objective": row["objective"],
                    "intervention_titles": titles,
                }
            )
        return out

    async def recent_feedback(self, limit: int) -> list[dict[str, Any]]:
        """Operator verdicts on past interventions — the feedback loop's memory."""
        await self.connect()
        assert self._pool is not None
        rows = await self._pool.fetch(
            """
            SELECT run_id, intervention_rank, verdict, outcome_note, metrics_delta
            FROM intervention_feedback
            ORDER BY created_at DESC
            LIMIT $1
            """,
            limit,
        )
        return [dict(row) for row in rows]

    async def record_feedback(
        self, run_id: str, intervention_rank: int, verdict: str, outcome_note: str | None
    ) -> None:
        await self.connect()
        assert self._pool is not None
        await self._pool.execute(
            """
            INSERT INTO intervention_feedback(
                run_id, intervention_rank, verdict, outcome_note
            ) VALUES($1,$2,$3,$4)
            """,
            run_id,
            intervention_rank,
            verdict,
            outcome_note,
        )


def _reusable(result: dict[str, Any]) -> bool:
    """Only original analyses (never a copy of a copy) in which no agent failed."""
    if result.get("reused_from_run_id"):
        return False
    agents = result.get("specialist_results") or []
    return bool(agents) and all(_clean_agent(item) for item in agents)


def _clean_agent(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    status = str(item.get("status"))
    routed = status == "NEEDS_DATA" and item.get("model") == "not-invoked"
    return status == "SUCCESS" or routed


def _int_or_none(value: object) -> int | None:
    return value if isinstance(value, int) else None


def _str_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _decimal_or_none(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None
