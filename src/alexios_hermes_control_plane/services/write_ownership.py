"""Hermes's own WordPress writes against the portfolio's ownership contract (fail closed).

The contract (`contracts/ownership.yaml` in the AEO Engine's repository, services/ownership.py)
names one writer per scope; Hermes is not one of them. Each Hermes mutation type writes one scope:

  TITLE    the WordPress post title (`title.raw` through the REST API): the post's own headline,
           which themes render as the page's H1. It is the post's content, so scope `content`.
           It is not the SEO title tag: that is `seo_titles_descriptions` (the AEO Engine's
           `seo_title` / `seo_meta` write kinds, through the SEO plugin), which Hermes never writes.
  CONTENT  the post body (`content.raw`): scope `content`.

In PRODUCTION_APPROVED mode a reserved write is refused (NOT_APPLIED) when the contract assigns the
scope to another engine (`OWNED_BY:<engine>:<scope>`), and also when the contract cannot be read,
names an unknown version, lists more than one owner for the scope, or the mutation type has no
scope here (`OWNERSHIP_UNKNOWN:<why>`): a write Hermes cannot prove is its own is not made.
OWNERSHIP_ENFORCED=false turns the check off. Staging writes go to a staging copy, never a live
page, and are not checked.

The contract is read fresh over the shared bounded reader (services/repo_files.py, cached per
process for CACHE_SECONDS), never from stored evidence: a stale copy must not decide a live write.
"""

import httpx

from alexios_hermes_control_plane.config import Settings
from alexios_hermes_control_plane.schemas.execution import MutationType
from alexios_hermes_control_plane.services import repo_files
from alexios_hermes_control_plane.services.http import shared_client
from alexios_hermes_control_plane.services.ownership import PATH as OWNERSHIP_PATH
from alexios_hermes_control_plane.services.ownership import (
    Ownership,
    OwnershipError,
    parse_ownership,
)
from alexios_hermes_control_plane.services.repo_files import ExportTooLarge

HERMES_ENGINE = "hermes"  # not in the contract today; a scope it lists for Hermes is Hermes's
MUTATION_SCOPES: dict[MutationType, str] = {
    MutationType.TITLE: "content",
    MutationType.CONTENT: "content",
}
CACHE_SECONDS = repo_files.CACHE_SECONDS

_cache: repo_files.Cache = {}


class OwnershipUnknown(Exception):
    """The contract could not be read or understood; the message is a short reason code."""


async def load_contract(settings: Settings) -> Ownership:
    """The contract as committed on the AEO Engine's main branch, or OwnershipUnknown."""
    try:
        status, body = await repo_files.fetch_bounded(
            shared_client("ownership", timeout=20.0),
            repo_files.raw_url(settings.aeo_engine_repo, OWNERSHIP_PATH),
            settings.coordination_token,
            cache=_cache,
            cache_seconds=CACHE_SECONDS,
        )
    except (httpx.HTTPError, ExportTooLarge, ValueError) as exc:
        raise OwnershipUnknown(f"READ_FAILED_{type(exc).__name__}") from None
    if status != 200:
        raise OwnershipUnknown(f"HTTP_{status}")
    try:
        return parse_ownership((body or b"").decode("utf-8", "replace"))
    except OwnershipError:
        raise OwnershipUnknown("UNREADABLE_OR_UNKNOWN_VERSION") from None


def refusal_for(owners: Ownership, mutation_type: MutationType) -> str | None:
    """Why the contract forbids Hermes this write, or None when it does not."""
    scope = MUTATION_SCOPES.get(mutation_type)
    if scope is None:
        return f"OWNERSHIP_UNKNOWN:NO_SCOPE_FOR_{mutation_type.value}"
    claimants = owners.claimants(scope)
    if len(claimants) > 1:
        return f"OWNERSHIP_UNKNOWN:SCOPE_{scope}_HAS_{len(claimants)}_OWNERS"
    if claimants and claimants[0] != HERMES_ENGINE:
        return f"OWNED_BY:{claimants[0]}:{scope}"
    return None


async def write_refusal(settings: Settings, mutation_type: MutationType) -> str | None:
    """None when Hermes may make a production write of this type; otherwise the refusal detail."""
    if not settings.ownership_enforced:
        return None
    try:
        owners = await load_contract(settings)
    except OwnershipUnknown as exc:
        return f"OWNERSHIP_UNKNOWN:{exc}"
    return refusal_for(owners, mutation_type)
