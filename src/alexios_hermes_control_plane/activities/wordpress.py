"""Guarded WordPress adapter.

Execution modes are typed (`RunMode`). READ_ONLY and DRAFT never write. STAGING reads and writes
only
through WORDPRESS_STAGING_SITES_JSON (a different host from the public site); PRODUCTION_APPROVED
writes only through WORDPRESS_SITES_JSON, with ALLOW_PRODUCTION_WRITES, a consumed production
authorization and a reservation (activities/write_safety.py), and only to a scope the portfolio's
ownership contract does not give another engine (services/write_ownership.py, fail closed).

Every write: canonical target identity (the post's own link is the target URL), the content version
captured in the snapshot is re-read and compared immediately before the write, a deterministic
content
guard (services/content_guard.py), a durable backup, fencing, at most one attempt, and an outcome of
APPLIED / NOT_APPLIED / AMBIGUOUS that never triggers a blind retry. Rollback restores only the
field
that was changed, and only when the post still holds what was written (no clobbering later edits).
Authenticated requests never follow redirects.
"""

import asyncio
import json
import logging
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import httpx
from temporalio import activity

from alexios_hermes_control_plane.activities import write_safety
from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.schemas.common import RunMode
from alexios_hermes_control_plane.schemas.execution import (
    MutationReceipt,
    MutationType,
    WordPressMutation,
    WordPressSnapshot,
)
from alexios_hermes_control_plane.services import change_control, content_guard, write_ownership
from alexios_hermes_control_plane.services.http import shared_client
from alexios_hermes_control_plane.services.identity import (
    canonical_path,
    canonical_url,
    sha256_text,
    site_key,
)
from alexios_hermes_control_plane.services.page_signals import fetch_signals

logger = logging.getLogger(__name__)

_SUPPORTED_POST_TYPES = ("posts", "pages")
_clients: dict[tuple[int, str, str], httpx.AsyncClient] = {}


class SiteConfigError(ValueError):
    pass


def _parse_registry(raw: str | None, *, staging: bool) -> dict[str, dict[str, str]]:
    if not raw:
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, list):
        raise SiteConfigError("WordPress site registry must be a JSON array")
    registry: dict[str, dict[str, str]] = {}
    for item in parsed:
        if not isinstance(item, dict):
            raise SiteConfigError("Each WordPress site entry must be an object")
        site_id = str(item.get("site_id", "")).strip()
        base_url = str(item.get("base_url", "")).strip().rstrip("/")
        public_url = str(item.get("public_url", base_url)).strip().rstrip("/")
        username = str(item.get("username", "")).strip()
        password = str(item.get("application_password", "")).strip()
        if not all((site_id, base_url, username, password)):
            raise SiteConfigError("WordPress site entry is missing required fields")
        if urlparse(base_url).scheme != "https" and not base_url.startswith("http://localhost"):
            raise SiteConfigError(f"{site_id}: base_url must use https")
        if staging and site_key(base_url) == site_key(public_url):
            raise SiteConfigError(f"{site_id}: staging base_url must not be the public host")
        registry[site_id] = {
            "base_url": base_url,
            "public_url": public_url,
            "username": username,
            "application_password": password,
        }
    return registry


def _site_registry(mode: RunMode = RunMode.PRODUCTION_APPROVED) -> dict[str, dict[str, str]]:
    settings = get_settings()
    if mode == RunMode.STAGING:
        return _parse_registry(settings.wordpress_staging_sites_json, staging=True)
    return _parse_registry(settings.wordpress_sites_json, staging=False)


def _credentials(site_id: str, mode: RunMode = RunMode.PRODUCTION_APPROVED) -> dict[str, str]:
    registry = _site_registry(mode)
    if mode == RunMode.STAGING and site_id in _site_registry(RunMode.PRODUCTION_APPROVED):
        staging = registry.get(site_id)
        production = _site_registry(RunMode.PRODUCTION_APPROVED)[site_id]
        if staging and site_key(staging["base_url"]) == site_key(production["base_url"]):
            raise SiteConfigError(f"{site_id}: staging and production share a host")
    try:
        return registry[site_id]
    except KeyError as exc:
        label = "staging" if mode == RunMode.STAGING else "production"
        raise SiteConfigError(f"No {label} WordPress credentials for {site_id}") from exc


def _client(site: dict[str, str], mode: RunMode = RunMode.PRODUCTION_APPROVED) -> httpx.AsyncClient:
    """Pooled authenticated client per (event loop, mode, site); never follows redirects."""
    key = (id(asyncio.get_running_loop()), mode.value, site["base_url"])
    client = _clients.get(key)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            timeout=get_settings().wordpress_request_timeout_seconds,
            auth=(site["username"], site["application_password"]),
            follow_redirects=False,
        )
        _clients[key] = client
    return client


def _slug_from_url(url: str) -> str:
    path = unquote(urlparse(url).path).strip("/")
    if not path:
        raise ValueError("Homepage mutation is not supported by the guarded WordPress adapter")
    return path.rsplit("/", 1)[-1]


def _hash_snapshot(snapshot: WordPressSnapshot) -> str:
    return sha256_text(f"{snapshot.title_raw}\n{snapshot.content_raw}")


async def _find_target(
    client: httpx.AsyncClient,
    base_url: str,
    slug: str,
) -> tuple[str, dict[str, Any]]:
    fields = "id,link,slug,status,modified_gmt,title,content"
    matches: list[tuple[str, dict[str, Any]]] = []
    for post_type in _SUPPORTED_POST_TYPES:
        endpoint = f"{base_url}/wp-json/wp/v2/{post_type}"
        params = {"slug": slug, "context": "edit", "_fields": fields, "status": "publish,draft"}
        response = await client.get(endpoint, params=params)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, list):
            raise ValueError(f"WordPress returned invalid {post_type} collection")
        for item in payload:
            if isinstance(item, dict):
                matches.append((post_type, item))
    if len(matches) != 1:
        raise ValueError(
            f"Expected exactly one WordPress post/page for slug {slug}; found {len(matches)}"
        )
    return matches[0]


def _item_endpoint(base_url: str, post_type: str, post_id: int) -> str:
    if post_type not in _SUPPORTED_POST_TYPES:
        raise ValueError(f"Unsupported WordPress REST post type: {post_type}")
    return f"{base_url}/wp-json/wp/v2/{post_type}/{post_id}"


def _raw_field(post: object, field: str) -> str | None:
    container = post.get(field) if isinstance(post, dict) else None
    raw = container.get("raw") if isinstance(container, dict) else None
    return raw if isinstance(raw, str) else None


async def _read_item(
    site: dict[str, str], mode: RunMode, post_type: str, post_id: int
) -> dict[str, Any]:
    response = await _client(site, mode).get(
        _item_endpoint(site["base_url"], post_type, post_id),
        params={"context": "edit", "_fields": "id,link,status,modified_gmt,title,content"},
    )
    response.raise_for_status()
    item = response.json()
    if not isinstance(item, dict):
        raise ValueError("WordPress item response was not an object")
    return item


def _check_identity(post_link: str, target_url: str, mode: RunMode) -> None:
    """The post found by slug must be the target itself, not another post sharing its slug."""
    if mode == RunMode.STAGING:
        if canonical_path(post_link) != canonical_path(target_url):
            raise ValueError("TARGET_IDENTITY_MISMATCH: staging post path differs from target")
        return
    if canonical_url(post_link) != canonical_url(target_url):
        raise ValueError("TARGET_IDENTITY_MISMATCH: post link differs from target URL")


async def _snapshot(site_id: str, target_url: str, mode: RunMode) -> WordPressSnapshot:
    read_mode = RunMode.STAGING if mode == RunMode.STAGING else RunMode.PRODUCTION_APPROVED
    site = _credentials(site_id, read_mode)
    slug = _slug_from_url(target_url)
    post_type, post = await _find_target(_client(site, read_mode), site["base_url"], slug)
    title = _raw_field(post, "title")
    content = _raw_field(post, "content")
    if title is None or content is None:
        raise ValueError("WordPress edit context did not return raw title/content")
    link = str(post.get("link") or "")
    if not link:
        raise ValueError("TARGET_IDENTITY_UNKNOWN: WordPress returned no link for the post")
    _check_identity(link, target_url, read_mode)
    public: dict[str, Any] | None = None
    if read_mode == RunMode.PRODUCTION_APPROVED:
        public = (await fetch_signals(shared_client("public-pages"), target_url)).as_dict()
    return WordPressSnapshot(
        site_id=site_id,
        post_id=int(post["id"]),
        post_type=post_type,
        url=link,
        slug=str(post["slug"]),
        status=str(post["status"]),
        title_raw=title,
        content_raw=content,
        modified_gmt=str(post.get("modified_gmt")) if post.get("modified_gmt") else None,
        title_sha256=sha256_text(title),
        content_sha256=sha256_text(content),
        mode=read_mode.value,
        public_signals=public,
    )


@activity.defn
async def wordpress_read_target(site_id: str, target_url: str) -> dict[str, Any]:
    """Legacy signature (in-flight workflows): production read with identity check."""
    snapshot = await _snapshot(site_id, target_url, RunMode.PRODUCTION_APPROVED)
    return snapshot.model_dump(mode="json")


@activity.defn
async def wordpress_read_target_v2(site_id: str, target_url: str, mode: str) -> dict[str, Any]:
    snapshot = await _snapshot(site_id, target_url, RunMode(mode))
    return snapshot.model_dump(mode="json")


def _backup_snapshot(snapshot: WordPressSnapshot, mutation_id: str) -> str:
    settings = get_settings()
    root = Path(settings.wordpress_backup_dir)
    root.mkdir(parents=True, exist_ok=True)
    safe_id = "".join(ch for ch in mutation_id if ch.isalnum() or ch in "-_")[:80]
    path = root / f"{snapshot.site_id}-{snapshot.post_type}-{snapshot.post_id}-{safe_id}.json"
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(snapshot.model_dump_json(indent=2), encoding="utf-8")
    temporary.replace(path)  # atomic: a crash never leaves a truncated backup
    return str(path)


def _write_allowed(mutation: WordPressMutation) -> None:
    settings = get_settings()
    if mutation.mutation_type == MutationType.TITLE and not settings.wordpress_allow_title_updates:
        raise PermissionError("WordPress title updates are disabled")
    if (
        mutation.mutation_type == MutationType.CONTENT
        and not settings.wordpress_allow_content_updates
    ):
        raise PermissionError("WordPress content updates are disabled")


CONDITIONAL_PROTOCOL = "hermes-cw"
CONDITIONAL_FEATURE = "if-match-sha256"
CONDITIONAL_HEADER = "X-Hermes-If-Match"
CONDITIONAL_CONFIRMATION = "X-Hermes-CW"


def precondition(**hashes: str) -> dict[str, str]:
    """`X-Hermes-If-Match: title=<sha256>;content=<sha256>` (raw stored field hashes)."""
    value = ";".join(f"{name}={digest}" for name, digest in hashes.items())
    return {CONDITIONAL_HEADER: value}


def _confirmed(response: httpx.Response) -> bool:
    return "checked" in response.headers.get(CONDITIONAL_CONFIRMATION, "")


async def conditional_support(site: dict[str, str], mode: RunMode) -> str | None:
    """None when the site's hermes-cw plugin advertises compare-and-set writes; else why not."""
    try:
        response = await _client(site, mode).get(
            f"{site['base_url']}/wp-json/{CONDITIONAL_PROTOCOL}/v1/capabilities"
        )
    except httpx.HTTPError as exc:
        return f"CONDITIONAL_WRITE_UNKNOWN:{type(exc).__name__}"
    if response.status_code == 404:
        return "CONDITIONAL_WRITE_UNSUPPORTED"
    if response.status_code != 200:
        return f"CONDITIONAL_WRITE_UNKNOWN:HTTP_{response.status_code}"
    try:
        payload = response.json()
    except ValueError:
        return "CONDITIONAL_WRITE_UNKNOWN:INVALID_JSON"
    if (
        not isinstance(payload, dict)
        or payload.get("protocol") != CONDITIONAL_PROTOCOL
        or not isinstance(payload.get("version"), int)
        or payload["version"] < 1
        or CONDITIONAL_FEATURE not in (payload.get("features") or [])
    ):
        return "CONDITIONAL_WRITE_UNSUPPORTED"
    return None


def _conditional_required(mode: RunMode) -> bool:
    return (
        mode == RunMode.PRODUCTION_APPROVED
        or get_settings().wordpress_staging_require_conditional_writes
    )


async def _change_lock_problem(mutation_id: str) -> str | None:
    """Production: the AXIOM ledger must still show this mutation as the site's holder."""
    intent = await write_safety.get_intent(mutation_id)
    if intent is None:
        return "NO_INTENT"
    if intent.get("change_lock_seq") is None or not intent.get("change_lock_site"):
        return "CHANGE_LOCK_NOT_HELD"
    return await change_control.verify_holder(
        get_settings(),
        str(intent["change_lock_site"]),
        mutation_id,
        int(intent["change_lock_seq"]),
    )


@activity.defn
async def wordpress_apply_mutation(
    mutation_payload: dict[str, Any], snapshot_payload: dict[str, Any], mode: str
) -> dict[str, Any]:
    """Superseded by wordpress_apply_reserved: writes without a reservation are refused."""
    mutation = WordPressMutation.model_validate(mutation_payload)
    if get_settings().site_paused(mutation.site_id, mutation.target_url):
        raise PermissionError(f"Edits to {mutation.site_id} are paused (WORDPRESS_PAUSED_SITES)")
    raise PermissionError(
        "Unreserved WordPress writes are disabled; the reservation protocol is required"
    )


def classify_failure(exc: BaseException) -> str:
    """NOT_APPLIED when WordPress cannot have stored the change; AMBIGUOUS when it might have."""
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if 300 <= code < 500 and code != 408:
            return "NOT_APPLIED"
        return "AMBIGUOUS"
    if isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout | httpx.PoolTimeout):
        return "NOT_APPLIED"
    return "AMBIGUOUS"


def _receipt(
    mutation: WordPressMutation,
    snapshot: WordPressSnapshot,
    status: str,
    *,
    fencing_token: int,
    detail: str | None = None,
    after_sha256: str | None = None,
    backup_path: str | None = None,
) -> dict[str, Any]:
    return MutationReceipt(
        mutation_id=mutation.mutation_id,
        site_id=mutation.site_id,
        post_id=mutation.post_id,
        post_type=snapshot.post_type,
        target_url=mutation.target_url,
        status=status,
        before_sha256=_hash_snapshot(snapshot),
        after_sha256=after_sha256,
        backup_path=backup_path,
        fencing_token=fencing_token,
        field=write_safety.mutation_field(mutation),
        detail=detail[:1000] if detail else None,
    ).model_dump(mode="json")


def guard_problems(mutation: WordPressMutation, current: str) -> list[str]:
    if mutation.mutation_type == MutationType.TITLE:
        return content_guard.check_title(mutation.value)
    return content_guard.check_content(current, mutation.value, site_key(mutation.target_url))


@activity.defn
async def wordpress_apply_reserved(
    mutation_payload: dict[str, Any],
    snapshot_payload: dict[str, Any],
    mode: str,
    fencing_token: int,
) -> dict[str, Any]:
    """At most one write attempt for a reserved mutation. Returns a receipt; never retries."""
    run_mode = RunMode(mode)
    mutation = WordPressMutation.model_validate(mutation_payload)
    snapshot = WordPressSnapshot.model_validate(snapshot_payload)
    field = write_safety.mutation_field(mutation)

    def receipt(status: str, **kwargs: Any) -> dict[str, Any]:
        return _receipt(mutation, snapshot, status, fencing_token=fencing_token, **kwargs)

    if run_mode not in write_safety.WRITE_MODES:
        return receipt("NOT_APPLIED", detail=f"MODE_DOES_NOT_WRITE:{run_mode.value}")
    if snapshot.mode and snapshot.mode != (
        RunMode.STAGING.value if run_mode == RunMode.STAGING else RunMode.PRODUCTION_APPROVED.value
    ):
        return receipt("NOT_APPLIED", detail="SNAPSHOT_FROM_OTHER_ENVIRONMENT")
    if mutation.site_id != snapshot.site_id or mutation.post_id != snapshot.post_id:
        return receipt("NOT_APPLIED", detail="SNAPSHOT_MISMATCH")
    try:
        _write_allowed(mutation)
    except PermissionError as exc:
        return receipt("NOT_APPLIED", detail=f"FIELD_UPDATES_DISABLED: {exc}")
    if run_mode == RunMode.PRODUCTION_APPROVED and not get_settings().allow_production_writes:
        return receipt("NOT_APPLIED", detail="PRODUCTION_WRITES_DISABLED")
    try:
        site = _credentials(mutation.site_id, run_mode)
    except SiteConfigError as exc:
        return receipt("NOT_APPLIED", detail=f"SITE_CONFIG: {exc}")

    if run_mode == RunMode.PRODUCTION_APPROVED:
        # The ownership contract names one writer per scope; Hermes writes none another engine
        # owns, and none at all while the contract cannot be read (services/write_ownership.py).
        owned = await write_ownership.write_refusal(get_settings(), mutation.mutation_type)
        if owned:
            return receipt("NOT_APPLIED", detail=owned)
        lock_problem = await _change_lock_problem(mutation.mutation_id)
        if lock_problem:
            return receipt("NOT_APPLIED", detail=lock_problem)
    if _conditional_required(run_mode):
        unsupported = await conditional_support(site, run_mode)
        if unsupported:
            return receipt("NOT_APPLIED", detail=unsupported)

    margin = write_safety.boundary_margin_seconds()
    before_field = snapshot.title_raw if field == "title" else snapshot.content_raw
    refusal = await write_safety.begin_write(
        mutation.mutation_id,
        fencing_token,
        intended_sha256=sha256_text(mutation.value),
        before_sha256=sha256_text(before_field),
        margin_seconds=margin,
    )
    if refusal is not None:
        # Fenced out, lease lost, paused, or already attempted: WordPress is not touched. A
        # REFUSED receipt makes the workflow reconcile from the intent instead of assuming.
        refused = refusal.startswith(("FENCED", "NOT_RESERVED", "NO_INTENT"))
        return receipt("REFUSED" if refused else "NOT_APPLIED", detail=refusal)

    async def not_applied(reason: str) -> dict[str, Any]:
        await write_safety.set_intent_state(
            mutation.mutation_id, "NOT_APPLIED", reason, from_states=("WRITING",)
        )
        return receipt("NOT_APPLIED", detail=reason)

    try:
        current = await _read_item(site, run_mode, snapshot.post_type, snapshot.post_id)
    except (httpx.HTTPError, ValueError) as exc:
        return await not_applied(f"PRECHECK_READ_FAILED:{type(exc).__name__}")
    current_title, current_content = _raw_field(current, "title"), _raw_field(current, "content")
    if current_title is None or current_content is None:
        return await not_applied("PRECHECK_NO_RAW_FIELDS")
    expected_title = snapshot.title_sha256 or sha256_text(snapshot.title_raw)
    expected_content = snapshot.content_sha256 or sha256_text(snapshot.content_raw)
    if (
        sha256_text(current_title) != expected_title
        or sha256_text(current_content) != expected_content
    ):
        return await not_applied("CONCURRENT_EDIT: post changed since the snapshot")
    if snapshot.modified_gmt and current.get("modified_gmt") not in (None, snapshot.modified_gmt):
        return await not_applied("CONCURRENT_EDIT: modified_gmt changed since the snapshot")
    problems = guard_problems(mutation, current_title if field == "title" else current_content)
    if problems:
        return await not_applied("CONTENT_GUARD: " + "; ".join(problems))

    snapshot_json = snapshot.model_dump_json()
    backup_path: str | None
    try:
        backup_path = await asyncio.to_thread(_backup_snapshot, snapshot, mutation.mutation_id)
    except OSError:
        backup_path = None  # the database copy below is the durable rollback source
    if not await write_safety.record_backup(mutation.mutation_id, backup_path, snapshot_json):
        return await not_applied("BACKUP_NOT_RECORDED")

    late = await write_safety.final_check(mutation.mutation_id, fencing_token, margin)
    if late is not None:
        return receipt("NOT_APPLIED", detail=f"FINAL_CHECK:{late}", backup_path=backup_path)

    body = {field: mutation.value}
    headers = precondition(title=expected_title, content=expected_content)
    try:
        response = await _client(site, run_mode).post(
            _item_endpoint(site["base_url"], snapshot.post_type, mutation.post_id),
            params={"context": "edit", "_fields": "id,title,content,modified_gmt"},
            json=body,
            headers=headers,
        )
        if response.status_code == 412:
            return await not_applied("CONCURRENT_EDIT: WordPress precondition failed (412)")
        response.raise_for_status()
        stored = _raw_field(response.json(), field)
    except (httpx.HTTPError, ValueError) as exc:
        outcome = classify_failure(exc) if isinstance(exc, httpx.HTTPError) else "AMBIGUOUS"
        detail = f"{outcome}: {type(exc).__name__}"
        await write_safety.set_intent_state(
            mutation.mutation_id, outcome, detail, from_states=("WRITING",)
        )
        return receipt(outcome, detail=detail, backup_path=backup_path)
    confirmed = _confirmed(response)
    await write_safety.record_conditional(mutation.mutation_id, confirmed)
    if not confirmed and _conditional_required(run_mode):
        # The plugin vanished between the capability check and the write: the change landed
        # without the compare-and-set. It is still recorded and validated as a normal write.
        logger.warning("write %s landed without a confirmed precondition", mutation.mutation_id)

    if stored is None:
        await write_safety.set_intent_state(
            mutation.mutation_id, "AMBIGUOUS", "no raw field in response", from_states=("WRITING",)
        )
        return receipt("AMBIGUOUS", detail="no raw field in response", backup_path=backup_path)
    after = sha256_text(stored)
    moved = await write_safety.set_intent_state(
        mutation.mutation_id, "APPLIED", None, from_states=("WRITING",)
    )
    if not moved:
        # Someone (a reconciler) changed the intent while the request was in flight.
        await write_safety.set_intent_state(
            mutation.mutation_id,
            "AMBIGUOUS",
            "write landed after the intent changed",
            from_states=("NOT_APPLIED", "CONFLICT"),
        )
        return receipt("AMBIGUOUS", detail="intent changed during write", backup_path=backup_path)
    return receipt(
        "APPLIED",
        after_sha256=after,
        backup_path=backup_path,
        detail=None if confirmed else "UNCONFIRMED_PRECONDITION",
    )


@activity.defn
async def wordpress_reconcile_intent(mutation_id: str) -> dict[str, Any]:
    """Resolve WRITING/AMBIGUOUS by reading WordPress: APPLIED, NOT_APPLIED or CONFLICT."""
    intent = await write_safety.get_intent(mutation_id)
    if intent is None:
        return {"mutation_id": mutation_id, "state": "NO_INTENT"}
    if intent["state"] not in ("WRITING", "AMBIGUOUS"):
        return {"mutation_id": mutation_id, "state": intent["state"]}
    mode = RunMode(str(intent["mode"]))
    site = _credentials(str(intent["site_id"]), mode)
    item = await _read_item(site, mode, str(intent["post_type"]), int(intent["post_id"]))
    raw = _raw_field(item, str(intent["field"]))
    if raw is None:
        return {"mutation_id": mutation_id, "state": intent["state"], "detail": "no raw field"}
    digest = sha256_text(raw)
    if digest == intent["intended_sha256"]:
        state, detail = "APPLIED", "reconciled: WordPress holds the intended value"
    elif digest == intent["before_sha256"]:
        state, detail = "NOT_APPLIED", "reconciled: WordPress still holds the previous value"
    else:
        state, detail = "CONFLICT", "reconciled: WordPress holds neither value (another editor)"
    moved = await write_safety.set_intent_state(
        mutation_id, state, detail, from_states=("WRITING", "AMBIGUOUS")
    )
    if not moved:
        current = await write_safety.get_intent(mutation_id)
        return {"mutation_id": mutation_id, "state": current["state"] if current else "NO_INTENT"}
    result: dict[str, Any] = {"mutation_id": mutation_id, "state": state, "detail": detail}
    if state == "APPLIED":
        result["receipt"] = MutationReceipt(
            mutation_id=mutation_id,
            site_id=str(intent["site_id"]),
            post_id=int(intent["post_id"]),
            post_type=str(intent["post_type"]),
            target_url=str(intent["target_url"]),
            status="APPLIED",
            before_sha256=str(intent["before_sha256"]),
            after_sha256=digest,
            backup_path=intent.get("backup_path"),
            fencing_token=int(intent["fencing_token"]),
            field=str(intent["field"]),
            detail=detail,
        ).model_dump(mode="json")
    return result


async def _public_check(snapshot: WordPressSnapshot, target_url: str) -> list[str]:
    before = snapshot.public_signals or {}
    after = (await fetch_signals(shared_client("public-pages"), target_url)).as_dict()
    problems: list[str] = []
    if after.get("error"):
        problems.append(f"PUBLIC_FETCH_FAILED:{after['error']}")
        return problems
    if before.get("status") == 200 and after.get("status") != 200:
        problems.append(f"PUBLIC_STATUS_{after.get('status')}")
    if before.get("canonical") and after.get("canonical") != before.get("canonical"):
        problems.append("CANONICAL_CHANGED")
    if before.get("noindex") is False and after.get("noindex"):
        problems.append("NOINDEX_ADDED")
    if (before.get("final_url") or target_url) != (after.get("final_url") or target_url):
        problems.append("FINAL_URL_CHANGED")
    return problems


@activity.defn
async def wordpress_validate_reserved(
    mutation_payload: dict[str, Any],
    receipt_payload: dict[str, Any],
    snapshot_payload: dict[str, Any],
    mode: str,
) -> dict[str, Any]:
    """Authenticated field check, then (production) public render checks."""
    run_mode = RunMode(mode)
    mutation = WordPressMutation.model_validate(mutation_payload)
    receipt = MutationReceipt.model_validate(receipt_payload)
    snapshot = WordPressSnapshot.model_validate(snapshot_payload)
    site = _credentials(mutation.site_id, run_mode)
    item = await _read_item(site, run_mode, receipt.post_type, mutation.post_id)
    field = write_safety.mutation_field(mutation)
    problems: list[str] = []
    if _raw_field(item, field) != mutation.value:
        problems.append(f"{field.upper()}_MISMATCH")
    if run_mode == RunMode.PRODUCTION_APPROVED and not problems:
        problems.extend(await _public_check(snapshot, mutation.target_url))
    status = "VALIDATION_FAILED" if problems else "VALIDATED"
    return receipt.model_copy(
        update={"status": status, "validation_error": "; ".join(problems) or None}
    ).model_dump(mode="json")


@activity.defn
async def wordpress_validate_mutation(
    mutation_payload: dict[str, Any], receipt_payload: dict[str, Any]
) -> dict[str, Any]:
    """Legacy signature (in-flight workflows)."""
    mutation = WordPressMutation.model_validate(mutation_payload)
    receipt = MutationReceipt.model_validate(receipt_payload)
    site = _credentials(mutation.site_id)
    item = await _read_item(site, RunMode.PRODUCTION_APPROVED, receipt.post_type, mutation.post_id)
    field = "title" if mutation.mutation_type == MutationType.TITLE else "content"
    if _raw_field(item, field) != mutation.value:
        return receipt.model_copy(
            update={"status": "VALIDATION_FAILED", "validation_error": f"{field} mismatch"}
        ).model_dump(mode="json")
    return receipt.model_copy(update={"status": "VALIDATED"}).model_dump(mode="json")


async def _load_backup(mutation_id: str, backup_path: str | None) -> WordPressSnapshot:
    """The pre-write snapshot: the copy stored with the intent first, the backup file second."""
    stored = await write_safety.backup_snapshot_json(mutation_id)
    if stored:
        return WordPressSnapshot.model_validate_json(stored)
    if not backup_path:
        raise ValueError("Rollback has no stored snapshot and no backup path")
    raw_snapshot = await asyncio.to_thread(Path(backup_path).read_text, encoding="utf-8")
    return WordPressSnapshot.model_validate_json(raw_snapshot)


async def _restore_field(
    site: dict[str, str],
    mode: RunMode,
    backup: WordPressSnapshot,
    field: str,
    current: dict[str, str],
) -> str:
    """Write `field` back to the backup value only while the post still holds `current` (both
    fields: WordPress rewrites every column on update, so an unpinned field could be reverted),
    compare-and-set when the site supports it, then verify with an independent read."""
    previous = backup.title_raw if field == "title" else backup.content_raw
    headers = (
        precondition(**{name: sha256_text(value) for name, value in current.items()})
        if await conditional_support(site, mode) is None
        else {}
    )
    response = await _client(site, mode).post(
        _item_endpoint(site["base_url"], backup.post_type, backup.post_id),
        params={"context": "edit", "_fields": "id,title,content"},
        json={field: previous},
        headers=headers,
    )
    if response.status_code == 412:
        return "ROLLBACK_CONFLICT"
    response.raise_for_status()
    verified = _raw_field(await _read_item(site, mode, backup.post_type, backup.post_id), field)
    if verified != previous:
        # Raised so the activity retries: the next attempt re-reads and decides again.
        raise RuntimeError(f"rollback not verified: {field} does not hold the previous value")
    return "ROLLED_BACK"


@activity.defn
async def wordpress_rollback_reserved(
    mutation_payload: dict[str, Any], receipt_payload: dict[str, Any], mode: str
) -> dict[str, Any]:
    """Field-level, conflict-safe rollback: restore the changed field from the stored snapshot
    only while WordPress still holds the value this mutation wrote (compare-and-set where
    supported), then verify by reading it back. Idempotent (already restored = done)."""
    run_mode = RunMode(mode)
    mutation = WordPressMutation.model_validate(mutation_payload)
    receipt = MutationReceipt.model_validate(receipt_payload)
    backup = await _load_backup(mutation.mutation_id, receipt.backup_path)
    field = write_safety.mutation_field(mutation)
    previous = backup.title_raw if field == "title" else backup.content_raw
    site = _credentials(mutation.site_id, run_mode)
    item = await _read_item(site, run_mode, backup.post_type, backup.post_id)
    both = {name: _raw_field(item, name) for name in ("title", "content")}
    current = both[field]
    if current == previous:
        state, detail = "ROLLED_BACK", "already holds the previous value (verified by read)"
    elif current != mutation.value:
        state, detail = "ROLLBACK_CONFLICT", "post changed after the write; not overwritten"
    else:
        pinned = {name: value for name, value in both.items() if value is not None}
        state = await _restore_field(site, run_mode, backup, field, pinned)
        detail = (
            "restored the changed field; verified by an independent read"
            if state == "ROLLED_BACK"
            else "post changed during rollback (412); not overwritten"
        )
    await write_safety.set_intent_state(
        mutation.mutation_id,
        state,
        detail,
        from_states=("APPLIED", "VALIDATION_FAILED", "VALIDATED"),
    )
    return receipt.model_copy(
        update={"status": state, "rolled_back": state == "ROLLED_BACK", "detail": detail}
    ).model_dump(mode="json")


@activity.defn
async def wordpress_rollback_mutation(receipt_payload: dict[str, Any]) -> dict[str, Any]:
    """Legacy signature (in-flight workflows). Legacy receipts do not say which field was written,
    so only a single field that differs from the backup is restored, never the post status;
    when both fields differ the post is left alone as a conflict. Verified by an independent read.
    """
    receipt = MutationReceipt.model_validate(receipt_payload)
    backup = await _load_backup(receipt.mutation_id, receipt.backup_path)
    site = _credentials(backup.site_id)
    mode = RunMode.PRODUCTION_APPROVED
    item = await _read_item(site, mode, backup.post_type, backup.post_id)
    current = {name: _raw_field(item, name) for name in ("title", "content")}
    previous = {"title": backup.title_raw, "content": backup.content_raw}
    changed = [name for name in ("title", "content") if current[name] != previous[name]]
    if not changed:
        state, detail = "ROLLED_BACK", "already holds the previous values (verified by read)"
    elif len(changed) > 1 or current[changed[0]] is None:
        state, detail = "ROLLBACK_CONFLICT", "title and content both changed; not overwritten"
    else:
        name = changed[0]
        pinned = {key: value for key, value in current.items() if value is not None}
        state = await _restore_field(site, mode, backup, name, pinned)
        detail = f"restored {name} only; verified by an independent read"
    return receipt.model_copy(
        update={"status": state, "rolled_back": state == "ROLLED_BACK", "detail": detail}
    ).model_dump(mode="json")
