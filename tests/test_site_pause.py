"""WORDPRESS_PAUSED_SITES: Hermes leaves a paused site alone (resolve flags it, writes refuse)."""

import asyncio

import pytest

from alexios_hermes_control_plane.activities import wordpress, wordpress_registry
from alexios_hermes_control_plane.config import Settings
from alexios_hermes_control_plane.schemas.execution import MutationType, WordPressMutation

SITES = (
    '[{"site_id":"gearuptofit","public_url":"https://gearuptofit.com","base_url":"https://gearuptofit.com",'
    '"username":"u","application_password":"p"},'
    '{"site_id":"plantastichaven","public_url":"https://plantastichaven.com",'
    '"base_url":"https://plantastichaven.com","username":"u","application_password":"p"}]'
)


def settings(paused: str = "") -> Settings:
    return Settings(_env_file=None, wordpress_sites_json=SITES, wordpress_paused_sites=paused)


def test_paused_sites_match_site_id_host_url_and_www() -> None:
    s = settings(" GearUpToFit.com , https://www.affiliatemarketingforsuccess.com/ ,plantastic ")
    assert s.site_paused("gearuptofit-id", "https://www.gearuptofit.com/best-shoes/")
    assert s.site_paused("x", "affiliatemarketingforsuccess.com")
    assert s.site_paused("plantastic")
    assert not s.site_paused("plantastichaven", "https://plantastichaven.com/a/")
    assert not settings().site_paused("gearuptofit", "https://gearuptofit.com/")
    assert settings().paused_sites == set()


def test_resolve_flags_a_paused_site(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wordpress_registry, "get_settings", lambda: settings("gearuptofit.com"))
    paused = asyncio.run(wordpress_registry.wordpress_resolve_site("https://gearuptofit.com/a/"))
    other = asyncio.run(wordpress_registry.wordpress_resolve_site("https://plantastichaven.com/b/"))
    assert paused["paused"] is True and paused["site_id"] == "gearuptofit"
    assert other["paused"] is False


def test_apply_refuses_a_paused_site_before_any_backup_or_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(wordpress, "get_settings", lambda: settings("gearuptofit"))

    def no_backup(*_: object) -> None:
        raise AssertionError("a paused site must not be backed up or written")

    monkeypatch.setattr(wordpress, "_backup_snapshot", no_backup)
    mutation = WordPressMutation(
        mutation_id="m1",
        site_id="gearuptofit",
        target_url="https://gearuptofit.com/a/",
        post_id=7,
        mutation_type=MutationType.TITLE,
        value="New title",
        reason="test pause",
    )
    snapshot = {
        "site_id": "gearuptofit",
        "post_id": 7,
        "url": "https://gearuptofit.com/a/",
        "slug": "a",
        "status": "publish",
        "title_raw": "Old",
        "content_raw": "<p>x</p>",
    }
    with pytest.raises(PermissionError, match="paused"):
        asyncio.run(wordpress.wordpress_apply_mutation(mutation.model_dump(), snapshot, "DRAFT"))
