import json

import httpx
import pytest

from alexios_hermes_control_plane.activities import wordpress
from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.db import pool
from alexios_hermes_control_plane.services import integration_health, integration_probes

SITES = json.dumps(
    [
        {
            "site_id": f"{name}.test",
            "base_url": f"https://{name}.test",
            "username": "u",
            "application_password": "app-secret",
        }
        for name in ("good", "noauth", "nocw", "viewer")
    ]
)


def _wp_handler(request: httpx.Request) -> httpx.Response:
    host = request.url.host
    if request.url.path == "/wp-json/wp/v2/users/me":
        if host == "noauth.test":
            return httpx.Response(401, json={"code": "rest_not_logged_in"})
        return httpx.Response(
            200, json={"id": 1, "capabilities": {"edit_posts": host != "viewer.test"}}
        )
    if request.url.path == "/wp-json/hermes-cw/v1/capabilities":
        if host == "nocw.test":
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={
                "protocol": "hermes-cw",
                "version": 1,
                "features": [wordpress.CONDITIONAL_FEATURE],
            },
        )
    return httpx.Response(404)


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    for name in (
        "TELEGRAM_BOT_TOKEN",
        "GSC_SERVICE_ACCOUNT_FILE",
        "AXIOM_CC_TOKEN",
        "INDEX_ENGINE_URL",
        "INDEX_ENGINE_READ_TOKEN",
        "WORDPRESS_SITES_JSON",
    ):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    yield monkeypatch
    get_settings.cache_clear()


async def test_wordpress_needs_auth_edit_rights_and_compare_and_set(settings) -> None:  # type: ignore[no-untyped-def]
    settings.setenv("WORDPRESS_SITES_JSON", SITES)
    get_settings.cache_clear()
    client = httpx.AsyncClient(transport=httpx.MockTransport(_wp_handler))
    settings.setattr(wordpress, "_client", lambda site, mode=None: client)
    results = {r["scope"]: r for r in await integration_probes.probe_wordpress(get_settings())}
    assert results["good.test"]["status"] == "VERIFIED"
    assert results["noauth.test"]["status"] == "FAILED"
    assert results["nocw.test"]["status"] == "DEGRADED"
    assert "CONDITIONAL_WRITE_UNSUPPORTED" in results["nocw.test"]["detail"]
    assert results["viewer.test"]["status"] == "DEGRADED"
    assert "app-secret" not in json.dumps(results)


async def test_unconfigured_integrations_are_never_healthy(settings) -> None:  # type: ignore[no-untyped-def]
    s = get_settings()
    for probe in (
        integration_probes.probe_wordpress,
        integration_probes.probe_gsc,
        integration_probes.probe_axiom,
        integration_probes.probe_index_engine,
        integration_probes.probe_telegram,
    ):
        (result,) = await probe(s)
        assert result["status"] == "NOT_CONFIGURED", result


async def test_telegram_failure_never_leaks_the_token(settings) -> None:  # type: ignore[no-untyped-def]
    token = "123456:secret-token-value"
    settings.setenv("TELEGRAM_BOT_TOKEN", token)
    get_settings.cache_clear()

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}")

    client = httpx.AsyncClient(transport=httpx.MockTransport(boom))
    settings.setattr(integration_probes, "shared_client", lambda *a, **k: client)
    (result,) = await integration_probes.probe_telegram(get_settings())
    assert result["status"] == "FAILED" and token not in json.dumps(result)


async def test_models_are_judged_by_recorded_calls(settings, database: None) -> None:  # type: ignore[no-untyped-def]
    s = get_settings()
    (none,) = await integration_probes.probe_models(s)
    assert none["status"] == "UNVERIFIED"
    connection_pool = await pool()
    for provider, state in [
        ("openai", "SUCCEEDED"),
        ("openai", "SUCCEEDED"),
        ("local", "FAILED"),
        ("mixed", "SUCCEEDED"),
        ("mixed", "FAILED"),
    ]:
        await connection_pool.execute(
            "INSERT INTO inference_attempts(attempt_id, role, tier, provider, model, fingerprint, "
            "state, reserved_usd, reserved_tokens, finished_at) "
            "VALUES(gen_random_uuid(), 'judge', 'specialist', $1, 'm', 'f', $2, 0, 0, now())",
            provider,
            state,
        )
    results = {r["scope"]: r["status"] for r in await integration_probes.probe_models(s)}
    assert results == {"openai": "VERIFIED", "local": "FAILED", "mixed": "DEGRADED"}


async def test_run_all_records_every_probe_and_isolates_crashes(settings, database: None) -> None:  # type: ignore[no-untyped-def]
    async def crash(_: object) -> list[dict[str, object]]:
        raise RuntimeError("boom")

    probes = {"postgres": integration_probes.probe_postgres, "telegram": crash}
    settings.setattr(integration_probes, "PROBES", probes)
    await integration_probes.run_all(get_settings())
    snapshot = {r["integration"]: r for r in await integration_health.snapshot()}
    assert snapshot["postgres"]["status"] == "VERIFIED"
    assert snapshot["telegram"]["status"] == "FAILED"
    assert "RuntimeError" in snapshot["telegram"]["detail"]
