"""What this control plane can actually reach, and why not when it cannot.

Each integration is AVAILABLE only through a contract verified in source (named in `contract`).
Engines without a verified machine-readable interface are listed as UNAVAILABLE rather than given
guessed endpoints. A missing credential disables only its own integration.
"""

from typing import Any

from alexios_hermes_control_plane.config import Settings

AVAILABLE = "AVAILABLE"
UNAVAILABLE = "UNAVAILABLE"


def _entry(
    key: str, role: str, available: bool, contract: str, reason: str, **extra: Any
) -> dict[str, Any]:
    return {
        "id": key,
        "role": role,
        "status": AVAILABLE if available else UNAVAILABLE,
        "contract": contract,
        "reason": None if available else reason,
        **extra,
    }


def capabilities(settings: Settings) -> list[dict[str, Any]]:
    coordination = settings.coordination_enabled
    return [
        _entry(
            "google_search_console",
            "evidence",
            bool(settings.gsc_service_account_file),
            "Search Console API searchanalytics.query (activities/evidence.py)",
            "GSC_SERVICE_ACCOUNT_FILE is not set",
        ),
        _entry(
            "technical_probe",
            "evidence",
            True,
            "public HTTP: robots.txt, sitemaps, sampled pages (activities/technical_evidence.py)",
            "",
        ),
        _entry(
            "index_engine",
            "evidence",
            bool(settings.index_engine_url and settings.index_engine_read_token),
            "index-engine READ_TOKEN, GET /api/data/summary, evidence_schema 2 "
            "(activities/index_engine.py)",
            "INDEX_ENGINE_URL or INDEX_ENGINE_READ_TOKEN is not set",
        ),
        _entry(
            "wordpress_production",
            "execution",
            bool(settings.wordpress_sites_json),
            "WordPress REST API with application passwords (activities/wordpress.py)",
            "WORDPRESS_SITES_JSON is not set",
            writes_enabled=bool(settings.wordpress_sites_json and settings.allow_production_writes),
        ),
        _entry(
            "wordpress_staging",
            "execution",
            bool(settings.wordpress_staging_sites_json),
            "WordPress REST API on separate staging hosts (activities/wordpress.py)",
            "WORDPRESS_STAGING_SITES_JSON is not set",
        ),
        _entry(
            "aeo_optimization",
            "coordination",
            coordination,
            f"published claims file in {settings.coordination_aeo_repo} (services/coordination.py)",
            "COORDINATION_ENABLED=false",
        ),
        _entry(
            "amazon_optimization",
            "coordination",
            coordination,
            f"published claims file in {settings.coordination_ace_repo} (services/coordination.py)",
            "COORDINATION_ENABLED=false",
        ),
        _entry(
            "aeo_engine_evidence",
            "evidence",
            settings.engine_evidence_enabled,
            f"committed data in {settings.aeo_engine_repo}: data/geo, data/actions.json, "
            "data/impact, data/revenue, data/recovery, contracts/ownership.yaml "
            "(activities/engine_evidence.py, services/engine_logs.py)",
            "ENGINE_EVIDENCE_ENABLED=false",
        ),
        _entry(
            "backlink_command_center",
            "evidence",
            False,
            "",
            "no verified machine-readable contract; not integrated (no endpoint is assumed)",
        ),
        _entry(
            "growthpilot_ai",
            "evidence",
            False,
            "",
            "no verified machine-readable contract; not integrated (no endpoint is assumed)",
        ),
        _entry(
            "telegram",
            "notification",
            bool(settings.telegram_bot_token),
            "Telegram Bot API sendMessage and webhook (activities/notifications.py, api/main.py)",
            "TELEGRAM_BOT_TOKEN is not set",
        ),
    ]


def unavailable_summary(settings: Settings) -> list[str]:
    return [
        f"{item['id']} ({item['reason']})"
        for item in capabilities(settings)
        if item["status"] == UNAVAILABLE and item["role"] == "evidence"
    ]
