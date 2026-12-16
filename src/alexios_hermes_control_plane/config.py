from functools import lru_cache
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from alexios_hermes_control_plane.services.identity import site_key as _site_key

# Reasoning efforts the configured providers accept (openai.types.shared_params.ReasoningEffort).
REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    log_level: str = "INFO"
    api_host: str = "0.0.0.0"
    api_port: int = 8080

    temporal_address: str = "localhost:7233"
    temporal_namespace: str = "default"
    temporal_task_queue: str = "alexios-hermes-control-plane"
    max_concurrent_activities: int = Field(default=6, ge=1, le=24)
    worker_shutdown_grace_seconds: int = Field(default=60, ge=0, le=600)
    database_url: str = "postgresql://postgres:postgres@localhost:5432/hermes_control_plane"
    database_pool_max_size: int = Field(default=10, ge=1, le=50)
    portfolio_sites_json: str | None = None

    gsc_service_account_file: str | None = None
    gsc_lookback_days: int = Field(default=28, ge=7, le=90)
    gsc_row_limit: int = Field(default=250, ge=25, le=25000)
    # Rows read per dimension across pages (startRow pagination); coverage says when it was reached.
    gsc_max_rows: int = Field(default=5000, ge=25, le=50000)
    # Days between today and the last day with final GSC data; windows end there so the current
    # and previous windows are equally complete.
    gsc_final_lag_days: int = Field(default=3, ge=2, le=7)
    # Reuse an earlier run's analysis when its inputs were identical (0 disables).
    analysis_reuse_max_age_hours: int = Field(default=20, ge=0, le=168)
    # Reuse an earlier run's analysis when the evidence changed only immaterially
    # (services/materiality.py); 0 disables. An analysis is refreshed at least this often.
    analysis_materiality_max_age_hours: int = Field(default=72, ge=0, le=168)
    # Re-analyse only the sites whose own evidence changed materially and carry the other sites'
    # findings forward (services/site_analysis.py); needs materiality reuse (max age above 0).
    # Off by default: in the 72h replay it cut specialist context 43.5% but raised model calls
    # 33% (docs/production/BENCHMARKS.md); enable once production token counts show a saving.
    analysis_per_site_enabled: bool = False
    gsc_max_sites_per_run: int = Field(default=12, ge=1, le=50)

    telegram_bot_token: str | None = None
    telegram_webhook_secret: str | None = None
    telegram_allowed_user_ids: str = ""
    autonomous_notification_chat_id: int | None = None
    # Daily digest (workflows/digest.py): one short Telegram message per UTC day to
    # AUTONOMOUS_NOTIFICATION_CHAT_ID. Off by default; the schedule stays paused until enabled.
    daily_digest_enabled: bool = False
    daily_digest_hour_utc: int = Field(default=6, ge=0, le=23)
    # Public URL of the operator console (e.g. https://hermes.example.com/console) linked from the
    # digest; unset = no link.
    console_public_url: str | None = None

    openai_api_key: str | None = None
    openai_base_url: str = "https://api.openai.com/v1"
    openai_luna_model: str = "gpt-5.6-luna"
    openai_luna_reasoning: str = "low"
    openai_terra_model: str = "gpt-5.6-terra"
    openai_terra_reasoning: str = "high"
    openai_sol_model: str = "gpt-5.6-sol"
    openai_sol_reasoning: str = "xhigh"

    glm_api_key: str | None = None
    glm_base_url: str | None = None
    glm_model: str = "glm-5.3"
    glm_flash_api_key: str | None = None
    glm_flash_base_url: str | None = None
    glm_flash_model: str = "glm-5.3-flash"

    deepseek_api_key: str | None = None
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-v4-flash"
    deepseek_reasoning: str = "high"

    autonomous_growth_enabled: bool = False
    autonomous_growth_interval_hours: int = Field(default=24, ge=1, le=168)
    autonomous_measurement_hour_utc: int = Field(default=6, ge=0, le=23)
    autonomous_growth_mode: str = "DRAFT"
    autonomous_growth_objective: str = (
        "Improve existing portfolio URLs for organic traffic, SEO, GEO, AEO, AI visibility, "
        "SERP performance, topical authority, user value, and monetization using verified evidence."
    )
    autonomous_max_interventions_per_cycle: int = Field(default=3, ge=1, le=10)
    autonomous_max_mutations_per_site: int = Field(default=1, ge=1, le=5)

    wordpress_sites_json: str | None = None
    wordpress_request_timeout_seconds: float = Field(default=30.0, ge=5.0, le=120.0)
    wordpress_allow_content_updates: bool = True
    wordpress_allow_title_updates: bool = True
    wordpress_allow_status_changes: bool = False
    wordpress_backup_dir: str = "/var/lib/ahcp/backups"
    # Sites whose posts Hermes must not edit for now (another engine owns them): site_ids or public
    # hostnames, comma-separated. Checked when a target is resolved and again before every write.
    wordpress_paused_sites: str = ""
    # STAGING writes go only to this registry (same shape as WORDPRESS_SITES_JSON; base_url must
    # be a different host from public_url). Production credentials are never used in STAGING.
    wordpress_staging_sites_json: str | None = None
    write_lease_seconds: int = Field(default=900, ge=60, le=3600)
    url_cooldown_days: int = Field(default=7, ge=1, le=90)

    # API bearer tokens, stored as SHA-256 hashes only:
    # [{"name": "ops", "sha256": "<hex>", "scopes": ["runs:read", "runs:write", ...]}]
    api_tokens_json: str | None = None
    api_rate_limit_per_minute: int = Field(default=60, ge=1, le=6000)
    # Operator console sign-in attempts per client address per minute (shared across replicas).
    console_sign_in_per_minute: int = Field(default=10, ge=1, le=600)
    # Reverse proxies whose X-Forwarded-For is trusted for client addresses (uvicorn syntax).
    api_trusted_proxies: str = "127.0.0.1"

    # Optional {model: {"input_per_mtok": usd, "output_per_mtok": usd}}; unpriced: NULL cost.
    model_pricing_json: str | None = None
    # Daily model spend cap in USD (UTC day), summed from priced calls; requires pricing.
    model_daily_budget_usd: float | None = Field(default=None, gt=0)
    # Optional per-run USD cap and daily token cap (the token cap needs no pricing).
    model_run_budget_usd: float | None = Field(default=None, gt=0)
    model_daily_token_budget: int | None = Field(default=None, ge=1000)
    # Output tokens reserved per call when the adapter has no explicit max_tokens.
    model_output_token_reserve: int = Field(default=32000, ge=256, le=200000)
    # Inference gateway (services/inference.py): request-level cache (0 disables, which also
    # disables cross-process single-flight), circuit breaker and stale-reservation reconciliation.
    inference_cache_ttl_hours: int = Field(default=24, ge=0, le=720)
    inference_breaker_failures: int = Field(default=4, ge=1, le=50)
    inference_breaker_cooldown_seconds: float = Field(default=120.0, ge=5.0, le=3600.0)
    inference_stale_reservation_minutes: int = Field(default=30, ge=5, le=1440)

    # Premium review (ported from PR #26): a scarce reviewer that may only drop an intervention or
    # lower its confidence, called on deterministic triggers only, with hard 24h caps. Off unless
    # PREMIUM_REVIEW_ENABLED=true and PREMIUM_REVIEW_MODEL names a model the operator has priced.
    premium_review_enabled: bool = False
    premium_review_model: str | None = None
    premium_review_reasoning: str = "low"
    premium_review_max_calls_24h: int = Field(default=2, ge=0, le=24)
    premium_review_max_tokens_24h: int = Field(default=80000, ge=1000, le=10_000_000)
    premium_ambiguity_score_gap: float = Field(default=6.0, ge=0.0, le=100.0)
    premium_low_confidence_threshold: float = Field(default=0.78, ge=0.0, le=1.0)
    premium_high_impact_threshold: int = Field(default=8, ge=0, le=10)
    premium_high_revenue_threshold: int = Field(default=8, ge=0, le=10)
    premium_max_evidence_items: int = Field(default=8, ge=1, le=30)
    premium_evidence_row_limit: int = Field(default=4, ge=1, le=20)

    # Cross-engine coordination (services/coordination.py): sibling engines' published claims.
    coordination_enabled: bool = True
    coordination_aeo_repo: str = "douphealth/aeo-optimization"
    coordination_ace_repo: str = "douphealth/amazon-optimization"
    coordination_token: str | None = None
    coordination_stale_days: int = Field(default=2, ge=1, le=14)
    coordination_edit_days: int = Field(default=3, ge=1, le=60)
    # GA4/Bing evidence from the ACE repository's committed exports (activities/ace_exports.py).
    ace_exports_enabled: bool = True
    # AEO Engine evidence and edit history from its public repository's committed data
    # (activities/engine_evidence.py, services/engine_logs.py); read-only, the token is optional.
    aeo_engine_repo: str = "douphealth/aeo-optimization"
    engine_evidence_enabled: bool = True
    # Days past a file's own cadence after which its evidence is flagged stale.
    engine_evidence_stale_days: int = Field(default=3, ge=1, le=30)
    # Hermes's own production writes follow the AEO Engine's contracts/ownership.yaml: a reserved
    # write to a scope another engine owns, or with the contract unreadable, is refused (fail
    # closed; services/write_ownership.py). false turns only that check off (rollback lever).
    ownership_enforced: bool = True
    # Share of newly detected opportunities held out for measurement (never authorized, never
    # dispatched), drawn once per opportunity from a salted hash; 0 disables new holdouts.
    holdout_fraction: float = Field(default=0.2, ge=0.0, le=1.0)
    # Matched-control calibration adjusts pathway priorities (services/calibration.py). false: the
    # daily learning run still computes and reports, detection uses the priors alone.
    learning_calibration_enabled: bool = True

    # Index Engine dashboard read API (READ_TOKEN); unset = the integration is reported unavailable.
    index_engine_url: str | None = None
    index_engine_read_token: str | None = None

    # AXIOM change control (protocol axiom-cc v1): the cross-agent contract for production writes.
    # One production writer per site across every agent; GitHub-backed locks and a JSON ledger.
    # Production writes are refused without a token or when the ledger is unreachable.
    axiom_cc_token: SecretStr | None = None
    axiom_cc_repo: str = "douphealth/hermes-config-001"
    axiom_cc_ledger_issue: int = Field(default=6, ge=1)
    axiom_cc_timeout_seconds: float = Field(default=20.0, ge=2.0, le=60.0)
    # AXIOM budget: existing content URLs edited per site per rolling 7 days, across all agents.
    axiom_site_weekly_url_edits: int = Field(default=2, ge=1, le=20)

    # Staging writes also require the hermes-cw conditional-write plugin unless this is false.
    # Production writes always require it.
    wordpress_staging_require_conditional_writes: bool = True

    # Retention (services/retention.py). The write audit trail itself is never purged.
    audit_retention_days: int = Field(default=365, ge=30, le=3650)
    idempotency_retention_days: int = Field(default=30, ge=1, le=365)
    backup_retention_days: int = Field(default=90, ge=14, le=3650)

    allow_production_writes: bool = Field(default=False)

    @field_validator("model_pricing_json")
    @classmethod
    def validate_model_pricing(cls, value: str | None) -> str | None:
        from alexios_hermes_control_plane.services.pricing import parse_pricing

        parse_pricing(value)  # fail at startup, not on the first priced call
        return value

    @field_validator("console_public_url")
    @classmethod
    def validate_console_public_url(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        normalized = value.strip()
        parts = urlsplit(normalized)
        if parts.scheme not in {"https", "http"} or not parts.hostname or parts.username:
            raise ValueError("CONSOLE_PUBLIC_URL must be an http(s) URL without credentials")
        if any(ch.isspace() or ord(ch) < 32 for ch in normalized):
            raise ValueError("CONSOLE_PUBLIC_URL must not contain whitespace")
        return normalized

    @field_validator("app_env")
    @classmethod
    def normalize_environment(cls, value: str) -> str:
        return value.strip().lower()

    @field_validator("autonomous_growth_mode")
    @classmethod
    def validate_autonomous_mode(cls, value: str) -> str:
        normalized = value.strip().upper()
        if normalized not in {"READ_ONLY", "DRAFT", "STAGING", "PRODUCTION_APPROVED"}:
            raise ValueError("AUTONOMOUS_GROWTH_MODE is invalid")
        return normalized

    @field_validator(
        "openai_luna_reasoning",
        "openai_terra_reasoning",
        "openai_sol_reasoning",
        "deepseek_reasoning",
    )
    @classmethod
    def validate_reasoning_effort(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in REASONING_EFFORTS:
            raise ValueError(f"reasoning effort must be one of {sorted(REASONING_EFFORTS)}")
        return normalized

    @property
    def allowed_telegram_users(self) -> set[int]:
        return {int(v.strip()) for v in self.telegram_allowed_user_ids.split(",") if v.strip()}

    @property
    def paused_sites(self) -> set[str]:
        return {_site_key(v) for v in self.wordpress_paused_sites.split(",") if _site_key(v)}

    def site_paused(self, site_id: str, url_or_host: str = "") -> bool:
        """True when WORDPRESS_PAUSED_SITES names the site by its site_id or its hostname."""
        paused = self.paused_sites
        return bool(paused) and bool({_site_key(site_id), _site_key(url_or_host)} & paused)

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    def assert_secure_telegram_config(self) -> None:
        """Fail closed in every environment: an unauthenticated webhook or an empty allowlist
        would let anyone who finds the URL start runs or write feedback."""
        if not self.telegram_bot_token:
            raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured")
        if not self.telegram_webhook_secret:
            raise RuntimeError("TELEGRAM_WEBHOOK_SECRET is required")
        if not self.allowed_telegram_users:
            raise RuntimeError("TELEGRAM_ALLOWED_USER_IDS must list the allowed Telegram users")

    @model_validator(mode="after")
    def budget_requires_pricing(self) -> "Settings":
        usd_budget = (
            self.model_daily_budget_usd is not None or self.model_run_budget_usd is not None
        )
        if usd_budget and not self.model_pricing_json:
            raise ValueError(
                "MODEL_DAILY_BUDGET_USD/MODEL_RUN_BUDGET_USD need MODEL_PRICING_JSON: "
                "unpriced spend cannot be capped"
            )
        if self.premium_review_enabled and not self.premium_review_model:
            raise ValueError("PREMIUM_REVIEW_ENABLED needs PREMIUM_REVIEW_MODEL")
        return self

    def assert_autonomous_write_safety(self) -> None:
        production_requested = self.autonomous_growth_mode == "PRODUCTION_APPROVED"
        if production_requested and not self.allow_production_writes:
            raise RuntimeError("Autonomous production mode requires ALLOW_PRODUCTION_WRITES=true")
        if self.autonomous_growth_mode != "READ_ONLY" and not self.wordpress_sites_json:
            raise RuntimeError("WordPress site credentials are required for autonomous write modes")
        if self.autonomous_growth_mode == "STAGING" and not self.wordpress_staging_sites_json:
            raise RuntimeError("STAGING mode requires WORDPRESS_STAGING_SITES_JSON")


@lru_cache
def get_settings() -> Settings:
    return Settings()
